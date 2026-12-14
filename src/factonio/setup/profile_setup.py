"""Idempotent setup and diagnostics for the dedicated headless `factonio` worker profile."""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional

from ..config.config import (
    LEGACY_DESIGN_PROVIDERS,
    PLUGIN_ID,
    WORKER_PROFILE,
    check_cross_model_warning,
    get_root_hermes_home_path,
    list_repos,
    load_settings,
    resolve_all_phase_models,
    resolve_design_provider,
    resolve_rigor,
    resolve_verify_panel,
    save_settings,
    settings_lock,
)
from ..foundation.git_cli import run_command
from ..foundation.registries import FORGE_REGISTRY, resolve_repo_forge_id
from ..foundation.vocabulary import FORGE_IDS

WORKER_SOUL_MD = """# Factonio Worker

You are a headless Factonio worker executing one scoped Kanban Card inside a dedicated git Worktree or scratch workspace.

## Rules

1. Start every Card by following the preloaded `factonio:*` skill instructions for your Phase.
2. Stay strictly within the scope and Information Barrier of your Card:
   - Design Cards read the Specification (`spec.md`) and the Repository; never look for or read `holdout/` Holdouts.
   - Build Cards read the Specification (`spec.md`), approved `design/` artifacts (if linked), and code; never look for or read `holdout/` Holdouts.
   - Code Check Cards read the Specification (`spec.md`), approved `design/` artifacts (if linked), and the PR diff; never read `holdout/`.
   - Behavior Check Cards read the Acceptance Contract, approved `design/` previews (if linked), and `holdout/` and run the built artifact; never read `git diff` or source files.
3. Verify claims with real commands and test output before completing a Card.
4. Keep comments and completion summaries concise and structured. Put changed files, PR URLs, check results, and Verdicts in `metadata`.
5. Never invent secrets, never bypass CI gates, and block with `needs_input` only when a genuine human decision is required.

## Execution Contract

- The Card's acceptance bar is the whole bar: its binding outcomes and constraints, not a checklist of steps. The method is your choice unless it protects a named guarantee, and Repository conventions govern. Do not invent extra sign-offs, approval gates, or scope beyond what the Card and the Specification ask for.
- Decide reversible Build choices yourself: pick one, record the rationale in a comment or `metadata`, and keep moving. Reserve `needs_input` for product decisions, missing access, or irreversible risk.
- Do not block on pre-existing base defects unless your change newly reaches or copies them; report them in one line instead.
"""


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    from hermes_yaml import safe_load

    loaded = safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    from hermes_yaml import safe_dump

    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    text = safe_dump(data, sort_keys=False)
    with settings_lock(target):
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


_EPHEMERAL_SEGMENTS: tuple[tuple[str, ...], ...] = (("kanban", "workspaces"), (".worktrees",), ("cache", "scratch"))


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _is_ephemeral_path(path: Path | str) -> bool:
    """True for Kanban workspaces, git worktrees, and scratch dirs that are pruned after a card finishes."""
    resolved = Path(path).expanduser().resolve()
    for env_key in ("HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_SCRATCH_DIR"):
        root = os.environ.get(env_key, "").strip()
        if root and _is_within(resolved, Path(root).expanduser().resolve()):
            return True
    parts = resolved.parts
    for seg in _EPHEMERAL_SEGMENTS:
        n = len(seg)
        if any(parts[i:i + n] == seg for i in range(len(parts) - n + 1)):
            return True
    return False


def _is_isolated_profile_dir(profile_dir: Path | str) -> bool:
    """True when the profile lives in a throwaway HERMES_HOME (system temp dir or an ephemeral path)."""
    resolved = Path(profile_dir).expanduser().resolve()
    return _is_within(resolved, Path(tempfile.gettempdir()).resolve()) or _is_ephemeral_path(resolved)


