#!/usr/bin/env python3
"""Self-contained backend probe of the open Unit rail facts `GET /v2/workstreams/{workstream}` serves.

It builds a throwaway Hermes home in a temporary directory (nothing outside it is read or written), seeds it only
through the public Hermes Kanban, Factonio repo registry, Decision Trail and Merge Gate snapshot APIs, and reads it
through the real dashboard router in a fresh interpreter (no canned payloads, no live data):

* `panel`: a registered Change with a green Merge Gate snapshot and a 4-lane Verification Panel (two vendors, Code
  Check + Behavior Check each). Two lanes pass, two stay queued: consensus `pending`, `2 of 4` lanes decided, Merge
  Gate evidence green but not ready to land. `POST /panels/evaluate` recognizes the served `panel_id`. Once the queued
  lanes pass and the panel is re-evaluated: consensus `pass`, `4 of 4`, the Unit verified and ready to land. Every
  read is repeated in a second fresh interpreter and must serve identical stage / state / badge / featured stage /
  actions.
* `restart`: one Build Card whose first attempt runs long, is reclaimed, waits through a long gap, then reruns
  briefly on the same Card. The Build clocks serve only the retry (never the first attempt or the gap) and stop at its
  end; shifting the first attempt changes nothing; a third, running attempt ticks from its own start.
* `mixed`: a Build Card runs and blocks, a 3000s Code Check runs, then the same Build Card restarts. The Unit clock
  serves nothing stale while it is queued, ticks only from the restarted run, ends at its 50s (plus a 40s Behavior
  Check run after the restart: 90s), whatever the Code Check's timing; the Code Check keeps its own 3000s.

With ``--baseline <checkout>`` (e.g. ``git worktree add --detach <dir> origin/main``) it also seeds a second pair of
homes the same way and reads one with that checkout's code: the stage statuses, Unit state, badge, tone, featured stage,
status line and every action's kind / enabled / reason must match (only the `recheck_panel` label may differ).

Usage:
    python3 tools/rail_backend_probe.py [--out report.json] [--keep-home DIR] [--baseline CHECKOUT]
Prints a JSON report (`checks`: name, expected, observed, ok); exit status 0 only if every check passes.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
API = "/api/plugins/factonio"
REPO = "acme/sample"
HEAD = "c" * 40
PANEL = "vp_0a1b2c3d4e"
LANES = (("openai", "gpt-5", "verify-code"), ("openai", "gpt-5", "verify-behavior"),
         ("xai", "grok-4", "verify-code"), ("xai", "grok-4", "verify-behavior"))
T0 = 1_790_000_000  # seeded Kanban clock (epoch seconds) for the restart scenario
FIRST, GAP, RETRY = 3600, 5000, 90  # first attempt, gap, retry (seconds)
STABLE_KEYS = ("state", "spine", "badge", "tone", "featured_stage", "status_line")


def home_env(home: Path, code: Path = ROOT) -> dict[str, str]:
    """A process confined to ``home`` importing Factonio from ``code``: no inherited ``HERMES_*`` variable (profile,
    board, task) reaches it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_") and k != "XDG_CACHE_HOME"}
    hermes = home / ".hermes"
    env.update(HOME=str(home), HERMES_HOME=str(hermes), HERMES_KANBAN_DB=str(hermes / "kanban.db"),
               HERMES_KANBAN_BOARD="default", HERMES_KANBAN_WORKSPACES_ROOT=str(hermes / "kanban" / "workspaces"),
               PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join([str(code), str(code / "src"), *filter(None, [env.get("PYTHONPATH")])]))
    return env


# --- seeding (child process, public store APIs only) ----------------------------------------------------------------


def _clock(at: int) -> Any:
    return mock.patch("time.time", return_value=float(at))


def _run(conn: Any, card: str, start: int, end: Optional[int], meta: Optional[dict[str, Any]] = None) -> None:
    """Claim ``card`` at ``start``; complete it at ``end`` (``None``: leave it running)."""
    from hermes_cli import kanban_db as kb

    with _clock(start):
        claimed = kb.claim_task(conn, card, claimer="rail-probe")
    if claimed is None:
        raise RuntimeError(f"could not claim {card}")
    if end is not None:
        with _clock(end):
            if not kb.complete_task(conn, card, summary="probe", metadata=meta or {}, force=True,
                                    fire_lifecycle_hook=False):
                raise RuntimeError(f"could not complete {card}")


