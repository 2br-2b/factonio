#!/usr/bin/env python3
"""Representative history API probe. Timings exclude process start, imports and copying.

Every command emits one JSON object. No latency target is judged by this tool.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tempfile
import platform
import re
import statistics
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cold_sidebar_probe import PAGE_LIMIT, ROOT, _client, _get, head_sha, home_env
from history_workload import SCALES, mutate, seed

PROPOSAL = ROOT / "docs/examples/journey-contracts/factonio-sidebar-history.json"
KINDS = {"first-useful": "first-useful", "complete": "complete", "concurrent-batch": "batch"}
CASES = ("restart-1x", "restart-2x", "rebuild-1x", "rebuild-2x")


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_set(client: Any, expected: dict[str, Any], kind: str) -> dict[str, Any] | None:
    status = _get(client, "/status")
    rows: list[Any] = []
    pages = []
    cursor = None
    while True:
        page = _get(client, f"/v2/workstreams?scope=global&limit={PAGE_LIMIT}"
                    + (f"&before={cursor}" if cursor else ""))
        if page is None:
            return None
        pages.append(page)
        rows.extend(page["workstreams"])
        if kind == "first-useful" or not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
        if not cursor:
            return None
    if status is None or len(rows) < min(expected["listed"], PAGE_LIMIT):
        return None
    if any(status.get("counts", {}).get(k) != v for k, v in expected.get("status_counts", {}).items()):
        return None
    bodies = {"workstreams": pages, "status_counts": status.get("counts")}
    if kind == "first-useful":
        return bodies
    inbox = _get(client, "/v2/inbox?scope=global")
    if len(rows) != expected["listed"] or inbox is None:
        return None
    lanes = {lane: sum(item["lane"] == lane for item in inbox["items"]) for lane in ("needs_you", "maintenance", "handled")}
    if "inbox" in expected and lanes != expected["inbox"]:
        return None
    return {**bodies, "inbox": inbox}


def trial(kind: str, expected: dict[str, Any], names: bool = False) -> dict[str, Any]:
    from factonio import metrics
    from factonio.projections import store

    clients = [_client() for _ in range(8 if kind == "batch" else 1)]
    projected: set[str] = set()
    original = metrics.thread_cards
    lock = threading.Lock()

    def observe(*args: Any, **kwargs: Any) -> Any:
        with lock:
            projected.update(kwargs.get("workstreams") or [kwargs.get("workstream", "global")])
        return original(*args, **kwargs)

    bodies: list[Any] = [None] * len(clients)
    barrier = threading.Barrier(len(clients))

    def run(i: int) -> None:
        barrier.wait()
        try:
            bodies[i] = read_set(clients[i], expected, "complete" if kind == "batch" else kind)
        except Exception:  # client errors are recorded as failed samples, never omitted
            bodies[i] = None

    start = time.perf_counter()
    with patch.object(metrics, "thread_cards", observe):
        if kind == "batch":
            threads = [threading.Thread(target=run, args=(i,)) for i in range(len(clients))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        else:
            run(0)
    elapsed = round((time.perf_counter() - start) * 1000, 3)
    success = all(bodies) and all(body == bodies[0] for body in bodies)
    signals = {"first-useful": "sidebar.workstreams", "complete": "sidebar.inbox", "batch": "sidebar.batch"}
    return {"outcome": "success" if success else "failure", "signal": signals[kind] if success else "sidebar.incomplete",
            "duration_ms": elapsed, "projected_workstreams": len(projected),
            "store_entries_used": store.STATS["used"], "store_entries_rejected": store.STATS["rejected"],
            "digests": {k: digest(v) for k, v in (bodies[0] or {}).items()},
            **({"projected": sorted(projected)} if names else {})}


def child(command: list[str], directory: Path, cache: Path | None = None) -> dict[str, Any]:
    env = home_env(directory)
    env["HERMES_HOME"] = str(directory)
    env["HERMES_KANBAN_DB"] = str(directory / "kanban.db")
    env["HERMES_KANBAN_WORKSPACES_ROOT"] = str(directory / "kanban/workspaces")
    env["XDG_CACHE_HOME"] = str(cache or directory.parent / "cache")
    directory.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), *command], env=env,
                            cwd=ROOT, capture_output=True, text=True, timeout=150, check=False)
    if result.returncode:
        raise RuntimeError("isolated child failed: " + result.stderr[-2000:])
    return json.loads(result.stdout)


def source_counts(home: Path) -> dict[str, Any]:
    """Only called on an isolated copy, never on the supplied source."""
    import sqlite3
    with sqlite3.connect(f"{(home / 'kanban.db').as_uri()}?mode=ro", uri=True) as conn:
        cards = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        workstreams = conn.execute("SELECT count(DISTINCT tenant) FROM tasks WHERE tenant != ''").fetchone()[0]
        listed = conn.execute("SELECT count(DISTINCT tenant) FROM tasks WHERE tenant != '' AND status != 'archived'").fetchone()[0]
    return {"cards": cards, "workstreams": workstreams, "listed": listed}


def contracts_by_id() -> dict[str, Any]:
    from factonio.foundation.journey_contract import validate_journey
    raw = os.environ.get("FACTONIO_JOURNEY_CONTRACTS")
    contracts = json.loads(raw) if raw is not None else json.loads(PROPOSAL.read_text())["report"]["journeys"]
    valid_ids = {f"factonio.sidebar.history.{case}.{kind}" for case in CASES[:3] for kind in KINDS}
    if not isinstance(contracts, list) or not contracts:
        raise ValueError("unsupported journey contracts")
    by_id = {}
    for c in contracts:
        validate_journey(c)
        if c["id"] not in valid_ids or c["id"] in by_id:
            raise ValueError("unsupported journey contracts")
        by_id[c["id"]] = c
    return by_id


def external_home(home: Path | None) -> Path | None:
    if home is None:
        return None
    from factonio.config.config import get_root_hermes_home_path
    source = home.resolve()
    if source == get_root_hermes_home_path().resolve():
        raise ValueError("refusing the active Hermes home")
    if not source.is_dir():
        raise ValueError("source home does not exist")
    return source


def check_output(source: Path | None, out: Path) -> None:
    if source is not None and out.resolve().is_relative_to(source):
        raise ValueError("evidence output must be outside the source home")


def copy_home(source: Path, target: Path) -> None:
    shutil.copytree(source, target, symlinks=True)
    if any(p.is_symlink() for p in target.rglob("*")):
        raise ValueError("symlinked input home is unsupported")


def precondition(case: str, sample: dict[str, Any]) -> dict[str, Any]:
    """A restart sample that projects any workstream, or a rebuild sample that finds or uses a stored entry, is not
    a sample of its case: it is recorded as a failure (never dropped)."""
    if sample.get("outcome") != "success":
        return sample
    restart = case.startswith("restart")
    found = sample.get("store_entries_used", 0) + sample.get("store_entries_rejected", 0)
    if (restart and sample.get("projected_workstreams", 0)) or (not restart and found):
        return {**sample, "outcome": "failure", "signal": "sidebar.precondition"}
    return sample


def take_samples(contract: dict[str, Any], case: str, kind: str, seeded_home: Path,
                 expected: dict[str, Any], cache: Path, root: Path, smoke: bool) -> list[dict[str, Any]]:
    count, warmup = (1, 0) if smoke else (contract["samples"]["min"], contract["samples"]["warmup"])
    samples = []
    timeout_ms = contract["samples"]["timeout_ms"]
    for i in range(warmup + count):
        home = seeded_home
        if case.startswith("rebuild"):
            home = root / "trial"
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(cache, ignore_errors=True)
            copy_home(seeded_home, home)
        try:
            sample = precondition(case, child(["_read", "--read-set", kind, "--expected", json.dumps(expected)],
                                              home, cache))
            if sample["duration_ms"] >= timeout_ms:
                sample["outcome"] = "timeout"
        except subprocess.TimeoutExpired:
            sample = {"outcome": "timeout", "duration_ms": timeout_ms}
        except (RuntimeError, ValueError):
            sample = {"outcome": "failure", "duration_ms": 0.0}
        if i >= warmup:
            samples.append(sample)
    return samples


def case_journeys(case: str, by_id: dict[str, Any], home: Path, expected: dict[str, Any],
                  root: Path, smoke: bool, external: bool) -> list[dict[str, Any]]:
    cache = root / (case + "-cache")
    if case.startswith("restart"):
        restart_home = root / case
        copy_home(home, restart_home)
        home = restart_home
        prepared = child(["_read", "--read-set", "complete", "--expected", json.dumps(expected)], home, cache)
        if prepared["outcome"] != "success":
            raise RuntimeError("earlier complete read failed")
    journeys = []
    for name, kind in KINDS.items():
        identifier = f"factonio.sidebar.history.{case}.{name}"
        template_id = identifier.replace("rebuild-2x", "rebuild-1x")
        if template_id not in by_id:
            continue
        contract = by_id[template_id]
        workload = {k: v for k, v in expected.items() if isinstance(v, int)}
        if external:
            workload["external_home"] = 1
        journeys.append({"id": identifier, "scope": "proxy", "phase": contract["phase"],
                         "cache": "warm" if case.startswith("restart") else "cold",
                         "concurrency": 8 if kind == "batch" else 1, "warmup": 0 if smoke else contract["samples"]["warmup"],
                         "workload_scale": workload,
                         "samples": take_samples(contract, case, kind, home, expected, cache, root, smoke)})
    return journeys


def summary(evidence: dict[str, Any]) -> dict[str, Any]:
    return {"head_sha": evidence["head_sha"], "probe": evidence["probe"], "journeys": [
        {"id": j["id"], "samples": len(j["samples"]), "failures": sum(s["outcome"] != "success" for s in j["samples"]),
         "max_ms": max(s["duration_ms"] for s in j["samples"]),
         "median_ms": statistics.median(s["duration_ms"] for s in j["samples"])} for j in evidence["journeys"]]}


def host_facts(scale: str, started: float, external: bool) -> dict[str, Any]:
    return {"name": "factonio-sidebar-history", "scale": scale, "external_home": external,
            "python": platform.python_version(), "host": platform.node(), "platform": platform.platform(),
            "cores": os.cpu_count(), "affinity": sorted(os.sched_getaffinity(0)), "load": os.getloadavg(),
            "wall_seconds": round(time.perf_counter() - started, 3)}


def calibrate(args: Any) -> dict[str, Any]:
    if args.home is None or args.out is None or args.scale not in ("smoke", "contract"):
        raise ValueError("calibrate requires --home, --out and --scale smoke|contract")
    source = external_home(args.home)
    check_output(source, args.out)
    assert source is not None
    started = time.perf_counter()
    count, warmup = (1, 0) if args.scale == "smoke" else (10, 1)
    parent = "/dev/shm" if Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK) else None
    sets: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="factonio-history-calibration-", dir=parent) as tmp:
        root = Path(tmp)
        generated = root / "generated"
        expected = child(["_seed", "--scale", "smoke" if args.scale == "smoke" else "calibration"], generated)
        frozen = root / "frozen"
        copy_home(source, frozen)
        inputs = {"generated": (generated, expected), "frozen": (frozen, source_counts(frozen))}
        for kind in KINDS.values():
            samples: dict[str, list[Any]] = {"generated": [], "frozen": []}
            for i in range(warmup + count):
                order = ("generated", "frozen") if i % 2 == 0 else ("frozen", "generated")
                for label in order:
                    home, counts = inputs[label]
                    sample = take_samples({"samples": {"min": 1, "warmup": 0, "timeout_ms": 30000}},
                                          "rebuild-1x", kind, home, counts, root / "cache", root, True)[0]
                    if i >= warmup:
                        samples[label].append(sample)
            sets[kind] = samples
    evidence = {"schema_version": 1, "kind": "history_calibration", "head_sha": head_sha(), "warmup": warmup,
                "read_sets": sets, "probe": host_facts(args.scale, started, True)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    if any(s["outcome"] != "success" or s["duration_ms"] <= 0
           for pair in sets.values() for samples in pair.values() for s in samples):
        raise ValueError("calibration contains failed, timed-out or nonpositive samples")
    return {"head_sha": evidence["head_sha"], "probe": evidence["probe"], "ratios": {
        k: statistics.median(s["duration_ms"] for s in v["generated"]) / statistics.median(s["duration_ms"] for s in v["frozen"])
        for k, v in sets.items()}}


def measure(args: Any) -> dict[str, Any]:
    started = time.perf_counter()
    by_id = contracts_by_id()
    cases = args.only.split(",") if args.only else list(CASES)
    if not cases or len(set(cases)) != len(cases) or set(cases) - set(CASES):
        raise ValueError("unsupported measurement case")
    source = external_home(args.home)
    check_output(source, args.out)
    # SQLite fsync dominates seeding on disk; ephemeral inputs fit in tmpfs.
    parent = "/dev/shm" if Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="factonio-history-", dir=parent) as tmp:
        root = Path(tmp)
        seeds: dict[str, tuple[Path, dict[str, Any]]] = {}
        journeys = []
        for case in cases:
            scale = "smoke" if args.scale == "smoke" else case.split("-", 1)[1]
            if scale not in seeds:
                home = root / scale / "home"
                if source:
                    copy_home(source, home)
                    expected = source_counts(home)
                else:
                    expected = child(["_seed", "--scale", scale], home)
                seeds[scale] = home, expected
            home, expected = seeds[scale]
            journeys.extend(case_journeys(case, by_id, home, expected, root, args.scale == "smoke", bool(source)))
    evidence = {"schema_version": 1, "head_sha": head_sha(), "journeys": journeys,
                "probe": host_facts(args.scale, started, bool(source))}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return summary(evidence)


def expected_after(change: str, expected: dict[str, Any]) -> dict[str, Any]:
    """The expected counts once ``change`` was applied to a home holding ``expected``."""
    expected = json.loads(json.dumps(expected))
    if change == "new-workstream":
        for key in ("cards", "workstreams", "listed"):
            expected[key] += 1
        for key in ("done", "total"):
            expected["status_counts"][key] += 1
    if change in ("trail-row", "superseding-row"):
        expected["trail_rows"] += 1
    mutations = expected.setdefault("mutated", {})
    if change == "gate-snapshot" and expected["inbox"]["maintenance"] and not mutations.get("gate-snapshot"):
        expected["inbox"]["maintenance"] -= 1
        expected["inbox"]["needs_you"] += 1
    mutations[change] = True
    return expected


def mutate_directory(args: Any, directory: Path, expected: dict[str, Any]) -> dict[str, Any]:
    if args.change is None:
        raise ValueError("mutate requires --change")
    result = child(["_mutate", "--change", args.change], directory / "home")
    (directory / "expected.json").write_text(json.dumps(expected_after(args.change, expected)), encoding="utf-8")
    return result


def alive(change: str, expected: dict[str, Any]) -> dict[str, Any]:
    """One process that stays alive across ``change``: a complete read, the change, the same read again."""
    before = trial("complete", expected, names=True)
    mutate(change)
    return {"before": before, "after": trial("complete", expected_after(change, expected), names=True)}


def seed_directory(home: Path, scale: str) -> dict[str, Any]:
    parent = "/dev/shm" if Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="factonio-history-seed-", dir=parent) as tmp:
        staging = Path(tmp) / "home"
        result = child(["_seed", "--scale", scale], staging)
        copy_home(staging, home)
    return result


# --- Unit 2 controls: restart parity, changed history, rejection --------------------------------------------------

CHANGES = ("card-event", "trail-row", "new-workstream", "gate-snapshot", "summary", "unrelated-summary",
           "superseding-row", "registry", "replace-store")
DAMAGES = ("truncated", "one-byte", "not-json", "other-format", "other-code", "other-home", "symlink")


def store_path(cache: Path, home: Path) -> Path:
    import hashlib as _h
    return cache / "factonio/projections" / _h.sha256(os.fsencode(os.path.realpath(home))).hexdigest()[:16]


def damage(directory: Path, name: str, kind: str) -> None:
    """Make the entry ``directory/name`` unusable in one of the `DAMAGES` ways (synthetic store only)."""
    path = directory / name
    raw = path.read_bytes()
    edits = {"truncated": lambda: raw[: len(raw) // 2], "one-byte": lambda: raw[:-2] + bytes([raw[-2] ^ 1]) + raw[-1:],
             "not-json": lambda: b"\xff\xfe" + raw[2:], "other-format": lambda: raw.replace(b'"format":1', b'"format":2', 1),
             "other-code": lambda: re.sub(rb'"code":"[0-9a-f]', b'"code":"x', raw, count=1),
             "other-home": lambda: raw.replace(b'"home":"', b'"home":"/elsewhere', 1)}
    if kind == "symlink":
        shadow = directory.parent / ("shadow-" + name)
        shadow.write_bytes(raw)
        path.unlink()
        path.symlink_to(shadow)
        return
    changed = edits[kind]()
    if changed == raw:
        raise RuntimeError("damage did not change the entry")
    path.write_bytes(changed)


def matches_live(restarted: dict[str, Any], oracle: dict[str, Any], live: dict[str, Any], want: Any) -> bool:
    """A changed-history restart passes when it, the empty-store oracle and both live-process reads succeeded, it
    serves the oracle's digests, projects what the live process projected and (when known) ``want`` workstreams."""
    return (restarted["outcome"] == oracle["outcome"] == live["before"]["outcome"] == live["after"]["outcome"]
            == "success" and restarted["digests"] == oracle["digests"]
            and restarted["projected"] == live["after"]["projected"]
            and (want is None or restarted["projected_workstreams"] == want))