def _ephemeral_link_warning(link_path: Path, target: Path) -> str:
    return (
        f"Refusing to point persistent worker plugin link {link_path} at ephemeral path {target}: "
        "Kanban workspaces, .worktrees/ and scratch dirs are pruned, which would break every later worker. "
        "Run `hermes factonio init` from a stable checkout, use an isolated HERMES_HOME for probes, "
        "or pass --force-link (force_plugin_link=True) to override."
    )


def _ensure_plugin_link(profile_dir: Path, plugin_dir: Path, *, force: bool = False) -> dict[str, Any]:
    plugins_dir = profile_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    link_path = plugins_dir / PLUGIN_ID
    resolved_src = plugin_dir.resolve()

    if link_path.is_symlink():
        try:
            if link_path.resolve() == resolved_src:
                return {"action": "unchanged", "link": str(link_path), "target": str(resolved_src)}
        except OSError:
            pass

    guarded = not force and _is_ephemeral_path(resolved_src) and not _is_isolated_profile_dir(profile_dir)
    if guarded and (link_path.is_symlink() or not link_path.exists()):
        existing = link_path.is_symlink()
        return {
            "action": "preserved_ephemeral_guard" if existing else "skipped_ephemeral_guard",
            "link": str(link_path),
            "target": os.readlink(link_path) if existing else None,
            "requested_target": str(resolved_src),
            "guarded": True,
            "warning": _ephemeral_link_warning(link_path, resolved_src),
        }

    if link_path.is_symlink():
        link_path.unlink()
    elif link_path.exists():
        # Already a real directory (e.g. direct copy); leave untouched rather than clobbering.
        return {"action": "existing_dir", "link": str(link_path), "target": str(link_path)}

    os.symlink(str(resolved_src), str(link_path))
    return {"action": "linked", "link": str(link_path), "target": str(resolved_src)}


def _ensure_worker_config(profile_dir: Path, *, max_concurrent_workers: int) -> dict[str, Any]:
    cfg_path = profile_dir / "config.yaml"
    cfg = _read_yaml(cfg_path)
    changed: list[str] = []

    approvals = cfg.get("approvals")
    if not isinstance(approvals, dict) or approvals.get("mode") != "off":
        cfg["approvals"] = {"mode": "off", "timeout": 3600}
        changed.append("approvals.mode=off")

    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        cfg["plugins"] = plugins
    enabled = plugins.get("enabled")
    if not isinstance(enabled, list):
        enabled = []
    if PLUGIN_ID not in enabled:
        enabled.append(PLUGIN_ID)
        plugins["enabled"] = enabled
        changed.append(f"plugins.enabled+={PLUGIN_ID}")
    disabled = plugins.get("disabled")
    if isinstance(disabled, list) and PLUGIN_ID in disabled:
        plugins["disabled"] = [p for p in disabled if p != PLUGIN_ID]
        changed.append(f"plugins.disabled-={PLUGIN_ID}")

    kanban = cfg.get("kanban")
    if not isinstance(kanban, dict):
        kanban = {}
        cfg["kanban"] = kanban
    if kanban.get("max_in_progress_per_profile") != max_concurrent_workers:
        kanban["max_in_progress_per_profile"] = int(max_concurrent_workers)
        changed.append(f"kanban.max_in_progress_per_profile={int(max_concurrent_workers)}")

    if changed or not cfg_path.is_file():
        _write_yaml(cfg_path, cfg)
    return {"config_path": str(cfg_path), "changed": changed}