def seed_panel(home: Path) -> dict[str, Any]:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    from factonio.repos import add_repo
    from factonio.trail import capture_gate_snapshot, log_decision
    from factonio.trail.store import connect

    (home / "dev" / "sample" / ".git").mkdir(parents=True)
    add_repo(REPO, local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False, merge_policy="ask")
    connect(create=True).close()  # the store a Workstream start creates, and its entry, before any Card
    log_decision("start_workstream", workstream="ws-panel", repo_slug="acme-sample", phase="build", result="spawned")
    pr = {"repo": REPO, "pr_number": 7, "head_sha": HEAD}
    ids: dict[str, str] = {}
    with connect_closing() as conn:
        build = kb.create_task(conn, title="[build] Rail unit", tenant="ws-panel", assignee="factonio",
                               skills=["factonio:build"], body="- Unit: `rail-unit`\n\n## Unit\nprobe")
        _run(conn, build, T0, T0 + 600, {"phase": "build", **pr})
        for vendor, model, phase in LANES:
            kind = phase.split("-")[1]
            header = (f"- Repository: `{REPO}`\n- Unit: `rail-unit`\n"
                      f"- Verification panel: `{PANEL}` (rigor=`high`, vendor=`{vendor}`, model=`{model}`)\n")
            ids[f"{vendor}:{kind}"] = kb.create_task(
                conn, title=f"[verify:{kind}] {REPO}#7 [panel:{vendor}]", tenant="ws-panel", assignee="factonio",
                skills=[f"factonio:{phase}"], parents=[build], body=header + "\n## Check\nprobe")
    log_decision("spawn_verify", workstream="ws-panel", repo_slug="acme-sample", phase="verify", card_id=build,
                 actor="factonio", why=f"high-rigor panel {PANEL}", result="spawned",
                 evidence={"pr_number": 7, "rigor": "high", "panel_id": PANEL, "expected_lane_count": 4,
                           "panel_lanes": [{"vendor": v, "verify_code_task_id": ids[f"{v}:code"],
                                            "verify_behavior_task_id": ids[f"{v}:behavior"]} for v in ("openai", "xai")]})
    log_decision("mechanical_verify", workstream="ws-panel", repo_slug="acme-sample", phase="verify", card_id=build,
                 actor="factonio", why="Mechanical Verification pass for PR #7", result="pass",
                 evidence=mechanical_receipt())
    gate = {"ok": True, "repo": REPO, "state": "OPEN", "head_sha": HEAD, "base_branch": "main",
            "head_rollup_state": "SUCCESS", "review_decision": "APPROVED", "unresolved_threads": [],
            "mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "ready_to_merge": True,
            "check_details": [{"name": "ci", "status": "pass", "optional": False, "duration_s": 4.0}]}
    if capture_gate_snapshot(gate, repo_slug="acme-sample", forge="github", change_id=7) is None:
        raise RuntimeError("could not store the Merge Gate snapshot")
    return {"lanes": ids}


def mechanical_receipt() -> dict[str, Any]:
    """A passing harnessed Mechanical Verification receipt for Change #7 at ``HEAD`` (the canonical builder)."""
    from factonio.verification import formal as fv

    checks = {"status": "pass", "ran": True, "ok": True, "harness_valid": True, "doctor_ok": True, "hooks_ok": True,
              "read_only_probes_ok": True, "formal_specs_in_sync": True}
    receipt = fv.build_mechanical_verify_evidence(
        target_mode="pr", repo=REPO, head_sha=HEAD, pr_number=7, base_branch="main", base_ref="origin/main",
        ci_gate=fv.evaluate_ci_pre_gate(policy="never", rigor="high", target_mode="pr"), harness_present=True,
        mechanical_checks=checks, formal_spec={"status": "pass", "in_sync": True, "checked": True, "hook_count": 1,
                                                "stale_count": 0, "errors": []},
        gate_loosening={"checked": True, "loosened": False, "findings": []},
        required_hooks=[{"name": "tests", "kind": "custom", "optional": False}],
        hook_results=[{"name": "tests", "kind": "custom", "ok": True}])
    if receipt.get("status") != "pass":
        raise RuntimeError(f"seeded receipt is not passing: {receipt.get('status')}")
    return {**receipt, "unit": "rail-unit"}


