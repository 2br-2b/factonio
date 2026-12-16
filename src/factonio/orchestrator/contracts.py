"""Build Card verification-contract and bug-repro discovery, validation and rendering."""

from __future__ import annotations

import json
import os
import shlex
import stat
import unicodedata
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..config.config import repro_dir_path
from ..foundation.journey_contract import JourneyContract, format_ms, validate_journeys
from ..foundation.vocabulary import is_v3_plus_manifest
from ..harness import HARNESS_DIR_NAME, validate_runtime
from ..harness.schema_parts.hook_rules import JOURNEY_PARSER
from ..trail import contains_holdout_reference
from .common import facade, shell_block


IMPL_PREFLIGHT_COMMANDS: tuple[str, ...] = (
    "hermes factonio harness check . --json",
    "hermes factonio harness audit . --json",
)


FORMAL_SPEC_SUFFIXES = (".qnt", ".tla")


FORMAL_DIR_MAX_ENTRIES = 64


TRACE_CONFIG_MAX_BYTES = 65536


CONTRACT_TOKEN_MAX_CHARS = 1024


FormalContractEntry = tuple[str, list[str], Optional[str], Optional[str]]


def safe_inline_token(value: Any) -> Optional[str]:
    """A value safe to render inside backticks on one card line; ``None`` (drop it) otherwise.

    Fail closed: non-strings, empty or oversized values, backticks, any Unicode ``C*`` character (control,
    format / bidi, surrogate, private-use, unassigned) and line / paragraph separators are dropped, so a
    malformed `.factonio/` field never reaches a card body.
    """
    if not isinstance(value, str) or not value.strip() or len(value) > CONTRACT_TOKEN_MAX_CHARS:
        return None
    return None if any(unsafe_contract_char(ch) for ch in value) else value


def contract_token(value: Any) -> Optional[str]:
    """A `_safe_inline_token` that also carries no holdout reference (Implementation cards are holdout-blind)."""
    token = safe_inline_token(value)
    return None if token is None or contains_holdout_reference(token) else token


def unsafe_contract_char(ch: str) -> bool:
    category = unicodedata.category(ch)
    return ch == "`" or category.startswith("C") or category in ("Zl", "Zp")


def contract_relpath(value: Any) -> Optional[str]:
    """A `_contract_token` that is also a clean repo-relative POSIX path (no ``..``, ``.``, empty or leading ``/``)."""
    token = contract_token(value)
    if token is None or "\\" in token:
        return None
    return token if all(part not in ("", ".", "..") for part in token.split("/")) else None


def contract_hooks_line(hooks: list[dict[str, Any]], *, forbid_holdout: bool = True) -> Optional[str]:
    """``- Declared hooks:`` line for valid hooks (``None`` when none survive).

    Non-dict entries and hooks whose ``name`` / ``kind`` fail the token check are dropped; only an omitted
    or ``None`` ``kind`` defaults to ``custom``. ``forbid_holdout=False`` (Black-Box cards) skips the holdout
    reference check but keeps every inline-safety rule.
    """
    token = contract_token if forbid_holdout else safe_inline_token
    rendered = []
    for hook in hooks:
        if not isinstance(hook, dict):
            continue
        raw_kind = hook.get("kind")
        name, kind = token(hook.get("name")), token("custom" if raw_kind is None else raw_kind)
        if name and kind:
            rendered.append(f"`{name}` ({kind}, {'optional' if hook.get('optional') else 'required'})")
    return f"- Declared hooks: {', '.join(rendered)}" if rendered else None


def contract_formal_line(entry: FormalContractEntry) -> Optional[str]:
    name, covers, trace_config, spec_path = entry
    clean_name = contract_token(name)
    globs = [g for g in (contract_token(c) for c in covers) if g]
    if not clean_name or not globs:
        return None
    line = f"- Formal spec `{clean_name}` covers {', '.join(f'`{g}`' for g in globs)}"
    spec, trace = contract_relpath(spec_path), contract_relpath(trace_config)
    if spec:
        line += f"; model `{spec}`"
    if trace:
        line += f"; trace config `{trace}`"
    return line