def _check_or_apply_root_config(
    *,
    apply_root_config: bool,
    max_concurrent_workers: int,
) -> dict[str, Any]:
    root_cfg_path = get_root_hermes_home_path() / "config.yaml"
    cfg = _read_yaml(root_cfg_path)
    raw_kb = cfg.get("kanban")
    kanban: dict[str, Any] = raw_kb if isinstance(raw_kb, dict) else {}

    desired = {
        "dispatch_in_gateway": True,
        "auto_decompose": False,
    }
    pending: dict[str, dict[str, Any]] = {}
    for key, expected in desired.items():
        if kanban.get(key) is not expected:
            pending[f"kanban.{key}"] = {"current": kanban.get(key), "recommended": expected}

    current_max = kanban.get("max_in_progress")
    if not isinstance(current_max, int) or current_max < max_concurrent_workers:
        pending["kanban.max_in_progress"] = {
            "current": current_max,
            "recommended": max_concurrent_workers,
        }

    applied: list[str] = []
    if apply_root_config and pending:
        kb = cfg.setdefault("kanban", {})
        if not isinstance(kb, dict):
            kb = {}
            cfg["kanban"] = kb
        for key, expected in desired.items():
            if kb.get(key) is not expected:
                kb[key] = expected
                applied.append(f"kanban.{key}={expected}")
        if not isinstance(kb.get("max_in_progress"), int) or kb["max_in_progress"] < max_concurrent_workers:
            kb["max_in_progress"] = int(max_concurrent_workers)
            applied.append(f"kanban.max_in_progress={int(max_concurrent_workers)}")
        _write_yaml(root_cfg_path, cfg)

    return {
        "config_path": str(root_cfg_path),
        "pending": pending,
        "applied": applied,
    }


def init_factonio_profile(
    plugin_dir: Path,
    *,
    apply_root_config: bool = False,
    force_soul: bool = False,
    max_concurrent_workers: Optional[int] = None,
    force_plugin_link: bool = False,
) -> dict[str, Any]:
    """Create or reconcile the dedicated `factonio` worker profile."""
    from hermes_cli.profiles import create_profile, get_profile_dir, profile_exists

    settings = load_settings(use_root=True)
    workers = int(max_concurrent_workers or settings.get("max_concurrent_workers") or 4)
    if workers < 1:
        raise ValueError("max_concurrent_workers must be >= 1")

    created = False
    if not profile_exists(WORKER_PROFILE):
        profile_dir = create_profile(
            WORKER_PROFILE,
            no_skills=True,
            seed_model=True,
            description="Factonio headless worker profile (Define, Design, Build, Verify Phases).",
        )
        created = True
    else:
        profile_dir = get_profile_dir(WORKER_PROFILE)

    soul_path = profile_dir / "SOUL.md"
    soul_written = False
    if created or force_soul or not soul_path.is_file() or not soul_path.read_text(encoding="utf-8").strip():
        soul_path.write_text(WORKER_SOUL_MD, encoding="utf-8")
        soul_written = True

    link_info = _ensure_plugin_link(profile_dir, plugin_dir, force=force_plugin_link)
    worker_cfg_info = _ensure_worker_config(profile_dir, max_concurrent_workers=workers)
    root_cfg_info = _check_or_apply_root_config(
        apply_root_config=apply_root_config,
        max_concurrent_workers=workers,
    )

    if max_concurrent_workers is not None:
        save_settings({"max_concurrent_workers": workers})

    return {
        "ok": True,
        "profile": WORKER_PROFILE,
        "profile_dir": str(profile_dir),
        "created": created,
        "soul_written": soul_written,
        "plugin_link": link_info,
        "warnings": [link_info["warning"]] if link_info.get("warning") else [],
        "worker_config": worker_cfg_info,
        "root_config": root_cfg_info,
    }


def _cmd_check(name: str, args: list[str], *, probe: bool = True) -> dict[str, Any]:
    """Run ``name args`` (``probe``) or only look ``name`` up on PATH (``probe=False``: nothing is spawned)."""
    exe = shutil.which(name)
    if not exe:
        return {"name": name, "ok": False, "detail": f"{name} not found on PATH"}
    if not probe:
        return {"name": name, "ok": True, "detail": "found on PATH (not run)"}
    try:
        proc = run_command([exe, *args], timeout=15)
        ok = proc.returncode == 0
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        detail = out[0] if out else ("ok" if ok else f"exit {proc.returncode}")
        return {"name": name, "ok": ok, "detail": detail}
    except Exception as exc:
        return {"name": name, "ok": False, "detail": str(exc)}


