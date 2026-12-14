#!/usr/bin/env python3
"""Standalone Quint formal model + JSONL boundary trace verifier (stdlib only, no Hermes install needed).

Usage:
    python3 tools/formal_trace_check.py --config .factonio/formal/panel_consensus_trace.json --self-trace-panel --json
    python3 tools/formal_trace_check.py --config .factonio/formal/fast_path_trace.json --self-trace-fast-path --json
    python3 tools/formal_trace_check.py --spec publish-merge --json
    python3 tools/formal_trace_check.py --config CFG [--spec S.qnt --module M] [--invariant I ...] [--trace T.jsonl]
        [--skip-model-check] [--max-samples N] [--max-steps N] [--seed N] [--timeout S] [--json]
    python3 tools/formal_trace_check.py --emit-panel-trace OUT.jsonl
    python3 tools/formal_trace_check.py --emit-fast-path-trace OUT.jsonl
    python3 tools/formal_trace_check.py --emit-publish-merge-trace OUT.jsonl

Dispatches on the trace config's optional `backend` (`quint` when omitted) through
`foundation.registries.FORMAL_BACKEND_REGISTRY`; the `quint` backend (`src/factonio/adapters/formal/quint.py`) runs the pinned
`npx --yes @informalsystems/quint@0.35.0` with `--backend typescript` (no Java, no Apalache, no binary download)
inside a throwaway `factonio-quint-*` temp directory: `parse` -> `typecheck` -> `run` (model check) -> `test` (trace
replay); the trace is validated (an invalid one fails without `test`) only once the earlier steps pass. The opt-in
`tlc` backend (`src/factonio/adapters/formal/tlc.py`, `"backend": "tlc"`) runs `java -cp $FACTONIO_TLA2TOOLS_JAR` SANY (`sany`),
a bounded TLC simulation (`tlc`) and one TLC replay per trace (`replay`) in a `factonio-tlc-*` temp directory, after
rejecting an invalid trace before any process starts. The checkout is never written. The trace is
`--trace`, else `$FACTONIO_FORMAL_TRACE_JSONL`, else (with `--self-trace-panel`) 5 real traces emitted from
`verification.aggregate_panel_verdicts`.
`--self-trace-fast-path` replays `$FACTONIO_FAST_PATH_TRACE_JSONL` when set, else 5 real traces emitted from
`formal_verification.evaluate_verification_fast_path`; it never reads the panel-scoped `$FACTONIO_FORMAL_TRACE_JSONL`.
`--self-trace-publish-merge` likewise replays `$FACTONIO_PUBLISH_MERGE_TRACE_JSONL`, else 7 real traces emitted from
`verification.land_gate.land_authorization` / `publish_authorization`. `--spec publish-merge` (a named preset, not a
path) is `--config .factonio/formal/publish_merge_trace.json --self-trace-publish-merge` (an explicit `--trace` or
`--config` still wins).
`--trace`, `--self-trace-panel`, `--self-trace-fast-path` and `--self-trace-publish-merge` are mutually exclusive.

Exit codes: 0 pass; 1 model / trace violation or invalid JSONL; 2 invalid arguments / config or unrunnable verifier
(exit 126 / 127 or timeout).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import stat
import sys
import types
from pathlib import Path
from typing import Any, Callable, Optional

# The checkout is never written: `_load`'s repo-local imports must not leave `__pycache__/*.pyc` behind.
sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
_PKG = "_factonio_formal_standalone"
EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
_INVALID_TRACE = "invalid trace: "  # the formal backends' invalid-trace error prefix
# The model-check and trace-replay step names of every backend (quint `run` / `test`, tlc `tlc` / `replay`).
_CHECK_STEPS = (("run", "tlc"), ("test", "replay"))

# (trace_id, steps): `add_lane` appends a lane; `resolve_pending_lane` completes the first pending lane.
PANEL_SCENARIOS: tuple[tuple[str, tuple[tuple[str, dict[str, str]], ...]], ...] = (
    ("two_vendor_pass", (
        ("add_lane", {"vendor": "openai", "status": "done", "bucket": "pass"}),
        ("add_lane", {"vendor": "anthropic", "status": "done", "bucket": "pass"}),
    )),
    ("single_vendor_degenerate", (
        ("add_lane", {"vendor": "openai", "status": "done", "bucket": "pass"}),
        ("add_lane", {"vendor": "openai", "status": "done", "bucket": "pass"}),
        ("add_lane", {"vendor": "unknown", "status": "done", "bucket": "pass"}),
    )),
    ("reject_dominates_disagreement", (
        ("add_lane", {"vendor": "openai", "status": "done", "bucket": "pass"}),
        ("add_lane", {"vendor": "anthropic", "status": "done", "bucket": "reject"}),
        ("add_lane", {"vendor": "google", "status": "done", "bucket": "inconclusive"}),
    )),
    ("inconclusive_blocks_merge", (
        ("add_lane", {"vendor": "openai", "status": "done", "bucket": "pass"}),
        ("add_lane", {"vendor": "anthropic", "status": "done", "bucket": "inconclusive"}),
        ("add_lane", {"vendor": "google", "status": "done", "bucket": "pass"}),
    )),
    ("incomplete_pass_stays_pending", (
        ("add_lane", {"vendor": "openai", "status": "running", "bucket": "pending"}),
        ("add_lane", {"vendor": "anthropic", "status": "done", "bucket": "pass"}),
        ("resolve_pending_lane", {"bucket": "pass"}),
    )),
)

# (trace_id, steps) over `fast_path.qnt`'s event actions; `record_hook` adds one required hook named `h<n>` whose
# results are: pass -> one passing result, fail -> one failing result, missing -> none, duplicate -> two passing.
_STANDARD_GATE: dict[str, Any] = {"enable": True, "level": "standard", "ui_change": False, "specs_in_sync": True}
FAST_PATH_SCENARIOS: tuple[tuple[str, tuple[tuple[str, dict[str, Any]], ...]], ...] = (
    ("earned_fast_path_skips_exploratory_checks", (
        ("set_gate", _STANDARD_GATE),
        ("set_files", {"scope": "pure_core"}),
        ("record_hook", {"kind": "architecture", "outcome": "pass"}),
        ("record_hook", {"kind": "property_test", "outcome": "pass"}),
        ("set_mechanical_checks", {"status": "passed"}),
        ("set_holdouts", {"status": "none"}),
    )),
    ("holdout_keeps_diff_fast_path_requires_exploratory_checks", (
        ("set_gate", _STANDARD_GATE),
        ("set_files", {"scope": "pure_core"}),
        ("record_hook", {"kind": "architecture", "outcome": "pass"}),
        ("record_hook", {"kind": "formal_spec", "outcome": "pass"}),
        ("set_mechanical_checks", {"status": "passed"}),
        ("set_holdouts", {"status": "none"}),
        ("set_holdouts", {"status": "has_holdouts"}),
    )),
    ("subflag_bad_and_high_rigor_escalate_to_full", (
        ("set_gate", _STANDARD_GATE),
        ("set_files", {"scope": "pure_core"}),
        ("record_hook", {"kind": "architecture", "outcome": "pass"}),
        ("record_hook", {"kind": "mutation", "outcome": "pass"}),
        ("set_holdouts", {"status": "none"}),
        ("set_mechanical_checks", {"status": "not_clean"}),
        ("set_mechanical_checks", {"status": "subflag_bad"}),
        ("set_mechanical_checks", {"status": "subflag_bad", "case": "flag_missing"}),
        ("set_mechanical_checks", {"status": "passed"}),
        ("set_gate", {**_STANDARD_GATE, "level": "high"}),
        ("set_gate", {**_STANDARD_GATE, "level": "bogus"}),
        ("set_gate", {**_STANDARD_GATE, "ui_change": True, "specs_in_sync": False}),
    )),
    ("duplicate_hook_clears_rungs_and_escalates", (
        ("set_gate", _STANDARD_GATE),
        ("set_files", {"scope": "pure_core"}),
        ("set_mechanical_checks", {"status": "passed"}),
        ("set_holdouts", {"status": "none"}),
        ("record_hook", {"kind": "architecture", "outcome": "pass"}),
        ("record_hook", {"kind": "property_test", "outcome": "missing"}),
        ("record_hook", {"kind": "mutation", "outcome": "pass"}),
        ("record_hook", {"kind": "formal_spec", "outcome": "duplicate"}),
    )),
    ("high_risk_file_escalates_even_when_glob_covered", (
        ("set_files", {"scope": "uncovered"}),
        ("record_hook", {"kind": "architecture", "outcome": "pass"}),
        ("record_hook", {"kind": "mutation", "outcome": "pass"}),
        ("set_mechanical_checks", {"status": "passed"}),
        ("set_holdouts", {"status": "none"}),
        ("set_gate", _STANDARD_GATE),
        ("set_files", {"scope": "high_risk"}),
        ("set_files", {"scope": "pure_core"}),
        ("record_hook", {"kind": "static_check", "outcome": "fail"}),
    )),
)
# Model scope -> (changed_files, pure_core_globs); `high_risk` is glob-covered but under `.factonio/**`.
FAST_PATH_FILES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "none": ((), ()),
    "pure_core": (("validators.py", "formal_verification.py"),
                  ("validators.py", "vocabulary.py", "formal_verification.py")),
    "uncovered": (("orchestrator.py",), ("validators.py",)),
    "high_risk": ((".factonio/harness.json",), ("**",)),
}
# Model Mechanical Checks status (or a concrete `case` of it) -> the `mechanical_checks_result` input. `passed` carries
# every canonical `MECHANICAL_CHECKS_FLAGS` flag; `flag_missing` is a `subflag_bad` subcase whose canonical `read_only_probes_ok`
# flag is absent.
_MECHANICAL_CHECKS_PASSED: dict[str, bool] = {"ran": True, "ok": True, "harness_valid": True, "doctor_ok": True,
                                              "hooks_ok": True, "read_only_probes_ok": True, "formal_specs_in_sync": True}
FAST_PATH_MECHANICAL_CHECKS: dict[str, Optional[dict[str, bool]]] = {
    "not_run": None,
    "not_clean": {"ran": True, "ok": False},
    "subflag_bad": {**_MECHANICAL_CHECKS_PASSED, "hooks_ok": False},
    "flag_missing": {k: v for k, v in _MECHANICAL_CHECKS_PASSED.items() if k != "read_only_probes_ok"},
    "passed": dict(_MECHANICAL_CHECKS_PASSED),
}
# Model holdout status -> the opaque hidden scenario inventory (None: never classified).
FAST_PATH_HOLDOUTS: dict[str, Optional[tuple[dict[str, str], ...]]] = {
    "unclassified": None, "has_holdouts": ({"name": "scenario-01"},), "none": (),
}
_HOOK_RESULTS: dict[str, tuple[bool, ...]] = {"pass": (True,), "fail": (False,), "missing": (), "duplicate": (True, True)}
_GATE_INPUTS = {"enable": "gate_enabled", "level": "rigor", "ui_change": "has_ui", "specs_in_sync": "formal_sync"}
_SCALAR_EVENTS = {"set_files": ("scope", "file_scope"), "set_mechanical_checks": ("status", "mechanical_checks_status"),
                  "set_holdouts": ("status", "holdout_status")}

# (trace_id, steps) over `publish_merge.qnt`'s event actions; each argument sets the input named in
# `PUBLISH_MERGE_INPUTS` and every state's outputs are what `verification.land_gate` returns for the inputs so far.
_GREEN: dict[str, Any] = {"ci": "green", "has_conflict": False}
_VERIFIED: dict[str, Any] = {"state": "pass", "verified": True}
_AUTO: dict[str, Any] = {"merge": "auto", "publish": "auto"}
PUBLISH_MERGE_SCENARIOS: tuple[tuple[str, tuple[tuple[str, dict[str, Any]], ...]], ...] = (
    ("ask_policies_need_exact_head_approvals", (
        ("set_gate", _GREEN), ("set_verify", _VERIFIED), ("approve", {"land": "exact_head", "publish": "none"}),
        ("approve", {"land": "none", "publish": "exact_head"}), ("approve", {"land": "exact_head", "publish": "exact_head"}),
    )),
    ("stale_or_unknown_approvals_never_authorize", (
        ("set_gate", _GREEN), ("set_verify", _VERIFIED), ("approve", {"land": "stale_head", "publish": "stale_head"}),
        ("set_policies", {"merge": "bogus", "publish": "bogus"}), ("set_policies", _AUTO),
        ("approve", {"land": "none", "publish": "none"}),
    )),
    ("gate_conflict_and_stale_head_refuse", (
        ("set_policies", _AUTO), ("set_verify", _VERIFIED), ("set_head", {"status": "stale"}),
        ("set_head", {"status": "exact"}), ("set_gate", {"ci": "failing", "has_conflict": False}),
        ("set_gate", {"ci": "error", "has_conflict": True}), ("set_gate", {"ci": "green", "has_conflict": True}),
        ("set_gate", _GREEN), ("set_head", {"status": "stale"}), ("set_head", {"status": "exact"}),
    )),
    ("non_pass_verdicts_refuse_unless_countersigned", (
        ("set_policies", _AUTO), ("set_gate", _GREEN), ("set_verify", {"state": "reject", "verified": False}),
        ("set_verify", {"state": "inconclusive", "verified": True}), ("set_verify", {"state": "stale_head", "verified": True}),
        ("set_verify", {"state": "pending", "verified": True}), ("set_verify", {"state": "countersigned", "verified": False}),
        ("set_verify", _VERIFIED),
    )),
    ("high_rigor_needs_panel_pass", (
        ("set_policies", _AUTO), ("set_gate", _GREEN), ("set_verify", _VERIFIED),
        ("set_rigor", {"level": "high", "consensus": "reject"}), ("set_rigor", {"level": "bogus", "consensus": "pending"}),
        ("set_rigor", {"level": "high", "consensus": "inconclusive"}),
        ("set_verify", {"state": "countersigned", "verified": True}), ("set_verify", _VERIFIED),
        ("set_rigor", {"level": "high", "consensus": "pass"}),
        ("set_rigor", {"level": "standard", "consensus": "none"}),
    )),
    ("untracked_lands_only_at_standard_rigor_with_approval", (
        ("set_gate", _GREEN), ("approve", {"land": "exact_head", "publish": "none"}),
        ("set_verify", {"state": "untracked", "verified": False}), ("approve", {"land": "none", "publish": "none"}),
        ("approve", {"land": "stale_head", "publish": "none"}), ("approve", {"land": "exact_head", "publish": "none"}),
        ("set_rigor", {"level": "high", "consensus": "pass"}), ("set_rigor", {"level": "high", "consensus": "none"}),
        ("set_rigor", {"level": "bogus", "consensus": "none"}), ("set_rigor", {"level": "standard", "consensus": "none"}),
        ("set_verify", {"state": "missing", "verified": False}),
    )),
    ("blocked_specialist_review_refuses_both_gates", (
        ("set_policies", _AUTO), ("set_gate", _GREEN), ("set_verify", _VERIFIED),
        ("set_specialist", {"state": "blocked"}), ("set_specialist", {"state": "bogus"}),
        ("set_specialist", {"state": "pass"}), ("set_specialist", {"state": "countersigned"}),
        ("set_verify", {"state": "reject", "verified": False}), ("set_specialist", {"state": "blocked"}),
        ("set_verify", _VERIFIED), ("set_rigor", {"level": "high", "consensus": "pass"}),
        ("set_policies", {"merge": "ask", "publish": "ask"}), ("set_specialist", {"state": "not_applicable"}),
    )),
)
# Event argument -> the `land_gate` input it sets; the initial inputs mirror `publish_merge.qnt`'s `init`.
PUBLISH_MERGE_INPUTS: dict[str, dict[str, str]] = {
    "set_gate": {"ci": "ci_status", "has_conflict": "conflict"}, "set_head": {"status": "head_status"},
    "set_verify": {"state": "verify_state", "verified": "local_verified"},
    "set_rigor": {"level": "rigor", "consensus": "panel_consensus"},
    "set_policies": {"merge": "merge_policy", "publish": "publish_policy"},
    "approve": {"land": "land_approval", "publish": "publish_approval"},
    "set_specialist": {"state": "specialist_state"},
}
_PUBLISH_MERGE_INIT: dict[str, Any] = {
    "ci_status": "pending", "conflict": False, "head_status": "exact", "verify_state": "missing", "rigor": "standard",
    "panel_consensus": "none", "merge_policy": "ask", "land_approval": "none", "local_verified": False,
    "publish_policy": "ask", "publish_approval": "none", "specialist_state": "not_applicable",
}


def _load(name: str) -> types.ModuleType:
    # The plugin modules load as a synthetic package so relative imports resolve without executing the plugin's
    # __init__.py (which needs a Hermes runtime).
    if _PKG not in sys.modules:
        pkg = types.ModuleType(_PKG)
        pkg.__path__ = [str(REPO_ROOT / "src" / "factonio")]
        sys.modules[_PKG] = pkg
    return importlib.import_module(f"{_PKG}.{name}")


def _panel_state(result: dict[str, Any]) -> dict[str, Any]:
    verdicts = result["verdicts"]
    return {
        "lane_count": result["lane_count"],
        "completed_count": result["completed_count"],
        "pass_count": len(verdicts["pass"]),
        "reject_count": len(verdicts["reject"]),
        "inconclusive_count": len(verdicts["inconclusive"]),
        "pending_count": len(verdicts["pending"]),
        "known_vendors": list(result["vendors"]),
        "distinct_vendor_count": result["distinct_vendor_count"],
        "consensus": result["consensus"],
        "merge_allowed": result["merge_allowed"],
        "has_disagreement": result["has_disagreement"],
    }


def _apply_panel_step(lanes: list[dict[str, Any]], event: str, args: dict[str, str]) -> None:
    if event == "add_lane":
        done = args["status"] == "done"
        lanes.append({"phase": "verify-code", "task_id": f"t_lane{len(lanes) + 1}", "vendor": args["vendor"],
                      "status": args["status"], "verdict": args["bucket"] if done else None})
        return
    pending = next(lane for lane in lanes if lane["status"] != "done")
    pending.update({"status": "done", "verdict": args["bucket"]})


_Record = tuple[str, dict[str, Any], dict[str, Any]]


def _trace_lines(trace_id: str, records: list[_Record]) -> list[str]:
    lines = []
    for seq, (event, args, state) in enumerate(records, 1):
        record: dict[str, Any] = {"seq": seq, "trace_id": trace_id, "event": event, "state": state}
        if args:
            record["args"] = args
        lines.append(json.dumps(record, sort_keys=True))
    return lines


def emit_panel_traces() -> str:
    """5 real multi-step JSONL traces: the state after every step is what `aggregate_panel_verdicts` returns."""
    aggregate = _load("verification.panel").aggregate_panel_verdicts
    lines: list[str] = []
    for trace_id, steps in PANEL_SCENARIOS:
        lanes: list[dict[str, Any]] = []
        records: list[_Record] = [("init", {}, _panel_state(aggregate([])))]
        for event, args in steps:
            _apply_panel_step(lanes, event, args)
            records.append((event, dict(args), _panel_state(aggregate([dict(lane) for lane in lanes]))))
        lines += _trace_lines(trace_id, records)
    return "\n".join(lines) + "\n"


def _fast_path_inputs() -> dict[str, Any]:
    """The `evaluate_verification_fast_path` defaults, mirrored by `fast_path.qnt`'s `init`."""
    return {"gate_enabled": False, "rigor": "standard", "has_ui": False, "formal_sync": True, "file_scope": "none",
            "outcomes": [], "hooks": [], "results": [], "mechanical_checks_status": "not_run", "holdout_status": "unclassified"}