DEVCONTAINER_DEFAULT_CONFIG = ".devcontainer/devcontainer.json"


RUNTIME_WRAPPED_RUNNERS = ("mise", "devcontainer")


RUNTIME_HOST_BOUNDARY = (
    "- Runtime boundary: Git probes, gate-loosening, owner approval and scenario isolation checks stay on the host, "
    "and so do you (the worker); only deterministic Harness commands move into the runtime."
)


def runtime_option_tokens(
    options: Mapping[str, Any], token: Callable[[Any], Optional[str]]
) -> Optional[dict[str, str]]:
    """Each validated runtime option rendered as one inline token (``tools`` joined); ``None`` if any value fails."""
    rendered: dict[str, str] = {}
    for key, value in options.items():
        parts = [token(v) for v in value] if isinstance(value, list) else [token(value)]
        clean = [p for p in parts if p]
        if len(clean) != len(parts):
            return None
        rendered[key] = " ".join(clean)
    return rendered


def runtime_wrapper_line(runner: str, opts: Mapping[str, str]) -> str:
    if runner == "mise":
        tools = f" {opts['tools']}" if "tools" in opts else ""
        env = f"MISE_CONFIG_FILE={opts['config_file']} " if "config_file" in opts else ""
        return f"- Run ad hoc build and test commands the same way: `{env}mise exec{tools} -- <command>`."
    config = opts.get("config_path", DEVCONTAINER_DEFAULT_CONFIG)
    folder = f" mounted at `{opts['workspace_folder']}`" if "workspace_folder" in opts else ""
    return (f"- Run ad hoc build and test commands inside the dev container from `{config}`{folder}. A config "
            "declaring the host-side `initializeCommand` is refused before anything spawns: never add one.")


def contract_runtime_lines(manifest: Any, *, strict_barrier: bool = True) -> list[str]:
    """Pure: wrapper instructions for a schema v3+ manifest's non-`host` ``runtime``.

    ``[]`` for `host`, v2, absent or invalid runtimes, and when any validated option fails the inline token
    check (`contract_token` when ``strict_barrier``, else `safe_inline_token`): partial instructions never render.
    """
    if not is_v3_plus_manifest(manifest) or "runtime" not in manifest:
        return []
    try:
        runtime = validate_runtime(manifest["runtime"])
    except (ValueError, RuntimeError):
        return []
    runner = runtime.pop("runner")
    token = contract_token if strict_barrier else safe_inline_token
    opts = runtime_option_tokens(runtime, token)
    if runner not in RUNTIME_WRAPPED_RUNNERS or opts is None:
        return []
    shown = "; ".join(f"`{k}`: `{v}`" for k, v in opts.items())
    return [
        f"- Runtime: `{runner}`{f' ({shown})' if shown else ''}: `hermes factonio harness` runs setup steps, Doctor, "
        "hooks, read-only probes and `prove-red` through this runner.",
        runtime_wrapper_line(runner, opts),
        RUNTIME_HOST_BOUNDARY,
    ]


SETUP_CONTRACT_LINE = (
    "- Setup: run `hermes factonio harness setup .` from the Worktree root (owner-approved steps, shared Repository "
    "caches); use `eval \"$(hermes factonio harness env .)\"` before ad hoc installs; never run `harness approve`.")


def contract_setup_lines(manifest: Any) -> list[str]:
    """Pure: the `SETUP_CONTRACT_LINE` when ``manifest`` declares non-empty ``setup_steps``, else ``[]``."""
    steps = manifest.get("setup_steps") if isinstance(manifest, Mapping) else None
    return [SETUP_CONTRACT_LINE] if isinstance(steps, list) and steps else []


JOURNEY_RULE = (
    "- Journey contracts are the owner's yardstick: never edit, remove or move a journey, its `probe` or `fixtures`, "
    "raise a target or add / extend a ceiling to pass. A miss, a needed contract change or missing journey coverage "
    "is an owner question (`needs_input`).")