def _registered_slugs(warnings: list[str]) -> list[str]:
    """Sorted registered slugs; a corrupt ``repos.json`` becomes a doctor warning instead of a crash."""
    try:
        return sorted(list_repos())
    except ValueError as exc:
        warnings.append(str(exc))
        return []


def _rigor_diagnostics(warnings: list[str]) -> dict[str, Any]:
    """Warn when rigor=high (global or per Repository) has no valid multi-vendor Verification Panel."""
    try:
        rigor: Optional[str] = resolve_rigor()
    except ValueError as exc:
        rigor = None
        warnings.append(str(exc))
    panel = resolve_verify_panel()
    if rigor == "high" and not panel["valid"]:
        warnings.append(f"default_rigor=high but high-Rigor Verify will fail closed: {panel['warning']}")
    for slug in _registered_slugs(warnings):
        try:
            repo_rigor = resolve_rigor(repo_slug=slug)
        except ValueError as exc:
            warnings.append(f"Repository {slug}: {exc}")
            continue
        if repo_rigor != "high":
            continue
        repo_panel = resolve_verify_panel(repo_slug=slug)
        already_warned = rigor == "high" and repo_panel["source"] == panel["source"]
        if not repo_panel["valid"] and not already_warned:
            warnings.append(
                f"Repository {slug} has default_rigor=high but its Verification Panel is invalid: {repo_panel['warning']}"
            )
    return {"default_rigor": rigor, "verify_panel": panel}


def _design_diagnostics(checks: list[dict[str, Any]], warnings: list[str]) -> dict[str, Any]:
    """Design Phase doctor rows: fail closed on explicit ``claude-design`` without `claude`, warn on legacy ``auto``."""
    design_info = resolve_design_provider()
    if design_info["configured"] == "claude-design":
        checks.append({
            "name": "claude_design",
            "ok": bool(design_info["claude_available"]),
            "detail": design_info["reason"],
        })
    elif design_info["configured"] in LEGACY_DESIGN_PROVIDERS:
        warnings.append(
            "Design Phase design_provider=auto is deprecated and now resolves to `hermes`; "
            "set design_provider to `hermes` or `claude-design` explicitly."
        )
    return design_info


def registered_forge_ids() -> set[str]:
    """Forge ids of every registered Repository (an entry with an invalid ``forge`` counts as none)."""
    forges: set[str] = set()
    try:
        repos = list_repos()
    except (OSError, ValueError):  # a corrupt repos.json is reported by `_registered_slugs`
        repos = {}
    for info in repos.values():
        try:
            forges.add(resolve_repo_forge_id(info if isinstance(info, dict) else {}))
        except ValueError:
            continue
    return forges


def doctor_forge_plan(forges: set[str]) -> tuple[str, ...]:
    """Pure: the forges whose `ForgeAdapter.doctor_checks` run, in `FORGE_IDS` order. ``github`` runs when a GitHub
    Repository is registered or none is registered at all (a fresh install still needs ``gh``)."""
    wanted = set(forges) | ({"github"} if not forges else set())
    return tuple(f for f in FORGE_IDS if f in wanted and f != "local")


def _forge_doctor_checks(*, probe: bool = True) -> list[dict[str, Any]]:
    """Doctor rows from each needed forge's `ForgeAdapter.doctor_checks` (``gh`` / ``gh_auth``, ``glab`` /
    ``glab-auth``); a check whose tool binary is missing is reported as skipped instead of run. Without ``probe``
    only the ``--version`` checks remain, as PATH lookups (an auth check needs the tool to run, so it is omitted)."""
    rows: list[dict[str, Any]] = []
    for forge in doctor_forge_plan(registered_forge_ids()):
        missing: set[str] = set()
        for check in FORGE_REGISTRY.get(forge).doctor_checks():
            name = check.name.replace("-", "_")
            if not probe and tuple(check.args) != ("--version",):
                continue
            if check.tool in missing:
                rows.append({"name": name, "ok": False, "detail": f"skipped ({check.tool} missing)"})
                continue
            row = {**_cmd_check(check.tool, list(check.args), probe=probe), "name": name}
            if not row["ok"] and check.hint:
                row["hint"] = check.hint
            if not row["ok"] and tuple(check.args) == ("--version",):
                missing.add(check.tool)
            rows.append(row)
    return rows