def _fast_path_hook_step(inputs: dict[str, Any], kind: str, outcome: str) -> None:
    name = f"h{len(inputs['outcomes']) + 1}"
    inputs["outcomes"].append(outcome)
    inputs["hooks"].append({"name": name, "kind": kind, "optional": False})
    inputs["results"].extend({"name": name, "ok": ok} for ok in _HOOK_RESULTS[outcome])


def _apply_fast_path_step(inputs: dict[str, Any], event: str, args: dict[str, Any]) -> None:
    if event == "record_hook":
        _fast_path_hook_step(inputs, args["kind"], args["outcome"])
    elif event == "set_gate":
        inputs.update({_GATE_INPUTS[key]: value for key, value in args.items()})
    else:
        arg, key = _SCALAR_EVENTS[event]
        inputs[key] = args[arg]
        if event == "set_mechanical_checks":
            inputs["mechanical_checks_case"] = args.get("case", args[arg])


def _model_args(args: dict[str, Any]) -> dict[str, Any]:
    """A step's model action arguments (a concrete ``case`` only selects the implementation input)."""
    return {k: v for k, v in args.items() if k != "case"}


def _evaluate_fast_path(fv: types.ModuleType, inputs: dict[str, Any]) -> dict[str, Any]:
    changed, globs = FAST_PATH_FILES[inputs["file_scope"]]
    mechanical_checks = FAST_PATH_MECHANICAL_CHECKS[inputs.get("mechanical_checks_case",
                                                                inputs["mechanical_checks_status"])]
    holdouts = FAST_PATH_HOLDOUTS[inputs["holdout_status"]]
    result: dict[str, Any] = fv.evaluate_verification_fast_path(
        enabled=inputs["gate_enabled"], rigor=inputs["rigor"], changed_files=list(changed),
        pure_core_globs=list(globs), required_hooks=[dict(h) for h in inputs["hooks"]],
        hook_results=[dict(r) for r in inputs["results"]], mechanical_checks_result=None if mechanical_checks is None else dict(mechanical_checks),
        holdout_scenarios=None if holdouts is None else [dict(h) for h in holdouts],
        has_ui=inputs["has_ui"], formal_specs_in_sync=inputs["formal_sync"])
    return result


