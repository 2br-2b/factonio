#!/usr/bin/env python3
"""Reproducible cold sidebar API probe: the ``journey_perf`` evidence for the Factonio cold sidebar journeys.

A **proxy** of the Desktop sidebar cold open: it times the dashboard API reads the sidebar mounts with, never Desktop
rendering. It seeds a deterministic synthetic Hermes home (fixed RNG seed; workstreams, Kanban cards and Decision Trail
rows sized by each journey's ``workload.scale``, written through the public Hermes Kanban and Factonio trail APIs) into a
temporary directory, then measures every sample in a fresh interpreter on a fresh copy of that home (cold: new process,
empty projection memo; the OS page cache is not dropped). The child imports the API router untimed, then times:

- ``first_useful_result``: ``GET /status`` + ``GET /v2/workstreams`` (both 200, at least one workstream row);
- ``completion``: that read set plus every ``/v2/workstreams`` page and ``GET /v2/inbox`` holding every seeded row
  (all workstreams listed, one needs-you item per workstream);
- the concurrent batch: ``concurrency`` clients fired together, each running the completion read set; one sample is
  the whole-batch wall time from the first request start to the last parsed response and fails if any client fails.

Contracts come from ``FACTONIO_JOURNEY_CONTRACTS`` (set by a ``journey_perf`` hook) or the inactive proposal
``docs/examples/journey-contracts/factonio-cold-sidebar.json``; ``head_sha`` from ``FACTONIO_HEAD_SHA`` or
``git rev-parse HEAD``. ``--scale proposal`` uses each contract's workload and sample counts; ``--scale smoke`` a tiny
workload and one sample per journey, echoed honestly (it is not the contracted workload). The probe never judges a
target: Factonio evaluates the evidence (``hermes factonio harness journeys <repo> --evidence <file>``).

Usage: ``python3 tools/journeys/cold_sidebar_probe.py --scale smoke|proposal --out PATH``
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

ROOT = Path(__file__).resolve().parents[2]
PROPOSAL = ROOT / "docs" / "examples" / "journey-contracts" / "factonio-cold-sidebar.json"
API = "/api/plugins/factonio"
SEED = 20261211
PAGE_LIMIT = 200
SMOKE_SCALE = {"workstreams": 3, "cards-per-workstream": 3, "trail-rows": 6}
# Journey id -> (measured read set, the boundary signal a success reports).
KINDS = {
    "factonio.sidebar.cold.first-useful": ("first_useful", "sidebar.workstreams"),
    "factonio.sidebar.cold.complete": ("complete", "sidebar.inbox"),
    "factonio.sidebar.cold.concurrent-batch": ("batch", "sidebar.batch"),
}
# Untimed interpreter start and router import allowance on top of a sample's timeout before the child is killed.
IMPORT_ALLOWANCE_S = 120.0
_HOOK_ENV = ("FACTONIO_JOURNEY_CONTRACTS", "FACTONIO_HEAD_SHA")


class ProbeError(RuntimeError):
    """The probe cannot produce evidence (unknown journey, unreadable contracts, failed seeding)."""


# --- the isolated home ----------------------------------------------------------------------------------------------


def home_env(home: Path) -> dict[str, str]:
    """The environment of a process confined to the synthetic ``home`` (``<home>/.hermes``): no inherited ``HERMES_*``
    variable (profile, board, Kanban task or delegation fence) reaches it."""
    env = {k: v for k, v in os.environ.items() if k not in _HOOK_ENV and not k.startswith("HERMES_")}
    hermes = home / ".hermes"
    env.update(HOME=str(home), HERMES_HOME=str(hermes), HERMES_KANBAN_DB=str(hermes / "kanban.db"),
               HERMES_KANBAN_WORKSPACES_ROOT=str(hermes / "kanban" / "workspaces"), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "src"), *filter(None, [env.get("PYTHONPATH")])]))
    return env


def seed_home(scale: Mapping[str, int]) -> dict[str, int]:
    """Seed the current ``HERMES_HOME`` (child mode): ``workstreams`` Workstreams of ``cards-per-workstream`` Kanban
    cards (a done Define, done Builds carrying a Change, one Build blocked ``needs_input``) and ``trail-rows`` Decision
    Trail rows spread across them. Returns the expected row counts."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    from factonio.trail import log_decision

    workstreams, cards = int(scale["workstreams"]), max(2, int(scale["cards-per-workstream"]))
    rng = random.Random(SEED)
    names = [f"synthetic-{i:04d}" for i in range(workstreams)]
    with connect_closing() as conn:
        for ws in names:
            define = kb.create_task(conn, title=f"[define] {ws}", tenant=ws, assignee="factonio",
                                    skills=["factonio:define"], body="synthetic")
            kb.complete_task(conn, define, summary="specified", metadata={"phase": "define"})
            for n in range(1, cards - 1):
                build = kb.create_task(conn, title=f"[build] {ws} unit {n}", tenant=ws, assignee="factonio",
                                       skills=["factonio:build"], parents=[define], body="synthetic")
                pr = {"phase": "build", "repo": "synthetic/app", "pr_number": rng.randint(1, 99999),
                      "head_sha": f"{rng.getrandbits(160):040x}"}
                kb.complete_task(conn, build, summary="built", metadata=pr)
            blocked = kb.create_task(conn, title=f"[build] {ws} needs owner", tenant=ws, assignee="factonio",
                                     skills=["factonio:build"], parents=[define], body="synthetic")
            kb.block_task(conn, blocked, reason="Which retention window?", kind="needs_input")
    from factonio.trail.store import connect
    connect(create=True).close()  # the store a Workstream start creates; Trail writers never create it
    for i in range(int(scale["trail-rows"])):
        log_decision(f"Synthetic decision {i}", workstream=names[rng.randrange(workstreams)], phase="build",
                     actor="factonio", why="seeded by the cold sidebar probe", evidence={"seed": SEED, "row": i})
    return {"workstreams": workstreams}


