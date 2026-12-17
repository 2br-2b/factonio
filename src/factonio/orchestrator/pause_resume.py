"""Owner action: resume one paused Workstream from the state it is in now (`hermes factonio resume`).

Resume runs only when the owner asks; nothing finishes, retries or repairs it in the background. It recomputes
everything from the live board and the Decision Trail every time it runs and never reads a stored plan. It records its
one ``resume_workstream`` row first, result ``resuming`` and the plan as intent (owner decisions d_a94f36af5537,
d_0c058598037f), then (re)creates the pause's hold Card if it is
missing, archives every unfinished Verify Card created before it, and starts one fresh full round per due Unit (from
recorded Build heads and targets, completed rounds and land records) as children of the hold Card, verifying each
Unit's exact recorded commit. It finishes only when a final board read shows every fresh round whole under the hold:
then it links and unblocks the Cards the pause stopped under the hold and completes the hold, which releases all of
them at once (owner decision d_26a3bed82418). Until the hold is completed by resume the Workstream reads paused, so a
resume that cannot finish leaves it paused and returns one ``resume_incomplete`` result; the owner's next resume
finishes it. Resume approves nothing and refuses (``state_unknown``, raised as `StateUnknown`) while any fact it needs
cannot be read before its row.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping, Optional

from ..config.config import PLUGIN_ID, kanban_spawn_lock
from ..foundation.store_kanban import (
    CardStateUnknown,
    board_file,
    load_runs_by_task,
    open_board,
    open_board_ro,
    owner_action,
    resolve_kanban_db_path,
)
from ..foundation.vocabulary import MECHANICAL_VERIFY_DECISION, RESUME_WORKSTREAM_DECISION, StateUnknown
from ..trail import query_decisions_by_name, query_decisions_in_append_order
from ..trail.pause import require_writable
from ..trail.store import iso, store_errors
from ..verification.panel import card_targets, parse_json_dict, parse_unit_slug
from ..verification.pause import (
    FORGE_DECISIONS,
    HOLD_RELEASED_RESULT,
    NO_LONGER_DUE,
    RESUMING_RESULT,
    VERIFY_CARD_PHASES,
    build_handoff,
    build_target,
    card_phase,
    counted,
    incomplete_result,
    missing_reviewers,
    needs_live_head,
    newest_builds,
    resume_plan,
    round_card_ids,
    round_ids_of,
    round_lane_ids,
    unknown_result,
)
from .common import facade
from .pause import (
    block_reason,
    board_errors,
    board_lock,
    ensure_hold,
    held_ids,
    is_verify_card,
    on_pause_board,
    open_holds,
    pause_holds,
    read_state,
    recorded_target,
    released_hold_pauses,
    row_board,
    started_cards,
    unfinished_verify_cards,
    work_cards,
    workstream_tasks,
)
from .pause_owner import decision_why, pending_decisions, preflight, record_pause_once, refused, repo_slug, reported_pending, unknown_workstream

def _pending_decisions(workstream: str, board: Optional[str]) -> int:
    return pending_decisions(workstream, board)


# --- facts -----------------------------------------------------------------------------------------------------------


def _epoch_iso(value: Any) -> Optional[str]:
    from datetime import datetime, timezone

    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return iso(datetime.fromtimestamp(value, timezone.utc))


def _evidence(row: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = row.get("evidence")
    return raw if isinstance(raw, Mapping) else {}


def _canonical_repo(value: Any, workstream_repo: str) -> Optional[str]:
    """One spelling per registered Repository (its ``repo``), so a slug and an ``owner/name`` target compare equal."""
    spec = str(value or workstream_repo or "")
    entry = facade().get_repo(spec) if spec else None
    return str(entry.get("repo") or entry.get("slug")) if entry is not None else (spec or None)


def live_head(target: Mapping[str, Any], workstream_repo: str) -> Optional[str]:
    """The head ``target``'s branch or Change points at right now, else ``None``: the fallback for a Build that
    recorded no head, and the live head an unfinished round's report names beside the recorded one."""
    from ..repos.forge import entry_checkout, inspect_forge_change
    from ..repos.git_ops import verify_commit

    entry = facade().get_repo(str(target.get("repo") or workstream_repo))
    try:
        if target.get("branch") and entry is not None:
            checkout = entry_checkout(entry)
            return verify_commit(checkout, f"refs/heads/{target['branch']}") if checkout else None
        if target.get("pr_number") is not None and entry is not None:
            return inspect_forge_change(entry, target["pr_number"]).head_sha
    except Exception:
        return None
    return None