def decide(lanes: list[str], at: int) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        for card in lanes:
            _run(conn, card, at, at + 120, {"repo": REPO, "pr_number": 7, "head_sha": HEAD, "verdict": "pass"})


def seed_restart(workstream: str, shift: int, live_third: bool) -> str:
    """A Build Card: a long first attempt (moved by ``shift``), reclaimed, a gap, then a short retry on the same Card."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        card = kb.create_task(conn, title="[build] Restarted unit", tenant=workstream, assignee="factonio",
                              skills=["factonio:build"], body="probe")
        first = T0 + shift
        _run(conn, card, first, None)
        with _clock(first + FIRST):
            if not kb.reclaim_task(conn, card, reason="probe restart"):
                raise RuntimeError("could not reclaim the first attempt")
        retry = T0 + FIRST + GAP
        if live_third:
            _run(conn, card, retry, None)
        else:
            _run(conn, card, retry, retry + RETRY, {"phase": "build", "repo": REPO, "pr_number": 9, "head_sha": "d" * 40})
    return card


MIXED_STAGES = ("ready", "running", "done", "lane")
CHECK, RESTART = 3000, 10_000  # the Code Check that ran before the restart; the restarted Build's start (from T0)


def seed_mixed(workstream: str, stage: str, shift: int) -> str:
    """A Build Card that ran and blocked, a long Code Check run (moved by ``shift``) linked under it, then the same Build
    Card unblocked and restarted: left queued (``ready``), ``running``, ``done`` after 50s, or done followed by a 40s
    Behavior Check run (``lane``). The checks carry no PR of their own, so they stay in the Build's Unit."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    body = "- Unit: `restart-unit`\n\n## Unit\nprobe"
    pr = {"repo": REPO, "pr_number": 11, "head_sha": "e" * 40}
    with connect_closing() as conn:
        with _clock(T0):
            build = kb.create_task(conn, title="[build] Restarted unit", tenant=workstream, assignee="factonio",
                                   skills=["factonio:build"], body=body)
        _run(conn, build, T0, None)
        with _clock(T0 + 100):
            if not kb.block_task(conn, build, reason="probe restart", kind="transient"):
                raise RuntimeError("could not block the first Build attempt")
        with _clock(T0 + 150):
            check = kb.create_task(conn, title="[verify:code] Restarted unit", tenant=workstream, assignee="factonio",
                                   skills=["factonio:verify-code"], body=body)
        _run(conn, check, T0 + 200 + shift, T0 + 200 + shift + CHECK, {"verdict": "reject"})
        kb.link_tasks(conn, build, check)  # after its run: a blocked parent would have held the check back
        with _clock(T0 + RESTART - 1000):
            if not kb.unblock_task(conn, build):
                raise RuntimeError("could not unblock the Build")
        if stage != "ready":
            _run(conn, build, T0 + RESTART, None if stage == "running" else T0 + RESTART + 50, {"phase": "build", **pr})
        if stage == "lane":
            with _clock(T0 + RESTART + 60):
                lane = kb.create_task(conn, title="[verify:behavior] Restarted unit", tenant=workstream,
                                      assignee="factonio", skills=["factonio:verify-behavior"], body=body,
                                      parents=[build])
            _run(conn, lane, T0 + RESTART + 100, T0 + RESTART + 140, {"verdict": "pass"})
    return build


# --- reads (fresh interpreter each) ---------------------------------------------------------------------------------


def _client() -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    return TestClient(app)


def read(workstreams: list[str], evaluate: bool) -> dict[str, Any]:
    client = _client()
    out: dict[str, Any] = {}
    if evaluate:
        res = client.post(f"{API}/panels/evaluate", json={"panel_id": PANEL})
        body = res.json()
        out["evaluate"] = {"status": res.status_code, "consensus": body.get("consensus"), "panel_id": body.get("panel_id")}
    for ws in workstreams:
        res = client.get(f"{API}/v2/workstreams/{ws}")
        if res.status_code != 200:
            raise RuntimeError(f"GET /v2/workstreams/{ws}: {res.status_code} {res.text[:300]}")
        out[ws] = res.json()["units"]
    return out


# --- orchestration (parent) -----------------------------------------------------------------------------------------