def controls(args: Any) -> dict[str, Any]:
    """Restart parity, changed-history and rejection controls on a synthetic home; exit 0 only when all pass."""
    if args.out is None or args.scale not in ("smoke", "1x"):
        raise ValueError("controls requires --out and --scale smoke|1x")
    from factonio.projections.store_codec import entry_name
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, **facts: Any) -> None:
        checks.append({"check": name, "pass": bool(ok), **facts})

    def read(home: Path, cache: Path, expected: dict[str, Any]) -> dict[str, Any]:
        return child(["_read", "--read-set", "complete", "--expected", json.dumps(expected)], home, cache)

    parent = "/dev/shm" if Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="factonio-history-controls-", dir=parent) as tmp:
        root = Path(tmp)
        pristine = root / "seed"
        expected = child(["_seed", "--scale", args.scale], pristine)
        home, cache = root / "base/home", root / "base/cache"
        copy_home(pristine, home)
        empty = read(home, root / "base/empty", expected)
        first = read(home, cache, expected)
        restart = read(home, cache, expected)
        again = read(home, root / "base/empty-2", expected)
        listed = expected["listed"]
        check("empty-store read projects every listed workstream and uses no entry",
              empty["projected_workstreams"] == listed and empty["store_entries_used"] == 0, read=empty)
        check("unchanged restart projects nothing and serves the empty-store digests",
              restart["outcome"] == "success" and restart["projected_workstreams"] == 0
              and restart["store_entries_used"] >= listed and restart["digests"] == empty["digests"]
              == first["digests"] == again["digests"], read=restart)
        for change in CHANGES:
            base = root / change
            home_c, cache_c = base / "home", base / "cache"
            copy_home(pristine, home_c)
            read(home_c, cache_c, expected)
            child(["_mutate", "--change", change], home_c)
            after = expected_after(change, expected)
            restarted = read(home_c, cache_c, after)
            oracle = read(home_c, base / "empty", after)
            live_home = base / "alive"
            copy_home(pristine, live_home)
            live = child(["_alive", "--change", change, "--expected", json.dumps(expected)], live_home, base / "alive-cache")
            want = {"card-event": 1, "unrelated-summary": 0, "registry": after["listed"], "replace-store": after["listed"]}
            count = restarted["projected_workstreams"]
            check(f"{change}: restart serves the empty-store digests and projects what a live process projects",
                  matches_live(restarted, oracle, live, want.get(change)), projected=count,
                  live_projected=len(live["after"]["projected"]), expected_projected=want.get(change))
        cached = store_path(cache, home)
        target = entry_name(("v2_workstream", first["projected"][0]))
        for kind in DAMAGES:
            damaged = root / f"damaged-{kind}"
            shutil.copytree(cache, damaged, symlinks=True)
            damage(store_path(damaged, home), target, kind)
            hit = read(home, damaged, expected)
            repaired = read(home, damaged, expected)
            check(f"{kind} entry is rejected, the read matches the empty store and the next restart is repaired",
                  hit["outcome"] == "success" and hit["digests"] == empty["digests"] and hit["store_entries_rejected"] >= 1
                  and hit["projected"] == first["projected"][:1] and repaired["store_entries_rejected"] == 0
                  and repaired["projected_workstreams"] == 0 and repaired["digests"] == empty["digests"],
                  rejected=hit["store_entries_rejected"], projected=hit["projected_workstreams"])
        for kind, mode in (("unreadable", 0o000), ("unwritable", 0o500), ("non-private", 0o755)):
            odd = root / f"dir-{kind}"
            shutil.copytree(cache, odd, symlinks=True)
            store_path(odd, home).chmod(mode)
            try:
                hit = read(home, odd, expected)
            finally:
                store_path(odd, home).chmod(0o700)
            check(f"{kind} store directory behaves like a store this process cannot use, never a failed read",
                  hit["outcome"] == "success" and hit["digests"] == empty["digests"]
                  and hit["store_entries_used"] == 0 and hit["projected_workstreams"] == listed, read=hit)
        linked = root / "dir-symlink"
        store_path(linked, home).parent.mkdir(parents=True)
        store_path(linked, home).symlink_to(cached)
        hit = read(home, linked, expected)
        check("a symlinked store directory is never used", hit["outcome"] == "success"
              and hit["store_entries_used"] == 0 and hit["digests"] == empty["digests"], read=hit)
    report = {"schema_version": 1, "kind": "history_controls", "head_sha": head_sha(), "scale": args.scale,
              "checks": checks, "passed": all(c["pass"] for c in checks)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not report["passed"]:
        raise RuntimeError("a store control failed")
    return {"passed": True, "checks": len(checks)}


def directory_command(args: Any) -> dict[str, Any]:
    if args.dir is None:
        raise ValueError("--dir is required")
    directory = args.dir.resolve()
    home = directory / "home"
    external_home(home) if home.exists() else None
    if args.command == "seed":
        if home.exists() or args.scale not in SCALES:
            raise ValueError("seed destination exists or scale is unsupported")
        result = seed_directory(home, args.scale)
        (directory / "expected.json").write_text(json.dumps(result), encoding="utf-8")
        return result
    expected = json.loads((directory / "expected.json").read_text(encoding="utf-8"))
    if args.command == "mutate":
        return mutate_directory(args, directory, expected)
    return child(["_read", "--read-set", args.read_set, "--expected", json.dumps(expected)], home, args.cache)


def dispatch(args: Any) -> dict[str, Any]:
    if args.command == "calibrate":
        return calibrate(args)
    if args.command == "measure":
        if args.out is None or args.scale not in ("smoke", "contract"):
            raise ValueError("measure requires --out and --scale smoke|contract")
        return measure(args)
    if args.command == "_seed":
        return seed(args.scale)
    if args.command == "_mutate":
        return mutate(args.change)
    children = {"_read": lambda: trial(args.read_set, json.loads(args.expected), names=True),
                "_alive": lambda: alive(args.change, json.loads(args.expected)), "controls": lambda: controls(args)}
    return children[args.command]() if args.command in children else directory_command(args)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("seed", "read", "measure", "mutate", "calibrate", "controls", "_seed", "_read",
                                                "_mutate", "_alive"))
    parser.add_argument("--scale", choices=(*SCALES, "contract"), default="smoke")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--only")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--dir", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--read-set", choices=("first-useful", "complete", "batch"), default="complete")
    parser.add_argument("--expected", help=argparse.SUPPRESS)
    parser.add_argument("--change", choices=("card-event", "trail-row", "new-workstream", "gate-snapshot", "summary",
                                             "unrelated-summary", "superseding-row", "registry", "replace-store"))
    args = parser.parse_args()
    try:
        result = dispatch(args)
    except (ValueError, RuntimeError, OSError):
        if args.command.startswith("_"):
            raise
        parser.error("command refused or failed; no private source details emitted")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())