def _build_fact(task: Mapping[str, Any], runs: list[dict[str, Any]], repo: str) -> dict[str, Any]:
    """One Build's target (structured handoff facts first, `build_target`) and the head it recorded."""
    pr, local = card_targets(dict(task), runs)
    target = build_target(pr, local, build_handoff([parse_json_dict(r.get("metadata")) for r in runs]))
    return {"card_id": str(task["id"]), "branch": target["branch"], "pr_number": target["pr_number"],
            "base_branch": target["base_branch"], "repo": _canonical_repo(target["repo"], repo),
            "unit": parse_unit_slug(task.get("body")), "completed_at": _epoch_iso(task.get("completed_at")) or "",
            "recorded_head": target["head_sha"]}


def _rounds(workstream: str, tasks: list[dict[str, Any]], repo: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(completed, rounds)`` of ``workstream``'s recorded Verification rounds (canonical or legacy evidence): the
    identity (repository, target, Unit, head) of each round whose required Cards (`round_card_ids`) are all
    ``done``, and of every round with the Cards it names (`round_lane_ids`)."""
    done = {str(t["id"]) for t in tasks if t["status"] == "done"}
    completed, rounds = [], []
    for row in query_decisions_by_name("spawn_verify", workstream=workstream):
        ev = _evidence(row)
        fact = {"repo": _canonical_repo(row.get("repo_slug"), repo), "branch": ev.get("branch"),
                "pr_number": ev.get("pr_number"), "unit": ev.get("unit"), "head_sha": ev.get("head_sha")}
        ids = round_card_ids(ev)
        if ids is not None and all(i in done for i in ids):
            completed.append(fact)
        rounds.append({**fact, "card_ids": round_lane_ids(ev)})
    return completed, rounds


def _change_fact(row: Mapping[str, Any], repo: str, head: Any) -> dict[str, Any]:
    """A ``land_change`` / ``restack_change`` row as a target fact: ``change_id`` is a branch or a Change number."""
    change = _evidence(row).get("change_id")
    target: dict[str, Any] = {"branch": change} if isinstance(change, str) else {"pr_number": change}
    return {**target, "repo": _canonical_repo(_evidence(row).get("repo") or row.get("repo_slug"), repo),
            "head_sha": head, "ts": row.get("ts")}


def _landed(repo: str) -> list[dict[str, Any]]:
    """Every ``land_change`` row with result ``merged``, of any Workstream (a landing may record none)."""
    return [_change_fact(r, repo, None) for r in query_decisions_by_name("land_change") if r.get("result") == "merged"]


def _restacks(repo: str) -> list[dict[str, Any]]:
    """Every sent restack of any Workstream (the owner CLI records them unscoped); a Build matches its own by
    repository and target (`recorded_head`)."""
    rows = [r for r in query_decisions_by_name("restack_change")
            if r.get("result") in FORGE_DECISIONS["restack_change"] and not _evidence(r).get("dry_run")]
    return [_change_fact(r, repo, _evidence(r).get("new_head_sha")) for r in rows]


def _mv_results(workstream: str, repo: str) -> list[dict[str, Any]]:
    """Every Mechanical Verification result of ``workstream`` in Decision Trail append order (oldest first), with the
    target, head and Unit it checked (`mv_failed_keys` keeps the newest per identity)."""
    rows = query_decisions_in_append_order((MECHANICAL_VERIFY_DECISION,), workstream=workstream)
    return [{"repo": _canonical_repo(_evidence(r).get("repo") or r.get("repo_slug"), repo),
             "branch": _evidence(r).get("branch"), "pr_number": _evidence(r).get("pr_number"),
             "unit": _evidence(r).get("unit"), "head_sha": _evidence(r).get("head_sha"), "result": r.get("result")}
            for r in rows]


def _builds(conn: sqlite3.Connection, tasks: list[dict[str, Any]], repo: str, facts: Mapping[str, Any]
            ) -> list[dict[str, Any]]:
    """The newest done Build of each Unit; its live branch is read only when `needs_live_head` allows it."""
    builds = newest_builds([{**t, "unit": parse_unit_slug(t.get("body"))} for t in work_cards(tasks)
                            if card_phase(t) == "build"])
    with board_errors(str(facts["workstream"])):
        runs = load_runs_by_task(conn, [b["id"] for b in builds]) if builds else {}
    out = [_build_fact(b, list(runs.get(b["id"]) or []), repo) for b in builds]
    for fact in out:
        if needs_live_head(fact, facts):
            fact["live_head"] = live_head(fact, repo)
    return out


def _resume_facts(conn: sqlite3.Connection, workstream: str, pause_id: str, own: set[str], board: Optional[str]
                  ) -> dict[str, Any]:
    """Every fact `resume_plan` needs, read now from the board and the Decision Trail (git only for the fallback);
    a store that cannot be read is `StateUnknown` naming it. ``own``: this run's own fresh Cards."""
    with board_errors(workstream):
        tasks = workstream_tasks(conn, workstream)
        unfinished = unfinished_verify_cards(tasks)
        verify = [str(t["id"]) for t in unfinished]
        facts: dict[str, Any] = {
            "workstream": workstream, "pause_id": pause_id, "verify_cards": verify, "own": sorted(own),
            "held": [i for i in held_ids(conn, tasks) if i not in verify],
            "verify_blocked": [{"card_id": str(t["id"]), "block_reason": block_reason(conn, t["id"])}
                               for t in unfinished if t["status"] == "blocked"],
            "blocked": [{"card_id": str(t["id"]), "block_reason": block_reason(conn, t["id"])}
                        for t in work_cards(tasks) if t["status"] == "blocked" and not is_verify_card(t)],
            "done_verify": [str(t["id"]) for t in work_cards(tasks) if t["status"] == "done" and is_verify_card(t)]}
    with store_errors(workstream):
        repo = repo_slug(workstream)
        facts["completed"], facts["rounds"] = _rounds(workstream, tasks, repo)
        facts.update(landed=_landed(repo), restacks=_restacks(repo), mv_results=_mv_results(workstream, repo))
    facts["pending_decisions"] = _pending_decisions(workstream, board)
    facts["builds"] = _builds(conn, tasks, repo, facts)
    return facts


def _plan(conn: sqlite3.Connection, workstream: str, pause_id: str, board: Optional[str],
          own: Optional[set[str]] = None) -> dict[str, Any]:
    """`resume_plan` over facts read now (reads only); `StateUnknown` names the store that could not be read."""
    try:
        return resume_plan(_resume_facts(conn, workstream, pause_id, own or set(), board))
    except ValueError as exc:  # a fact that does not parse (a Repository entry, a recorded target)
        raise CardStateUnknown(f"the resume facts cannot be read ({exc})", workstream) from None


def _archive(conn: sqlite3.Connection, items: list[Mapping[str, Any]], done: list[dict[str, Any]]) -> None:
    """Archive each Verify Card of ``items``, its reason recorded on the Card first, appending each archived one to
    ``done``; a Card Hermes does not archive raises ``RuntimeError`` naming it."""
    from hermes_cli import kanban_db

    for item in items:
        task = kanban_db.get_task(conn, item["card_id"])
        if task is not None and task.status == "archived":
            continue
        kanban_db.add_comment(conn, item["card_id"], PLUGIN_ID, item["reason"])
        if not kanban_db.archive_task(conn, item["card_id"]):
            raise RuntimeError(f"archiving Verify Card {item['card_id']} failed")
        done.append({"card_id": str(item["card_id"]), "reason": item["reason"]})


# --- one fresh round ---------------------------------------------------------------------------------------------


def resume_lock(board: Optional[str], workstream: str) -> Any:
    """Serializes one Workstream's resumes end to end (a second resume waits, then finds the first one's work). Taken
    before the board lock and never inside it."""
    db = resolve_kanban_db_path(board)
    return kanban_spawn_lock(db.with_name(f"{db.name}.resume-{workstream}"))


def _store_failure(exc: BaseException) -> bool:
    return isinstance(exc, (StateUnknown, sqlite3.Error, OSError))


def _start(workstream: str, pause_id: str, item: Mapping[str, Any], board: Optional[str]) -> dict[str, Any]:
    """Create one fresh full round for a due Unit at its exact recorded head (Mechanical Verification and every Card
    verify that commit, never the live branch): ``{cards, note, store}``, ``note`` saying which lane is missing and
    why when the round is not whole, ``store`` when a store failed. Every gate stays in `spawn_verification_pair`,
    which creates the Cards under the hold Card (``resume_of``)."""
    build, head = item["card_id"], str(item["head_sha"])
    target: dict[str, Any] = ({"pr_number": item["pr_number"]} if item.get("pr_number") is not None else
                              {"branch": item["branch"], "base_branch": item.get("base_branch")})
    try:
        res = facade().spawn_verification_pair(str(item.get("repo") or ""), workstream, impl_card_id=build,
                                               unit=item.get("unit"), board=board, resume_of=pause_id,
                                               head_sha=head, **target)
    except Exception as exc:  # nothing is final: the Unit stays due for the owner's next resume
        lane = next((n[5:] for n in getattr(exc, "__notes__", ()) if str(n).startswith("lane ")), None)
        what = f"The {lane} Card" if lane else "Verification"
        return {"cards": [], "store": _store_failure(exc),
                "note": f"{what} for build {build} at {head[:12]} was not created: {exc}"}
    if res.get("ok") is not True:
        why = res.get("error") or "; ".join(str(r) for r in res.get("mechanical_verify_reasons") or ()) \
            or res.get("blocked_by") or "no Verification Card was created"
        live = live_head(item, str(item.get("repo") or ""))
        drift = f" (recorded head {head}, live head {live or 'unresolved'})" if live != head else ""
        return {"cards": [], "store": res.get("blocked_by") == "state_unknown",
                "note": f"Verification for build {build} at its recorded head {head[:12]} is waiting: {why}{drift}"}
    ids, missing = round_ids_of(res), missing_reviewers(res)
    note = (f"Verification for build {build} is missing required reviewer(s) {', '.join(missing)}" if missing else
            None if ids is not None else f"The round for build {build} reported an incomplete set of Cards")
    return {"cards": ids or [], "note": note, "store": False}


# --- the release -----------------------------------------------------------------------------------------------------


def unblock_under_hold(conn: sqlite3.Connection, workstream: str, pause_id: str, unblock: Iterable[str]
                       ) -> list[str]:
    """Link each ``unblock`` Card (stopped with a ``workstream_paused:`` reason, `resume_plan`) under the pause's
    open hold Card and unblock it there, where it stays unstarted until `release_holds`; returns them. A board
    operation that fails raises (``RuntimeError`` names it): the hold stays open and the Workstream paused."""
    from hermes_cli import kanban_db

    mine = pause_holds(workstream_tasks(conn, workstream), pause_id)
    if not mine:
        raise RuntimeError(f"the hold Card of pause {pause_id} is missing")
    unblocked = []
    for card in unblock:
        if card not in kanban_db.child_ids(conn, mine[0]):
            kanban_db.link_tasks(conn, mine[0], card)
        if not kanban_db.unblock_task(conn, card):
            raise RuntimeError(f"unblocking Card {card} under the hold Card {mine[0]} failed")
        unblocked.append(card)
    return unblocked


def release_holds(conn: sqlite3.Connection, workstream: str, pause_id: str, *, summary: str
                  ) -> list[dict[str, str]]:
    """Release pause ``pause_id`` in one step (owner decision d_26a3bed82418): complete every other open hold Card,
    then the pause's own with `HOLD_RELEASED_RESULT`, releasing every Card under it. That durable completion is
    resume's one commit point: a failure before it raises (still paused); after it nothing raises, and which side a
    ``complete_task`` failure fell on is read back from the hold Card (`_hold_committed`). Returns the warnings."""
    from hermes_cli import kanban_db

    tasks = workstream_tasks(conn, workstream)
    mine = pause_holds(tasks, pause_id)
    if not mine:
        raise RuntimeError(f"the hold Card of pause {pause_id} is missing")
    for hold_id in (h for h in open_holds(tasks) if h not in mine):
        if not kanban_db.complete_task(conn, hold_id, result=HOLD_RELEASED_RESULT, summary=summary):
            raise RuntimeError(f"completing the hold Card {hold_id} failed")
    try:
        done, failure = kanban_db.complete_task(conn, mine[0], result=HOLD_RELEASED_RESULT, summary=summary), None
    except Exception as exc:
        done, failure = False, exc
    warnings = [] if done else _hold_committed(conn, workstream, pause_id, mine[0], failure)
    return warnings + _after_release(conn, workstream, pause_id, mine[1:], summary)


class ReleaseUnknown(CardStateUnknown):
    """Completing the hold Card failed and its durable state cannot be read: whether resume committed is unknown."""


def _hold_committed(conn: sqlite3.Connection, workstream: str, pause_id: str, hold_id: str,
                    failure: Optional[BaseException]) -> list[dict[str, str]]:
    """Re-read the hold Card after ``complete_task`` raised ``failure`` or returned false: completed, the release
    committed and ``failure`` (Hermes's post-commit work) is a warning; open, it raises; unreadable, `ReleaseUnknown`."""
    try:
        committed = pause_id in released_hold_pauses(conn, workstream)
    except Exception as exc:
        raise ReleaseUnknown(f"completing the hold Card {hold_id} failed ({failure or 'refused'}) and whether it "
                             f"committed cannot be read ({exc})", workstream) from None
    if not committed:
        raise failure or RuntimeError(f"completing the hold Card {hold_id} failed")
    return [{"read": f"Hermes's completion of the hold Card {hold_id}", "error": str(failure or "it returned false")}]


def _after_release(conn: sqlite3.Connection, workstream: str, pause_id: str, rest: list[str], summary: str
                   ) -> list[dict[str, str]]:
    """What follows the commit point of `release_holds`: complete the pause's other open hold Cards (``rest``) and
    read the board back. Never raises: a read that fails is one ``{read, error}`` warning, and a board that still
    shows a hold Card open names it. Only a board read showing the pause itself unreleased raises
    ``RuntimeError``: then the Workstream truly reads paused."""
    from hermes_cli import kanban_db

    try:
        for hold_id in rest:
            kanban_db.complete_task(conn, hold_id, result=HOLD_RELEASED_RESULT, summary=summary)
        left = open_holds(workstream_tasks(conn, workstream))
        released = pause_id in released_hold_pauses(conn, workstream)
    except Exception as exc:
        return [{"read": "the board kanban.db after the release", "error": str(exc)}]
    if not released:
        raise RuntimeError(f"after the release the board still shows the hold Card of pause {pause_id} unreleased")
    return [{"read": "the board kanban.db after the release", "error": f"hold Card {', '.join(left)} is still open"}
            ] if left else []


# --- resume ----------------------------------------------------------------------------------------------------------


def resume_workstream(workstream: Any, *, why: Any = None, actor: str = "cli", board: Optional[str] = None
                      ) -> dict[str, Any]:
    """Resume one paused Workstream from the state it is in now (owner-only, exactly once).

    Reads the board and the Decision Trail afresh and raises `StateUnknown` (still paused, nothing changed) when
    any fact cannot be read. Records its one ``resume_workstream`` row first (`_record_resume`: ``resuming``, the plan
    as intent), committed to the existing Trail, before it creates, archives or releases anything (a Trail that
    refuses the row raises `StateUnknown` with nothing changed). Then it (re)creates the pause's hold Card, archives every unfinished Verify Card created before it and
    every done Card of a round it replaces, starts one fresh full round per due Unit at its recorded head under the
    hold Card and, only when a final board read shows each round whole, links and unblocks the Cards the pause
    stopped under the hold and completes it. Until then the Workstream reads paused: an unfinished run returns
    ``ok: false``, ``paused: true``, ``resume_incomplete: true``, ``incomplete`` (each missing item, its build or
    lane and the cause), what it archived and created so far, and ``blocked_by: state_unknown`` when a store failed;
    only the owner's next resume continues it, writing no second row. The hold completion is the one commit point:
    everything the result reports is read before it, and a failure after it (`release_holds` reads the hold Card
    back) never turns the released Workstream back into ``paused``; it is one ``warnings`` entry (``{read, error}``)
    of the ``ok`` result. A hold Card that cannot be read back returns ``paused: None`` (`unknown_result`).
    Approves nothing. A repeat returns ``already_resumed: true`` with the same decision."""
    refusal, clean_why = preflight(workstream, why, "resume")
    if refusal is not None:
        return refusal
    with board_errors(workstream), resume_lock(board, workstream):
        require_writable(workstream)  # every branch, before any read: a Trail that takes no write is unknown
        return _resume(workstream, clean_why, actor, board)


def _resume(workstream: str, why: Optional[str], actor: str, board: Optional[str]) -> dict[str, Any]:
    with board_lock(board), open_board(board) as conn:
        done, row, plan = _prepare(conn, workstream, why, actor, board)
    if done is not None:
        return done
    pause_id = str(row["id"])
    outcomes: dict[str, dict[str, Any]] = {}
    with owner_action(workstream, pause_id):  # only this resume's own Cards use the resume exemption
        for item in plan["start"]:  # outside the board lock: Mechanical Verification is slow and takes the lock
            outcomes[str(item["card_id"])] = _start(workstream, pause_id, item, board)
    try:
        with board_errors(workstream), board_lock(board), open_board(board) as conn:
            return _finish(conn, workstream, row, plan, outcomes, board)
    except StateUnknown as exc:  # the hold stays open: every Card it parents stays held
        return incomplete_result(_partial(workstream, row, plan, board), [f"The resume could not finish: {exc}"],
                                  store=True)


def _prepare(conn: sqlite3.Connection, workstream: str, why: Optional[str], actor: str, board: Optional[str]
             ) -> tuple[Optional[dict[str, Any]], Any, Any]:
    """Under the board lock: ``(final result, None, None)`` when there is nothing to resume here (or the run could
    not get past its row), else ``(None, pause row, plan)`` with the resume row committed, then the hold Card
    present and every earlier unfinished Verify Card archived. Nothing is created before the row commits, so a Trail
    that refuses it leaves no replacement hold behind."""
    state = read_state(conn, workstream)
    row = state["decision"]
    if not state["paused"]:
        found = work_cards(workstream_tasks(conn, workstream))
        return (_already_resumed(workstream, row, board) if found else unknown_workstream(workstream)), None, None
    if not on_pause_board(conn, row):
        return refused(workstream, f"Resume refused; the workstream stays paused: its pause {row['id']} holds board "
                        f"{row_board(row)}; run `hermes factonio resume {workstream}` on that board.",
                        paused=True, blocked_by="other_board", board=board_file(conn),
                        workstream_board=row_board(row)), None, None
    plan = _plan(conn, workstream, str(row["id"]), board)
    if plan["state_unknown"]:
        raise CardStateUnknown("; ".join(plan["unknown"]), workstream)
    resuming = state.get("resuming") or _record_resume(workstream, row, plan, why, actor, board_file(conn))
    archived: list[dict[str, Any]] = []
    stage = "re-creating the pause hold Card"
    try:
        with board_errors(workstream):
            with owner_action(workstream, str(row["id"])):
                ensure_hold(conn, workstream, str(row["id"]))
            stage = "archiving the unfinished Verify Cards"
            _archive(conn, plan["invalidated"], archived)
    except Exception as exc:  # the row is recorded: report the partial progress, never a bare refusal
        result = {**_summary(workstream, row, {**plan, "resume_decision_id": str(resuming["id"])}, board),
                  "invalidated": archived}
        return incomplete_result(result, [f"The resume is recorded, but {stage} failed: {exc}"],
                                  store=_store_failure(exc)), None, None
    return None, row, {**plan, "invalidated": archived, "resume_decision_id": str(resuming["id"])}


def _record_resume(workstream: str, row: Mapping[str, Any], plan: Mapping[str, Any], why: Optional[str], actor: str,
                   board: Optional[str]) -> Mapping[str, Any]:
    """Commit the one ``resume_workstream`` row of pause ``row`` (owner decision d_0c058598037f), result
    ``resuming`` and keyed ``resume:<pause decision id>``, before anything is archived, created, released or
    unblocked. Its evidence is the plan as intent, never what was done: the outcome is the run's Cards, each linked
    to this decision, and the hold Card the finished resume completes. A re-run finds the row and never rewrites it."""
    pause_id = str(row["id"])
    intent = {"release": list(plan["released"]), "archive": [dict(i) for i in plan["invalidated"]],
              "start": [{k: s.get(k) for k in ("card_id", "unit", "head_sha")} for s in plan["start"]],
              "unblock": list(plan["unblock"])}
    evidence = {"pause_decision_id": pause_id, "board": row_board(row) or board, "intent": intent,
                "pending_decisions": plan["pending_decisions"], "next_steps": list(plan["next_steps"])}
    resume, _ = record_pause_once(RESUME_WORKSTREAM_DECISION, workstream=workstream, actor=actor,
                                  repo=repo_slug(workstream), why=decision_why(f"Resuming workstream {workstream}", why),
                                  evidence=evidence, result=RESUMING_RESULT, idempotency_key=f"resume:{pause_id}")
    return resume


def _summary(workstream: str, row: Mapping[str, Any], plan: Mapping[str, Any], board: Optional[str]
             ) -> dict[str, Any]:
    """An unfinished run's report; its pending owner decisions are read again now (`reported_pending`)."""
    return {"workstream": workstream, "decision_id": row["id"], "resume_decision_id": plan.get("resume_decision_id"),
            "invalidated": list(plan["invalidated"]), "started": [],
            **counted([plan], reported_pending(workstream, board))}


def _reconcile(conn: sqlite3.Connection, workstream: str, pause_id: str, plan: Mapping[str, Any],
               first: Mapping[str, Any], outcomes: Mapping[str, Mapping[str, Any]],
               archived: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """Check this run's fresh rounds against a final board read: ``(what is still missing, whether a store
    failed)``. A round counts only when each of its Cards is on the board, unfinished, a Verify Card of the
    recorded head under the pause's open hold Card; a round whose Build is no longer due is archived; a Build that
    became due meanwhile, or whose start failed (its own Mechanical Verification included), stays missing."""
    from hermes_cli import kanban_db

    tasks = {str(t["id"]): t for t in workstream_tasks(conn, workstream)}
    holds = pause_holds(tasks.values(), pause_id)
    if not holds:
        return ["The pause hold Card is missing; run resume again"], False
    held = {str(c) for h in holds for c in kanban_db.child_ids(conn, h)}
    due, failed = {str(s["card_id"]) for s in plan["start"]}, set(map(str, plan["failed"]))
    missing: list[str] = []
    store = False
    runs = load_runs_by_task(conn, [c for o in outcomes.values() for c in o["cards"]])
    for item in first["start"]:
        build, out = str(item["card_id"]), outcomes.get(str(item["card_id"])) or {"cards": [], "note": None}
        if build not in due and build not in failed:
            _archive(conn, [{"card_id": c, "reason": NO_LONGER_DUE} for c in out["cards"] if c in tasks], archived)
            continue
        if out.get("note") or not out["cards"]:
            missing.append(str(out.get("note") or f"Verification for build {build} is still due"))
            store = store or bool(out.get("store"))
            continue
        for card in out["cards"]:
            task = tasks.get(card)
            stamped = recorded_target(task, list(runs.get(card) or [])) if task is not None else {}
            if task is None or task["status"] in ("done", "archived") or card_phase(task) not in VERIFY_CARD_PHASES:
                missing.append(f"The fresh Card {card} for build {build} is "
                               f"{task['status'] if task else 'missing or archived'}")
            elif card not in held:
                missing.append(f"The fresh Card {card} for build {build} is not under the pause hold Card")
            elif stamped.get("head_sha") not in (None, str(item["head_sha"]).lower()):
                missing.append(f"The fresh Card {card} for build {build} targets {stamped['head_sha']}, not the "
                               f"recorded head {item['head_sha']}")
    started = {str(s["card_id"]) for s in first["start"]}
    missing += [f"Verification for build {s['card_id']} became due while this resume ran" for s in plan["start"]
                if str(s["card_id"]) not in started]
    return missing, store


def _finish(conn: sqlite3.Connection, workstream: str, row: Mapping[str, Any], first: Mapping[str, Any],
            outcomes: Mapping[str, Mapping[str, Any]], board: Optional[str]) -> dict[str, Any]:
    """Under the board lock: recompute the plan (stopping, still paused, when any fact is now unknown), archive every
    unfinished Verify Card this run did not create, reconcile this run's fresh rounds against the board
    (`_reconcile`) and release only when nothing is missing."""
    pause_id = str(row["id"])
    archived: list[dict[str, Any]] = list(first["invalidated"])
    state = read_state(conn, workstream)
    resuming = state.get("resuming") is not None and str(state["decision"]["id"]) == pause_id
    if not resuming:
        return incomplete_result({**_summary(workstream, row, first, board), "invalidated": archived},
                                  ["The pause changed while this resume ran"])
    own = {c["card_id"] for c in started_cards(workstream_tasks(conn, workstream), pause_id)}
    plan = _plan(conn, workstream, pause_id, board, own)
    if plan["state_unknown"]:  # before any archive or release: a fact that became unknown keeps the hold open
        return incomplete_result(_final(conn, workstream, row, [first, plan], archived, board),
                                  [str(u) for u in plan["unknown"]], store=True)
    stage, releasing = "archiving the unfinished Verify Cards", False
    try:
        _archive(conn, plan["invalidated"], archived)
        missing, store = _reconcile(conn, workstream, pause_id, plan, first, outcomes, archived)
        if not missing:  # every pre-release step and fallible read runs before the one commit point
            stage, releasing = "unblocking the Cards the pause stopped under the hold", True
            unblocked = unblock_under_hold(conn, workstream, pause_id, plan["unblock"])
            stage, releasing = "reading what the resume reports", False  # after the unblocks: no longer pending
            result = _final(conn, workstream, row, [first, plan], archived, board, decides=True)
            stage, releasing = "releasing the hold", True  # whatever stopped it, the board is part-way through
            warnings = release_holds(conn, workstream, pause_id,
                                     summary=f"Workstream {workstream} resumed (pause {pause_id})")
    except ReleaseUnknown as exc:
        return unknown_result(result, str(exc))  # raised only by `release_holds`, after ``result`` was read
    except Exception as exc:  # the hold Card is not completed (read back): the resume stays incomplete
        missing = [f"The resume is recorded, but {stage} failed: {exc}"]
        store = _store_failure(exc) or releasing
    if missing:
        return incomplete_result(_final(conn, workstream, row, [first, plan], archived, board), missing, store=store)
    # The hold completion committed the release: what the result reports was read before it, never re-read.
    return {"ok": True, "paused": False, "already_resumed": False, "resume_incomplete": False, "incomplete": [],
            "released": list(plan["released"]), "unblocked": unblocked, **result,
            "decision_id": state["resuming"]["id"], "warnings": warnings}


def _final(conn: sqlite3.Connection, workstream: str, row: Mapping[str, Any], plans: list[Mapping[str, Any]],
           archived: list[dict[str, Any]], board: Optional[str], *, decides: bool = False) -> dict[str, Any]:
    """The reported state from one final read: the fresh Cards on the board now, and the pending owner decisions
    with the ``next_steps`` line derived from that same count (the other steps of this run's ``plans`` kept). Read
    before the hold completes (``decides``), a count that cannot be read raises `CardStateUnknown` and the hold stays
    open; an unfinished run reports it as ``None``. An earlier plan's count is never substituted."""
    started = started_cards(workstream_tasks(conn, workstream), str(row["id"]))
    pending = _pending_decisions(workstream, board) if decides else reported_pending(workstream, board)
    return {"workstream": workstream, "decision_id": row["id"], "resume_decision_id": plans[0].get("resume_decision_id"),
            "invalidated": archived, "started": started, **counted(plans, pending)}


def _partial(workstream: str, row: Mapping[str, Any], plan: Mapping[str, Any], board: Optional[str]
             ) -> dict[str, Any]:
    """What a resume that failed while finishing had done: its archived Cards and, when the board still reads, the
    Cards it created."""
    try:
        with open_board_ro(board) as conn:
            started = started_cards(workstream_tasks(conn, workstream), str(row["id"]))
    except (CardStateUnknown, sqlite3.Error, OSError):
        started = []
    return {**_summary(workstream, row, plan, board), "started": started}


def _already_resumed(workstream: str, row: Optional[Mapping[str, Any]], board: Optional[str]) -> dict[str, Any]:
    """A Workstream that is not paused: its latest resume decision (``None`` when it was never paused). Nothing is
    read from that decision's evidence and nothing changes."""
    return {"ok": True, "workstream": workstream, "paused": False, "already_resumed": True, "resume_incomplete": False,
            "decision_id": row.get("id") if row is not None else None, "released": [], "invalidated": [],
            "started": [], "unblocked": [], "incomplete": [], "pending_decisions": reported_pending(workstream, board),
            "next_steps": []}
