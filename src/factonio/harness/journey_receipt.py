"""Journey evidence on a Mechanical Verification receipt: the per-journey results of every evaluated ``journey_perf``
hook (`journey_receipt_fields`) and the freshness rule binding such a receipt to the host UTC day and the resolved
base commit (`journey_receipt_errors`). Pure and deterministic: callers resolve today's date and the base commit.

A receipt carrying none of `JOURNEY_RECEIPT_KEYS` is a legacy receipt and is never judged here.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Iterable, Mapping, Optional, Sequence

from ..foundation.journey_contract import parse_review_date
from ..foundation.validators import is_full_sha
from ..foundation.vocabulary import HOLDOUT_REDACTED, contains_holdout_reference, scrub_public
from .journey_acceptance import ACCEPTED_KEY, valid_acceptance

JOURNEY_RECEIPT_KEYS = ("journey_results", "target_misses", "journey_as_of", "journey_valid_through",
                        "journey_base_sha")
JOURNEY_RESULT_KEYS = ("id", "hook", "verdict", "statistic", "value_ms", "target_ms", "target_met", "ceiling_ms",
                       "review_by", "successes", "failures")
_VERDICTS = ("met", "within_ceiling", "failed")
_STATISTICS = ("p50", "p90", "p95", "p99", "max")


def receipt_base_ref(target_mode: str, base_branch: str) -> str:
    """The ref a receipt's base is resolved from in the registered checkout: the local branch for a ``local`` target,
    else its ``origin`` remote-tracking branch."""
    return f"refs/heads/{base_branch}" if target_mode == "local" else f"origin/{base_branch}"


def is_journey_receipt(receipt: Any) -> bool:
    return isinstance(receipt, Mapping) and any(key in receipt for key in JOURNEY_RECEIPT_KEYS)


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _evaluations(hook_results: Any) -> list[Mapping[str, Any]]:
    reports = [r.get("report") for r in _list(hook_results) if isinstance(r, Mapping)]
    return [rep["journeys"] for rep in reports if isinstance(rep, Mapping) and isinstance(rep.get("journeys"), Mapping)]


def _target_misses(results: Sequence[Mapping[str, Any]]) -> list[Any]:
    return [r.get("id") for r in results if r.get("value_ms") is not None and r.get("target_met") is not True]


def _valid_through(results: Sequence[Mapping[str, Any]], as_of: Optional[date]) -> Optional[str]:
    """The earliest ``review_by`` not before ``as_of`` (the active ceilings), else ``None``."""
    days = [d for d in (parse_review_date(r.get("review_by")) for r in results) if d is not None]
    active = [d for d in days if as_of is not None and d >= as_of]
    return min(active).isoformat() if active else None


def journey_receipt_fields(hook_results: Any, base_sha: str) -> dict[str, Any]:
    """The receipt's journey fields from raw `check_harness` hook results (passing and failing alike), measured
    against the base commit ``base_sha``: ``journey_results`` (`JOURNEY_RESULT_KEYS` per journey, no violation text),
    ``target_misses``, ``journey_as_of`` (the earliest evaluation day), ``journey_valid_through`` (the earliest active
    ceiling ``review_by``, absent when none) and ``journey_base_sha``. ``{}`` when no hook carried an evaluation."""
    evaluations = _evaluations(hook_results)
    if not evaluations:
        return {}
    journeys = [j for e in evaluations for j in _list(e.get("journeys"))]
    results = sorted(({k: j.get(k) for k in JOURNEY_RESULT_KEYS} for j in journeys if isinstance(j, Mapping)),
                     key=lambda r: str(r["id"]))
    days = [parse_review_date(e.get("as_of")) for e in evaluations]
    as_of = None if None in days else min(d for d in days if d is not None)
    fields: dict[str, Any] = {"journey_results": results, "target_misses": _target_misses(results),
                              "journey_as_of": None if as_of is None else as_of.isoformat()}
    valid_through = _valid_through(results, as_of)
    if valid_through is not None:
        fields["journey_valid_through"] = valid_through
    fields["journey_base_sha"] = base_sha.lower() if isinstance(base_sha, str) else base_sha
    return fields


def distinct_redacted_ids(fields: Mapping[str, Any]) -> dict[str, Any]:
    """``fields`` with each distinct holdout-referencing journey ``id`` (in ``journey_results`` and
    ``target_misses`` alike) replaced by its own ``[redacted]-<n>`` label, so barrier redaction never merges two
    journeys into one id. Journey ids never contain ``[``, so a label cannot collide with a real id."""
    results = fields.get("journey_results")
    labels: dict[str, str] = {}
    for r in _list(results):
        rid = r.get("id") if isinstance(r, Mapping) else None
        if isinstance(rid, str) and rid not in labels and contains_holdout_reference(rid):
            labels[rid] = f"{HOLDOUT_REDACTED}-{len(labels) + 1}"
    if not labels:
        return dict(fields)

    def label(value: Any) -> Any:
        return labels.get(value, value) if isinstance(value, str) else value

    out = dict(fields)
    out["journey_results"] = [{**r, "id": label(r.get("id"))} if isinstance(r, Mapping) else r for r in _list(results)]
    if isinstance(fields.get("target_misses"), list):
        out["target_misses"] = [label(m) for m in fields["target_misses"]]
    return out


def _number(value: Any, *, positive: bool) -> bool:
    """A finite number representable as a float (an oversized JSON integer such as ``10**400`` is not)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and (number > 0 if positive else number >= 0)


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _result_errors(index: int, r: Any) -> list[str]:
    """Why ``journey_results[index]`` is malformed or self-contradictory (``[]`` when well formed)."""
    where = f"journey_results[{index}]"
    if not isinstance(r, Mapping) or set(r) != set(JOURNEY_RESULT_KEYS):
        return [f"{where} must be an object with exactly the keys {', '.join(JOURNEY_RESULT_KEYS)}"]
    ceiling = (r["ceiling_ms"], r["review_by"])
    checks: tuple[tuple[str, bool], ...] = (
        ("id", isinstance(r["id"], str) and bool(r["id"])), ("hook", isinstance(r["hook"], str) and bool(r["hook"])),
        ("verdict", r["verdict"] in _VERDICTS), ("statistic", r["statistic"] in _STATISTICS),
        ("value_ms", r["value_ms"] is None or _number(r["value_ms"], positive=False)),
        ("target_ms", _number(r["target_ms"], positive=True)), ("target_met", isinstance(r["target_met"], bool)),
        ("ceiling", ceiling == (None, None) or (_number(ceiling[0], positive=True)
                                                and parse_review_date(ceiling[1]) is not None)),
        ("successes", _count(r["successes"])), ("failures", _count(r["failures"])),
        ("verdict", r["verdict"] != "met" or r["target_met"] is True),
        ("verdict", r["verdict"] != "within_ceiling" or (r["target_met"] is False and ceiling[0] is not None)),
        ("target_met", r["target_met"] is False or r["value_ms"] is not None),
        ("verdict", r["verdict"] != "within_ceiling" or r["value_ms"] is not None),
    )
    errors = list(dict.fromkeys(f"{where} has an invalid {name}" for name, ok in checks if not ok))
    return errors or _relation_errors(where, r)


def _relation_errors(where: str, r: Mapping[str, Any]) -> list[str]:
    """Why a well-typed result contradicts its own numbers. The receipt does not record ``lt`` / ``le``, so a value
    equal to its target (or ceiling) is consistent either way."""
    if r["ceiling_ms"] is not None and r["ceiling_ms"] <= r["target_ms"]:
        return [f"{where} has an invalid ceiling"]  # a contract ceiling is always above its target
    value = r["value_ms"]
    if value is None:
        return []
    checks = (
        ("target_met", value <= r["target_ms"] if r["target_met"] else value >= r["target_ms"]),
        ("verdict", r["verdict"] != "within_ceiling" or value <= r["ceiling_ms"]),
    )
    return [f"{where} has an invalid {name}" for name, ok in checks if not ok]


def journey_receipt_shape_errors(receipt: Mapping[str, Any]) -> list[str]:
    """Why the journey fields of ``receipt`` are malformed or inconsistent (``[]`` for a legacy receipt): every
    result well formed with a unique ``id``, ``target_misses`` and ``journey_valid_through`` exactly as the results
    imply on ``journey_as_of`` (where an overdue ceiling fails its journey), and a full ``journey_base_sha``. Every required field must be present."""
    if not is_journey_receipt(receipt):
        return []
    results = receipt.get("journey_results")
    if not isinstance(results, list):
        return ["journey_results must be a list"]
    errors = [e for i, r in enumerate(results) for e in _result_errors(i, r)]
    if errors:
        return errors
    ids = [r["id"] for r in results]
    if len(set(ids)) != len(ids):
        errors.append("journey_results ids must be unique")
    if receipt.get("target_misses") != _target_misses(results):
        errors.append("target_misses must list exactly the journeys whose computed value misses its target")
    as_of = parse_review_date(receipt.get("journey_as_of"))
    if as_of is None:
        errors.append("journey_as_of must be a YYYY-MM-DD date")
    else:
        if receipt.get("journey_valid_through") != _valid_through(results, as_of):
            errors.append("journey_valid_through must be the earliest active ceiling review_by (absent when none)")
        reviews = [parse_review_date(r["review_by"]) for r in results]
        overdue = [i for i, (r, day) in enumerate(zip(results, reviews, strict=True))
                   if r["verdict"] != "failed" and day is not None and day < as_of]
        errors += [f"journey_results[{i}] has a ceiling overdue on journey_as_of but is not failed" for i in overdue]
    if "journey_valid_through" in receipt and receipt["journey_valid_through"] is None:
        errors.append("journey_valid_through must be absent, not null, when no ceiling is active")
    if not is_full_sha(receipt.get("journey_base_sha")):
        errors.append("journey_base_sha must be a full commit SHA")
    return errors


def with_journey_fields(receipt: dict[str, Any], fields: Mapping[str, Any]) -> dict[str, Any]:
    """``receipt`` plus the barrier-scrubbed `JOURNEY_RECEIPT_KEYS` of ``fields`` (none: the legacy receipt, unchanged);
    a malformed or inconsistent journey field fails the receipt closed with its reasons in ``public_errors``."""
    journey = {k: fields[k] for k in JOURNEY_RECEIPT_KEYS if k in fields}
    if not journey:
        return receipt
    receipt.update(scrub_public(distinct_redacted_ids(journey)))
    errors = journey_receipt_shape_errors(receipt)
    if errors:
        receipt.update(public_errors=[*receipt["public_errors"], *errors], status="fail", ok=False)
    return receipt


def journey_receipt_errors(receipt: Any, *, as_of: date, base_sha: Optional[str]) -> list[str]:
    """Why a journey ``receipt`` may not be reused or landed on the host UTC day ``as_of`` against the currently
    resolved base commit ``base_sha`` (``None``: unresolvable, which fails closed): malformed journey fields, a
    measurement against another base commit or from a later day, an expired ``journey_valid_through``, or a failed
    journey. ``[]`` for a legacy receipt without journey fields."""
    if not is_journey_receipt(receipt):
        return []
    errors = journey_receipt_shape_errors(receipt)
    if errors:
        return errors
    if not is_full_sha(base_sha):
        errors.append("journey evidence cannot be bound: the base commit could not be resolved")
    elif receipt["journey_base_sha"] != str(base_sha).lower():
        errors.append(f"stale journey evidence: measured against base {receipt['journey_base_sha'][:12]}, "
                      f"the base is now {str(base_sha).lower()[:12]}")
    if receipt["journey_as_of"] > as_of.isoformat():
        errors.append(f"journey evidence dated {receipt['journey_as_of']} is later than today {as_of.isoformat()}")
    through = receipt.get("journey_valid_through")
    if through is not None and through < as_of.isoformat():
        errors.append(f"stale journey evidence: a journey ceiling was valid through {through}, before today "
                      f"{as_of.isoformat()}")
    failed = [r["id"] for r in receipt["journey_results"] if r["verdict"] == "failed"]
    if failed:
        errors.append(f"journey evidence failed for {', '.join(failed)}")
    return errors


def claims_acceptance(receipt: Any) -> bool:
    """Whether a receipt records `ACCEPTED_KEY` or an unloosened gate that still lists findings (only an owner
    acceptance may produce one)."""
    if not isinstance(receipt, Mapping):
        return False
    gate = receipt.get("gate_loosening")
    return ACCEPTED_KEY in receipt or (isinstance(gate, Mapping) and gate.get("loosened") is False
                                       and bool(gate.get("findings")))


def acceptance_receipt_errors(receipt: Any, candidates: Iterable[Any], base_sha: Optional[str]) -> list[str]:
    """Why a receipt that `claims_acceptance` may not be reused or landed against the current base commit
    ``base_sha`` (``None``: unresolvable): the acceptance is missing or malformed, no longer an active owner acceptance
    of its head (`trail.loosening_acceptance.journey_acceptances` ``candidates``) or bound to another base. ``[]`` for any
    other receipt."""
    if not claims_acceptance(receipt):
        return []
    accepted = receipt.get(ACCEPTED_KEY)
    if not valid_acceptance(accepted):
        return [f"{ACCEPTED_KEY} must be exactly {{decision_id, findings_digest}}"]
    head = str(receipt.get("head_sha") or "").lower()
    match = next((c for c in candidates if isinstance(c, Mapping) and c.get("decision_id") == accepted["decision_id"]
                  and c.get("findings_digest") == accepted["findings_digest"] and c.get("head_sha") == head), None)
    if match is None:
        return [f"journey loosening acceptance {accepted['decision_id']} is not an active owner acceptance of this head"]
    if not is_full_sha(base_sha) or match["base_sha"] != str(base_sha).lower():
        return [f"journey loosening acceptance {accepted['decision_id']} was recorded against base "
                f"{match['base_sha'][:12]}, not the current base"]
    return []