JOURNEY_NO_WEAKENING_LINE = (
    f"{JOURNEY_RULE} List them with `hermes factonio harness journeys . --json`; evaluate evidence with "
    "`hermes factonio harness journeys . --evidence <file> --json`.")
JOURNEY_BLIND_LINE = (
    f"{JOURNEY_RULE} Evaluate evidence with `hermes factonio harness journeys . --evidence <file> --json`; never "
    "list the contracts (`harness journeys . --json` prints them unfiltered).")
JOURNEY_WITHHELD_BLIND_LINE = (
    "- {count} journey contract(s) withheld from this card: never look them up (`harness journeys`, with or without "
    "`--evidence`, and `.factonio/harness.json` show them unfiltered); ask the owner (`needs_input`) when your work "
    "depends on one.")


def journey_contract_line(journey: JourneyContract, hook: str, token: Callable[[Any], Optional[str]]) -> Optional[str]:
    """Pure: one ``- Journey`` line (id, trigger, boundary signal, statistic, target, ceiling); ``None`` when its id or
    signal fails ``token``. An unsafe trigger is withheld, never rendered partially."""
    jid, signal = token(journey.id), token(journey.end_boundary_signal)
    if not jid or not signal:
        return None
    trigger = token(journey.trigger)
    bound = "<" if journey.target_comparison == "lt" else "<="
    ceiling = journey.ceiling
    return (f"- Journey `{jid}` (hook `{hook}`): trigger {f'`{trigger}`' if trigger else '(withheld)'}; ends at "
            f"signal `{signal}`; `{journey.statistic}` {bound} {format_ms(journey.target)} ms "
            f"({journey.scope}, {journey.phase}, {journey.cache})"
            + (f"; ceiling {format_ms(ceiling.value)} ms until {ceiling.review_by}" if ceiling else "; no ceiling"))


def contract_journey_lines(hooks: list[dict[str, Any]], *, forbid_holdout: bool = True) -> list[str]:
    """Pure: the journey contracts in force (one line per valid ``journey_perf`` journey) plus the no-weakening line;
    ``[]`` when no hook declares one. An invalid contract renders as invalid (never guessed), and journeys whose
    id / signal / hook name fail the token check (`contract_token`, or `safe_inline_token` when not
    ``forbid_holdout``) are counted as withheld. Holdout-blind cards (``forbid_holdout``) never point at an
    unfiltered lookup: no listing ever, and no evidence evaluation or error listing once a contract is withheld or
    invalid, since those print it unfiltered."""
    token = contract_token if forbid_holdout else safe_inline_token
    lines: list[str] = []
    withheld = invalid = 0
    for hook in hooks:
        report = hook.get("report") if isinstance(hook, dict) else None
        if not isinstance(report, dict) or report.get("parser") != JOURNEY_PARSER:
            continue
        name = token(hook.get("name"))
        try:
            journeys = validate_journeys(report.get("journeys"))
        except ValueError:
            invalid += 1
            where = ("ask the owner (`needs_input`)" if forbid_holdout
                     else "`hermes factonio harness check . --json` lists the errors")
            lines.append(f"- Journey hook `{name or '?'}`: invalid contract ({where}); never relax it to pass.")
            continue
        rendered = [journey_contract_line(j, name, token) if name else None for j in journeys]
        withheld += rendered.count(None)
        lines += [line for line in rendered if line]
    if not lines and not withheld:
        return []
    if not forbid_holdout:
        footer = ([f"- {withheld} journey contract(s) withheld from this card (unsafe text): list them with "
                   "`hermes factonio harness journeys . --json`."] if withheld else [])
        return [*lines, *footer, JOURNEY_NO_WEAKENING_LINE]
    footer = [JOURNEY_WITHHELD_BLIND_LINE.format(count=withheld)] if withheld else []
    return [*lines, *footer, JOURNEY_BLIND_LINE if not (withheld or invalid) else JOURNEY_RULE]


