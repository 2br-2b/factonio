#!/usr/bin/env python3
"""Deterministic, hermetic OTLP/JSON self-trace emitter (stdlib + Factonio's own pure modules; no network, no LLM).

Usage:
    python3 tools/emit_self_traces.py --out PATH [--json]

Drives Factonio's real `metrics.otlp` span builders over a tiny synthetic in-memory Workstream lifecycle
(``define -> build -> verify -> land_gate``, the landing authorized by the real `verification.land_gate`) and writes
one compact ``ExportTraceServiceRequest`` document to ``PATH``: every span carries ``service.name=factonio``,
``factonio.phase``, ``factonio.workstream`` and ``status.code`` OK. The same inputs always produce the same bytes.

The parent directories are created; a symlinked or otherwise non-regular ``PATH`` is refused, and the document is
written to a temporary sibling and atomically renamed into place. The written bytes are parsed back with
`adapters.reports.otel_traces` (the ``otel_traces`` report parser) and must hold spans, no error / orphan span and
every required attribute on every span.

Exit codes: 0 written and valid; 1 the emitted document failed its own validation; 2 invalid ``--out``.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import stat
import sys
import tempfile
import types
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

# The checkout is never written: the repo-local imports must not leave `__pycache__/*.pyc` behind.
sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
_PKG = "_factonio_self_traces"
EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
STATUS_CODE_OK = 1
WORKSTREAM = "factonio-self-trace"
REQUIRED_ATTRIBUTES = ("factonio.phase", "factonio.workstream", "service.name")
# (card id, factonio.phase, Verify verdict) of the synthetic lifecycle, one minute apart (spans sort by card id).
LIFECYCLE: tuple[tuple[str, str, str], ...] = (
    ("t_self_1_define", "define", ""),
    ("t_self_2_build", "build", ""),
    ("t_self_3_verify", "verify", "pass"),
    ("t_self_4_land_gate", "land_gate", ""),
)
START_S = 1_800_000_000  # 2027-01-15T08:00:00Z
HEAD_SHA = "0" * 39 + "1"


def _load(name: str) -> types.ModuleType:
    # The plugin modules load as a synthetic package so relative imports resolve without executing the plugin's
    # __init__.py (which needs a Hermes runtime).
    if _PKG not in sys.modules:
        pkg = types.ModuleType(_PKG)
        pkg.__path__ = [str(REPO_ROOT / "src" / "factonio")]
        sys.modules[_PKG] = pkg
    return importlib.import_module(f"{_PKG}.{name}")


def _land_decision() -> Any:
    """The real land-gate decision for the synthetic Change: green gate, verified exact head, ``auto`` policy."""
    decision = _load("verification.land_gate").land_authorization(
        ci_status="green", conflict=False, head_status="exact", verify_state="pass", rigor="standard",
        panel_consensus="none", specialist_state="not_applicable", merge_policy="auto", approval="none")
    if not decision.allowed:
        raise RuntimeError(f"synthetic landing refused by the land gate: {decision.check}")
    return decision


def _facts(otlp: types.ModuleType) -> Any:
    cards = tuple(
        otlp.CardFacts(card_id=card_id, workstream=WORKSTREAM, phase=phase, status="done", verdict=verdict,
                       unit="self-trace", rigor="standard", change_id=1, head_sha=HEAD_SHA,
                       created_at=START_S + 60 * i, started_at=START_S + 60 * i + 1,
                       completed_at=START_S + 60 * i + 59)
        for i, (card_id, phase, verdict) in enumerate(LIFECYCLE))
    _land_decision()
    landed = otlp.DecisionFacts(
        decision_id="d_self_land_change", workstream=WORKSTREAM, decision="land_change",
        ts="2027-01-15T08:03:30Z", phase="land_gate", result="merged",
        card_id="t_self_4_land_gate", change_id=1, head_sha=HEAD_SHA)
    return otlp.WorkstreamFacts(workstream=WORKSTREAM, repo="omnim-ai/factonio", mode="feature", cards=cards,
                                decisions=(landed,))


def build_request() -> dict[str, Any]:
    """The self-trace ``ExportTraceServiceRequest``: the root span is the Workstream itself (``factonio.phase`` =
    ``workstream``) and every span is marked OK (an error span refuses)."""
    otlp = _load("metrics.otlp")
    spans = []
    for span in otlp.project_workstream(_facts(otlp)):
        if span.error:
            raise RuntimeError(f"synthetic span {span.name!r} is an error span")
        if "factonio.phase" not in dict(span.attributes):
            span = replace(span, attributes=(*span.attributes, ("factonio.phase", "workstream")))
        spans.append(span)
    request: dict[str, Any] = otlp.encode_export_request(spans, service_version=None)
    for scope in request["resourceSpans"][0]["scopeSpans"]:
        for encoded in scope["spans"]:
            encoded["status"] = {"code": STATUS_CODE_OK}
    return request


def validate_document(data: bytes) -> dict[str, Any]:
    """``{ok, spans, traces, error_spans, orphan_spans, missing_attributes}`` of an OTLP/JSON document parsed by the
    ``otel_traces`` report parser."""
    summary = _load("adapters.reports.otel_traces").OtelTracesReportParser().parse(data)
    presence = summary.attribute_presence or {}
    spans = int(summary.metrics.get("spans") or 0)
    missing = {key: spans - presence.get(key, 0) for key in REQUIRED_ATTRIBUTES if presence.get(key, 0) < spans}
    counts = {key: int(summary.metrics.get(key) or 0) for key in ("traces", "error_spans", "orphan_spans")}
    ok = spans > 0 and not missing and counts["error_spans"] == 0 and counts["orphan_spans"] == 0
    return {"ok": ok, "spans": spans, **counts, "missing_attributes": missing}


def _refuse_unsafe(out: Path) -> None:
    """``ValueError`` when ``out`` exists as a symlink or any other non-regular file."""
    try:
        mode = os.lstat(out).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise ValueError(f"--out {out} exists and is a symlink or not a regular file")


def write_atomic(out: Path, text: str) -> None:
    """Write ``text`` to a temporary sibling of ``out`` and rename it into place (never following a symlink)."""
    _refuse_unsafe(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    _refuse_unsafe(out)
    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="emit_self_traces.py", description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", required=True, help="Path of the OTLP/JSON document to write.")
    parser.add_argument("--json", action="store_true", help="Print the JSON receipt.")
    args = parser.parse_args(argv)
    if not args.out or "\x00" in args.out:
        print(json.dumps({"ok": False, "error": "--out must be a non-empty path"}))
        return EXIT_USAGE
    out = Path(os.path.abspath(args.out))
    text = _load("metrics.otlp").encode_line(build_request()) + "\n"
    try:
        write_atomic(out, text)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": f"cannot write --out: {exc}"}))
        return EXIT_USAGE
    receipt = {**validate_document(text.encode("utf-8")), "out": str(out)}
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(f"{'PASS' if receipt['ok'] else 'FAIL'}: {receipt['spans']} spans -> {out}")
    return EXIT_PASS if receipt["ok"] else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