def _child(home: Path, *args: str, code: Path = ROOT) -> Any:
    out = subprocess.run([sys.executable, str(Path(__file__).resolve()), *args], env=home_env(home, code), cwd=home,
                         capture_output=True, text=True, timeout=300, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"{args[0]} failed (exit {out.returncode}): {out.stderr.strip()[-3000:]}")
    return json.loads(out.stdout)


def _fresh_read(home: Path, workstreams: list[str], evaluate: bool = False, code: Path = ROOT) -> dict[str, Any]:
    """One read in a fresh interpreter, then the same GETs again in another: both must serve the same facts."""
    first = _child(home, "--_read", json.dumps(workstreams), *(["--_evaluate"] if evaluate else []), code=code)
    again = _child(home, "--_read", json.dumps(workstreams), code=code)
    first["repeat_identical"] = all(first[ws] == again[ws] for ws in workstreams)
    return first


def _unit_facts(unit: dict[str, Any]) -> dict[str, Any]:
    panel, gate = unit.get("panel") or {}, unit.get("merge_gate") or {}
    stages = {s["stage"]: s for s in unit["stage_flow"]}
    return {**{k: unit[k] for k in STABLE_KEYS}, "panel_id": panel.get("id"), "consensus": panel.get("consensus"),
            "decided_lanes": panel.get("decided_lanes"), "expected_lanes": panel.get("expected_lanes"),
            "lanes": sorted((lane["vendor"], lane["phase"], lane["status"], lane["verdict"]) for lane in panel.get("lanes", [])),
            "merge_gate_state": gate.get("state"), "ready_to_land": gate.get("ready_to_land"),
            "merge_state": unit.get("merge_state"), "actions": sorted((a["kind"], a["label"], a["enabled"], a["disabled_reason"]) for a in unit["actions"]),
            "ai_verification": stages["ai_verification"]["status"]}


def _build_clock(unit: dict[str, Any]) -> dict[str, Any]:
    build = next(s for s in unit["stage_flow"] if s["stage"] == "build")
    card = unit["rounds"][-1]["cards"][0]
    return {"build_started_ms": build["started_ms"], "build_ended_ms": build["ended_ms"],
            "card_active_seconds": card["active_seconds"], "card_anchor_ms": card["anchor_epoch_ms"],
            "unit_active_seconds": unit["active_seconds"], "unit_live_anchors_ms": unit["live_anchors_ms"],
            "rounds": len(unit["rounds"])}


