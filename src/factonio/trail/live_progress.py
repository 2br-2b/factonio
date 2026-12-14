"""Live Mechanical Verification progress: one atomic JSON snapshot per running target, outside every git checkout.

`<root HERMES_HOME>/plugin-data/factonio/live-checks/<sha256>.json`, keyed by the canonical
``(workstream, repo_slug, target_mode, pr_number | branch)`` so same-number PRs or same-name branches in distinct
repositories or Workstreams never share a file. The writer (`LiveCheckTracker`, driven by
`orchestrator.run_mechanical_verify`) replaces the file atomically (temp file + `os.replace`) and removes it in a
``finally``; `read_live_check_progress` is strictly read-only (never ``mkdir``) and fails closed on a missing
directory, symlinks, malformed or barrier-tainted JSON, a dead writer PID or a stale ``updated_at``.

Pure core: `normalize_live_snapshot`, `apply_progress_event`, `max_stale_s`, `is_stale_snapshot`, `live_gate_entry`
and `merge_live_gates`. Shell: `LiveCheckTracker`, `write_live_check_progress`, `clear_live_check_progress` and
`read_live_check_progress`. Snapshots hold only public hook names, hook kinds, statuses, ISO timestamps, positive
integer timeouts and finite non-negative durations: never commands, paths, output or scenario names.

The trail-side twin of `live_gate_entry` lives here too: `public_gate` summarizes one recorded `mechanical_verify`
receipt row into the same public gate entry shape (`decisions.mechanical_verify_from_trail` reads the rows).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterable, Mapping
from typing import Any, Callable, Optional

from ..config.config import PLUGIN_ID, get_root_hermes_home_path
from ..foundation.validators import SLUG_RE, is_full_sha
from ..foundation.vocabulary import (
    GATE_VERIFY_ON_CI_POLICIES,
    HOOK_KINDS,
    MECHANICAL_CHECK_GROUPS,
    MECHANICAL_CHECK_STATES,
    MECHANICAL_HOOK_STATUSES,
    MECHANICAL_VERIFY_STATUSES,
    canonical_or_legacy,
    contains_holdout_reference,
    duration_or_none,
    is_public_hook_name,
    is_utf8_text,
    mechanical_check_failed_flags,
    scrub_public,
    timeout_or_none,
)
from .store import row_to_dict

logger = logging.getLogger(__name__)

LIVE_SNAPSHOT_SCHEMA_VERSION = 1
LIVE_CHECKS_DIRNAME = "live-checks"
MIN_STALE_S = 180
MAX_STALE_S = 1800
STALE_GRACE_S = 60
MAX_LIVE_HOOKS = 200
_MAX_SNAPSHOT_BYTES = 1 << 20
_SNAPSHOT_NAME_RE = re.compile(r"[0-9a-f]{64}\.json")
_TARGET_MODES = ("pr", "local")
_TERMINAL_HOOK = ("pass", "fail")


# ---------------------------------------------------------------------------------------------------------------
# Pure core
# ---------------------------------------------------------------------------------------------------------------


def canonical_repo_key(raw: Any) -> str:
    """Canonical ``owner-repo`` slug (``acme/api`` == ``acme-api``); ``""`` when absent."""
    return SLUG_RE.sub("-", str(raw or "").strip().lower()).strip("-")[:64]


def live_check_key(workstream: str, repo_slug: str, target_mode: str, target: Any) -> str:
    """SHA-256 file key of one canonical ``(workstream, repo_slug, target_mode, pr_number | branch)`` target."""
    canonical = json.dumps([workstream, canonical_repo_key(repo_slug), target_mode, target], ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def iso_utc(dt: datetime) -> str:
    """Fixed-width ISO-8601 UTC with microseconds (the `trail.db` ``ts`` format, so the two compare cleanly)."""
    utc = dt.astimezone(timezone.utc)
    return (f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
            f"T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond:06d}Z")


def parse_iso_utc(value: Any) -> Optional[datetime]:
    """An aware UTC datetime from an ISO-8601 string, else ``None`` (fail closed, never raises: an offset that pushes
    the instant outside ``datetime``'s range, e.g. ``0001-01-01T00:00:00+01:00``, is rejected too)."""
    if not is_utf8_text(value) or not value.strip() or "\x00" in value:
        return None
    text = value.strip()
    text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(text)
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _clean_str(value: Any) -> bool:
    return (is_utf8_text(value) and bool(value.strip()) and value == value.strip()
            and not any(ord(ch) < 32 or ord(ch) == 0x7F for ch in value) and not contains_holdout_reference(value))


def _opt_clean_str(value: Any) -> bool:
    return value is None or _clean_str(value)


WAITING_MESSAGE_MAX = 200


def waiting_message_or_none(value: Any) -> Optional[str]:
    """A server-written resource wait message (`resource_slots.wait_message`), else None."""
    ok = (_clean_str(value) and isinstance(value, str) and value.startswith("Waiting for ")
          and len(value) <= WAITING_MESSAGE_MAX)
    return value if ok else None


def _opt_iso(value: Any) -> bool:
    return value is None or parse_iso_utc(value) is not None


def _opt_duration(value: Any) -> bool:
    return value is None or duration_or_none(value) is not None


def _opt_timeout(value: Any) -> bool:
    return value is None or timeout_or_none(value) is not None


def _norm_check_group(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, Mapping) or raw.get("state") not in MECHANICAL_CHECK_STATES:
        return None
    if not _opt_iso(raw.get("started_at")) or not _opt_duration(raw.get("duration_s")):
        return None
    return {"state": raw["state"], "started_at": raw.get("started_at"), "duration_s": duration_or_none(raw.get("duration_s"))}


def _norm_hook(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, Mapping) or raw.get("status") not in MECHANICAL_HOOK_STATUSES:
        return None
    if not (_clean_str(raw.get("name")) and is_public_hook_name(raw["name"])):
        return None
    kind, optional = raw.get("kind"), raw.get("optional")
    if (kind is not None and kind not in HOOK_KINDS) or not isinstance(optional, bool):
        return None
    if not (_opt_iso(raw.get("started_at")) and _opt_duration(raw.get("duration_s")) and _opt_timeout(raw.get("timeout_s"))):
        return None
    waiting = raw.get("waiting_message")
    if waiting is not None and waiting_message_or_none(waiting) is None:
        return None
    return {"name": raw["name"], "kind": kind, "optional": optional, "status": raw["status"],
            "started_at": raw.get("started_at"), "duration_s": duration_or_none(raw.get("duration_s")),
            "timeout_s": timeout_or_none(raw.get("timeout_s")), "waiting_message": waiting}


def _norm_target(raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    mode, pr, branch = raw.get("target_mode"), raw.get("pr_number"), raw.get("branch")
    if mode not in _TARGET_MODES or not _opt_clean_str(branch) or not _opt_clean_str(raw.get("base_branch")):
        return None
    if mode == "pr" and (type(pr) is not int or pr < 1):
        return None
    if mode == "local" and branch is None:
        return None
    return {"target_mode": mode, "pr_number": pr if mode == "pr" else None, "branch": branch,
            "base_branch": raw.get("base_branch")}


def _norm_identity(raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    pid, head = raw.get("writer_pid"), raw.get("head_sha")
    if type(pid) is not int or pid < 1 or not (head is None or is_full_sha(head)):
        return None
    workstream = canonical_or_legacy(raw, "workstream", "tenant")  # pre-rename live snapshots still read
    if not (_clean_str(workstream) and _clean_str(raw.get("repo")) and canonical_repo_key(raw.get("repo_slug"))):
        return None
    if parse_iso_utc(raw.get("started_at")) is None or parse_iso_utc(raw.get("updated_at")) is None:
        return None
    return {"writer_pid": pid, "workstream": workstream, "repo": raw["repo"],
            "repo_slug": canonical_repo_key(raw["repo_slug"]), "head_sha": head.lower() if head else None,
            "started_at": raw["started_at"], "updated_at": raw["updated_at"]}


def _norm_flags(raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    policy = raw.get("ci_policy")
    if policy is not None and policy not in GATE_VERIFY_ON_CI_POLICIES:
        return None
    if not isinstance(raw.get("ci_required"), bool) or not isinstance(raw.get("harness_present"), bool):
        return None
    if not _opt_timeout(raw.get("active_timeout_s")):
        return None
    return {"ci_policy": policy, "ci_required": raw["ci_required"], "harness_present": raw["harness_present"],
            "active_timeout_s": raw.get("active_timeout_s")}


def _norm_parts(raw: Mapping[str, Any]) -> Optional[tuple[dict[str, Any], list[dict[str, Any]]]]:
    check_groups_raw, hooks_raw = canonical_or_legacy(raw, "check_groups", "pillars"), raw.get("hooks")
    if not isinstance(check_groups_raw, Mapping) or not isinstance(hooks_raw, list) or len(hooks_raw) > MAX_LIVE_HOOKS:
        return None
    check_groups = {p: _norm_check_group(check_groups_raw.get(p)) for p in MECHANICAL_CHECK_GROUPS}
    hooks = [_norm_hook(h) for h in hooks_raw]
    if any(v is None for v in check_groups.values()) or any(h is None for h in hooks):
        return None
    names = [h["name"] for h in hooks if h is not None]
    if len(set(names)) != len(names):
        return None
    return {p: v for p, v in check_groups.items() if v is not None}, [h for h in hooks if h is not None]


def normalize_live_snapshot(raw: Any) -> Optional[dict[str, Any]]:
    """The canonical live snapshot, or ``None`` on any malformed, unknown or barrier-tainted field (fail closed)."""
    if not isinstance(raw, Mapping) or type(raw.get("schema_version")) is not int:
        return None
    if raw["schema_version"] != LIVE_SNAPSHOT_SCHEMA_VERSION:
        return None
    identity, target, flags, parts = _norm_identity(raw), _norm_target(raw), _norm_flags(raw), _norm_parts(raw)
    if identity is None or target is None or flags is None or parts is None:
        return None
    return {"schema_version": LIVE_SNAPSHOT_SCHEMA_VERSION, **identity, **target, **flags,
            "check_groups": parts[0], "hooks": parts[1]}


def snapshot_target(snapshot: Mapping[str, Any]) -> Any:
    """The ``pr_number`` of a PR target, else the ``branch`` of a local one."""
    return snapshot["pr_number"] if snapshot["target_mode"] == "pr" else snapshot["branch"]


def snapshot_key(snapshot: Mapping[str, Any]) -> str:
    return live_check_key(snapshot["workstream"], snapshot["repo_slug"], snapshot["target_mode"], snapshot_target(snapshot))


def max_stale_s(snapshot: Mapping[str, Any]) -> int:
    """``min(1800, max(180, active_timeout_s + 60))``: the longest silence a live writer can legitimately have."""
    timeouts = [timeout_or_none(snapshot.get("active_timeout_s")) or 0]
    timeouts += [timeout_or_none(h.get("timeout_s")) or 0 for h in snapshot.get("hooks") or [] if h.get("status") == "running"]
    return min(MAX_STALE_S, max(MIN_STALE_S, max(timeouts) + STALE_GRACE_S))


def is_stale_snapshot(snapshot: Mapping[str, Any], now: datetime, *, writer_alive: bool) -> bool:
    """A dead writer, or ``now - updated_at`` beyond `max_stale_s`, is abandoned (never shown as running)."""
    updated = parse_iso_utc(snapshot.get("updated_at"))
    if not writer_alive or updated is None:
        return True
    return (now - updated).total_seconds() > max_stale_s(snapshot)


def _hook_index(hooks: list[dict[str, Any]], name: Any) -> Optional[int]:
    return next((i for i, h in enumerate(hooks) if h["name"] == name), None)


def _planned_hooks(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = event.get("hooks")
    planned = [_norm_hook({**h, "status": "pending", "started_at": None, "duration_s": None, "waiting_message": None})
               for h in (raw if isinstance(raw, list) else [])[:MAX_LIVE_HOOKS] if isinstance(h, Mapping)]
    out: list[dict[str, Any]] = []
    for hook in planned:
        if hook is not None and _hook_index(out, hook["name"]) is None:
            out.append(hook)
    return out


def _formal_rollup(snap: dict[str, Any], now_iso: str) -> None:
    """The ``formal`` check_group follows the `formal_spec` hooks: running from the first start, final once all ended."""
    formal = [h for h in snap["hooks"] if h["kind"] == "formal_spec"]
    check_group = dict(snap["check_groups"]["formal"])
    if not formal:
        check_group.update(state="skipped")
    elif all(h["status"] in _TERMINAL_HOOK for h in formal):
        check_group.update(state="pass" if all(h["status"] == "pass" for h in formal) else "fail",
                      duration_s=round(sum(h["duration_s"] or 0.0 for h in formal), 3))
    elif any(h["status"] != "pending" for h in formal):
        check_group.update(state="running", started_at=check_group["started_at"] or now_iso)
    snap["check_groups"] = {**snap["check_groups"], "formal": check_group}


def _on_hook_event(snap: dict[str, Any], event: Mapping[str, Any], now_iso: str) -> None:
    hooks = [dict(h) for h in snap["hooks"]]
    idx = _hook_index(hooks, event.get("name"))
    if idx is None:
        return
    if event.get("event") == "hook_waiting":
        hooks[idx].update(waiting_message=waiting_message_or_none(event.get("message")))
    elif event.get("event") == "hook_started":
        hooks[idx].update(status="running", started_at=now_iso, duration_s=None, waiting_message=None)
        snap["active_timeout_s"] = hooks[idx]["timeout_s"]
    else:
        hooks[idx].update(status="pass" if event.get("ok") is True else "fail",
                          duration_s=duration_or_none(event.get("duration_s")), waiting_message=None)
        snap["active_timeout_s"] = None
    snap["hooks"] = hooks
    _formal_rollup(snap, now_iso)


def apply_progress_event(snapshot: Mapping[str, Any], event: Any, now_iso: str) -> dict[str, Any]:
    """The snapshot after one harness progress event (unknown or malformed events change only ``updated_at``)."""
    snap = {**snapshot, "updated_at": now_iso}
    kind = event.get("event") if isinstance(event, Mapping) else None
    if kind == "hooks_planned":
        snap.update(hooks=_planned_hooks(event), harness_present=True)
        _formal_rollup(snap, now_iso)
    elif kind in ("hook_waiting", "hook_started", "hook_finished"):
        _on_hook_event(snap, event, now_iso)
    return snap


def set_check_group(snapshot: Mapping[str, Any], name: str, state: str, now_iso: str,
               duration_s: Optional[float] = None) -> dict[str, Any]:
    """The snapshot with check_group ``name`` moved to ``state`` (``running`` stamps ``started_at`` once)."""
    if name not in MECHANICAL_CHECK_GROUPS or state not in MECHANICAL_CHECK_STATES:
        return {**snapshot}
    check_group = dict(snapshot["check_groups"][name])
    check_group["state"] = state
    if state == "running":
        check_group["started_at"] = check_group["started_at"] or now_iso
    elif duration_or_none(duration_s) is not None:
        check_group["duration_s"] = duration_or_none(duration_s)
    return {**snapshot, "updated_at": now_iso, "check_groups": {**snapshot["check_groups"], name: check_group}}


def new_live_snapshot(*, workstream: str, repo: str, repo_slug: str, target_mode: str, pr_number: Optional[int],
                      branch: Optional[str], base_branch: Optional[str], head_sha: Optional[str],
                      ci_policy: Optional[str], ci_required: bool, writer_pid: int, now_iso: str) -> dict[str, Any]:
    """A fresh snapshot: every check_group ``queued``, no hooks yet."""
    return {
        "schema_version": LIVE_SNAPSHOT_SCHEMA_VERSION, "writer_pid": writer_pid, "workstream": workstream, "repo": repo,
        "repo_slug": canonical_repo_key(repo_slug), "target_mode": target_mode,
        "pr_number": pr_number if target_mode == "pr" else None, "branch": branch, "base_branch": base_branch,
        "head_sha": head_sha, "started_at": now_iso, "updated_at": now_iso, "ci_policy": ci_policy,
        "ci_required": ci_required is True, "harness_present": False, "active_timeout_s": None,
        "check_groups": {p: {"state": "queued", "started_at": None, "duration_s": None} for p in MECHANICAL_CHECK_GROUPS},
        "hooks": [],
    }


def _live_counts(hooks: list[dict[str, Any]]) -> dict[str, int]:
    required = [h for h in hooks if not h["optional"]]
    return {"harness_passed": sum(1 for h in required if h["status"] == "pass"), "harness_total": len(required),
            "formal_hooks": sum(1 for h in hooks if h["kind"] == "formal_spec"), "formal_stale": 0,
            "ci_passed": 0, "ci_failed": 0, "ci_pending": 0, "gate_loosening_findings": 0}


def live_gate_entry(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """The `GET /cards` ``mechanical_verifications`` entry of a normalized live snapshot (``live: true``)."""
    check_groups = {p: dict(snapshot["check_groups"][p]) for p in MECHANICAL_CHECK_GROUPS}
    return {
        "decision_id": None, "live": True, "ts": snapshot["started_at"], "started_at": snapshot["started_at"],
        "updated_at": snapshot["updated_at"], "repo": snapshot["repo"], "repo_slug": snapshot["repo_slug"],
        "target_mode": snapshot["target_mode"], "pr_number": snapshot["pr_number"], "branch": snapshot["branch"],
        "base_branch": snapshot["base_branch"], "head_sha": snapshot["head_sha"], "status": "running", "ok": False,
        "harness_present": snapshot["harness_present"], "mechanical_checks": check_groups["harness"]["state"],
        "formal_spec": check_groups["formal"]["state"],
        "ci_gate": {"policy": snapshot["ci_policy"], "required": snapshot["ci_required"],
                    "status": check_groups["ci"]["state"]},
        "gate_loosening": False, "formal_in_sync": check_groups["formal"]["state"] == "pass",
        "counts": _live_counts(list(snapshot["hooks"])), "blackbox_mode": None, "scenario_count": 0,
        "public_error_count": 0, "scenario_symptom_error_count": 0, "duration_s": None, "check_groups": check_groups,
        "check_group_durations": {p: check_groups[p]["duration_s"] for p in MECHANICAL_CHECK_GROUPS},
        "hooks": [dict(h) for h in snapshot["hooks"]],
    }


def gate_target_key(gate: Mapping[str, Any]) -> tuple[str, Any, Any]:
    """``(repo_slug, target_mode, pr_number | branch)`` of a ``mechanical_verifications`` entry."""
    mode = gate.get("target_mode")
    return (canonical_repo_key(gate.get("repo_slug")), mode, gate.get("pr_number") if mode == "pr" else gate.get("branch"))


def merge_live_gates(receipts: Iterable[Mapping[str, Any]],
                     live: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Completed receipts merged with live entries per ``(repo_slug, target)``.

    A live entry replaces the receipt for its target when ``live.started_at >= receipt.ts`` (a new run of an older
    receipt); a receipt newer than the live entry's start wins (the run finished, or the live file is orphaned).
    """
    merged = [dict(r) for r in receipts]
    for entry in live:
        key = gate_target_key(entry)
        idx = next((i for i, g in enumerate(merged) if not g.get("live") and gate_target_key(g) == key), None)
        started = parse_iso_utc(entry.get("started_at"))
        if started is None:
            continue
        if idx is None:
            merged.append(dict(entry))
            continue
        receipt_ts = parse_iso_utc(merged[idx].get("ts"))
        if receipt_ts is None or started >= receipt_ts:
            merged[idx] = dict(entry)
    return merged


# ---------------------------------------------------------------------------------------------------------------
# Shell: atomic file I/O
# ---------------------------------------------------------------------------------------------------------------


def live_checks_dir() -> Path:
    """``<root HERMES_HOME>/plugin-data/factonio/live-checks`` (never created by a read)."""
    return get_root_hermes_home_path() / "plugin-data" / PLUGIN_ID / LIVE_CHECKS_DIRNAME


def real_dir(path: Path) -> bool:
    """``True`` only for a real directory (never a symlink to one)."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def atomic_write_json(directory: Path, name: str, payload: Any, *, prefix: str) -> Path:
    """Atomically replace ``directory/name`` with ``payload`` as sorted JSON (temp file + `os.replace`; the temp file
    is removed on failure); ``OSError`` when ``directory`` is not a real directory or the write fails."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not real_dir(directory):
        raise OSError(f"{directory.name} is not a real directory")
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True, allow_nan=False)
        target = directory / name
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def write_live_check_progress(snapshot: Mapping[str, Any]) -> Path:
    """Atomically replace the snapshot file of ``snapshot``'s target; ``ValueError`` when it does not normalize,
    ``OSError`` when the live directory is not a real directory or the write fails (the temp file is removed)."""
    clean = normalize_live_snapshot(snapshot)
    if clean is None:
        raise ValueError("live Mechanical Verification snapshot is malformed or barrier-tainted")
    return atomic_write_json(live_checks_dir(), f"{snapshot_key(clean)}.json", clean, prefix=".live-")


def read_regular_json(path: Path) -> Any:
    """One JSON file read without following symlinks; ``None`` on any irregularity (missing, symlink, special file,
    oversized, undecodable or non-finite JSON).

    ``O_NONBLOCK`` keeps a FIFO (or other special file) planted under a snapshot name from blocking the open before
    the ``S_ISREG`` check rejects it."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            data = fh.read(_MAX_SNAPSHOT_BYTES + 1)
    except OSError:
        return None
    if len(data) > _MAX_SNAPSHOT_BYTES:
        return None
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _load_snapshot_file(path: Path) -> Optional[dict[str, Any]]:
    """One snapshot file (`read_regular_json`) that normalizes and is named by its own canonical key, else ``None``."""
    clean = normalize_live_snapshot(read_regular_json(path))
    return clean if clean is not None and f"{snapshot_key(clean)}.json" == path.name else None


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # the PID exists but belongs to another user
    except (OSError, OverflowError):
        return False
    return True


def clear_live_check_progress(snapshot: Mapping[str, Any]) -> bool:
    """Remove ``snapshot``'s file when this writer (same PID and ``started_at``) still owns it; never raises."""
    clean = normalize_live_snapshot(snapshot)
    if clean is None:
        return False
    path = live_checks_dir() / f"{snapshot_key(clean)}.json"
    current = _load_snapshot_file(path) if real_dir(path.parent) else None
    if current is None or (current["writer_pid"], current["started_at"]) != (clean["writer_pid"], clean["started_at"]):
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def read_live_check_progress(workstreams: Iterable[Any], *, now: Optional[datetime] = None,
                             pid_alive: Callable[[int], bool] = _pid_alive) -> dict[str, list[dict[str, Any]]]:
    """``{workstream: [live mechanical_verifications entry, ...]}`` of every active, non-stale live snapshot.

    Strictly read-only: never creates the live directory. Symlinked directories or files, malformed or barrier-tainted
    JSON, a file whose name is not its own canonical key, a dead writer PID and a stale ``updated_at`` are all
    skipped (fail closed). Entries are `scrub_public`-cleaned."""
    wanted = [str(t) for t in workstreams if isinstance(t, str) and t.strip() and not contains_holdout_reference(t)]
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in wanted}
    directory = live_checks_dir()
    if not wanted or not real_dir(directory):
        return out
    moment = now or datetime.now(timezone.utc)
    try:
        names = sorted(e.name for e in os.scandir(directory) if _SNAPSHOT_NAME_RE.fullmatch(e.name))
    except OSError:
        return out
    for name in names:
        snap = _load_snapshot_file(directory / name)
        if snap is None or snap["workstream"] not in out:
            continue
        if is_stale_snapshot(snap, moment, writer_alive=pid_alive(snap["writer_pid"])):
            continue
        entry = scrub_public(live_gate_entry(snap))
        if not contains_holdout_reference(json.dumps(entry, sort_keys=True, ensure_ascii=False)):
            out[snap["workstream"]].append(entry)
    return out


class LiveCheckTracker:
    """Best-effort writer of one Mechanical Verification run's live snapshot: no method ever raises or changes the gate outcome.

    ``snapshot`` only ever holds a state that normalizes (a candidate that does not is dropped before it replaces
    it), and `clear` removes exactly the last snapshot this tracker successfully published."""

    def __init__(self, snapshot: dict[str, Any], *, clock: Callable[[], float] = time.monotonic) -> None:
        self.snapshot = snapshot
        self._clock = clock
        self._marks: dict[str, float] = {}
        self._published: Optional[dict[str, Any]] = None

    @classmethod
    def start(cls, **target: Any) -> "LiveCheckTracker":
        """Begin tracking ``target`` (`new_live_snapshot` keywords minus ``writer_pid`` / ``now_iso``) and publish."""
        tracker = cls(new_live_snapshot(**target, writer_pid=os.getpid(), now_iso=_now_iso()))
        tracker.publish()
        return tracker

    def publish(self) -> None:
        try:
            write_live_check_progress(self.snapshot)
            self._published = normalize_live_snapshot(self.snapshot)
        except (OSError, ValueError) as exc:
            logger.debug("factonio live progress: publish skipped: %s", exc)

    def _accept(self, candidate: dict[str, Any]) -> bool:
        """Replace ``snapshot`` with ``candidate`` only when it normalizes and keeps the same target file (fail
        closed: a malformed, barrier-tainted or retargeting candidate never poisons the state or orphans a file)."""
        clean, current = normalize_live_snapshot(candidate), normalize_live_snapshot(self.snapshot)
        if clean is None or (current is not None and snapshot_key(clean) != snapshot_key(current)):
            logger.debug("factonio live progress: malformed, barrier-tainted or retargeting update dropped")
            return False
        self.snapshot = candidate
        return True

    def update(self, **fields: Any) -> None:
        """Re-pin identity fields (e.g. the PR's live ``head_sha`` / ``base_branch``) and publish; each field that
        would not normalize (e.g. a barrier-tainted ``base_branch``) is dropped while the valid ones still apply."""
        for key, value in fields.items():
            self._accept({**self.snapshot, key: value})
        self._accept({**self.snapshot, "updated_at": _now_iso()})
        self.publish()

    def check_group(self, name: str, state: str) -> None:
        """Move check_group ``name`` to ``state``; leaving ``running`` records its monotonic wall duration."""
        now = self._clock()
        duration = None
        if state == "running":
            self._marks.setdefault(name, now)
        elif name in self._marks:
            duration = round(now - self._marks.pop(name), 3)
        if self._accept(set_check_group(self.snapshot, name, state, _now_iso(), duration)):
            self.publish()

    def progress(self, event: dict[str, Any]) -> None:
        """`harness` ``progress_cb``: apply one public progress event and publish."""
        try:
            candidate = apply_progress_event(self.snapshot, event, _now_iso())
        except (KeyError, TypeError, ValueError) as exc:
            logger.debug("factonio live progress: event ignored: %s", exc)
            return
        if self._accept(candidate):
            self.publish()

    def clear(self) -> None:
        if self._published is not None:
            clear_live_check_progress(self._published)


def _now_iso() -> str:
    return iso_utc(datetime.now(timezone.utc))


_RESULT_STATUSES = tuple(s for s in MECHANICAL_VERIFY_STATUSES if s != "skipped")


def _status_of(value: Any) -> Optional[str]:
    status = value.get("status") if isinstance(value, Mapping) else None
    return status if isinstance(status, str) and status in MECHANICAL_VERIFY_STATUSES else None


def _list_len(value: Any) -> int:
    return len(value) if isinstance(value, list) else 0


def _int_count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _mechanical_checks(ev: Mapping[str, Any]) -> Any:
    """A receipt's ``mechanical_checks`` block, or a historical row's ``local_layer_a`` when it is absent."""
    return canonical_or_legacy(ev, "mechanical_checks", "local_layer_a")


def _historical_cqs_failed(local: Mapping[str, Any]) -> bool:
    """A historical ``cqs_ok`` that is present but not exactly ``True`` (the receipt validator rejects it)."""
    return "cqs_ok" in local and local["cqs_ok"] is not True


def _mechanical_checks_status(local: Mapping[str, Any]) -> Optional[str]:
    """The block's status, failed closed when it carries a non-empty or malformed ``failed_sub_checks`` or a
    historical ``cqs_ok`` other than exactly ``True`` (as the receipt validator rejects both) even beside a
    contradictory ``pass``."""
    if local.get("failed_sub_checks", []) != [] or _historical_cqs_failed(local):
        return "fail"
    return _status_of(local)


# Failing non-hook Mechanical Checks sub-checks → fixed public tokens (never raw keys); order is the canonical display order.
# ``cqs_ok`` / ``cqs`` are historical `trail.db` names of the read-only probes flag, read only.
_MECHANICAL_CHECKS_HARNESS_FLAGS: tuple[tuple[str, str], ...] = (
    ("harness_valid", "harness_valid"), ("doctor_ok", "doctor"), ("read_only_probes_ok", "read_only_probes"),
    ("cqs_ok", "read_only_probes"), ("formal_specs_in_sync", "formal_specs_in_sync"),
)
_MECHANICAL_CHECKS_COMMON_FLAGS: tuple[tuple[str, str], ...] = (("scripts_ok", "scripts"), ("repo_clean", "repo_clean"))
_MECHANICAL_CHECKS_TOKEN_ORDER: tuple[str, ...] = (
    "harness_valid", "doctor", "read_only_probes", "formal_specs_in_sync", "scripts", "repo_clean", "not_run", "other",
)
_MECHANICAL_CHECKS_HARNESS_TOKENS = frozenset(token for _, token in _MECHANICAL_CHECKS_HARNESS_FLAGS)
_MECHANICAL_CHECKS_TOKEN_MAP: dict[str, str] = {
    **{flag: token for flag, token in (*_MECHANICAL_CHECKS_HARNESS_FLAGS, *_MECHANICAL_CHECKS_COMMON_FLAGS)},
    **{token: token for _, token in (*_MECHANICAL_CHECKS_HARNESS_FLAGS, *_MECHANICAL_CHECKS_COMMON_FLAGS)},
    "cqs": "read_only_probes",
}
_MECHANICAL_CHECKS_KNOWN_BOOL_KEYS = frozenset({
    "ran", "ok", "hooks_ok", "harness_valid", "doctor_ok", "read_only_probes_ok", "cqs_ok", "formal_specs_in_sync",
    "scripts_ok", "repo_clean",
})


def _sub_check_token(entry: Any, harness_present: bool) -> str:
    token = _MECHANICAL_CHECKS_TOKEN_MAP.get(entry, "other") if isinstance(entry, str) else "other"
    return "other" if token in _MECHANICAL_CHECKS_HARNESS_TOKENS and not harness_present else token


def _failed_sub_check_tokens(local: Mapping[str, Any], harness_present: bool) -> list[str]:
    if "failed_sub_checks" not in local:
        return []
    extra = local["failed_sub_checks"]
    if not isinstance(extra, list):
        return ["other"]
    return [_sub_check_token(entry, harness_present) for entry in extra]


def _mechanical_checks_failed(ev: Mapping[str, Any]) -> list[str]:
    """Allowlisted tokens naming each failing non-hook Mechanical Checks sub-check of a failing receipt (``[]`` otherwise).

    Unknown or malformed sub-checks fail closed to ``"other"``; raw keys never reach the public summary."""
    local = _as_mapping(_mechanical_checks(ev))
    if _mechanical_checks_status(local) != "fail":
        return []
    failed = set(mechanical_check_failed_flags(local))
    if "ran" in failed:
        return ["not_run"]
    harness_present = ev.get("harness_present") is True
    pairs = (*_MECHANICAL_CHECKS_HARNESS_FLAGS, *_MECHANICAL_CHECKS_COMMON_FLAGS) if harness_present else _MECHANICAL_CHECKS_COMMON_FLAGS
    found = {token for flag, token in pairs if flag in failed}
    found.update(_failed_sub_check_tokens(local, harness_present))
    if failed - _MECHANICAL_CHECKS_KNOWN_BOOL_KEYS or (not harness_present and _historical_cqs_failed(local)):
        found.add("other")
    return [token for token in _MECHANICAL_CHECKS_TOKEN_ORDER if token in found]


def _script_counts(ev: Mapping[str, Any]) -> dict[str, int]:
    local = _as_mapping(_mechanical_checks(ev))
    run = _int_count(local.get("scripts_run"))
    return {"scripts_passed": min(_int_count(local.get("scripts_passed")), run), "scripts_run": run} if run else {}


def _gate_counts(ev: Mapping[str, Any]) -> dict[str, int]:
    """Bare counts for the Desktop Mechanical Verification view: Harness hooks, Formal Check hooks, GitHub CI checks and,
    when any ran, verification scripts."""
    hooks = ev.get("hook_results")
    entries = hooks if isinstance(hooks, list) else []
    formal, ci, gate = (_as_mapping(ev.get(k)) for k in ("formal_spec", "ci_gate", "gate_loosening"))
    return {
        "harness_passed": sum(1 for h in entries if isinstance(h, Mapping) and h.get("ok") is True),
        "harness_total": len(entries),
        "formal_hooks": _int_count(formal.get("hook_count")),
        "formal_stale": _int_count(formal.get("stale_count")),
        "ci_passed": _int_count(ci.get("checks_passed")),
        "ci_failed": _int_count(ci.get("checks_failed")),
        "ci_pending": _int_count(ci.get("checks_pending")),
        "gate_loosening_findings": _list_len(gate.get("findings")),
        **_script_counts(ev),
    }


def gate_target(ev: Mapping[str, Any]) -> Optional[tuple[str, Any]]:
    """``(target_mode, pr_number | branch)`` of a well-typed receipt, else ``None``."""
    mode, pr, branch = ev.get("target_mode"), ev.get("pr_number"), ev.get("branch")
    if mode == "pr" and type(pr) is int and pr > 0:
        return mode, pr
    if mode == "local" and _display_text(branch):
        return mode, branch
    return None


def _display_text(value: Any) -> bool:
    """A non-blank string that encodes to UTF-8 and is printable (no control characters or unpaired surrogates)."""
    return is_utf8_text(value) and bool(value.strip()) and value.isprintable()


def repo_key(raw: Any) -> str:
    """Canonical ``owner-repo`` slug of a row's ``repo_slug`` (``acme/api`` == ``acme-api``); ``""`` when absent."""
    return canonical_repo_key(raw)


def _public_hook(res: Any, required: Mapping[str, Any], *, optional: bool) -> Optional[dict[str, Any]]:
    if not isinstance(res, Mapping) or not is_public_hook_name(res.get("name")):
        return None
    req = required.get(res["name"], {})
    kind = next((k for k in (res.get("kind"), req.get("kind")) if isinstance(k, str) and k in HOOK_KINDS), None)
    return {"name": res["name"], "kind": kind, "optional": optional or req.get("optional") is True,
            "status": "pass" if res.get("ok") is True else "fail",
            "duration_s": duration_or_none(res.get("duration_s")), "timeout_s": timeout_or_none(res.get("timeout_s"))}


def _public_hooks(ev: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Per-hook ``{name, kind, optional, status, duration_s, timeout_s}`` of a receipt's ``hook_results`` then its
    executed ``optional_hook_results`` (``optional: true``; a name already listed is not repeated); ``kind`` and
    ``optional`` fall back to the matching ``required_hooks`` entry. Strictly typed: no commands, output or errors."""
    required_raw = ev.get("required_hooks")
    required = {h["name"]: h for h in (required_raw if isinstance(required_raw, list) else [])
                if isinstance(h, Mapping) and is_public_hook_name(h.get("name"))}
    out: list[dict[str, Any]] = []
    for key, optional in (("hook_results", False), ("optional_hook_results", True)):
        results = ev.get(key)
        for res in results if isinstance(results, list) else []:
            hook = _public_hook(res, required, optional=optional)
            if hook is not None and all(h["name"] != hook["name"] for h in out):
                out.append(hook)
    return out


def _check_group_durations(ev: Mapping[str, Any]) -> dict[str, Optional[float]]:
    """``{harness, formal, ci}`` wall durations of a receipt's ``mechanical_checks`` / ``formal_spec`` / ``ci_gate``."""
    blocks = (("harness", _mechanical_checks(ev)), ("formal", ev.get("formal_spec")), ("ci", ev.get("ci_gate")))
    return {group: duration_or_none(_as_mapping(block).get("duration_s")) for group, block in blocks}


def _consistent_status(status: Any, mechanical_checks: Optional[str], harness_present: Any) -> Any:
    """A receipt's outer ``status``, degraded from ``pass`` unless its resolved Mechanical Checks also passed, or
    were legitimately ``skipped`` on a repository with no harness (``harness_present is False``); ``pending`` stays
    ``pending``; failed, absent or malformed checks, or skipped checks on a harnessed repository, fail closed."""
    if status != "pass" or mechanical_checks == "pass":
        return status
    if mechanical_checks == "skipped" and harness_present is False:
        return status
    return "pending" if mechanical_checks == "pending" else "fail"


def _gate_summary(row: sqlite3.Row, ev: Mapping[str, Any]) -> dict[str, Any]:
    mechanical_checks = _mechanical_checks_status(_as_mapping(_mechanical_checks(ev)))
    status = _consistent_status(ev["status"], mechanical_checks, ev.get("harness_present"))
    raw_ci = ev.get("ci_gate")
    ci: Mapping[str, Any] = raw_ci if isinstance(raw_ci, Mapping) else {}
    policy = ci.get("policy")
    gate = ev.get("gate_loosening")
    return {
        "decision_id": str(row["id"]),
        "ts": str(row["ts"]),
        "repo": str(row["repo_slug"] or "") or None,
        "repo_slug": repo_key(row["repo_slug"]) or None,
        "target_mode": ev["target_mode"],
        "pr_number": ev.get("pr_number") if ev["target_mode"] == "pr" else None,
        "branch": ev["branch"] if _display_text(ev.get("branch")) else None,
        "base_branch": ev["base_branch"] if _display_text(ev.get("base_branch")) else None,
        "head_sha": str(ev["head_sha"]).lower(),
        "status": status,
        "ok": status == "pass" and ev.get("ok") is True,
        "harness_present": ev.get("harness_present") is True,
        "mechanical_checks": mechanical_checks,
        "mechanical_checks_failed": _mechanical_checks_failed(ev),
        "formal_spec": _status_of(ev.get("formal_spec")),
        "ci_gate": {
            "policy": policy if isinstance(policy, str) and policy in GATE_VERIFY_ON_CI_POLICIES else None,
            "required": ci.get("required") is True,
            "status": _status_of(ci),
        },
        "gate_loosening": not isinstance(gate, Mapping) or gate.get("loosened") is not False,
        "formal_in_sync": _as_mapping(ev.get("formal_spec")).get("in_sync") is True,
        "counts": _gate_counts(ev),
        "blackbox_mode": None,
        "scenario_count": _list_len(ev.get("scenarios")),
        "public_error_count": _list_len(ev.get("public_errors")),
        "scenario_symptom_error_count": _list_len(ev.get("scenario_symptom_errors")),
        "live": False,
        "duration_s": duration_or_none(ev.get("duration_s")),
        "check_group_durations": _check_group_durations(ev),
        "hooks": _public_hooks(ev),
    }


def public_gate(row: sqlite3.Row, ev: Optional[Mapping[str, Any]] = None
                ) -> Optional[tuple[tuple[str, Any], dict[str, Any]]]:
    """``(target_key, summary)`` of one receipt row; ``None`` when malformed or still barrier-tainted. ``ev``: the
    row's already decoded ``evidence`` (`row_to_dict`), else decoded here."""
    ev = row_to_dict(row)["evidence"] if ev is None else ev
    target = gate_target(ev)
    if target is None or ev.get("status") not in _RESULT_STATUSES or not is_full_sha(ev.get("head_sha")):
        return None
    summary = scrub_public(_gate_summary(row, ev))
    if contains_holdout_reference(json.dumps(summary, sort_keys=True, ensure_ascii=False)):
        return None
    return target, summary
