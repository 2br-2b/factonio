"""Information Barrier audit: phase vocabulary and shell / argv command checks."""

from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex
from typing import Any, Callable, Mapping, Optional

from ..foundation.vocabulary import CARD_PHASE_ALIASES


PHASES: tuple[str, ...] = (
    "define", "design", "build", "verify-code", "verify-behavior", "verify-formal", "verify-specialist", "orchestrator",
    "onboard", "assess",
)

# Canonical (`build`, `verify-code`, `verify-behavior`) and legacy spellings share one alias table onto `PHASES`.
_PHASE_ALIASES = CARD_PHASE_ALIASES
HOLDOUT_PHASES = frozenset({"build", "design", "verify-code", "verify-formal", "verify-specialist", "onboard", "assess"})


def normalize_phase(phase: Any) -> str:
    """Canonical or legacy phase name -> its `PHASES` key; ``ValueError`` on non-strings or unknown names."""
    if not isinstance(phase, str):
        raise ValueError(f"phase must be a string; got {type(phase).__name__}")
    norm = phase.strip().lower()
    norm = _PHASE_ALIASES.get(norm, norm)
    if norm not in PHASES:
        raise ValueError(f"unknown phase {phase!r}; expected one of {', '.join(PHASES)}")
    return norm



Finding = tuple[str, Optional[str], str]  # (rule, path or None, reason)


# Bucket 1 helpers: lexical path checks ---------------------------------------------------

_BB_DIRS = frozenset({".factonio", "holdout", "design", "docs"})
_BB_RUN_DIRS = frozenset({".factonio", "holdout", "design"})
_BB_NAME_RE = re.compile(
    r"(?:readme|changelog|license)(?:\.(?:md|rst|txt))?|pyproject\.toml|package\.json|makefile|(?:spec|acceptance)\.md",
    re.IGNORECASE,
)
_RUN_SUFFIX_RE = re.compile(r"/runs/[^/]+/(.+)$")
_SEG_SPLIT_RE = re.compile(r"[/\\:=.{},@]+")
V4A_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)


def _norm_path(path: str) -> str:
    """Lexically normalize a path (``\\`` -> ``/``, collapse ``.`` / ``..``) without touching disk."""
    p = str(path).strip().strip("\"'").replace("\\", "/")
    return posixpath.normpath(p) if p else ""


def _holdout_segment(seg: str) -> bool:
    s = seg.lower()
    if s == "holdout":
        return True
    # A glob segment such as `hold*` may expand to `holdout`; bare `*` / `**` never name it.
    return any(c in s for c in "*?[") and bool(s.strip("*")) and fnmatch.fnmatchcase("holdout", s)


def holdout_path(value: str) -> bool:
    """True when a raw or normalized path/glob has a `holdout` segment (negated `!globs` excluded)."""
    raw = str(value).strip().strip("\"'")
    if not raw or raw.startswith("!"):
        return False
    return any(_holdout_segment(s) for s in (*_SEG_SPLIT_RE.split(raw), *_SEG_SPLIT_RE.split(_norm_path(raw))))


def bb_readable(path: str, *, root: bool = False) -> bool:
    """A black-box-readable doc/harness/holdout/design path (``root``: the bare directory too)."""
    norm = _norm_path(path)
    if not norm or norm in (".", "..", "/") or norm.startswith(("../", "~")):
        return False
    if norm.startswith("/") or re.match(r"[A-Za-z]:/", norm):
        m = _RUN_SUFFIX_RE.search(norm)
        if not m:
            return False
        parts = m.group(1).split("/")
        return m.group(1) in ("spec.md", "acceptance.md") or (parts[0] in _BB_RUN_DIRS and (len(parts) > 1 or root))
    parts = norm.split("/")
    if parts[0] in _BB_DIRS:
        return len(parts) > 1 or root
    return len(parts) == 1 and bool(_BB_NAME_RE.fullmatch(parts[0]))