def run_probe(home: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, expected: Any, observed: Any, ok: Optional[Callable[[Any], bool]] = None) -> None:
        checks.append({"name": name, "expected": expected, "observed": observed,
                       "ok": bool(ok(observed)) if ok else observed == expected})

    (home / ".hermes" / "kanban" / "workspaces").mkdir(parents=True)
    lanes = _child(home, "--_seed", "panel")["lanes"]
    _child(home, "--_decide", json.dumps([lanes["openai:code"], lanes["openai:behavior"]]), str(T0 + 700))
    pending = _fresh_read(home, ["ws-panel"])
    before = _unit_facts(pending["ws-panel"][0])
    check("pending: repeated fresh reads serve identical units", True, pending["repeat_identical"])
    check("pending: panel recognized with consensus, lane counts and ready_to_land; a green forge holds",
          {"panel_id": PANEL, "consensus": "pending", "decided_lanes": 2, "expected_lanes": 4,
           "merge_gate_state": "pending", "ready_to_land": False, "merge_state": "held"},
          {k: before[k] for k in ("panel_id", "consensus", "decided_lanes", "expected_lanes", "merge_gate_state",
                                  "ready_to_land", "merge_state")})
    check("pending: the before case spine (Mechanical Verification passed, AI Verification pending, not merged)",
          ["pass", "pass", "pending", "pending"], before["spine"])
    check("pending: Re-evaluate panel served; Land disabled with a reason", "recheck_panel + disabled land_change",
          before["actions"], lambda acts: any(a[:2] == ("recheck_panel", "Re-evaluate panel") for a in acts)
          and all(not a[2] and a[3] for a in acts if a[0] == "land_change"))
    evaluated = _fresh_read(home, ["ws-panel"], evaluate=True)
    check("pending: POST /panels/evaluate recognizes the served panel_id",
          {"status": 200, "panel_id": PANEL, "consensus": "pending"}, evaluated["evaluate"])
    check("pending: re-evaluation moves no served fact", before, _unit_facts(evaluated["ws-panel"][0]))
    _child(home, "--_decide", json.dumps([lanes["xai:code"], lanes["xai:behavior"]]), str(T0 + 900))
    passed = _fresh_read(home, ["ws-panel"], evaluate=True)
    after = _unit_facts(passed["ws-panel"][0])
    check("pass: POST /panels/evaluate records consensus pass", {"status": 200, "panel_id": PANEL, "consensus": "pass"},
          passed["evaluate"])
    check("pass: repeated fresh reads serve identical units", True, passed["repeat_identical"])
    check("pass: consensus, 4 of 4 decided, verified and ready to land",
          {"consensus": "pass", "decided_lanes": 4, "expected_lanes": 4, "ai_verification": "pass",
           "state": "done", "merge_gate_state": "pending", "ready_to_land": True, "merge_state": "ready"},
          {k: after[k] for k in ("consensus", "decided_lanes", "expected_lanes", "ai_verification", "state",
                                 "merge_gate_state", "ready_to_land", "merge_state")})
    check("pass: Land enabled once ready", True, any(a[0] == "land_change" and a[2] for a in after["actions"]))
    check("pass: only AI Verification (now the furthest reached stage), state, badge, tone and status line move; "
          "actions keep their kinds and labels",
          {"spine": ["pass", "pass", "pass", "pending"], "featured_stage": "ai_verification"},
          {"spine": after["spine"], "featured_stage": after["featured_stage"],
           "action_kinds": [a[:2] for a in after["actions"]] == [a[:2] for a in before["actions"]]},
          lambda o: o["spine"] == ["pass", "pass", "pass", "pending"] and o["featured_stage"] == "ai_verification"
          and o["action_kinds"])

    for ws, shift, live in (("ws-restart", 0, False), ("ws-restart-shifted", -50_000, False), ("ws-restart-live", 0, True)):
        _child(home, "--_seed", "restart", ws, str(shift), "1" if live else "0")
    clocks = _fresh_read(home, ["ws-restart", "ws-restart-shifted", "ws-restart-live"])
    retry_ms = (T0 + FIRST + GAP) * 1000
    done, shifted, running = (_build_clock(clocks[ws][0]) for ws in ("ws-restart", "ws-restart-shifted", "ws-restart-live"))
    check("restart: finished retry serves only its own attempt (no first attempt, no gap)",
          {"build_started_ms": retry_ms, "build_ended_ms": retry_ms + RETRY * 1000, "card_active_seconds": RETRY,
           "card_anchor_ms": None, "unit_active_seconds": RETRY, "unit_live_anchors_ms": [], "rounds": 1}, done)
    check("restart: shifting the first attempt changes no clock", done, shifted)
    check("restart: a running retry ticks from its own start",
          {"build_started_ms": retry_ms, "build_ended_ms": None, "card_active_seconds": 0, "card_anchor_ms": retry_ms,
           "unit_active_seconds": 0, "unit_live_anchors_ms": [retry_ms], "rounds": 1}, running)
    check("restart: repeated fresh reads serve identical units", True, clocks["repeat_identical"])

    mixed = [(f"ws-mixed-{stage}-{i}", stage, shift) for stage in MIXED_STAGES for i, shift in enumerate((0, 5000))]
    for ws, stage, shift in mixed:
        _child(home, "--_seed", "mixed", ws, stage, str(shift))
    served = _fresh_read(home, [ws for ws, _, _ in mixed])
    restart_ms = (T0 + RESTART) * 1000
    want = {"ready": (0, []), "running": (0, [restart_ms]), "done": (50, []), "lane": (90, [])}
    observed = {ws: _mixed_clock(served[ws][0]) for ws, _, _ in mixed}
    for ws, stage, shift in mixed:
        check(f"same-Card restart after a Code Check ({stage}, check moved {shift}s): the Unit clock counts only the "
              "restarted execution; the Code Check keeps its own duration",
              {"unit": want[stage], "check_seconds": CHECK}, observed[ws])
    check("same-Card restart: repeated fresh reads serve identical units", True, served["repeat_identical"])
    return {"pass": all(c["ok"] for c in checks), "checks": checks,
            "facts": {"pending": before, "pass": after, "restart": {"done": done, "shifted": shifted, "live": running},
                      "mixed": observed}}


