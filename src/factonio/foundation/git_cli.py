"""Foundation-layer `git` / `gh` / `glab` subprocess seam plus the captured target-command runner (stdlib only).

Every Factonio git/gh/glab call funnels through `run_command`, which resolves its runner at call time:
an explicit ``runner=``, else the `use_runner` override, else ``subprocess.run``. Looking
``subprocess.run`` up per call keeps ``mock.patch("subprocess.run")`` test seams working, and
modules keep their own patchable wrappers (``factonio.repos._run_gh`` / ``_run_git``).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Union

Runner = Callable[..., Any]
PathLike = Union[str, Path]

_RUNNER_OVERRIDE: Optional[Runner] = None

# The only parent variables (plus ``LC_*``) a target-repository command inherits. Allowlist, never denylist:
# provider keys, tokens, cloud credentials, proxies (may embed credentials), `SSH_AUTH_SOCK`, `GH_TOKEN`,
# `GITHUB_TOKEN` and every `HERMES_*` variable (`HERMES_HOME`, `HERMES_KANBAN_DB`, ...) stay behind.
SUBPROCESS_ENV_ALLOWLIST: frozenset[str] = frozenset({
    # Core POSIX OS
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR", "TMP", "TEMP",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
    # Windows OS equivalents (``os.environ`` keys are upper-cased on Windows)
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "USERNAME", "HOMEDRIVE",
    "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    # Toolchains and caches
    "VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "PYTHONHOME", "PYTHONIOENCODING", "PYTHONUTF8",
    "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONHASHSEED", "PIP_CACHE_DIR", "UV_CACHE_DIR",
    "UV_PYTHON", "UV_TOOL_DIR", "UV_PYTHON_INSTALL_DIR", "MYPY_CACHE_DIR", "RUFF_CACHE_DIR", "NODE_PATH",
    "NPM_CONFIG_CACHE", "BUN_INSTALL", "DENO_DIR", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOROOT", "GOCACHE",
    "GOMODCACHE", "GOTOOLCHAIN", "JAVA_HOME", "GRADLE_USER_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
    "CI", "NO_COLOR",
    # CA bundles
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "GIT_SSL_CAINFO",
    # Non-secret Factonio hook control variables
    "FACTONIO_BASE_REF", "FACTONIO_CHANGED_ONLY", "FACTONIO_COVERAGE_JSON", "FACTONIO_FORMAL_TRACE_CONFIG",
    "FACTONIO_FORMAL_TRACE_JSONL", "FACTONIO_FAST_PATH_TRACE_JSONL", "FACTONIO_MAX_CLONE_PERCENT",
    "FACTONIO_MAX_CRAP", "FACTONIO_MAX_DIFF", "FACTONIO_MAX_MUTANTS", "FACTONIO_MIN_KILL_RATE",
    "FACTONIO_MUTATION_MANIFEST", "FACTONIO_PARALLEL_HOOKS",
})


def minimal_subprocess_env(
    extra: Optional[Mapping[str, str]] = None, *, base: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """``base`` (default ``os.environ``) filtered to `SUBPROCESS_ENV_ALLOWLIST` and ``LC_*``, then ``extra`` on top.

    The environment for target-repository commands (hooks, Doctor, read-only probes, proofs, setup, generated rebuilds);
    operator `git` / `gh` calls keep their own environment.
    """
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if k in SUBPROCESS_ENV_ALLOWLIST or k.startswith("LC_")}
    if extra:
        env.update(extra)
    return env


# Inherited repository-location overrides: a caller's Git hook environment must never redirect a command that
# targets another checkout (a private clone, a temp worktree) back to the caller's repository.
GIT_LOCATION_ENV_VARS: frozenset[str] = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX",
})


def clean_git_env(base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """``base`` (default ``os.environ``) without any `GIT_LOCATION_ENV_VARS` entry."""
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if k not in GIT_LOCATION_ENV_VARS}


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """SIGKILL the command's whole process group (POSIX) so shell descendants cannot outlive a timeout."""
    if os.name != "posix":
        proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        proc.poll()  # reap the leader so its zombie does not keep the group alive
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.02)


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _tail(raw: bytes, limit: int) -> str:
    text = _decode(raw)
    return text if len(text) <= limit else "..." + text[-limit:]