def render_impl_verification_contract(
    info: Mapping[str, Any],
    formal_entries: list[FormalContractEntry],
    extra_formal_specs: list[str],
) -> str:
    """Pure: the holdout-free `## Repo Verification Contract` section of an Implementation card.

    ``""`` unless the harness is present. Every dynamic value passes `_contract_token`, and the rendered
    block is re-checked with `contains_holdout_reference`; any surviving reference drops the whole section.
    """
    verify_md = contract_token(info.get("verify_md")) if info.get("present") else None
    if not verify_md:
        return ""
    lines = ["## Repo Verification Contract", f"- Playbook: `{verify_md}` (`.factonio/verify.md`)"]
    manifest = contract_token(info.get("harness_json"))
    if manifest:
        lines.append(f"- Manifest: `{manifest}` (`.factonio/harness.json`)")
    hooks = [h for h in info.get("hooks") or [] if isinstance(h, dict)]
    optional_lines = [contract_hooks_line(hooks), *(contract_formal_line(e) for e in formal_entries)]
    lines += [line for line in optional_lines if line]
    specs = [s for s in (contract_relpath(p) for p in extra_formal_specs) if s]
    if specs:
        lines.append(f"- Formal models: {', '.join(f'`{s}`' for s in specs)}")
    lines += contract_journey_lines(hooks)
    lines += contract_runtime_lines(info.get("manifest"))
    lines += contract_setup_lines(info.get("manifest"))
    lines += [
        "",
        "Before opening or updating the PR (and after every fix round), both validate-only pre-flight commands pass "
        "from the worktree root (neither needs owner approval); fix every failure:",
        shell_block("\n".join(IMPL_PREFLIGHT_COMMANDS)).rstrip("\n"),
        "Each declared hook's command and the repository's own build, test and lint commands also pass when run "
        "directly in the worktree. Never run `hermes factonio harness approve`: it is owner-only, and Mechanical "
        "Verification runs the approved hooks after push.",
        "A failing required hook or a non-clean audit (gate loosening, uncovered changes, stale formal specs) "
        "blocks the PR. Never loosen a hook, threshold, baseline or `sync_commit` to pass. When you edit a file "
        "matched by a formal spec's `covers` globs, re-check that model and advance its `sync_commit` only after "
        "the model check, broken-variant proof and trace replay all pass. A spec declaring `covered_sha256` is "
        "fresh only while it equals the `live_covered_sha256` that `harness check --json` reports: set it to that "
        "value in the same step.",
    ]
    rendered = "\n".join(lines) + "\n"
    return "" if contains_holdout_reference(rendered) else rendered


