"""Deterministic synthetic history, written only through public store APIs."""
from __future__ import annotations

import itertools
import random
import uuid
from typing import Any
from unittest.mock import patch

SCALES = {
    "smoke": {"workstreams": 4, "listed": 3, "cards": 12, "trail_rows": 24},
    "1x": {"workstreams": 203, "listed": 189, "cards": 4546, "trail_rows": 12420},
    "2x": {"workstreams": 406, "listed": 378, "cards": 9092, "trail_rows": 24840},
    "calibration": {"workstreams": 190, "listed": 177, "cards": 4310, "trail_rows": 11715},
}
STAMP = "2026-12-11T12:00:00+00:00"


def distribution(total: int, count: int) -> list[int]:
    """Skew card allocation, preserving exact totals and nonempty tenants."""
    if total < count:
        raise ValueError("each workstream needs a card")
    if total < count * 15:
        values = [total // count] * count
    else:
        values = []
        for i in range(count):
            q = i / max(1, count - 1)
            if q <= 0.5:
                value = 1 + 14 * (q / 0.5) ** 2
            elif q <= 0.9:
                value = 15 + 43 * ((q - 0.5) / 0.4) ** 3
            else:
                value = 58 + 180 * ((q - 0.9) / 0.1) ** 4
            values.append(round(value))
    while sum(values) != total:
        step = 1 if sum(values) < total else -1
        for i in range(count):
            if sum(values) == total:
                break
            if total < count * 15 or 16 <= values[i] <= 56:
                values[i] = max(1, values[i] + step)
    return sorted(values)


def text(size: int) -> str:
    return ("Synthetic history evidence. " * (size // 28 + 2))[:size]


def snapshot(change_id: int, state: str = "merged") -> None:
    from factonio.trail.gate_snapshots import build_gate_snapshot, write_gate_snapshot
    value = build_gate_snapshot({"ok": True, "repo": "synthetic/app", "state": state,
                                 "head_sha": f"{change_id:040x}", "head_rollup_state": "SUCCESS"},
                                repo_slug="synthetic-app", forge="github", change_id=change_id,
                                url=f"https://github.com/synthetic/app/pull/{change_id}",
                                entry_has_required_checks=False, source="change_gate", checked_at=STAMP)
    if value is None:
        raise ValueError("synthetic gate snapshot invalid")
    write_gate_snapshot(value)


def forced_phase(ws_index: int, n: int, smoke: bool, running: int) -> str | None:
    if n == 0 or (not smoke and 7 <= ws_index < 6 + running and n == 1):
        return "build"
    if not smoke and ws_index < 7 and n < 4:
        return ("build", "verify:code", "verify:behavior", "build")[n]
    if not smoke and ws_index == 6 and n == 4:
        return "build"
    return None


def phase_plan(allocation: list[int], smoke: bool, rng: random.Random) -> list[str]:
    running = round(sum(allocation) * 5 / 4310)
    slots = [forced_phase(ws, n, smoke, running) for ws, count in enumerate(allocation) for n in range(count)]
    if smoke:
        return [phase or rng.choice(("build", "verify:code", "verify:behavior")) for phase in slots]
    shares = {"build": 19, "implement": 10, "define": 4, "verify:code": 33, "verify:behavior": 33}
    quota = {phase: round(len(slots) * share / 100) for phase, share in shares.items()}
    quota["misc"] = len(slots) - sum(quota.values())
    for phase in slots:
        if phase is not None:
            quota[phase] -= 1
    if min(quota.values()) < 0:
        raise ValueError("scale cannot hold the pinned phase shares")
    remaining = [phase for phase, count in quota.items() for _ in range(count)]
    rng.shuffle(remaining)
    return [phase or remaining.pop() for phase in slots]


def size_at(index: int, count: int, floor: int, median: int, p90: int, peak: int, power: float) -> int:
    rank = index * 317 % count
    middle, upper = count // 2, (9 * count + 9) // 10 - 1
    if rank < middle - 1:
        return round(floor + (median - floor) * (rank / max(1, middle - 1)) ** power)
    if rank <= middle:
        return median
    if rank <= upper:
        return round(median + (p90 - median) * (rank - middle) / max(1, upper - middle))
    return round(p90 + (peak - p90) * (rank - upper) / max(1, count - 1 - upper))


def metadata_for(phase: str, change: int, index: int, total: int, rejected: bool) -> dict[str, Any]:
    import json
    metadata = {"phase": phase.replace(":", "-"), "repo": "synthetic/app", "pr_number": change,
                "head_sha": f"{change:040x}", "verdict": "reject" if rejected else "pass", "synthetic_evidence": ""}
    size = size_at(index, total, 256, 2163, 5417, 6000, 1.0)
    if index % 15 < 8:
        count = min(32, max(0, (size - len(json.dumps(metadata)) - 20) // 60))
        metadata["checks_run"] = [{"command": f"synthetic-check-{n:03d}", "exit_code": 0} for n in range(count)]
    metadata["synthetic_evidence"] = text(max(0, size - len(json.dumps(metadata))))
    return metadata


def finish_card(conn: Any, card: str, metadata: dict[str, Any], running: bool, extra_run: bool) -> None:
    from hermes_cli import kanban_db as kb
    if running or extra_run:
        if not kb.request_review(conn, card, summary="Synthetic first run", metadata=metadata):
            raise RuntimeError("could not seed run")
    if running:
        if kb.claim_review_task(conn, card, claimer="synthetic-probe") is None:
            raise RuntimeError("could not seed running card")
    elif not kb.complete_task(conn, card, summary="Synthetic completed unit", metadata=metadata,
                              fire_lifecycle_hook=False):
        raise RuntimeError("could not complete synthetic card")


def extras(conn: Any, card: str, index: int, n: int, ws_index: int, change: int,
           expected: dict[str, int], smoke: bool) -> None:
    from hermes_cli import kanban_db as kb
    from factonio.summaries import put_ready_sync
    if ws_index >= expected["listed"]:
        kb.archive_task(conn, card)
    if index < round(expected["cards"] * 3041 / 4310):
        if put_ready_sync("card_name", card, {"title": f"Synthetic unit {n}"},
                          {"name": f"Synthetic task {n}"}, now=1796990400) is None:
            raise RuntimeError("could not seed summary")
    if not smoke and ws_index < 7 and n == 0:
        snapshot(change, "merged" if ws_index < 5 else "open")


def seed_workstream(conn: Any, ws: str, count: int, ws_index: int, index: int,
                    expected: dict[str, int], smoke: bool, phases: list[str]) -> int:
    from hermes_cli import kanban_db as kb
    parent: str | None = None
    change = index + 1
    for n in range(count):
        phase = phases[index]
        retry = not smoke and ws_index == 6 and n == 3
        running = retry or (not smoke and 7 <= ws_index < 6 + round(expected["cards"] * 5 / 4310) and n == 0)
        build = phase in ("build", "implement")
        if build and not retry:
            change = index + 1
        parents = [parent] if parent and phase.startswith("verify") else []
        if ws_index >= expected["listed"]:
            parents = []
        card = kb.create_task(conn, title=f"[{phase}] Synthetic unit {n}", tenant=ws,
                              assignee="factonio", workspace_kind="scratch", parents=parents,
                              body=text(size_at(index, expected["cards"], 512, 4582, 7814, 10000, 1.5)))
        rejected = not smoke and ws_index < 7 and n == 1
        metadata = metadata_for(phase, change, index, expected["cards"], rejected)
        finish_card(conn, card, metadata, running, index < round(expected["cards"] * 366 / 4310) - round(expected["cards"] * 5 / 4310))
        if build and not running:
            parent = card
        extras(conn, card, index, n, ws_index, change, expected, smoke)
        index += 1
    return index


def seed_cards(expected: dict[str, int], scale: str, rng: random.Random) -> list[str]:
    from hermes_cli.kanban_db_connect import connect_closing
    archived = 3 if scale == "smoke" else round(expected["cards"] * 150 / 4310)
    allocation = list(reversed(distribution(expected["cards"] - archived, expected["listed"]))) + distribution(
        archived, expected["workstreams"] - expected["listed"])
    names = [f"synthetic-{i:04d}" for i in range(expected["workstreams"])]
    phases = phase_plan(allocation, scale == "smoke", rng)
    with connect_closing() as conn:
        index = 0
        for ws_index, (ws, count) in enumerate(zip(names, allocation, strict=True)):
            index = seed_workstream(conn, ws, count, ws_index, index, expected, scale == "smoke", phases)
    return names


def seed_event_history(cards: int) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing() as conn:
        tasks = conn.execute("SELECT id, title FROM tasks ORDER BY id").fetchall()
        for task in tasks[:round(cards * 233 / 4310)]:
            kb.add_comment(conn, task["id"], "synthetic", "Synthetic progress comment")
        missing = round(cards * 77752 / 4310) - conn.execute("SELECT count(*) FROM task_events").fetchone()[0]
        # Event maxima participate in cold versions; matching cards without their event history is lighter.
        for i in range(max(0, missing)):
            task = tasks[i % len(tasks)]
            kb.edit_task(conn, task["id"], title=task["title"])


def fill_snapshots(cards: int) -> None:
    import json
    import os
    from pathlib import Path
    from hermes_cli.kanban_db_connect import connect_closing
    directory = Path(os.environ["HERMES_HOME"]) / "plugin-data/factonio/pr-gates"
    existing = {json.loads(p.read_text())["change_id"] for p in directory.glob("*.json")}
    target = max(len(existing), round(cards * 217 / 4310))
    with connect_closing() as conn:
        for row in conn.execute("SELECT metadata FROM task_runs ORDER BY id"):
            change = json.loads(row[0] or "{}").get("pr_number")
            if len(existing) >= target:
                break
            if change is not None and change not in existing:
                snapshot(change)
                existing.add(change)


def trail_content(phase: str, index: int, gate_change: int) -> tuple[str, str, dict[str, Any]]:
    import json
    change = 100000 + index % 11
    evidence: dict[str, Any] = {"repo": "synthetic/app", "pr_number": change, "head_sha": f"{change:040x}"}
    decisions = {"gate": "change_gate", "verify": "verify_panel_consensus", "harness": "harness_check",
                 "build": "publish_change", "merge": "land_change", "define": "owner_note"}
    decision = decisions[phase]
    result = {"build": "published", "merge": "merged"}.get(phase, "pass")
    if phase == "gate":
        change = gate_change
        decision = "mechanical_verify"
        evidence = {"target_mode": "pr", "pr_number": change, "status": "pass", "head_sha": f"{change:040x}",
                    "ok": True, "harness_present": False, "mechanical_checks": {"status": "skipped"}}
        if index % 10 >= 8:
            evidence["harness_present"] = True
            evidence["mechanical_checks"] = {"status": "pass"}
            evidence["hook_results"] = [{"name": f"synthetic-check-{n}", "kind": "static_check", "ok": True,
                                         "duration_s": 0.001, "timeout_s": 60} for n in range(8)]
    elif phase == "verify":
        evidence.update(verdict="pass", panel_id=f"synthetic-panel-{index}")
    size = 226 if index % 10 < 8 else 1504
    evidence["synthetic"] = ""
    evidence["synthetic"] = text(max(0, size - len(json.dumps(evidence))))
    return decision, result, evidence


def gate_changes() -> dict[str, list[int]]:
    import json
    from hermes_cli.kanban_db_connect import connect_closing
    changes: dict[str, set[int]] = {}
    with connect_closing() as conn:
        for row in conn.execute("SELECT tasks.tenant, task_runs.metadata FROM task_runs JOIN tasks ON tasks.id = task_runs.task_id"):
            metadata = json.loads(row[1] or "{}")
            if metadata.get("phase") in ("build", "implement"):
                changes.setdefault(row[0], set()).add(metadata["pr_number"])
    return {ws: sorted(numbers) for ws, numbers in changes.items()}


def seed_trail(names: list[str], count: int, rng: random.Random) -> None:
    from factonio.trail import log_decision
    from factonio.trail.store import connect
    connect(create=True).close()  # the store a Workstream start creates; Trail writers never create it
    previous = None
    changes = gate_changes()
    for i in range(count):
        phase = rng.choices(["gate", "verify", "harness", "build", "merge", "define"],
                            [54, 22, 7, 7, 4, 6])[0]
        numbers = changes[names[i % len(names)]]
        change = numbers[i // len(names) % len(numbers)]
        decision, result, evidence = trail_content(phase, i, change)
        row = log_decision(decision, workstream=names[i % len(names)], repo_slug="synthetic-app", phase=phase,
                           actor="factonio", why="Synthetic benchmark history", evidence=evidence, result=result,
                           supersedes_id=previous if i and i % 143 == 0 else None)
        previous = row["id"]


def mutate(change: str) -> dict[str, Any]:
    """Change only the isolated home selected by the parent process."""
    import os
    import sqlite3
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from factonio.config.config import list_repos, save_repos_store
    from factonio.summaries import put_ready_sync
    from factonio.trail import log_decision

    home = Path(os.environ["HERMES_HOME"])
    with connect_closing() as conn:
        row = conn.execute("SELECT id, tenant, title FROM tasks WHERE status != 'archived' ORDER BY id LIMIT 1").fetchone()
        names = [r[0] for r in conn.execute("SELECT DISTINCT tenant FROM tasks WHERE status != 'archived' ORDER BY tenant")]
        if change == "card-event":
            kb.add_comment(conn, row["id"], "synthetic", "Synthetic changed history")
        elif change == "new-workstream":
            existing = {r[0] for r in conn.execute("SELECT DISTINCT tenant FROM tasks")}
            added = next(f"synthetic-added-{i}" for i in itertools.count(1) if f"synthetic-added-{i}" not in existing)
            card = kb.create_task(conn, title="[build] Synthetic new workstream", tenant=added,
                                  assignee="factonio", workspace_kind="scratch")
            kb.complete_task(conn, card, summary="Synthetic new completion", metadata={"phase": "build"},
                             fire_lifecycle_hook=False)
    affected = [row["tenant"]]
    if change in ("trail-row", "superseding-row"):
        previous = None
        if change == "superseding-row":
            with sqlite3.connect(f"{(home / 'plugin-data/factonio/trail.db').as_uri()}?mode=ro", uri=True) as conn:
                previous = conn.execute("SELECT id FROM decisions ORDER BY ts, id LIMIT 1").fetchone()[0]
        log_decision("Synthetic changed history", workstream=row["tenant"], phase="build", supersedes_id=previous)
    elif change in ("summary", "unrelated-summary"):
        key = row["id"] if change == "summary" else "synthetic-unrelated"
        put_ready_sync("card_name", key, {"title": row["title"], "change": "synthetic"}, {"name": "Synthetic changed name"})
        affected = [row["tenant"]] if change == "summary" else []
    elif change == "gate-snapshot":
        snapshot(1, "open")
    elif change == "registry":
        registry = list_repos()
        registry["synthetic-app"]["merge_policy"] = "auto"
        save_repos_store(registry)
        affected = names
    elif change == "replace-store":
        source = home / "kanban.db"
        target = home / "replacement.db"
        with sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True) as conn, sqlite3.connect(target) as copy:
            conn.backup(copy)
        target.replace(source)
        affected = names
    elif change == "new-workstream":
        affected = [added]
    return {"affected_workstreams": affected}


def seed_config() -> None:
    from hermes_cli.config import save_config
    # Match aggregate YAML node kinds; a flat or absent config skips representative parser work.
    groups: dict[str, Any] = {f"group_{i:02d}": {} for i in range(36)}
    for i, group in enumerate(groups.values()):
        if i < 8:
            group["values"] = [f"Synthetic value {n}" for n in range(3)]
        elif i < 17:
            group["number"] = i
        elif i < 24:
            group["flag"] = True
    values = list(groups.values())
    for i in range(174):
        values[i % len(values)][f"field_{i:02d}"] = f"Synthetic value {i}"
    save_config({"synthetic": groups}, strip_defaults=False)


def seed(scale: str) -> dict[str, Any]:
    from hermes_cli import kanban_db as kb
    from factonio.config.config import save_repos_store
    save_repos_store({"synthetic-app": {"repo": "synthetic/app", "forge": "github"}})
    expected = dict(SCALES[scale])
    rng = random.Random(20261211)
    ids = itertools.count(1)
    clock = itertools.count()
    # Fix identities and clocks only in this seeder process, never in the measured interpreter.
    with patch.object(kb, "_new_task_id", side_effect=lambda: f"t_{next(ids):08x}"), \
            patch("uuid.uuid4", side_effect=lambda: uuid.UUID(int=next(ids) << 80)), \
            patch("time.time", side_effect=lambda: 1796990400 + next(clock)), \
            patch("factonio.trail.decisions.now_iso", return_value=STAMP):
        names = seed_cards(expected, scale, rng)
        seed_event_history(expected["cards"])
        fill_snapshots(expected["cards"])
        seed_trail(names, expected["trail_rows"], rng)
    seed_config()
    archived = 3 if scale == "smoke" else round(expected["cards"] * 150 / 4310)
    running = 0 if scale == "smoke" else round(expected["cards"] * 5 / 4310)
    return {**expected, "inbox": {"needs_you": 0 if scale == "smoke" else 1,
                                  "maintenance": 0 if scale == "smoke" else 5,
                                  "handled": 0 if scale == "smoke" else 1},
            "status_counts": {"running": running, "done": expected["cards"] - archived - running,
                              "total": expected["cards"] - archived}}