# The private sink of `capture_full_streams`, per thread / task context (never process-wide).
_FULL_STREAMS: contextvars.ContextVar[Optional[list[tuple[str, str]]]] = contextvars.ContextVar(
    "factonio_full_streams", default=None)


@contextlib.contextmanager
def capture_full_streams() -> Iterator[list[tuple[str, str]]]:
    """Yield a list that receives the complete decoded ``(stdout, stderr)`` of every `run_process_captured` call made
    in this context while it is open; the returned results (tails, digests) are unchanged."""
    sink: list[tuple[str, str]] = []
    token = _FULL_STREAMS.set(sink)
    try:
        yield sink
    finally:
        _FULL_STREAMS.reset(token)


def _communicate(proc: subprocess.Popen[Any], timeout: Union[int, float], mod: Any) -> tuple[bytes, bytes, bool]:
    """``(stdout, stderr, timed_out)``; a timeout kills the process group and appends a note to ``stderr``."""
    try:
        out, err = proc.communicate(timeout=timeout)
        return out or b"", err or b"", False
    except mod.TimeoutExpired:
        kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except mod.TimeoutExpired:  # a descendant escaped the group and holds the pipes
            out, err = b"", b""
        return out or b"", ((err or b"") + f"\nTimed out after {timeout}s".encode()).strip(), True


def _release(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is None:
        kill_process_tree(proc)
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()
    proc.wait()


def run_process_captured(
    command: Any, cwd: PathLike, timeout: Union[int, float], env: Optional[Mapping[str, str]] = None, *,
    max_output_chars: int = 4000, popen_mod: Any = None,
) -> dict[str, Any]:
    """Run a target-repository ``command`` (a string through the shell, an argv list without one) in its own
    process group; ``env=None`` means `minimal_subprocess_env()`, never the full parent environment.

    Returns the Harness command-result dict: ``exit_code`` (126 when spawning is denied, 127 when it otherwise cannot spawn, ``None`` on timeout), ``ok``,
    ``timed_out``, ``duration_s``, decoded ``stdout`` / ``stderr`` tails of ``max_output_chars`` and SHA-256
    digests of the raw output bytes (CRLF vs LF and invalid UTF-8 change the digest). ``popen_mod`` (default
    ``subprocess``, looked up per call) supplies ``Popen`` / ``PIPE`` / ``DEVNULL`` / ``TimeoutExpired``."""
    mod = subprocess if popen_mod is None else popen_mod
    started = time.monotonic()
    # A dedicated session/process group lets a timeout kill every descendant, not just `/bin/sh`.
    isolation: dict[str, Any] = (
        {"start_new_session": True} if os.name == "posix"
        else {"creationflags": getattr(mod, "CREATE_NEW_PROCESS_GROUP", 0)}
    )
    code: Optional[int] = None
    out, err, timed_out = b"", b"", False
    try:
        proc = mod.Popen(
            command, cwd=str(cwd), shell=isinstance(command, str), stdin=mod.DEVNULL, stdout=mod.PIPE,
            stderr=mod.PIPE, env=minimal_subprocess_env() if env is None else dict(env), **isolation,
        )
    except OSError as exc:  # POSIX shell exit codes: 126 found but not executable, 127 not found
        code, err = 126 if isinstance(exc, PermissionError) else 127, str(exc).encode("utf-8", "replace")
    else:
        try:
            out, err, timed_out = _communicate(proc, timeout, mod)
            code = None if timed_out else proc.returncode
        finally:
            _release(proc)
    sink = _FULL_STREAMS.get()
    if sink is not None:
        sink.append((_decode(out), _decode(err)))
    return {
        "command": command,
        "exit_code": code,
        "ok": code == 0 and not timed_out,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - started, 3),
        "stdout": _tail(out, max_output_chars),
        "stderr": _tail(err, max_output_chars),
        "stdout_sha256": hashlib.sha256(out).hexdigest(),
        "stderr_sha256": hashlib.sha256(err).hexdigest(),
    }