def _mixed_clock(unit: dict[str, Any]) -> dict[str, Any]:
    cards = [c for r in unit["rounds"] for c in r["cards"]]
    check = next(c["active_seconds"] for c in cards if c["phase"] == "verify-code")
    return {"unit": (unit["active_seconds"], unit["live_anchors_ms"]), "check_seconds": check}


def panel_facts(home: Path, code: Path) -> dict[str, dict[str, Any]]:
    """The pending and the passed panel Unit's facts with Factonio imported from ``code`` (seeded the same way)."""
    (home / ".hermes" / "kanban" / "workspaces").mkdir(parents=True)
    lanes = _child(home, "--_seed", "panel", code=code)["lanes"]
    _child(home, "--_decide", json.dumps([lanes["openai:code"], lanes["openai:behavior"]]), str(T0 + 700), code=code)
    pending = _unit_facts(_fresh_read(home, ["ws-panel"], code=code)["ws-panel"][0])
    _child(home, "--_decide", json.dumps([lanes["xai:code"], lanes["xai:behavior"]]), str(T0 + 900), code=code)
    passed = _unit_facts(_fresh_read(home, ["ws-panel"], evaluate=True, code=code)["ws-panel"][0])
    return {"pending": pending, "pass": passed}


def _comparable(facts: dict[str, Any]) -> dict[str, Any]:
    """The facts a checkout without this Unit must serve identically: stage statuses, Unit state, badge, featured
    stage and every action's kind / enabled / reason (the `recheck_panel` label is the authorized copy change)."""
    return {**{k: facts[k] for k in (*STABLE_KEYS, "consensus", "merge_gate_state", "ai_verification")},
            "actions": [(a[0], a[2], a[3]) + (() if a[0] == "recheck_panel" else (a[1],)) for a in facts["actions"]]}


def compare_baseline(baseline: Path, root: Path) -> list[dict[str, Any]]:
    """Seed two fresh homes identically; read one with this checkout and one with ``baseline``."""
    head, base = panel_facts(root / "head", ROOT), panel_facts(root / "baseline", baseline)
    return [{"name": f"baseline: {case} Unit serves the same stage / state / badge / featured stage / actions",
             "expected": _comparable(base[case]), "observed": _comparable(head[case]),
             "ok": _comparable(base[case]) == _comparable(head[case])} for case in ("pending", "pass")]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated backend probe of the served Unit rail facts.")
    parser.add_argument("--out", type=Path, help="Also write the JSON report here.")
    parser.add_argument("--keep-home", type=Path, help="Seed into this new directory and keep it for inspection.")
    parser.add_argument("--baseline", type=Path,
                        help="Also seed a second home identically and read it with this checkout (e.g. a worktree of "
                             "origin/main): the stable served facts must match.")
    parser.add_argument("--_seed", nargs="+", help=argparse.SUPPRESS)
    parser.add_argument("--_decide", nargs=2, help=argparse.SUPPRESS)
    parser.add_argument("--_read", help=argparse.SUPPRESS)
    parser.add_argument("--_evaluate", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args._seed:
        kind, *rest = args._seed
        result: Any = seed_panel(Path(os.environ["HOME"])) if kind == "panel" else \
            seed_mixed(rest[0], rest[1], int(rest[2])) if kind == "mixed" else \
            seed_restart(rest[0], int(rest[1]), rest[2] == "1")
        print(json.dumps(result))
        return 0
    if args._decide:
        decide(json.loads(args._decide[0]), int(args._decide[1]))
        print("{}")
        return 0
    if args._read:
        print(json.dumps(read(json.loads(args._read), args._evaluate)))
        return 0
    if args.baseline is not None and not (args.baseline / "dashboard" / "plugin_api.py").is_file():
        parser.error(f"--baseline {args.baseline} is not a Factonio checkout")

    def probe(root: Path) -> dict[str, Any]:
        report = run_probe(root / "probe")
        if args.baseline is not None:
            report["checks"] += compare_baseline(args.baseline.resolve(), root / "compare")
            report["pass"] = all(c["ok"] for c in report["checks"])
        return report

    if args.keep_home is not None:
        args.keep_home.mkdir(parents=True)  # must be new: never seed into an existing home
        report = probe(args.keep_home.resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="factonio-rail-probe-") as tmp:
            report = probe(Path(tmp))
    text = json.dumps(report, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