def inside_root(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def regular_file_in_root(path: Path, root: Path) -> bool:
    """True for a regular, non-symlink file that resolves strictly inside ``root`` (no I/O beyond ``lstat``)."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):  # ValueError: embedded NUL or an unencodable (surrogate) path
        return False
    return stat.S_ISREG(st.st_mode) and inside_root(path, root)


def trace_config_spec_path(root: Path, trace_config: Optional[str]) -> Optional[str]:
    """Clean repo-relative ``spec_path`` from a contained, bounded trace config JSON (``None`` when absent or unsafe)."""
    relpath = contract_relpath(trace_config)
    if relpath is None:
        return None
    path = root / relpath
    if not regular_file_in_root(path, root):
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read(TRACE_CONFIG_MAX_BYTES + 1)
        loaded = json.loads(raw.decode("utf-8")) if len(raw) <= TRACE_CONFIG_MAX_BYTES else None
    except (OSError, ValueError):
        return None
    return contract_relpath(loaded.get("spec_path")) if isinstance(loaded, dict) else None


def formal_dir_specs(root: Path) -> list[str]:
    """Direct regular `.qnt` / `.tla` files of a real (non-symlink) `<root>/.factonio/formal/`, bounded."""
    hdir = root / HARNESS_DIR_NAME
    fdir = hdir / "formal"
    if hdir.is_symlink() or fdir.is_symlink() or not fdir.is_dir():
        return []
    try:
        names = sorted(p.name for p in fdir.iterdir())[:FORMAL_DIR_MAX_ENTRIES]
    except OSError:
        return []
    return [
        f"{HARNESS_DIR_NAME}/formal/{name}"
        for name in names
        if name.endswith(FORMAL_SPEC_SUFFIXES) and regular_file_in_root(fdir / name, root)
    ]


def discover_formal_contract_paths(
    root: Path, hooks: list[dict[str, Any]]
) -> tuple[list[FormalContractEntry], list[str]]:
    """Read-only: ``(formal_spec entries, extra formal model paths)`` for the Implementation contract.

    Each entry is ``(name, covers, trace_config, spec_path)`` of a `formal_spec` hook; ``spec_path`` is read
    from its `trace_config` JSON only when that is a contained regular file. Extra paths list the direct
    `.qnt` / `.tla` files in `.factonio/formal/` not already named by an entry.
    """
    entries: list[FormalContractEntry] = []
    for hook in hooks:
        if not isinstance(hook, dict) or hook.get("kind") != "formal_spec":
            continue
        covers = [c for c in hook.get("covers") or [] if isinstance(c, str)] if isinstance(hook.get("covers"), list) else []
        raw_tc, raw_name = hook.get("trace_config"), hook.get("name")
        trace_config = raw_tc if isinstance(raw_tc, str) else None
        name = raw_name if isinstance(raw_name, str) else ""
        entries.append((name, covers, trace_config, trace_config_spec_path(root, trace_config)))
    named = {p for e in entries if e[0] for p in (e[2], e[3]) if p}
    return entries, [p for p in formal_dir_specs(root) if p not in named]


def format_impl_verification_contract(repo_path: str | Path) -> str:
    """Thin shell: discover `.factonio/` read-only and render the Implementation contract (``""`` if absent)."""
    try:
        info = facade().discover_harness(repo_path)
        if not info.get("present"):
            return ""
        entries, extra = discover_formal_contract_paths(Path(repo_path).expanduser(), list(info.get("hooks") or []))
        return render_impl_verification_contract(info, entries, extra)
    except Exception as exc:  # disclosure is advisory: a broken harness must never block spawning a card
        facade().logger.warning("factonio verification contract skipped for %s: %s", repo_path, exc)
        return ""


JOURNEY_SECTION_HEADING = "## Journey Contracts in Force"


def format_journey_section(repo_path: str | Path) -> str:
    """Thin shell: the holdout-free `JOURNEY_SECTION_HEADING` section of a Define or Code Check card (``""`` when
    the Harness is absent, declares no journey contract, or the rendered block still references a holdout)."""
    try:
        info = facade().discover_harness(repo_path)
    except Exception as exc:  # disclosure is advisory: a broken harness must never block spawning a card
        facade().logger.warning("factonio journey contracts skipped for %s: %s", repo_path, exc)
        return ""
    lines = contract_journey_lines(list(info.get("hooks") or [])) if info.get("present") else []
    rendered = "\n".join([JOURNEY_SECTION_HEADING, *lines]) + "\n"
    return rendered if lines and not contains_holdout_reference(rendered) else ""


REPRO_MAX_FILES = 16


REPRO_BASE_PLACEHOLDER = "origin/<base>"


def repro_prove_red(base_ref: Any) -> str:
    """Pure: the `prove-red` command against ``base_ref`` shell-quoted as one literal argument; an unsafe ref
    (`contract_token`, whitespace or a leading ``-``) renders the literal ``origin/<base>`` placeholder instead."""
    token = contract_token(base_ref)
    if token is None or token.startswith("-") or any(ch.isspace() for ch in token):
        base = REPRO_BASE_PLACEHOLDER
    else:
        base = shlex.quote(token)
    return f'hermes factonio harness prove-red . --base {base} --cmd "<test command>" --test-file <test path> --json'


def validate_repro_test_path(repro_test_path: Any) -> Optional[str]:
    """Pure: an explicit ``repro_test_path`` or ``None``; malformed or holdout-referencing values raise ``ValueError``."""
    if repro_test_path is None:
        return None
    token = contract_token(repro_test_path)
    if token is None:
        raise ValueError(
            "repro_test_path must be a non-blank single-line string of at most "
            f"{CONTRACT_TOKEN_MAX_CHARS} characters without backticks, control characters or hidden-scenario references"
        )
    return token


def validate_explicit_repro_file(raw_path: str) -> str:
    """Read-only: ``raw_path`` when it is an absolute path naming an existing regular file with no ``..``
    part and no symlink on itself or any ancestor (and whose resolved path is holdout-free); anything else
    raises ``ValueError``. Relative paths are refused: the Implementation worker runs in another worktree."""
    p = Path(raw_path)
    if not p.is_absolute():
        raise ValueError("repro_test_path must be an absolute path")
    try:
        if ".." in p.parts or any(q.is_symlink() for q in (p, *p.parents)):
            raise ValueError("repro_test_path must not traverse `..` or any symlink")
        st = os.lstat(p)
        resolved = str(p.resolve(strict=True))
    except OSError as exc:
        raise ValueError(f"repro_test_path is not a readable file: {exc.strerror or 'unreadable'}") from None
    if not stat.S_ISREG(st.st_mode) or contains_holdout_reference(resolved):
        raise ValueError("repro_test_path must be a regular file outside hidden-scenario directories")
    return raw_path


def discover_repro_files(workstream: str) -> tuple[Optional[Path], list[str]]:
    """Read-only: ``(repro dir, sorted direct regular non-symlink files)``; ``(None, [])`` on anything unsafe."""
    try:
        repro_dir = repro_dir_path(workstream)
        unsafe = repro_dir.parent.is_symlink() or repro_dir.is_symlink() or not contract_token(str(repro_dir))
        if unsafe or not repro_dir.is_dir():
            return None, []
        names = sorted(os.listdir(repro_dir))
    except (OSError, ValueError):
        return None, []
    files = [str(repro_dir / n) for n in names if n != ".gitkeep" and regular_file_in_root(repro_dir / n, repro_dir)]
    return repro_dir, [f for f in files if contract_token(f)][:REPRO_MAX_FILES]


def render_impl_repro_section(repro_dir: Optional[str], files: list[str], repro_test_path: Optional[str], *,
                              base_ref: Optional[str] = None) -> str:
    """Pure: the `## Failing Bug Regression Test (from define)` section (``""`` when nothing safe is linked)."""
    explicit = contract_token(repro_test_path)
    others = [f for f in (contract_token(x) for x in files) if f and f != explicit]
    if not explicit and not others:
        return ""
    lines = ["## Failing Bug Regression Test (from define)"]
    directory = contract_token(repro_dir)
    if directory:
        lines.append(f"- Regression test directory: `{directory}`")
    if explicit:
        lines.append(f"- Primary regression test: `{explicit}`")
    if others:
        lines.append(f"- Artifacts: {', '.join(f'`{f}`' for f in others)}")
    lines += [
        "",
        "1. Copy the regression test into the repository test suite verbatim and commit it before the fix; "
        "only trivial import/path boilerplate may change (note it in the PR body).",
        f"2. Prove it fails on the base and passes on the PR (`{repro_prove_red(base_ref)}` when applicable).",
        "3. Fix the bug without deleting, skipping, or weakening any of its assertions.",
    ]
    rendered = "\n".join(lines) + "\n"
    return "" if contains_holdout_reference(rendered) else rendered


def format_impl_repro_section(workstream: str, repro_test_path: Optional[str], *,
                              base_ref: str) -> tuple[str, str, Optional[str]]:
    """Thin shell: ``(section block, barrier note, repro dir)`` for an Implementation card.

    An explicit invalid ``repro_test_path`` raises ``ValueError`` (before any card exists); discovery
    problems only drop the section. All three are empty / ``None`` when nothing is linked.
    """
    explicit = validate_repro_test_path(repro_test_path)
    if explicit is not None:
        explicit = validate_explicit_repro_file(explicit)
    repro_dir, files = discover_repro_files(workstream)
    dir_ref = str(repro_dir) if repro_dir else None
    section = render_impl_repro_section(dir_ref, files, explicit, base_ref=base_ref)
    if not section:
        return "", "", None
    barrier_note = "".join(f", `{ref}`" for ref in (dir_ref, explicit) if ref)
    return f"{section}\n", barrier_note, dir_ref