@contextlib.contextmanager
def use_runner(runner: Optional[Runner]) -> Iterator[None]:
    """Route every `run_command` call without an explicit ``runner`` through ``runner`` (tests)."""
    global _RUNNER_OVERRIDE
    prior = _RUNNER_OVERRIDE
    _RUNNER_OVERRIDE = runner
    try:
        yield
    finally:
        _RUNNER_OVERRIDE = prior


def run_command(
    argv: list[str],
    *,
    cwd: Optional[PathLike] = None,
    input_text: Optional[Union[str, bytes]] = None,
    timeout: float = 30,
    text: bool = True,
    capture_errors: bool = False,
    runner: Optional[Runner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Run ``argv`` with captured output and ``check=False``.

    ``capture_errors`` turns a spawn failure or timeout into a ``returncode=128`` result whose
    ``stderr`` carries the error, for read-only probes that must never raise. ``env`` replaces the
    child environment wholesale when given (otherwise it is inherited).
    """
    run = runner or _RUNNER_OVERRIDE or subprocess.run
    kwargs: dict[str, Any] = {"cwd": str(cwd) if cwd else None, "capture_output": True, "timeout": timeout, "check": False}
    if text:
        kwargs["text"] = True
    if input_text is not None:
        kwargs["input"] = input_text
    if env is not None:
        kwargs["env"] = dict(env)
    try:
        return run(list(argv), **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        if not capture_errors:
            raise
        empty: Any = "" if text else b""
        err: Any = str(exc) if text else str(exc).encode("utf-8", "replace")
        return subprocess.CompletedProcess(list(argv), 128, empty, err)


def run_git(
    args: list[str],
    *,
    cwd: PathLike,
    input_text: Optional[Union[str, bytes]] = None,
    timeout: float = 30,
    text: bool = True,
    capture_errors: bool = False,
    runner: Optional[Runner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess:
    return run_command(
        ["git", *args], cwd=cwd, input_text=input_text, timeout=timeout, text=text,
        capture_errors=capture_errors, runner=runner, env=env,
    )


def run_git_ro(
    args: list[str],
    *,
    cwd: PathLike,
    input_text: Optional[Union[str, bytes]] = None,
    timeout: float = 30,
    text: bool = True,
    capture_errors: bool = False,
    runner: Optional[Runner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Read-only git probe: never refresh/rewrite the index or take optional locks."""
    return run_git(
        ["--no-optional-locks", *args], cwd=cwd, input_text=input_text, timeout=timeout, text=text,
        capture_errors=capture_errors, runner=runner, env=env,
    )


def run_gh(
    args: list[str],
    *,
    cwd: Optional[PathLike] = None,
    timeout: float = 30,
    runner: Optional[Runner] = None,
    host: Optional[str] = None,
    capture_errors: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``gh`` (``capture_errors`` as in `run_command`); a non-empty ``host`` other than ``github.com`` routes it via ``GH_HOST`` (GitHub Enterprise), while
    a ``github.com`` call scrubs any ambient ``GH_HOST`` so it can never be redirected to another host."""
    if isinstance(host, str) and host and host.lower() != "github.com":
        env: Optional[dict[str, str]] = {**os.environ, "GH_HOST": host}
    elif "GH_HOST" in os.environ:
        env = {k: v for k, v in os.environ.items() if k != "GH_HOST"}
    else:
        env = None
    return run_command(["gh", *args], cwd=cwd, timeout=timeout, runner=runner, env=env, capture_errors=capture_errors)


def run_glab(
    args: list[str],
    *,
    cwd: Optional[PathLike] = None,
    input_text: Optional[str] = None,
    timeout: float = 30,
    runner: Optional[Runner] = None,
    host: Optional[str] = None,
    capture_errors: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``glab`` (``capture_errors`` as in `run_command`) pinned to one host via ``GITLAB_HOST`` and ``GITLAB_API_HOST``: ``host`` for self-managed GitLab
    (optionally ``host:port``), else ``gitlab.com``, so neither an ambient ``GITLAB_HOST`` / ``GITLAB_API_HOST`` nor
    the working directory's git remote
    (which ``glab api`` otherwise follows) can redirect the call."""
    target = host if isinstance(host, str) and host and host.lower() != "gitlab.com" else "gitlab.com"
    env = {**os.environ, "GITLAB_HOST": target, "GITLAB_API_HOST": target}
    return run_command(["glab", *args], cwd=cwd, input_text=input_text, timeout=timeout, runner=runner, env=env,
                       capture_errors=capture_errors)


def is_git_repo(path: PathLike, *, runner: Optional[Runner] = None) -> bool:
    proc = run_git_ro(["rev-parse", "--is-inside-work-tree"], cwd=path, capture_errors=True, runner=runner)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


# Settings that would make a status read run checkout-configured code, take a lock or read a file outside its storage.
INERT_GIT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"), ("core.untrackedCache", "false"), ("core.hooksPath", os.devnull),
    ("core.attributesFile", os.devnull), ("core.excludesFile", os.devnull))
_FILTER_KEYS_RE = r"^filter\..+\.(clean|smudge|process|required)$"


def _config_env(env: Mapping[str, str], pairs: list[tuple[str, str]]) -> dict[str, str]:
    """``env`` plus ``pairs`` as ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` (a key may hold
    ``=``, which ``-c key=value`` would split on)."""
    out = {k: v for k, v in env.items() if k != "GIT_CONFIG_PARAMETERS" and not k.startswith(
        ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    for n, (key, value) in enumerate(pairs):
        out[f"GIT_CONFIG_KEY_{n}"], out[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return {**out, "GIT_CONFIG_COUNT": str(len(pairs)), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


def hidden_index_entries(ls_files_z: bytes) -> list[str]:
    """Pure: the paths in ``git ls-files -z -s -v`` output whose edits ``git status`` would not show: gitlinks (mode
    ``160000``: a submodule or embedded repository, with or without ``.gitmodules``) and entries marked
    assume-unchanged (a lowercase tag) or skip-worktree (``S``). Unparseable records count as hidden."""
    out = []
    for record in os.fsdecode(ls_files_z).split("\0"):
        if not record:
            continue
        meta, tab, path = record.partition("\t")
        fields = meta.split(" ")
        if not tab or len(fields) != 4 or fields[1] == "160000" or fields[0] == "S" or fields[0].islower():
            out.append(path or record)
    return out


def head_gitlinks(ls_tree_z: bytes) -> list[str]:
    """Pure: the paths in ``git ls-tree -r -z HEAD`` output that are not a plain blob (file, executable or symlink):
    gitlinks, whose staged deletion ``git status --ignore-submodules=all`` would not show. Unparseable records count."""
    return [rec.partition("\t")[2] or rec for rec in os.fsdecode(ls_tree_z).split("\0")
            if rec and not rec.startswith(("100644 blob ", "100755 blob ", "120000 blob "))]


def pinned_git_env(work_tree: str, git_dir: str, common_dir: str,
                   base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """A scrubbed environment (`minimal_subprocess_env`, every inherited ``GIT_*`` dropped) that pins git to one
    proven storage: explicit work tree, git dir, common dir, index and object directory, no alternates, no system or
    global config, and discovery stopped above the work tree."""
    env = {k: v for k, v in minimal_subprocess_env(base=base).items() if not k.startswith("GIT_")}
    return {**env, "GIT_DIR": git_dir, "GIT_WORK_TREE": work_tree, "GIT_COMMON_DIR": common_dir,
            "GIT_INDEX_FILE": os.path.join(git_dir, "index"), "GIT_OBJECT_DIRECTORY": os.path.join(common_dir, "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
            "GIT_CEILING_DIRECTORIES": os.path.dirname(work_tree.rstrip(os.sep)) or os.sep}


def inert_status_paths(work_tree: str, git_dir: str, common_dir: str, *, timeout: float = 10,
                       runner: Optional[Runner] = None) -> tuple[bytes, ...]:
    """The modified or staged tracked files of ``work_tree`` (raw path bytes, each once, sorted), read by git pinned to the already-proven storage
    (`pinned_git_env`) without running anything the checkout configures and without taking locks: `INERT_GIT_CONFIG`
    and every configured ``filter.<driver>`` neutralized (listed by a ``git config`` read first), no rename detection
    (it would read, or lazily fetch, blob contents). ``RuntimeError`` when git cannot run, times out or fails (an
    unborn ``HEAD`` too), and when the index or ``HEAD`` holds an entry whose edits status would not show
    (`hidden_index_entries`, `head_gitlinks`: nested repositories are never entered, so "nothing modified" cannot
    be confirmed).

    shortcut: with filters off, a stat-dirty file whose clean filter (e.g. Git LFS) normalizes it reads as modified
    (errs toward ``present``, never ``cleared``); upgrade to per-filter inert reads if that misleads owners."""
    if not all(os.path.isabs(p) for p in (work_tree, git_dir, common_dir)):
        raise RuntimeError("git storage paths are not absolute")
    env, pairs = pinned_git_env(work_tree, git_dir, common_dir), list(INERT_GIT_CONFIG)
    listed = run_git_ro(["config", "--null", "--name-only", "--get-regexp", _FILTER_KEYS_RE], cwd=work_tree,
                        env=_config_env(env, pairs), text=False, timeout=timeout, runner=runner, capture_errors=True)
    if listed.returncode not in (0, 1):  # 1: no filter configured
        raise RuntimeError(f"git config exited {listed.returncode}")
    drivers = sorted({key.rpartition(".")[0] for key in os.fsdecode(listed.stdout).split("\0") if key})
    pairs += [(f"{d}.{k}", v) for d in drivers for k, v in (("clean", ""), ("smudge", ""), ("process", ""),
                                                             ("required", "false"))]
    index = run_git_ro(["ls-files", "-z", "-s", "-v"], cwd=work_tree, env=_config_env(env, pairs), text=False,
                       timeout=timeout, runner=runner, capture_errors=True)
    if index.returncode != 0:
        raise RuntimeError(f"git ls-files exited {index.returncode}")
    if hidden_index_entries(index.stdout):
        raise RuntimeError("the index holds entries whose edits git status does not show")
    tree = run_git_ro(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=work_tree, env=_config_env(env, pairs),
                      text=False, timeout=timeout, runner=runner, capture_errors=True)
    if tree.returncode != 0:
        raise RuntimeError(f"git ls-tree exited {tree.returncode}")
    if head_gitlinks(tree.stdout):
        raise RuntimeError("HEAD holds entries whose staged edits git status does not show")
    proc = run_git_ro(["status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=all",
                       "--no-renames"], cwd=work_tree, env=_config_env(env, pairs), text=False, timeout=timeout,
                      runner=runner, capture_errors=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git status exited {proc.returncode}")
    status = parse_status_z(proc.stdout.decode("utf-8", "surrogateescape"))
    return tuple(sorted({path.encode("utf-8", "surrogateescape") for _, path in status}))


def git_err(proc: subprocess.CompletedProcess, what: str) -> str:
    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return f"git {what} failed: {detail}"


def parse_status_z(text: str) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain=v1 -z`` into ``(XY, path)`` pairs (rename sources skipped)."""
    out: list[tuple[str, str]] = []
    records = text.split("\0")
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        if len(rec) < 4:
            continue
        code, path = rec[:2], rec[3:]
        out.append((code, path))
        if "R" in code or "C" in code:
            i += 1  # the next record is the rename/copy source path
    return out


MANAGED_WORKTREES_DIR = ".worktrees"


def dirty_status_entries(status_z: str) -> list[tuple[str, str]]:
    """`parse_status_z` minus only untracked (``??``) records in the top-level managed ``.worktrees/`` directory.

    Paths are matched exactly (never normalized): ``.worktreesx``, ``sub/.worktrees/x`` and every staged or
    modified record, even under ``.worktrees/``, stay dirty."""
    prefix = MANAGED_WORKTREES_DIR + "/"
    return [
        (code, path) for code, path in parse_status_z(status_z)
        if not (code == "??" and (path in (MANAGED_WORKTREES_DIR, prefix) or path.startswith(prefix)))
    ]