# --- one timed sample (child mode) ----------------------------------------------------------------------------------


def _client() -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    return TestClient(app)


def _get(client: Any, path: str) -> Optional[dict[str, Any]]:
    res = client.get(f"{API}{path}")
    if res.status_code != 200:
        return None
    body = res.json()
    return body if isinstance(body, dict) else None


def first_useful(client: Any, expected: Mapping[str, int]) -> bool:
    status, page = _get(client, "/status"), _get(client, f"/v2/workstreams?scope=global&limit={PAGE_LIMIT}")
    return status is not None and page is not None and len(page.get("workstreams") or []) >= 1


def complete(client: Any, expected: Mapping[str, int]) -> bool:
    """The whole sidebar read set: ``/status``, every workstream page and the inbox holding every seeded row."""
    if _get(client, "/status") is None:
        return False
    rows, cursor = 0, None
    while True:
        page = _get(client, f"/v2/workstreams?scope=global&limit={PAGE_LIMIT}"
                            + (f"&before={cursor}" if cursor else ""))
        if page is None:
            return False
        rows += len(page.get("workstreams") or [])
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    inbox = _get(client, "/v2/inbox?scope=global")
    needs = 0 if inbox is None else sum(1 for item in inbox.get("items") or [] if item.get("lane") == "needs_you")
    return rows == expected["workstreams"] and needs == expected["workstreams"]


def batch(clients: list[Any], expected: Mapping[str, int]) -> bool:
    """Every client runs `complete` at once (released together by a barrier); all must succeed."""
    gate, results = threading.Barrier(len(clients)), [False] * len(clients)

    def run(i: int) -> None:
        gate.wait()
        try:
            results[i] = complete(clients[i], expected)
        except Exception:  # a crashed client is a failed sample, never a lost one
            results[i] = False

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(clients))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return all(results)


def run_trial(kind: str, concurrency: int, expected: Mapping[str, int]) -> dict[str, Any]:
    """One sample in this (fresh) process: build the client(s) untimed, then time the read set."""
    signal = next(sig for k, sig in KINDS.values() if k == kind)
    clients = [_client() for _ in range(concurrency if kind == "batch" else 1)]
    reads: Callable[[], bool] = {"first_useful": lambda: first_useful(clients[0], expected),
                                 "complete": lambda: complete(clients[0], expected),
                                 "batch": lambda: batch(clients, expected)}[kind]
    start = time.perf_counter()
    try:
        ok = reads()
    except Exception:
        ok = False
    elapsed = (time.perf_counter() - start) * 1000.0
    return {"outcome": "success" if ok else "failure", "duration_ms": round(elapsed, 3),
            "signal": signal if ok else "sidebar.incomplete"}


# --- the parent: contracts, seeding, fresh processes, evidence ------------------------------------------------------


def load_contracts() -> list[dict[str, Any]]:
    raw = os.environ.get("FACTONIO_JOURNEY_CONTRACTS")
    try:
        contracts = json.loads(raw) if raw else json.loads(PROPOSAL.read_text(encoding="utf-8"))["report"]["journeys"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProbeError(f"unreadable journey contracts: {exc}") from None
    if not isinstance(contracts, list) or not contracts:
        raise ProbeError("no journey contracts to measure")
    unknown = sorted(str(c.get("id")) for c in contracts if not isinstance(c, dict) or c.get("id") not in KINDS)
    if unknown:
        raise ProbeError(f"this probe does not measure journey(s) {unknown}")
    return contracts


def head_sha() -> str:
    env = os.environ.get("FACTONIO_HEAD_SHA")
    if env:
        return env
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise ProbeError("cannot resolve HEAD: set FACTONIO_HEAD_SHA or run inside the git checkout")
    return out.stdout.strip()


def _child(args: list[str], home: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), *args], env=home_env(home), cwd=home,
                          capture_output=True, text=True, timeout=timeout, check=False)