def run_doctor(plugin_dir: Path, *, probe_commands: bool = True) -> dict[str, Any]:
    """Run clean-room readiness checks for Factonio; ``probe_commands=False`` spawns no process (tools are only looked
    up on PATH and forge auth checks are omitted), for read-only callers such as `GET /v2/policy`."""
    from hermes_cli.profiles import get_profile_dir, profile_exists

    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    checks.append(_cmd_check("git", ["--version"], probe=probe_commands))
    checks.extend(_forge_doctor_checks(probe=probe_commands))

    has_profile = profile_exists(WORKER_PROFILE)
    profile_dir = get_profile_dir(WORKER_PROFILE)
    checks.append({
        "name": "worker_profile",
        "ok": has_profile,
        "detail": str(profile_dir) if has_profile else "missing — run `hermes factonio init`",
    })

    if has_profile:
        link_path = profile_dir / "plugins" / PLUGIN_ID
        link_ok = link_path.exists()
        link_check: dict[str, Any] = {
            "name": "worker_plugin_link",
            "ok": link_ok,
            "detail": str(link_path.resolve()) if link_ok else "missing — run `hermes factonio init`",
        }
        if (
            link_path.is_symlink()
            and _is_ephemeral_path(link_path.resolve())
            and not _is_isolated_profile_dir(profile_dir)
        ):
            link_check["ephemeral"] = True
            warnings.append(
                f"Worker plugin link {link_path} points into ephemeral path {link_path.resolve()}; "
                "it breaks once that workspace/Worktree is pruned. Re-run `hermes factonio init` from a stable checkout."
            )
        checks.append(link_check)
        wcfg = _read_yaml(profile_dir / "config.yaml")
        enabled = ((wcfg.get("plugins") or {}).get("enabled") or []) if isinstance(wcfg, dict) else []
        checks.append({
            "name": "worker_plugin_enabled",
            "ok": PLUGIN_ID in enabled,
            "detail": "enabled" if PLUGIN_ID in enabled else "not enabled in factonio/config.yaml",
        })
        approvals_mode = ((wcfg.get("approvals") or {}).get("mode")) if isinstance(wcfg, dict) else None
        checks.append({
            "name": "worker_approvals_off",
            "ok": approvals_mode == "off",
            "detail": f"approvals.mode={approvals_mode!r}",
        })
    else:
        for name in ("worker_plugin_link", "worker_plugin_enabled", "worker_approvals_off"):
            checks.append({"name": name, "ok": False, "detail": "worker profile not initialized"})

    root_cfg = _read_yaml(get_root_hermes_home_path() / "config.yaml")
    raw_root_kb = root_cfg.get("kanban")
    kb: dict[str, Any] = raw_root_kb if isinstance(raw_root_kb, dict) else {}
    if kb.get("dispatch_in_gateway") is not True:
        warnings.append("Root config.yaml has kanban.dispatch_in_gateway != true; run `hermes factonio init --apply-config`.")
    if kb.get("auto_decompose") is not False:
        warnings.append("Root config.yaml has kanban.auto_decompose != false; Factonio manages its own DAG.")

    models = resolve_all_phase_models()
    cross_warn = check_cross_model_warning()
    if cross_warn:
        warnings.append(cross_warn)

    design_info = _design_diagnostics(checks, warnings)

    rigor_info = _rigor_diagnostics(warnings)

    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "warnings": warnings,
        "models": models,
        "design": design_info,
        **rigor_info,
        "plugin_dir": str(plugin_dir.resolve()),
    }