def _fast_path_state(inputs: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    outcomes = inputs["outcomes"]
    return {
        **{key: inputs[key] for key in ("gate_enabled", "rigor", "has_ui", "formal_sync", "file_scope",
                                        "mechanical_checks_status", "holdout_status")},
        "hook_count": len(outcomes),
        "hook_evidence_ok": all(o in ("pass", "missing") for o in outcomes),
        "missing_required_hook_count": outcomes.count("missing"),
        "active_rungs": list(result["active_rungs"]),
        **{key: result[key] for key in ("fast_path_enabled", "diff_mode", "mechanical_checks_required",
                                        "exploratory_checks_required")},
    }


def emit_fast_path_traces() -> str:
    """5 real multi-step JSONL traces: every state's outputs are what `evaluate_verification_fast_path` returns."""
    fv = _load("verification.formal")
    lines: list[str] = []
    for trace_id, steps in FAST_PATH_SCENARIOS:
        inputs = _fast_path_inputs()
        records: list[_Record] = [("init", {}, _fast_path_state(inputs, _evaluate_fast_path(fv, inputs)))]
        for event, args in steps:
            _apply_fast_path_step(inputs, event, args)
            records.append((event, _model_args(args), _fast_path_state(inputs, _evaluate_fast_path(fv, inputs))))
        lines += _trace_lines(trace_id, records)
    return "\n".join(lines) + "\n"


def _publish_merge_state(gate: types.ModuleType, inputs: dict[str, Any]) -> dict[str, Any]:
    land = gate.land_authorization(
        ci_status=inputs["ci_status"], conflict=inputs["conflict"], head_status=inputs["head_status"],
        verify_state=inputs["verify_state"], rigor=inputs["rigor"], panel_consensus=inputs["panel_consensus"],
        specialist_state=inputs["specialist_state"], merge_policy=inputs["merge_policy"],
        approval=inputs["land_approval"])
    publish = gate.publish_authorization(
        head_status=inputs["head_status"], local_verified=inputs["local_verified"],
        specialist_state=inputs["specialist_state"], publish_policy=inputs["publish_policy"],
        approval=inputs["publish_approval"])
    return {**inputs, "land_allowed": land.allowed, "land_check": land.check, "publish_allowed": publish.allowed,
            "publish_check": publish.check}


def emit_publish_merge_traces() -> str:
    """7 real multi-step JSONL traces: every state's outputs are what `verification.land_gate` decides."""
    gate = _load("verification.land_gate")
    lines: list[str] = []
    for trace_id, steps in PUBLISH_MERGE_SCENARIOS:
        inputs = dict(_PUBLISH_MERGE_INIT)
        records: list[_Record] = [("init", {}, _publish_merge_state(gate, inputs))]
        for event, args in steps:
            inputs.update({PUBLISH_MERGE_INPUTS[event][arg]: value for arg, value in args.items()})
            records.append((event, dict(args), _publish_merge_state(gate, inputs)))
        lines += _trace_lines(trace_id, records)
    return "\n".join(lines) + "\n"


SELF_TRACES: dict[str, Callable[[], str]] = {
    "<self-trace-panel>": emit_panel_traces, "<self-trace-fast-path>": emit_fast_path_traces,
    "<self-trace-publish-merge>": emit_publish_merge_traces,
}
# `--spec <name>` presets: name -> (trace config, self-trace flag).
SPEC_PRESETS: dict[str, tuple[str, str]] = {
    "publish-merge": (".factonio/formal/publish_merge_trace.json", "self_trace_publish_merge"),
}


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer; got {text!r}")
    return value


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be a non-negative integer; got {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="formal_trace_check.py", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--config", help="Trace config JSON (default: $FACTONIO_FORMAL_TRACE_CONFIG).")
    p.add_argument("--spec", help="Override the config's repo-relative spec_path (`.qnt`; `.tla` for tlc), or a "
                                  f"named preset ({', '.join(sorted(SPEC_PRESETS))}).")
    p.add_argument("--module", help="Override the config's module name.")
    p.add_argument("--invariant", action="append", help="Override the config's invariants (repeatable).")
    p.add_argument("--trace", help="JSONL trace to replay (default: $FACTONIO_FORMAL_TRACE_JSONL).")
    p.add_argument("--self-trace-panel", action="store_true",
                   help="Replay 5 real traces emitted from verification.aggregate_panel_verdicts.")
    p.add_argument("--emit-panel-trace", metavar="PATH", help="Write the 5 real panel traces to PATH and exit.")
    p.add_argument("--self-trace-fast-path", action="store_true",
                   help="Replay $FACTONIO_FAST_PATH_TRACE_JSONL, else 5 real traces emitted from "
                        "formal_verification.evaluate_verification_fast_path.")
    p.add_argument("--emit-fast-path-trace", metavar="PATH", help="Write the 5 real fast-path traces to PATH and exit.")
    p.add_argument("--self-trace-publish-merge", action="store_true",
                   help="Replay $FACTONIO_PUBLISH_MERGE_TRACE_JSONL, else 7 real traces emitted from "
                        "verification.land_gate.")
    p.add_argument("--emit-publish-merge-trace", metavar="PATH",
                   help="Write the 7 real publish / land-gate traces to PATH and exit.")
    p.add_argument("--skip-model-check", action="store_true", help="Only parse, typecheck and replay the trace.")
    p.add_argument("--max-samples", type=_positive)
    p.add_argument("--max-steps", type=_positive)
    p.add_argument("--seed", type=_non_negative)
    p.add_argument("--timeout", type=_positive, default=60, help="Per formal tool command timeout in seconds.")
    p.add_argument("--json", action="store_true", help="Print the JSON receipt.")
    return p


class UsageError(Exception):
    """Invalid arguments or config: exit 2."""


def _repo_path(value: str, what: str) -> str:
    """``value`` as a normalized path relative to the repository root (the working directory): no absolute path, no
    empty / ``.`` / ``..`` segment, no backslash or control character (`UsageError` otherwise)."""
    parts = value.split("/")
    if (not value or value.startswith("/") or "\\" in value or any(ord(ch) < 32 for ch in value)
            or any(part in ("", ".", "..") for part in parts)):
        raise UsageError(f"{what} must be a normalized path inside the repository; got {value!r}")
    return value


def _read_in_repo(rel: str) -> str:
    """Text of the regular file ``rel`` below the real working directory, opened component by component with
    ``O_NOFOLLOW`` against its parent's descriptor (a symlinked ancestor or leaf, a FIFO or a directory is refused
    with ``OSError``, so nothing outside the repository is ever read)."""
    try:
        return _read_nofollow(rel)
    except OSError as exc:
        raise OSError(f"{rel} is missing, unreadable, a symlink or not a regular file in the repository ({exc})") \
            from exc


def _read_nofollow(rel: str) -> str:
    nofollow, names = getattr(os, "O_NOFOLLOW", 0), rel.split("/")
    walk = (getattr(os, "O_PATH", 0) or os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0) | nofollow
    descriptors = [os.open(os.path.realpath(os.getcwd()), walk)]
    try:
        for name in names[:-1]:
            descriptors.append(os.open(name, walk, dir_fd=descriptors[-1]))
        leaf = os.open(names[-1], os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0), dir_fd=descriptors[-1])
    finally:
        for fd in descriptors:
            os.close(fd)
    with open(leaf, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(f"{rel} is not a regular file")
        return fh.read().decode("utf-8")


def _read_outside_trace(path: str) -> str:
    """An operator-supplied (``$FACTONIO_*_TRACE_JSONL``) trace may live outside the checkout (CI writes it to the
    runner temp dir), but must still be a regular non-symlink file."""
    with open(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return fh.read().decode("utf-8")


def _resolve_config(args: argparse.Namespace, registries: types.ModuleType) -> Any:
    """The `ports.FormalBackendConfig` of the trace config, dispatched on its optional ``backend`` (``quint``)."""
    path = args.config or os.environ.get("FACTONIO_FORMAL_TRACE_CONFIG")
    if not path:
        raise UsageError("--config (or $FACTONIO_FORMAL_TRACE_CONFIG) is required")
    try:
        raw = json.loads(_read_in_repo(_repo_path(path, "--config")))
        overrides = {"spec_path": args.spec, "module": args.module, "invariants": args.invariant,
                     "max_samples": args.max_samples, "max_steps": args.max_steps, "seed": args.seed}
        if isinstance(raw, dict):
            raw.update({k: v for k, v in overrides.items() if v is not None})
        return registries.validate_formal_config(raw)
    except (OSError, ValueError) as exc:
        raise UsageError(f"invalid trace config {path}: {exc}") from exc


def _apply_preset(args: argparse.Namespace) -> None:
    """Expand a named ``--spec`` preset into its config and self-trace (an explicit ``--config`` / ``--trace`` /
    self-trace flag wins)."""
    preset = SPEC_PRESETS.get(args.spec or "")
    if preset is None:
        return
    config, flag = preset
    args.spec = None
    explicit_config = bool(args.config)
    args.config = args.config or config
    explicit_trace = args.trace or args.self_trace_panel or args.self_trace_fast_path or args.self_trace_publish_merge
    if not (explicit_config or explicit_trace):
        setattr(args, flag, True)


def _trace_source(args: argparse.Namespace) -> Optional[str]:
    flags = (args.trace, args.self_trace_panel, args.self_trace_fast_path, args.self_trace_publish_merge)
    if sum(bool(flag) for flag in flags) > 1:
        raise UsageError("--trace, --self-trace-panel, --self-trace-fast-path and --self-trace-publish-merge are "
                         "mutually exclusive")
    if args.self_trace_fast_path:
        return os.environ.get("FACTONIO_FAST_PATH_TRACE_JSONL") or "<self-trace-fast-path>"
    if args.self_trace_publish_merge:
        return os.environ.get("FACTONIO_PUBLISH_MERGE_TRACE_JSONL") or "<self-trace-publish-merge>"
    if args.trace:
        return _repo_path(args.trace, "--trace")
    env = os.environ.get("FACTONIO_FORMAL_TRACE_JSONL")
    if env:
        return env
    return "<self-trace-panel>" if args.self_trace_panel else None


def _sources(spec_path: str, suffix: str) -> dict[str, str]:
    """name -> text of the spec and its sibling ``*<suffix>`` files (imports resolve there), each a regular
    non-symlink file inside the repository."""
    spec = _repo_path(spec_path, "spec_path")
    parent, _, name = spec.rpartition("/")
    try:
        texts = {name: _read_in_repo(spec)}
        for sibling in sorted(n for n in os.listdir(os.path.join(os.getcwd(), parent)) if n.endswith(suffix)):
            texts.setdefault(sibling, _read_in_repo(f"{parent}/{sibling}" if parent else sibling))
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"spec {spec_path} (or a sibling {suffix}) is missing, unreadable, a symlink or not a "
                         f"regular file: {exc}") from exc
    return texts


def _trace_text(trace_path: str) -> str:
    """A self-trace emitter's output, an absolute operator trace (only `$FACTONIO_*_TRACE_JSONL` may be absolute:
    `--trace` never is) or a regular non-symlink trace file inside the repository."""
    emitter = SELF_TRACES.get(trace_path)
    if emitter:
        return emitter()
    if os.path.isabs(trace_path):
        return _read_outside_trace(trace_path)
    return _read_in_repo(_repo_path(trace_path, "trace path"))


def _receipt(config: Any, engine: str, trace_path: Optional[str]) -> dict[str, Any]:
    options = config.options
    return {
        "ok": False, "spec": options["spec_path"], "module": options.get("module"), "backend": engine,
        "formal_backend": config.backend,
        "model_check": {"ran": False, "ok": None, "exit_code": None, "invariants": list(options.get("invariants", ()))},
        "trace_validation": {"ran": False, "ok": None, "trace_path": trace_path, "trace_count": 0,
                             "record_count": 0, "exit_code": None},
        "steps": [], "errors": [],
    }


def _apply(receipt: dict[str, Any], result: Any, trace_path: Optional[str]) -> None:
    """Map a `ports.FormalVerifyResult` onto the receipt (a check "ran" once its result is known); an invalid-trace
    error names ``trace_path``."""
    exits = {step.name: step.exit_code for step in result.steps}
    model_exit, trace_exit = (next((exits[n] for n in names if n in exits), None) for names in _CHECK_STEPS)
    receipt["steps"] = [{"name": s.name, "exit_code": s.exit_code, "ok": s.ok} for s in result.steps]
    if result.model_check_ok is not None:
        receipt["model_check"].update({"ran": True, "ok": result.model_check_ok, "exit_code": model_exit})
    if result.trace_ok is not None:
        receipt["trace_validation"].update({"ran": True, "ok": result.trace_ok, "exit_code": trace_exit,
                                            "trace_count": result.trace_count, "record_count": result.record_count})
    errors = [f"invalid trace {trace_path}: {e[len(_INVALID_TRACE):]}" if e.startswith(_INVALID_TRACE) else e
              for e in result.errors]
    receipt.update({"ok": result.ok, "formal_backend": result.backend, "errors": errors})


def _verify(config: Any, args: argparse.Namespace, trace_path: Optional[str]) -> tuple[dict[str, Any], bool]:
    """``(receipt, unrunnable)`` of the registered backend's run on the spec, its siblings and the trace."""
    ports, registries = _load("foundation.ports"), _load("foundation.registries")
    backend = registries.FORMAL_BACKEND_REGISTRY.get(config.backend)
    sources = _sources(config.options["spec_path"], backend.spec_suffix)
    receipt = _receipt(config, backend.engine, trace_path)
    text, unreadable = None, None
    if trace_path is not None:
        try:
            text = _trace_text(trace_path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            unreadable = f"invalid trace {trace_path}: {exc}"
    # An unreadable trace still runs the syntax / model steps first (legacy order); it fails only once they pass.
    try:
        request = ports.FormalVerifyRequest(config, sources, text, not args.skip_model_check, True, args.timeout,
                                            {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except ValueError as exc:  # e.g. a NUL byte in the spec or a sibling source
        raise UsageError(str(exc)) from exc
    try:
        result = backend.verify(request)
    except ports.FormalBackendError as exc:
        raise UsageError(str(exc)) from exc
    _apply(receipt, result, trace_path)
    if unreadable is not None and result.ok:
        receipt["trace_validation"].update({"ran": True, "ok": False})
        receipt.update({"ok": False, "errors": [unreadable]})
    return receipt, result.unrunnable


def _print(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    print(f"{'PASS' if data.get('ok') else 'FAIL'}: {data.get('spec', '')} ({data.get('module', '')})")
    for err in data.get("errors") or []:
        print(f"  - {err}")


_EMITTERS: tuple[tuple[str, str, Callable[[], str]], ...] = (
    ("emit_panel_trace", "verification.aggregate_panel_verdicts", emit_panel_traces),
    ("emit_fast_path_trace", "formal_verification.evaluate_verification_fast_path", emit_fast_path_traces),
    ("emit_publish_merge_trace", "verification.land_gate", emit_publish_merge_traces),
)


def _emit(args: argparse.Namespace) -> Optional[int]:
    """Write the requested real traces (``--emit-*-trace PATH``) and exit 0; None when no emit flag is set."""
    requested = [(getattr(args, flag), module, emitter) for flag, module, emitter in _EMITTERS if getattr(args, flag)]
    for path, module, emitter in requested:
        text = emitter()
        Path(path).write_text(text, encoding="utf-8")
        parsed = _load("verification.formal").parse_and_validate_trace(text)
        _print({"ok": True, "spec": path, "module": module, "trace_count": parsed["trace_count"],
                "record_count": parsed["record_count"], "errors": []}, args.json)
    return EXIT_PASS if requested else None


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    emitted = _emit(args)
    if emitted is not None:
        return emitted
    _load("adapters").register_builtin_adapters()
    _apply_preset(args)
    try:
        config = _resolve_config(args, _load("foundation.registries"))
        trace_path = _trace_source(args)
        if args.skip_model_check and trace_path is None:
            raise UsageError("--skip-model-check needs a trace (--trace, $FACTONIO_FORMAL_TRACE_JSONL, "
                             "--self-trace-panel, --self-trace-fast-path or --self-trace-publish-merge)")
        receipt, unrunnable = _verify(config, args, trace_path)
    except UsageError as exc:
        _print({"ok": False, "errors": [str(exc)]}, args.json)
        return EXIT_USAGE
    _print(receipt, args.json)
    if receipt["ok"]:
        return EXIT_PASS
    return EXIT_USAGE if unrunnable else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