def seeded(root: Path, scale: Mapping[str, int]) -> tuple[Path, dict[str, int]]:
    home = root / ("seed-" + "-".join(f"{k}.{v}" for k, v in sorted(scale.items())))
    (home / ".hermes" / "kanban" / "workspaces").mkdir(parents=True)
    out = _child(["--_seed", json.dumps(dict(scale))], home, 1800)
    if out.returncode != 0:
        raise ProbeError(f"seeding failed: {out.stderr.strip()[-2000:]}")
    return home, json.loads(out.stdout)


def sample(kind: str, concurrency: int, seed_home_dir: Path, expected: Mapping[str, int], timeout_ms: float,
           scratch: Path) -> dict[str, Any]:
    """One sample: a fresh copy of the seeded home and a fresh interpreter."""
    home = scratch / "trial"
    shutil.rmtree(home, ignore_errors=True)
    shutil.copytree(seed_home_dir, home, symlinks=True)
    try:
        out = _child(["--_trial", kind, "--concurrency", str(concurrency), "--expected", json.dumps(dict(expected))],
                     home, timeout_ms / 1000.0 + IMPORT_ALLOWANCE_S)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "duration_ms": float(timeout_ms)}
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if out.returncode != 0:
        return {"outcome": "failure", "duration_ms": 0.0}
    result: dict[str, Any] = json.loads(out.stdout)
    if result["duration_ms"] > timeout_ms:
        result["outcome"] = "timeout"
    return result


def measure(contract: Mapping[str, Any], smoke: bool, root: Path, homes: dict[str, Any]) -> dict[str, Any]:
    scale = dict(SMOKE_SCALE) if smoke else {str(k): int(v) for k, v in contract["workload"]["scale"].items()}
    samples_spec = contract["samples"]
    count, warmup = (1, 0) if smoke else (int(samples_spec["min"]), int(samples_spec["warmup"]))
    key = json.dumps(scale, sort_keys=True)
    if key not in homes:
        homes[key] = seeded(root, scale)
    home, expected = homes[key]
    kind, concurrency = KINDS[contract["id"]][0], int(contract["concurrency"])
    taken = [sample(kind, concurrency, home, expected, float(samples_spec["timeout_ms"]), root)
             for _ in range(warmup + count)][warmup:]
    return {"id": contract["id"], "scope": contract["scope"], "phase": contract["phase"], "cache": contract["cache"],
            "concurrency": concurrency, "warmup": warmup, "workload_scale": scale, "samples": taken}


def probe(out: Path, smoke: bool) -> dict[str, Any]:
    contracts, head = load_contracts(), head_sha()
    with tempfile.TemporaryDirectory(prefix="factonio-cold-sidebar-") as tmp:
        homes: dict[str, Any] = {}
        journeys = [measure(c, smoke, Path(tmp), homes) for c in sorted(contracts, key=lambda c: c["id"])]
    evidence = {"schema_version": 1, "head_sha": head, "journeys": journeys,
                "probe": {"name": "factonio-cold-sidebar", "scale": "smoke" if smoke else "proposal",
                          "claim": "proxy: dashboard API reads, excludes Desktop render", "python": sys.version.split()[0]}}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return evidence


def _summary(evidence: Mapping[str, Any]) -> str:
    lines = []
    for j in evidence["journeys"]:
        ok = [s["duration_ms"] for s in j["samples"] if s["outcome"] == "success"]
        worst = f"max {max(ok):.1f} ms" if ok else "no successful sample"
        lines.append(f"{j['id']}: {worst} over {len(ok)}/{len(j['samples'])} samples, scale {j['workload_scale']}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible cold sidebar API probe (journey_perf evidence).")
    parser.add_argument("--scale", choices=("smoke", "proposal"), default="proposal")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--_seed", help=argparse.SUPPRESS)
    parser.add_argument("--_trial", choices=("first_useful", "complete", "batch"), help=argparse.SUPPRESS)
    parser.add_argument("--concurrency", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--expected", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args._seed:
        print(json.dumps(seed_home(json.loads(args._seed))))
        return 0
    if args._trial:
        print(json.dumps(run_trial(args._trial, args.concurrency, json.loads(args.expected))))
        return 0
    if args.out is None:
        parser.error("--out is required")
    try:
        evidence = probe(args.out, args.scale == "smoke")
    except ProbeError as exc:
        print(f"cold_sidebar_probe: {exc}", file=sys.stderr)
        return 1
    print(_summary(evidence))
    return 0


if __name__ == "__main__":
    sys.exit(main())