def scratch_path(path: str) -> bool:
    norm = _norm_path(path)
    return norm.startswith("/tmp/") or "/scratch/" in norm + "/"


_DIFFY_RE = re.compile(r"\b(?:diff|show|difftool|format-patch)\b|\blog\b.*\s(?:-p|--patch|-u)\b")


def fail(canon: str, text: str, reason: str, path: Optional[str] = None) -> Finding:
    """The phase's fail-closed finding for an action that cannot be shown safe."""
    if canon == "verify-behavior":
        rule = "diff_inspection" if _DIFFY_RE.search(text) else "source_read"
    else:
        rule = "holdout_access"
    return (rule, path, f"fail_closed: {reason}")



# Bucket 2: `terminal` shell commands ----------------------------------------------------

_SHELL_OPERATORS = frozenset(";&|<>(){}")


def _is_pwd(cmd: str, i: int) -> bool:
    nxt = cmd[i + 4:i + 5]
    return cmd.startswith("$PWD", i) and not (nxt.isalnum() or nxt == "_")


def _shell_quote_step(ch: str, quote: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(reject reason, new quote state)`` for a plain character outside single quotes."""
    if quote == '"':
        return None, None if ch == '"' else quote
    if ch in "'\"":
        return None, ch
    if ch in _SHELL_OPERATORS:
        return f"shell operator {ch!r}", quote
    return None, quote


def _shell_char_reject(cmd: str, i: int, quote: Optional[str]) -> tuple[Optional[str], int, Optional[str]]:
    """``(reject reason, next index, new quote state)`` for ``cmd[i]`` outside single quotes."""
    ch = cmd[i]
    if ch == "\\":
        if cmd[i + 1:i + 2] in ("\n", "\r"):
            return "line continuation", i, quote
        return None, i + 2, quote
    if ch == "$":
        if not _is_pwd(cmd, i):
            return "`$` expansion", i, quote
        return None, i + 4, quote
    if ch in "`\n\r":
        return f"shell control character {ch!r}", i, quote
    reason, quote = _shell_quote_step(ch, quote)
    return reason, i + 1, quote


def _shell_reject_reason(cmd: str) -> Optional[str]:
    """Why ``cmd`` is not one simple command: unquoted operators, newlines, backticks or
    `$` expansions (other than exact `$PWD`) outside single quotes."""
    quote: Optional[str] = None
    i = 0
    while i < len(cmd):
        if quote == "'":
            quote = None if cmd[i] == "'" else quote
            i += 1
            continue
        reason, i, quote = _shell_char_reject(cmd, i, quote)
        if reason:
            return reason
    return None


def _holdout_args(args: list[str], canon: str) -> list[Finding]:
    if canon not in HOLDOUT_PHASES:
        return []
    return [("holdout_access", a, "holdout path operand") for a in args if holdout_path(a)]


_GIT_BB_SAFE = frozenset({"status", "rev-parse", "branch", "rev-list", "merge-base", "remote"})
_GIT_WORK = frozenset({"status", "diff", "show", "log", "commit", "add", "checkout", "switch", "branch",
                       "rev-parse", "merge-base", "fetch", "push", "pull", "rebase", "stash", "restore",
                       "reset", "merge", "cherry-pick", "rev-list", "remote", "tag", "worktree", "ls-files"})
# verify-behavior git option allowlists: every other option fails closed as `diff_inspection`.
_GIT_LOG_FLAGS = frozenset({"--oneline", "--no-merges", "--merges", "--first-parent", "--graph", "--decorate",
                            "--no-decorate", "--abbrev-commit", "--reverse", "--all", "--no-patch", "-s", "--quiet",
                            "--topo-order", "--date-order", "--author-date-order", "--"})
_GIT_LOG_VALUE_FLAGS = frozenset({"--format", "--pretty", "--max-count", "-n", "--date", "--since", "--until",
                                  "--after", "--before", "--author", "--committer", "--grep"})
_GIT_STATUS_FLAGS = frozenset({"-s", "--short", "-b", "--branch", "--porcelain", "--porcelain=v1", "--porcelain=v2",
                               "-z", "-u", "-uno", "-unormal", "-uall", "--untracked-files", "--ignored",
                               "--ahead-behind", "--no-ahead-behind", "--renames", "--no-renames", "--"})
_GIT_BB_DENY_RE = re.compile(r"-p|--patch.*|-v+|--verbose|--stat.*|-U.*|--unified.*")


def _git_log_bad_option(rest: list[str]) -> Optional[str]:
    i = 0
    while i < len(rest):
        tok, nxt = rest[i], rest[i + 1] if i + 1 < len(rest) else ""
        i += 1
        if tok == "--":
            return None
        if not tok.startswith("-") or tok in _GIT_LOG_FLAGS or re.fullmatch(r"-\d+|-n\d+", tok):
            continue
        name, eq, _ = tok.partition("=")
        if name not in _GIT_LOG_VALUE_FLAGS:
            return tok
        if eq:
            continue
        if name in ("-n", "--max-count") and not nxt.isdigit():
            return tok
        if nxt and not nxt.startswith("-"):
            i += 1
    return None


def _git_status_option_ok(tok: str) -> bool:
    return (tok in _GIT_STATUS_FLAGS or tok.startswith(("--untracked-files=", "--ignored="))
            or bool(re.fullmatch(r"-[sbz]+", tok)))


def _git_bb_bad_option(sub: str, rest: list[str]) -> Optional[str]:
    """The first option of a black-box ``git <sub>`` outside its allowlist (``log`` / ``status``)
    or that may print diffs (other `_GIT_BB_SAFE` subcommands), else None."""
    if sub == "log":
        return _git_log_bad_option(rest)
    opts = rest[:rest.index("--")] if "--" in rest else rest
    for tok in opts:
        if tok.startswith("-") and not (_git_status_option_ok(tok) if sub == "status"
                                        else not _GIT_BB_DENY_RE.fullmatch(tok)):
            return tok
    return None


def _drop_commit_message(args: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for tok in args:
        if skip:
            skip = False
        elif tok in ("-m", "--message"):
            skip = True
        elif not tok.startswith(("--message=", "-m")):
            out.append(tok)
    return out


def _git(args: list[str], canon: str, cmd: str) -> list[Finding]:
    i, dirs = 0, []
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--no-pager":
            i += 1
        elif args[i] == "-C" and i + 1 < len(args) and args[i + 1] and not args[i + 1].startswith(("-", "@")):
            dirs.append(args[i + 1])
            i += 2
        else:
            return [fail(canon, cmd, f"git global option {args[i]}")]
    if i >= len(args):
        return [fail(canon, cmd, "git without a subcommand")]
    sub, rest = args[i], args[i + 1:]
    if canon == "verify-behavior":
        if sub not in _GIT_BB_SAFE and sub != "log":
            return [("diff_inspection", None, f"git {sub} may show diffs or file contents")]
        bad = _git_bb_bad_option(sub, rest)
        if bad:
            return [("diff_inspection", None, f"fail_closed: git {sub} option {bad} is not allowlisted")]
        return []
    if sub not in _GIT_WORK:
        return [fail(canon, cmd, f"git {sub} is not allowlisted")]
    # `-m` is a commit message only for `git commit`; on show/log/diff it is a boolean flag.
    return _holdout_args(dirs + (_drop_commit_message(rest) if sub == "commit" else rest), canon)


_GH_BB_SAFE = frozenset({("pr", "checks"), ("pr", "status"), ("pr", "list"), ("run", "list"), ("run", "view")})


def _gh(args: list[str], canon: str, cmd: str) -> list[Finding]:
    if not args or not re.fullmatch(r"[a-z][a-z-]*", args[0]):
        return [fail(canon, cmd, "gh needs a bare subcommand first")]
    if canon == "verify-behavior":
        if tuple(args[:2]) in _GH_BB_SAFE:
            return []
        return [("diff_inspection", None, f"gh {' '.join(args[:2])} is not a black-box gh command")]
    return _holdout_args(args, canon)


# Read-only GitLab review commands, classified exactly like their GitHub equivalents; any other glab use fails closed.
GLAB_AS_GH = {("mr", "diff"): ("pr", "diff"), ("mr", "view"): ("pr", "view"), ("mr", "list"): ("pr", "list"),
              ("ci", "status"): ("pr", "checks"), ("ci", "list"): ("run", "list"), ("ci", "get"): ("run", "view")}
# The read-only `gh` / `glab` subcommand pairs: the only forge CLI calls a paused Workstream's worker may still run.
FORGE_CLI_READ_ONLY = {"gh": _GH_BB_SAFE | frozenset(GLAB_AS_GH.values()), "glab": frozenset(GLAB_AS_GH)}


def _glab(args: list[str], canon: str, cmd: str) -> list[Finding]:
    gh = GLAB_AS_GH.get((args[0], args[1])) if len(args) > 1 else None
    if gh is None:
        return [fail(canon, cmd, f"glab {' '.join(args[:2])} is not allowlisted".rstrip())]
    return _gh([*gh, *args[2:]], canon, cmd)


def _hermes(args: list[str], canon: str, cmd: str) -> list[Finding]:
    if args[:1] != ["factonio"]:
        return [fail(canon, cmd, "only `hermes factonio ...` is allowlisted")]
    return _holdout_args(args, canon)


_ANY = r"[^-@].*"  # any non-option value
_CODES = r"[A-Za-z0-9,]+"
_NAME = r"[A-Za-z0-9_][\w-]*"
_DOTTED = r"[A-Za-z_][\w.]*"
# Strict per-runner option allowlists: ``(boolean flags, {value flag: full-match value shape},
# flags allowed after ``--``)``. Every other option fails closed: executable, shell, plugin,
# config-file and output-path overrides (`--python-executable`, `-exec`, `--config <file>`,
# `--script-shell`, `-p <plugin>`, `-o addopts=...`) are simply never listed.
_RunnerSpec = tuple[frozenset[str], dict[str, str], frozenset[str]]
_RUNNER_SPECS: dict[str, _RunnerSpec] = {
    "pytest": (frozenset({
        "-q", "--quiet", "-v", "-vv", "-vvv", "--verbose", "-s", "-x", "--exitfirst", "--ff", "--failed-first",
        "--lf", "--last-failed", "--nf", "--new-first", "--collect-only", "--co", "--no-header", "--no-summary",
        "--disable-warnings", "--strict-markers", "--strict-config", "--color=yes", "--color=no", "--color=auto",
    }), {"-k": _ANY, "-m": _ANY, "-r": r"[A-Za-z]+", "--maxfail": r"\d+", "--durations": r"\d+",
         "--tb": r"auto|long|short|line|native|no"}, frozenset()),
    "mypy": (frozenset({
        "--strict", "--no-error-summary", "--show-error-codes", "--no-color-output", "--ignore-missing-imports",
        "--check-untyped-defs", "--warn-unused-ignores", "--pretty", "--no-pretty", "--no-incremental",
    }), {"--python-version": r"\d+\.\d+", "-p": _DOTTED, "-m": _DOTTED}, frozenset()),
    "ruff": (frozenset({"-q", "--quiet", "--no-fix", "--check", "--no-cache", "--statistics"}), {
        "--select": _CODES, "--ignore": _CODES, "--extend-select": _CODES, "--output-format": r"[a-z-]+",
        "--target-version": r"py3\d+", "--line-length": r"\d+",
        # Inline TOML `key=value` lint/format settings only: never a file (`--config x.toml`, `extend=`).
        "--config": r"(?!.*\.\.)(?:(?:lint|format)\.[\w.-]+|line-length|indent-width|target-version)\s*=\s*[^/\\@]+",
    }, frozenset()),
    "go": (frozenset({"-v", "-race", "-short", "-json", "-failfast"}), {
        "-run": _ANY, "-count": r"\d+", "-timeout": r"(?:\d+(?:\.\d+)?(?:ns|us|ms|s|m|h))+"}, frozenset()),
    "cargo": (frozenset({
        "-q", "--quiet", "-v", "--verbose", "--all-targets", "--all-features", "--no-default-features", "--lib",
        "--bins", "--tests", "--workspace", "--offline", "--locked", "--frozen",
    }), {"-p": _NAME, "--package": _NAME, "--test": _NAME, "--features": r"[\w,/ -]+"},
        frozenset({"--nocapture", "--exact", "--ignored", "--include-ignored", "--show-output", "-q", "--quiet"})),
    "npm": (frozenset({"-s", "--silent", "--if-present"}), {}, frozenset()),
    "unittest": (frozenset({"-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-b", "--buffer", "--locals"}),
                 {"-s": _ANY, "-p": _ANY, "-t": _ANY, "-k": _ANY}, frozenset()),
    "compileall": (frozenset({"-q", "-f", "-l", "-b"}), {"-j": r"\d+", "-r": r"\d+"}, frozenset()),
    "py_compile": (frozenset({"-q"}), {}, frozenset()),
}
_RUNNER_SUBCOMMANDS = {"npm": ("test", "run"), "cargo": ("test", "check"), "go": ("test", "vet"),
                       "ruff": ("check", "format")}
_NPM_SCRIPT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]*")


def _unsafe_operand(tok: str) -> bool:
    """An `@<argfile>` operand or one with a `..` path segment."""
    return tok.startswith("@") or ".." in re.split(r"[/\\]", tok)


def _option_value(tok: str, values: Mapping[str, str]) -> tuple[Optional[str], Optional[str]]:
    """``(flag, attached value or None)`` when ``tok`` names an allowlisted value flag."""
    name, eq, val = tok.partition("=")
    if name in values:
        return name, val if eq else None
    if not tok.startswith("--") and tok[:2] in values and len(tok) > 2:
        return tok[:2], tok[2:]  # attached short value: `-rA`, `-kexpr`, `-pkg`
    return None, None


def _bad_post_dash_token(prog: str, tok: str, tail: frozenset[str]) -> bool:
    """A flag after ``--`` that the runner's tail allowlist does not permit."""
    return tok not in tail and not (prog == "cargo" and re.fullmatch(r"--test-threads=\d+", tok))


def _consume_runner_option(
    tok: str, args: list[str], i: int, bools: frozenset[str], values: Mapping[str, str]
) -> tuple[bool, int]:
    """``(bad, next index)`` for option ``tok``; a value flag may consume ``args[i]``."""
    if tok in bools:
        return False, i
    name, val = _option_value(tok, values)
    if name is None:
        return True, i
    if val is None:
        if i >= len(args):
            return True, i
        val, i = args[i], i + 1
    return bool(not re.fullmatch(values[name], val) or _unsafe_operand(val)), i


def _bad_runner_token(prog: str, args: list[str]) -> Optional[str]:
    """The first token of ``prog``'s arguments outside its strict allowlist, else None."""
    bools, values, tail = _RUNNER_SPECS[prog]
    i, opts = 0, True
    while i < len(args):
        tok = args[i]
        i += 1
        if opts and tok == "--":
            opts = False
            continue
        if not tok.startswith("-") or tok == "-":
            bad = tok == "-" or _unsafe_operand(tok)
        elif not opts:
            bad = _bad_post_dash_token(prog, tok, tail)
        else:
            bad, i = _consume_runner_option(tok, args, i, bools, values)
        if bad:
            return tok
    return None


def _npm(sub: str, args: list[str], canon: str, cmd: str) -> list[Finding]:
    """`npm test [flags]` / `npm run [flags] <script> [flags]` with only the safe boolean flags."""
    flags = _RUNNER_SPECS["npm"][0]
    names = [a for a in args if a not in flags]
    if sub == "run" and (len(names) != 1 or not _NPM_SCRIPT_RE.fullmatch(names[0])):
        return [fail(canon, cmd, "npm run needs exactly one bare script name and only -s/--silent/--if-present")]
    if sub == "test" and names:
        return [fail(canon, cmd, f"npm test argument {names[0]} is not allowlisted")]
    return _holdout_args(args, canon)


def _runner(prog: str, args: list[str], canon: str, cmd: str) -> list[Finding]:
    rest = list(args)
    allowed = _RUNNER_SUBCOMMANDS.get(prog)
    if allowed is not None:
        if not rest or rest[0] not in allowed:
            return [fail(canon, cmd, f"{prog} {' '.join(rest[:1])} is not allowlisted")]
        sub, rest = rest[0], rest[1:]
        if prog == "npm":
            return _npm(sub, rest, canon, cmd)
        if prog == "ruff" and sub == "format" and "--check" not in rest:
            return [fail(canon, cmd, "only `ruff format --check` is allowlisted")]
    bad = _bad_runner_token(prog, rest)
    if bad is not None:
        return [fail(canon, cmd, f"{prog} argument {bad} is not allowlisted")]
    return _holdout_args(args, canon)


_PY_RE = re.compile(r"python(?:3(?:\.\d+)?)?")
_PY_MODULES = frozenset({"unittest", "pytest", "compileall", "py_compile"})
_TOOL_SCRIPT_RE = re.compile(r"tools/[\w.-]+\.py")


def _bb_holdout_script(path: str) -> bool:
    """A normalized file path strictly inside the hidden verification directory: `holdout/<subpath>` or
    `/runs/<workstream>/holdout/<subpath>`, with no backslash, `..` segment, leading `~`, `@` or wildcard."""
    if not path or any(c in path for c in "\\@*?[") or path.startswith("~") or ".." in path.split("/"):
        return False
    norm = _norm_path(path)
    if norm.startswith("/"):
        m = _RUN_SUFFIX_RE.search(norm)
        norm = m.group(1) if m else ""
    parts = norm.split("/")
    return len(parts) > 1 and parts[0] == "holdout" and all(parts)


_NODE_EVAL_FLAGS = ("-e", "--eval", "-r", "--require", "--import")


def _bb_script_run(args: list[str], canon: str, exts: tuple[str, ...]) -> bool:
    """``<script>.<ext> [args]`` executing a hidden verification script: `verify-behavior` only."""
    return (canon == "verify-behavior" and bool(args) and args[0].endswith(exts) and _bb_holdout_script(args[0])
            and not any(_unsafe_operand(a) or a.startswith(_NODE_EVAL_FLAGS) for a in args[1:]))


def _python(args: list[str], canon: str, cmd: str) -> list[Finding]:
    rest = list(args)
    warned = rest[:2] == ["-W", "error"]
    if warned:
        rest = rest[2:]
    if len(rest) >= 2 and rest[0] == "-m" and rest[1] in _PY_MODULES:
        return _runner(rest[1], rest[2:], canon, cmd)
    if not warned and rest[:1] == ["-S"]:
        rest = rest[1:]
    if not warned and rest and _TOOL_SCRIPT_RE.fullmatch(rest[0]):
        return _holdout_args(rest, canon)
    if not warned and _bb_script_run(rest, canon, (".py",)):
        return []
    return [fail(canon, cmd, "python is allowlisted only for `-m unittest|pytest|compileall|py_compile` "
                              "and `tools/<script>.py` (and hidden verification scripts in verify-behavior)")]


def _node(args: list[str], canon: str, cmd: str) -> list[Finding]:
    if _bb_script_run(args, canon, (".js", ".mjs", ".cjs")):
        return []
    target = args[1] if len(args) == 2 and args[0] == "--check" else ""
    if target and not target.startswith("-") and not _unsafe_operand(target):
        return _holdout_args([target], canon)
    return [fail(canon, cmd, "node is allowlisted only for `node --check <file>` "
                              "(and hidden verification scripts in verify-behavior)")]


_UV_TARGETS = frozenset({"ruff", "mypy", "pytest"})
_UV_WITH_RE = re.compile(r"[A-Za-z0-9][\w.\-\[\],<>=!~*+]*")  # bare PEP 508 names/versions, never paths/URLs


def _uv(prog: str, args: list[str], canon: str, cmd: str) -> list[Finding]:
    rest = list(args)
    if prog == "uv":
        if rest[:1] != ["run"]:
            return [fail(canon, cmd, "only `uv run` is allowlisted")]
        rest = rest[1:]
        with_args: list[str] = []
        while rest and ((rest[0] == "--with" and len(rest) >= 2) or rest[0].startswith("--with=")):
            with_args.append(rest[0][len("--with="):] if rest[0].startswith("--with=") else rest[1])
            rest = rest[1:] if rest[0].startswith("--with=") else rest[2:]
        with_args = [item for w in with_args for item in w.split(",")]
        found = _holdout_args(with_args, canon)
        if found:
            return found
        bad = [w for w in with_args if ".." in w or not _UV_WITH_RE.fullmatch(w)]
        if bad:
            return [fail(canon, cmd, f"uv run --with {bad[0]} is not a bare package specifier")]
    if rest and (rest[0] in _UV_TARGETS or (prog == "uv" and _PY_RE.fullmatch(rest[0]))):
        return _argv_findings(rest, canon, cmd)
    return [fail(canon, cmd, f"{prog} may only wrap an allowlisted runner")]


_COUNT = r"[+-]?\d+"
# Per-viewer option arity: boolean flags never consume the next token; value flags consume exactly
# one token of the listed full-match shape. Anything else fails closed.
_VIEWER_BOOL_FLAGS: dict[str, frozenset[str]] = {
    "cat": frozenset({"-n", "-b", "-v", "-e", "-t", "-E", "-T", "-A", "-s", "-u"}),
    "head": frozenset(), "tail": frozenset(), "nl": frozenset(), "stat": frozenset(),
    "wc": frozenset({"-l", "-w", "-c", "-m", "-L"}),
    "ls": frozenset({"-1", "-a", "-l", "-h", "-la", "-lh", "-al", "-ah", "-lah", "-alh"}),
}
_VIEWER_VALUE_FLAGS: dict[str, dict[str, str]] = {
    "head": {"-n": _COUNT, "-c": _COUNT}, "tail": {"-n": _COUNT, "-c": _COUNT},
    "nl": {"-b": "[atn]", "-v": r"\d+", "-w": r"\d+", "-n": "ln|rn|rz"},
}
_VIEWERS = frozenset(_VIEWER_BOOL_FLAGS)
_BUILTINS = frozenset({"echo", "printf", "true", "false", "pwd"})


def _viewer_option_arity(prog: str, tok: str, nxt: Optional[str]) -> Optional[int]:
    """Tokens consumed by viewer option ``tok`` (1 or 2), or None when it is not allowlisted."""
    if tok in _VIEWER_BOOL_FLAGS[prog]:
        return 1
    values = _VIEWER_VALUE_FLAGS.get(prog, {})
    if tok in values:
        return 2 if nxt is not None and re.fullmatch(values[tok], nxt) else None
    if prog in ("head", "tail") and re.fullmatch(r"-\d+|-[nc][+-]?\d+", tok):
        return 1  # attached count: `-5`, `-n5`, `-c+10`
    return None


def _viewer_operands(prog: str, args: list[str]) -> tuple[list[str], Optional[str]]:
    operands: list[str] = []
    i, opts_done = 0, False
    while i < len(args):
        tok = args[i]
        if tok == "-":
            return [], "stdin operand"
        if opts_done or not tok.startswith("-"):
            operands.append(tok)
            i += 1
            continue
        if tok == "--":
            opts_done, i = True, i + 1
            continue
        width = _viewer_option_arity(prog, tok, args[i + 1] if i + 1 < len(args) else None)
        if width is None:
            return [], f"{prog} option {tok} is not allowlisted"
        i += width
    return operands, None if operands else "missing file operand"


def _viewer(prog: str, args: list[str], canon: str, cmd: str, workdir: Optional[str] = None) -> list[Finding]:
    operands, why = _viewer_operands(prog, args)
    if not why:
        glob = next((op for op in operands if any(c in op for c in "*?[")), None)
        why = f"wildcard operand {glob}" if glob else None
    if why:
        return [fail(canon, cmd, why)]
    found: list[Finding] = []
    for op in (posixpath.join(workdir, o) for o in operands) if workdir else operands:
        if canon == "verify-behavior":
            if not bb_readable(op, root=prog in ("ls", "stat")):
                found.append(("source_read", op, f"{prog} outside the black-box allowlist"))
        elif holdout_path(op):
            found.append(("holdout_access", op, "holdout path operand"))
        elif _norm_path(op) in (".", "..", "/"):
            found.append(("holdout_access", op, "fail_closed: root listing"))
    return found


TRUSTED_BIN_DIRS = frozenset({"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"})
_ARGV_CHECKERS: dict[str, Callable[[list[str], str, str], list[Finding]]] = {
    "git": _git, "gh": _gh, "glab": _glab, "hermes": _hermes, "node": _node,
}


def _argv_findings(argv: list[str], canon: str, cmd: str, workdir: Optional[str] = None) -> list[Finding]:
    """Findings for one simple command ``argv``; an unlisted program fails closed."""
    head = argv[0]
    prog = posixpath.basename(head)
    if ("/" in head or "\\" in head) and ("\\" in head or ".." in head or holdout_path(head)
                                          or posixpath.dirname(head) not in TRUSTED_BIN_DIRS):
        return [fail(canon, cmd, f"program path {head} is not in a trusted system bin directory")]
    args = argv[1:]
    if prog in _BUILTINS:
        return []
    if prog in _VIEWERS:
        return _viewer(prog, args, canon, cmd, workdir)
    # `@<file>` response files (mypy, ruff, pytest, ...) make the runner open and echo the file.
    checked = _drop_commit_message(args) if prog == "git" and "commit" in args else args
    argfile = next((a for a in checked if a.startswith("@")), None)
    if argfile is not None:
        return [fail(canon, cmd, f"@argfile operand {argfile}", argfile)]
    if _PY_RE.fullmatch(prog):
        return _python(args, canon, cmd)
    if prog in ("uv", "uvx"):
        return _uv(prog, args, canon, cmd)
    if prog in ("pytest", "ruff", "mypy", "npm", "cargo", "go"):
        return _runner(prog, args, canon, cmd)
    checker = _ARGV_CHECKERS.get(prog)
    if checker is None:
        return [fail(canon, cmd, f"`{prog}` is not an allowlisted command")]
    return checker(args, canon, cmd)


def terminal_findings(cmd: Any, canon: str, workdir: Any = None) -> list[Finding]:
    if not isinstance(cmd, str) or not cmd.strip():
        return [fail(canon, str(cmd), "empty or non-string command")]
    if workdir is not None and (not isinstance(workdir, str) or not workdir.strip()):
        return [fail(canon, cmd, "non-string, empty or conflicting workdir/cwd")]
    if workdir is not None and canon in HOLDOUT_PHASES and holdout_path(workdir):
        return [("holdout_access", workdir, "workdir is a holdout path")]
    why = _shell_reject_reason(cmd)
    if why:
        return [fail(canon, cmd, why)]
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return [fail(canon, cmd, "unbalanced shell quoting")]
    if not argv:
        return [fail(canon, cmd, "empty command")]
    argv = ["." + tok[4:] if tok.startswith("$PWD") else tok for tok in argv]
    return _argv_findings(argv, canon, cmd, workdir)
