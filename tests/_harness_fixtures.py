"""Shared real-git fixtures for the harness test suites.

`tests/test_verify_harness.py` re-exports these names, so sibling suites that import them from there keep working.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT


# A hand-written `verify.md`-only harness (no `harness.json`): one required and one optional hook.
HAND_VERIFY_MD = (
    "# Hand harness\n\n## Launch\n```bash\necho launch\n```\n\n## Doctor\n```bash\ntrue\n```\n\n"
    "## Drive\n```bash\necho drive\n```\n\n## Evidence\n- logs\n\n## Cleanup\n- none\n\n"
    "## Hooks\n- **lint** (`static_check`, required): `true`\n- **pixels** (`visual_diff`, optional): `false`\n"
)


def _git(repo: Path, *args: str) -> str:
    """``git`` in ``repo``, never redirected by an inherited ``GIT_DIR``-style variable (a caller's Git hook)."""
    from factonio.foundation.git_cli import clean_git_env

    proc = subprocess.run(
        ["git", "-c", "user.name=Factonio Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args],
        cwd=str(repo), capture_output=True, text=True, check=True, env=clean_git_env(),
    )
    return proc.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit_all(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(root: Path, name: str = "svc") -> Path:
    """A small Python service: FastAPI-style routes, argparse CLI, pyproject scripts, CI workflow."""
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _write(repo, "pyproject.toml", '[project]\nname = "svc"\n\n[project.scripts]\nsvc = "svc.cli:main"\n')
    _write(repo, "api/server.py", (
        "from fastapi import APIRouter\nrouter = APIRouter()\n\n"
        "@router.get(\"/items\")\ndef items():\n    return []\n\n"
        "@router.post('/items/{item_id}')\ndef create(item_id):\n    return {}\n"
    ))
    _write(repo, "svc/cli.py", (
        "import argparse\n\ndef main():\n    p = argparse.ArgumentParser()\n    sub = p.add_subparsers()\n"
        "    sub.add_parser(\"serve\")\n    sub.add_parser('sync')\n"
    ))
    _write(repo, "tests/test_basic.py", "import unittest\n")
    _write(repo, ".github/workflows/ci.yml", "jobs:\n  t:\n    steps:\n      - run: python3 -m unittest discover -s tests -q\n")
    _commit_all(repo, "initial")
    return repo


def approve_test_repo(repo: Path | str) -> dict[str, Any]:
    """Owner-approve ``repo``'s live `.factonio/` command digest (a path or registered slug) in the isolated test
    HERMES_HOME; never writes outside `isolated_hermes_home()`."""
    from factonio.harness import approve_harness

    assert "factonio-test-home-" in os.environ.get("HERMES_HOME", ""), "approve only inside isolated_hermes_home()"
    res = approve_harness(str(repo))
    assert res["approved"], res
    return res


def approval_stub() -> Any:
    """A patcher under which every live command digest counts as owner-approved (extraction and digesting still
    run), for tests whose subject is hook / Doctor / read-only probe / proof / Mechanical Verification behavior rather than owner approval. The
    real gate is covered end to end by `tests/test_harness_approval.py`."""
    return mock.patch("factonio.harness.approval.evaluate_approval_match", return_value=(True, None))


def start_approval_stub() -> None:
    """``setUpModule``: `approval_stub` for the whole module, stopped by a module cleanup."""
    patcher = approval_stub()
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def approval_stubbed(setup: Callable[[], None]) -> Callable[[], None]:
    """A ``setUpModule`` running another module stub's ``setup``, then `start_approval_stub`."""

    def setup_module() -> None:
        setup()
        start_approval_stub()

    return setup_module


def as_v2_manifest(data: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """``data`` (an init-written v4 manifest) downgraded to schema v2: the v3- and v4-only keys init emits (such as
    ``toolkit``) are dropped."""
    from factonio.harness.schema import V3_ONLY_MANIFEST_KEYS, V4_ONLY_MANIFEST_KEYS

    dropped = V3_ONLY_MANIFEST_KEYS | V4_ONLY_MANIFEST_KEYS
    return {**{k: v for k, v in data.items() if k not in dropped}, "schema_version": 2, **fields}


def _harnessed_repo(home: Path) -> Path:
    """`_make_repo` plus a committed `.factonio/` harness with two required no-op hooks (`arch`, `props`)."""
    from factonio.harness import bootstrap_verify_harness

    repo = _make_repo(home)
    res = bootstrap_verify_harness(str(repo), hooks=[
        {"name": "arch", "kind": "architecture", "command": "true"},
        {"name": "props", "kind": "property_test", "command": "true"},
    ])
    assert res["written"], res
    _commit_all(repo, "harness")
    approve_test_repo(repo)
    return repo


def _rendezvous_hook(markers: Path, mine: str, theirs: str) -> str:
    """A hook that drops its own marker, then passes only once the other hook's marker appears (10 s budget),
    so two such hooks both pass only when they run concurrently."""
    me, other = shlex.quote(str(markers / mine)), shlex.quote(str(markers / theirs))
    return (f"touch {me}; i=0; while [ ! -e {other} ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done; "
            f"[ -e {other} ]")


def _rendezvous_repo(home: Path) -> tuple[Path, Path]:
    """``(repo, markers)``: `_make_repo` plus a committed harness whose two required hooks (`arch`, `props`) wait for
    each other, with the markers written outside the checkout."""
    from factonio.harness import bootstrap_verify_harness

    markers = home / "rendezvous"
    markers.mkdir()
    repo = _make_repo(home)
    res = bootstrap_verify_harness(str(repo), hooks=[
        {"name": "arch", "kind": "architecture", "command": _rendezvous_hook(markers, "arch", "props")},
        {"name": "props", "kind": "property_test", "command": _rendezvous_hook(markers, "props", "arch")},
    ])
    assert res["written"], res
    _commit_all(repo, "harness")
    approve_test_repo(repo)
    return repo, markers


def _index_fingerprint(repo: Path) -> tuple[bytes, int]:
    index = repo / ".git" / "index"
    return index.read_bytes(), index.stat().st_mtime_ns


def _copy_tracked_checkout(src: Path, dest: Path) -> Path:
    """Snapshot the checkout's tracked + untracked (non-ignored) files as a single root commit of a
    `git clone --no-hardlinks` copy, so the source history (e.g. a `formal_spec` `sync_commit`) still resolves."""
    listed = subprocess.run(
        ["git", "--no-optional-locks", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=str(src), capture_output=True, text=True, check=False,
    )
    if listed.returncode != 0:
        raise unittest.SkipTest(f"{src} is not a git checkout: {listed.stderr.strip()}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(dest.parent, "clone", "-q", "--no-hardlinks", str(src), dest.name)
    # The history stays reachable from the clone's refs; the snapshot branch starts fresh from the working tree.
    _git(dest, "checkout", "-q", "--orphan", "factonio-snapshot")
    _git(dest, "rm", "-rqf", "--cached", ".")
    for child in dest.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for rel in filter(None, listed.stdout.split("\0")):
        path = src / rel
        if not path.is_file():
            continue  # deleted-but-unstaged entries
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest / rel)
    _commit_all(dest, "snapshot")
    return dest


def _formal(name: str, covers: list[str], sync: str, **extra: Any) -> dict[str, Any]:
    """A schema v2 `formal_spec` hook with every required metadata field."""
    return {"name": name, "kind": "formal_spec", "command": "true", "covers": covers, "sync_commit": sync,
            "bounds": f"{name} model: single process, bounded queue", "mutation_proof": {"command": "exit 3"}, **extra}


class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.blueprints: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"schema": schema, "handler": handler}

    def register_automation_blueprint(self, name: str, **kwargs: Any) -> None:
        self.blueprints[name] = kwargs

    def __getattr__(self, name: str) -> Any:
        return lambda *a, **kw: None


def harness_cli() -> Callable[..., tuple[int, str, str]]:
    """The registered `hermes factonio` CLI run in-process: ``run(*argv) -> (exit_code, stdout, stderr)``."""
    from factonio.entrypoints.commands import register_cli

    ctx = _FakeCtx()
    register_cli(ctx, PLUGIN_ROOT)
    entry = ctx.cli["factonio"]
    parser = argparse.ArgumentParser(prog="hermes factonio")
    entry["setup_fn"](parser)

    def run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                entry["handler_fn"](parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    return run


class TemplateRepo:
    """A git repository built once (e.g. in ``setUpClass``) that tests never touch directly: each test calls
    `clone` for a private, mutable copy. `assert_untouched` fails if anything wrote to the template."""

    def __init__(self, build: Callable[[Path], Path] = _make_repo) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="factonio-template-repo-")
        self.path = build(Path(self._tmp.name))
        self._head = _git(self.path, "rev-parse", "HEAD")

    def clone(self, root: Path, name: str = "svc") -> Path:
        dest = root / name
        shutil.copytree(self.path, dest, symlinks=True)
        return dest

    def assert_untouched(self) -> None:
        status = _git(self.path, "status", "--porcelain", "--untracked-files=all")
        head = _git(self.path, "rev-parse", "HEAD")
        if status or head != self._head:
            raise AssertionError(f"read-only template repo was mutated: HEAD {head} (built {self._head}), {status!r}")

    def cleanup(self) -> None:
        try:
            self.assert_untouched()
        finally:
            self._tmp.cleanup()


class TemplateRepoTestCase(unittest.TestCase):
    """``setUpClass`` builds ``cls.template`` (`template_builder`, default `_make_repo`) once per class; tests get
    their own copy with ``self.template.clone(home)`` instead of rebuilding the repository every time."""

    template: TemplateRepo
    template_builder: Callable[[Path], Path] = staticmethod(_make_repo)

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.template = TemplateRepo(cls.template_builder)
        cls.addClassCleanup(cls.template.cleanup)


@contextlib.contextmanager
def fake_env_runner(runner_id: str = "mise", *, fail: Optional[str] = None, fail_run: Optional[str] = None,
                    on_open: Optional[Callable[[Path], None]] = None) -> Iterator[dict[str, Any]]:
    """The registered ``runner_id`` Env Runner (its real ``validate_config``) with ``open_session`` replaced by a
    recorder whose sessions run every command for real on the host: ``opened`` repo roots, ``closed`` ``(root,
    root still existed)`` pairs and ``runs`` ``(command, cwd, env)``. ``fail`` makes ``open_session`` raise
    `EnvRunnerError` with that message before anything runs, ``fail_run`` every ``run``; ``on_open(root)`` stands in
    for container lifecycle commands. Container cache dirs a recorded ``mkdir`` made on the host are removed."""
    from factonio.foundation.git_cli import run_process_captured
    from factonio.foundation.ports import EnvCommandResult, EnvRunnerError
    from factonio.foundation.registries import ENV_RUNNER_REGISTRY

    rec: dict[str, Any] = {"opened": [], "closed": [], "runs": []}

    class Session:
        def __init__(self) -> None:
            self.runner_id = runner_id

        def run(self, command: Any, *, cwd: Path, timeout: float, env: Optional[dict[str, str]] = None,
                unset_env: Any = ()) -> Any:  # ``env`` already leaves those names out on the host
            rec["runs"].append((command, Path(cwd), dict(env or {})))
            if fail_run is not None:
                raise EnvRunnerError(fail_run)
            return EnvCommandResult(**run_process_captured(command, cwd, timeout, env))

    @contextlib.contextmanager
    def open_session(repo_root: Path, config: Any) -> Iterator[Session]:
        if fail is not None:
            raise EnvRunnerError(fail)
        rec["opened"].append(Path(repo_root))
        if on_open is not None:
            on_open(Path(repo_root))
        try:
            yield Session()
        finally:
            rec["closed"].append((Path(repo_root), Path(repo_root).exists()))

    try:
        with mock.patch.object(ENV_RUNNER_REGISTRY.get(runner_id), "open_session", open_session):
            yield rec
    finally:
        for command, _, _ in rec["runs"]:
            if isinstance(command, list) and command[:3] == ["mkdir", "-p", "--"]:
                for made in (m for m in command[3:] if m.startswith("/tmp/factonio-cache-")):
                    shutil.rmtree("/".join(made.split("/")[:3]), ignore_errors=True)
