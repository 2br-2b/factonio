"""Static architecture invariants for Factonio's production modules (AST only; nothing is imported).

Pins the layered module graph from the SOLID refactor: no internal import cycles (top-level, and
top-level plus function-local lazy imports combined), no cross-module ``_private`` imports or
``module._private`` attribute reads, the 5-layer DAG, one read-only `kanban.db` opener, one
full-SHA regex, ratcheted Pure Core (no new I/O imports in pure-core modules) and Stable Dependencies
(no new edge onto a less stable module), and the `pyproject.toml` Ruff + mypy quality floor enforced by CI and
the harness (including the required `property-tests` and `code-health` hooks). Test-suite governance: a
domain registry for `tests/test_*.py`, shrink-only LOC / single-PR ratchets, the Desktop bundle / `node` boundary
and no verification-tool runs against the live checkout.
"""

from __future__ import annotations

import ast
import functools
import io
import itertools
import json
import re
import subprocess
import sys
import tokenize
import tomllib
import unittest
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
SRC_PKG = ROOT / "src" / "factonio"


@functools.cache
def _parse(source: str) -> ast.Module:
    """``ast.parse`` once per source text: the scanners only read trees, and re-parsing per rule kept this hook
    near its timeout."""
    return ast.parse(source)


@functools.cache
def _walk(node: ast.AST) -> tuple[ast.AST, ...]:
    """``ast.walk`` (same order) once per node of the read-only trees `_parse` shares."""
    return tuple(ast.walk(node))


def _production_files() -> dict[str, Path]:
    """``{module name: path}`` of `src/factonio/**` (prefix stripped: its ``__init__`` is ``""``) plus the dotted
    `dashboard/*.py`; the root `__init__.py` shim is not a module of the package."""
    mods: dict[str, Path] = {}
    for base, prefix in ((SRC_PKG, ()), (ROOT / "dashboard", ("dashboard",))):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(base)
            if any(p.startswith(".") or p == "__pycache__" for p in rel.parts):
                continue
            parts = [*prefix, *rel.with_suffix("").parts]
            if parts[-1] == "__init__":
                parts = parts[:-1]
            mods[".".join(parts)] = path
    return mods


MODULES = _production_files()


def _package_of(mod: str) -> list[str]:
    is_pkg = MODULES[mod].name == "__init__.py"
    parts = mod.split(".") if mod else []
    return parts if is_pkg else parts[:-1]


def _dynamic_module(node: ast.AST) -> str | None:
    """Target of ``importlib.import_module(f"{_PKG_NAME}.x")`` (the dashboard's loader), else ``None``."""
    if not (isinstance(node, ast.Call) and node.args and getattr(node.func, "attr", None) == "import_module"):
        return None
    arg = node.args[0]
    if isinstance(arg, ast.JoinedStr) and arg.values and isinstance(arg.values[-1], ast.Constant):
        tail = str(arg.values[-1].value)
        if tail.startswith("."):
            return tail[1:] if tail[1:] in MODULES else None
    return None


class _Scan(NamedTuple):
    top: set[str]
    lazy: set[str]
    private: list[str]


def _import_from_target(mod: str, node: ast.ImportFrom) -> str | None:
    """Internal module named by ``from <x> import ...`` (relative or absolute ``factonio.``), else ``None``."""
    if node.level:
        base = _package_of(mod)
        base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
        return ".".join(base + ([node.module] if node.module else []))
    if node.module and (node.module == "factonio" or node.module.startswith("factonio.")):
        return node.module[len("factonio"):].lstrip(".")
    return None


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


class _Scanner:
    """Collects one module's internal import edges, import aliases and cross-module private accesses."""

    def __init__(self, mod: str, tree: ast.Module) -> None:
        self.mod = mod
        self.toplevel: set[int] = set()
        for stmt in tree.body:
            nodes = _walk(stmt) if isinstance(stmt, (ast.If, ast.Try)) else [stmt]
            self.toplevel.update(id(n) for n in nodes)
        self.top: set[str] = set()
        self.lazy: set[str] = set()
        self.private: list[str] = []
        self.aliases: dict[str, str] = {}

    def add(self, target: str, node: ast.AST) -> None:
        if target != self.mod:
            (self.top if id(node) in self.toplevel else self.lazy).add(target)

    def import_from(self, node: ast.ImportFrom) -> None:
        target = _import_from_target(self.mod, node)
        if target is None:
            return
        for alias in node.names:
            sub = f"{target}.{alias.name}" if target else alias.name
            if sub in MODULES:
                self.add(sub, node)
                self.aliases[alias.asname or alias.name] = sub
            elif target in MODULES:
                self.add(target, node)
                if _is_private(alias.name) and target != self.mod:
                    self.private.append(f"{self.mod}:{node.lineno} from {target} import {alias.name}")

    def import_(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.name[len("factonio."):] if alias.name.startswith("factonio.") else None
            if name in MODULES:
                self.add(name, node)

    def assign(self, node: ast.Assign) -> None:
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = _dynamic_module(node.value)
            if target is not None:
                self.add(target, node)
                self.aliases[node.targets[0].id] = target

    def attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id in self.aliases and _is_private(node.attr):
            self.private.append(f"{self.mod}:{node.lineno} {self.aliases[node.value.id]}.{node.attr}")


def _scan(mod: str) -> _Scan:
    """Internal import edges (``top`` / ``lazy``) and cross-module private name accesses."""
    tree = _parse(MODULES[mod].read_text(encoding="utf-8"))
    scanner = _Scanner(mod, tree)
    for node in _walk(tree):
        if isinstance(node, ast.ImportFrom):
            scanner.import_from(node)
        elif isinstance(node, ast.Import):
            scanner.import_(node)
        elif isinstance(node, ast.Assign):
            scanner.assign(node)
    # Aliases are complete only after every import is seen, so attribute reads are a second pass.
    for node in _walk(tree):
        if isinstance(node, ast.Attribute):
            scanner.attribute(node)
    return _Scan(scanner.top, scanner.lazy, scanner.private)


SCANS = {mod: _scan(mod) for mod in MODULES}


class _Tarjan:
    """Tarjan SCC state; ``out`` collects components with more than one module."""

    def __init__(self, graph: dict[str, set[str]]) -> None:
        self.graph = graph
        self.index: dict[str, int] = {}
        self.low: dict[str, int] = {}
        self.stack: list[str] = []
        self.on_stack: set[str] = set()
        self.out: list[list[str]] = []

    def visit(self, v: str) -> None:
        self.index[v] = self.low[v] = len(self.index)
        self.stack.append(v)
        self.on_stack.add(v)
        for w in sorted(self.graph.get(v, ())):
            if w not in self.index:
                self.visit(w)
                self.low[v] = min(self.low[v], self.low[w])
            elif w in self.on_stack:
                self.low[v] = min(self.low[v], self.index[w])
        if self.low[v] == self.index[v]:
            self._pop_component(v)

    def _pop_component(self, v: str) -> None:
        comp = []
        while True:
            w = self.stack.pop()
            self.on_stack.discard(w)
            comp.append(w)
            if w == v:
                break
        if len(comp) > 1:
            self.out.append(sorted(comp))


def _cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components with more than one module (Tarjan)."""
    tarjan = _Tarjan(graph)
    for v in sorted(graph):
        if v not in tarjan.index:
            tarjan.visit(v)
    return tarjan.out


def _source(name: str) -> str:
    return MODULES[name].read_text(encoding="utf-8")


class TestImportGraph(unittest.TestCase):
    def test_scanner_sees_every_production_module(self):
        for name in ("foundation.vocabulary", "foundation.validators", "foundation.git_cli", "foundation.store_kanban",
                     "verification.panel", "metrics", "orchestrator", "repos", "trail", "dashboard.plugin_api", ""):
            self.assertIn(name, MODULES)
        self.assertIn("metrics", SCANS["dashboard.plugin_api"].top, "dynamic import_module edges are scanned")

    def test_no_top_level_import_cycles(self):
        self.assertEqual(_cycles({m: set(s.top) for m, s in SCANS.items()}), [])

    def test_no_cycles_including_lazy_imports(self):
        combined = {m: set(s.top) | set(s.lazy) for m, s in SCANS.items()}
        self.assertEqual(_cycles(combined), [])

    def test_cycle_detector_reports_a_lazy_cycle(self):
        self.assertEqual(_cycles({"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": {"a"}}), [["a", "b", "c"]])

    def test_no_cross_module_private_imports(self):
        found = [p for s in SCANS.values() for p in s.private]
        self.assertEqual(found, [])

    def test_leaf_layer_imports_only_the_leaf_layer(self):
        allowed = {
            "foundation.vocabulary": set(),
            "foundation.git_cli": set(),
            "foundation.validators": {"foundation.vocabulary"},
            "foundation.kanban_subscribe": set(),
            "foundation.store_kanban": {"foundation.kanban_subscribe", "foundation.vocabulary"},
            "foundation.journey_contract": set(),
            "foundation.ports": {"foundation.journey_contract"},
            "foundation.registries": {"foundation.journey_contract", "foundation.ports", "foundation.validators",
                                      "foundation.vocabulary"},
        }
        for mod, deps in allowed.items():
            edges = set(SCANS[mod].top) | set(SCANS[mod].lazy)
            self.assertEqual(edges - deps, set(), mod)

    def test_layer_dependencies_point_down(self):
        forbidden = {
            "config.config": {"trail", "metrics", "verification.panel", "arena.arena", "harness", "repos", "orchestrator",
                              "repos.issues"},
            "trail": {"repos", "metrics", "verification.panel", "arena.arena", "harness", "orchestrator", "repos.issues",
                      "runtime.watchdog"},
            "summaries": {"trail", "repos", "metrics", "verification.panel", "arena.arena", "harness", "orchestrator",
                          "repos.issues", "runtime.watchdog", "foundation.store_kanban"},
            "verification.panel": {"metrics", "arena.arena", "harness", "repos", "orchestrator", "repos.issues",
                                   "runtime.watchdog"},
            "verification.formal": {"verification.panel", "metrics", "arena.arena", "harness", "repos", "orchestrator",
                                    "repos.issues", "runtime.watchdog", "config.config", "trail", "foundation.git_cli",
                                    "foundation.store_kanban", "foundation.validators"},
            "arena.arena": {"orchestrator", "metrics", "repos", "repos.issues"},
            "metrics": {"orchestrator", "repos", "repos.issues", "runtime.watchdog"},
            "harness": {"orchestrator", "metrics", "repos", "repos.issues", "arena.arena"},
            "repos": {"orchestrator", "repos.issues", "runtime.watchdog"},
        }
        for mod, bad in forbidden.items():
            edges = set(SCANS[mod].top) | set(SCANS[mod].lazy)
            self.assertEqual(edges & bad, set(), mod)


    def test_only_the_package_init_imports_concrete_adapters(self):
        importers = sorted(mod or "__init__" for mod, scan in SCANS.items() if mod.split(".")[0] != "adapters"
                           for dep in scan.top | scan.lazy if dep.split(".")[0] == "adapters")
        self.assertEqual(importers, ["__init__"], "core modules reach adapters through registries.FORGE_REGISTRY")

    def test_adapters_import_only_foundation(self):
        foundation = {m for m, layer in MODULE_LAYERS.items() if layer == "Foundation"}
        for mod, scan in SCANS.items():
            if mod.split(".")[0] == "adapters":
                allowed = foundation | {"adapters"} | _adapter_import_allowlist(mod)
                outside = {d for d in scan.top | scan.lazy if d.split(".")[0] not in allowed and d not in allowed}
                self.assertEqual(outside, set(), mod)

    def test_adapter_import_allowlist_is_narrow_and_scoped_to_its_package(self):
        self.assertEqual(ADAPTER_IMPORT_ALLOWLIST, {"adapters.formal": frozenset({"verification.formal"})})
        self.assertEqual(_adapter_import_allowlist("adapters.formal.tlc"), {"verification.formal"})
        for mod in ("adapters", "adapters.reports", "adapters.formalx", "adapters.runners.host"):
            self.assertEqual(_adapter_import_allowlist(mod), frozenset(), mod)

    def test_report_parsers_are_zero_io(self):
        parsers = sorted(m for m in MODULES if m == "adapters.reports" or m.startswith("adapters.reports."))
        self.assertIn("adapters.reports", parsers)
        banned = IO_IMPORTS | REPORT_PARSER_EXTRA_IO_IMPORTS
        found = {m: sorted(_all_imports(_source(m)) & banned) for m in parsers}
        self.assertEqual(found, dict.fromkeys(parsers, []))
        self.assertEqual({m: _report_io_calls(_source(m)) for m in parsers}, dict.fromkeys(parsers, []))

    def test_formal_backends_spawn_processes_only_through_git_cli(self):
        backends = sorted(m for m in MODULES if m == "adapters.formal" or m.startswith("adapters.formal."))
        self.assertIn("adapters.formal", backends)
        self.assertEqual({m: sorted(_all_imports(_source(m)) & {"subprocess", "multiprocessing", "pty"})
                          for m in backends}, dict.fromkeys(backends, []))
        self.assertEqual({m: _spawn_violations(_source(m)) for m in backends}, dict.fromkeys(backends, []))

    def test_report_and_formal_scanners_flag_io_and_spawns(self):
        src = ("import os.path\nimport pathlib\nfrom os import execv, environ\nos.system('x')\nopen('f')\n"
               "os.posix_spawn('x')\nf(shell=True)\nfrom .x import y\n")
        self.assertEqual(_all_imports(src), {"os", "pathlib"})
        self.assertEqual([_dotted(c.func) for c in _calls(src)], ["os.system", "open", "os.posix_spawn", "f"])
        self.assertEqual(_spawn_violations(src), ["3: from os import execv", "4: os.system", "6: os.posix_spawn",
                                                  "7: f(shell=...)"])
        launchers = ("from .. import git_cli as g\nfrom ..git_cli import run_git as rg, run_process_captured\n"
                     "import factonio.git_cli\ng.run_gh([])\nrg([])\nrun_process_captured([], '.', 1)\n"
                     "factonio.git_cli.run_command([])\ngit_cli.run_glab([])\nparse(b'')\n")
        self.assertEqual(_report_io_calls(launchers), ["4: git_cli.run_gh", "5: git_cli.run_git",
                                                       "6: git_cli.run_process_captured", "7: git_cli.run_command",
                                                       "8: git_cli.run_glab"])
        reexported = "from ...ports import Path\nPath('x').read_bytes()\n"
        self.assertEqual(_report_io_calls(reexported), ["2: ...ports.Path"])
        aliased = "import os as o\no.execv('x', [])\no.posix_spawnp('x')\no.forkpty()\no.spawnl(0, 'x')\no.getcwd()\n"
        self.assertEqual(_spawn_violations(aliased), ["2: os.execv", "3: os.posix_spawnp", "4: os.forkpty",
                                                      "5: os.spawnl"])
        shell = ("from ..git_cli import run_process_captured as rpc\nfrom .. import git_cli\n"
                 "rpc('quint run', '.', 1)\ngit_cli.run_process_captured(f'tlc {x}', '.', 1)\n"
                 "rpc(command='a' + b, cwd='.', timeout=1)\nrpc(cmd=' '.join(argv), cwd='.', timeout=1)\n"
                 "rpc(str(p), '.', 1)\nrpc('%s' % p, '.', 1)\nrpc('a' if c else ['a'], '.', 1)\n"
                 "rpc(['quint', 'run'], '.', 1)\ngit_cli.run_process_captured(argv, '.', 1)\n"
                 "rpc(command=[*argv, f'--out={o}'], cwd='.', timeout=1)\nrpc(('java', '-jar'), '.', 1)\n")
        self.assertEqual(_spawn_violations(shell), [f"{n}: git_cli.run_process_captured(<shell string>)"
                                                    for n in range(3, 10)])

    def test_env_runners_spawn_processes_only_through_git_cli(self):
        runners = sorted(m for m in MODULES if m.startswith("adapters.runners"))
        self.assertEqual(runners, ["adapters.runners", *(f"adapters.runners.{n}" for n in
                                                         ("common", "devcontainer", "host", "mise"))])
        self.assertEqual({m: sorted(_io_imports(_source(m)) & {"subprocess"}) for m in runners}, dict.fromkeys(runners, []))
        shell_kwargs = [m for m in runners for n in _walk(_parse(_source(m))) if isinstance(n, ast.Call)
                        for k in n.keywords if k.arg == "shell"]
        self.assertEqual(shell_kwargs, [])

    def test_no_runtime_plugin_loaders(self):
        loader = re.compile(r"\bentry_points\s*\(|^\s*(?:import|from)\s+pluggy\b", re.MULTILINE)
        self.assertEqual(sorted(m for m in MODULES if loader.search(_source(m))), [])


class TestSingleSources(unittest.TestCase):
    def test_single_kanban_read_only_opener(self):
        # `trail/store.py` / `summaries/store.py` open their own `trail.db` / `summaries.db` read-only; every
        # `kanban.db` opener is `store_kanban.py`.
        holders = sorted(m for m in MODULES if "?mode=ro" in _source(m))
        self.assertEqual(holders, ["foundation.store_kanban", "summaries.store", "trail.store"])
        self.assertIn('f"{path.resolve().as_uri()}?mode=ro"', _source("foundation.store_kanban"))
        raw_uri = [m for m in MODULES if re.search(r"""f["']file:""", _source(m))]
        self.assertEqual(raw_uri, [], "kanban.db URIs must come from Path.as_uri() in store_kanban")

    def test_single_full_sha_regex(self):
        definers = []
        for mod in MODULES:
            for node in _walk(_parse(_source(mod))):
                is_compile = isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and getattr(
                    node.value.func, "attr", None
                ) == "compile"
                if is_compile:
                    for target in node.targets:
                        if isinstance(target, ast.Name) and re.fullmatch(r"_?(FULL_)?SHA_RE", target.id):
                            definers.append(f"{mod}.{target.id}")
        self.assertEqual(definers, ["foundation.validators.FULL_SHA_RE"])
        hex40 = re.compile(r"\[0-9a-f(?:A-F)?\]\{40\}")
        offenders = [m for m in MODULES if m not in ("foundation.validators", "evals.eval_skills") and hex40.search(_source(m))]
        # eval_skills keeps a rubric *text detector* (`\b[0-9a-f]{40}\b|head_sha`), not a validator.
        self.assertEqual(offenders, [])

    def test_single_git_gh_and_glab_subprocess_seam(self):
        raw_argv = re.compile(r"""\[\s*["'](?:git|gh|glab)["']\s*,""")
        # `harness/templates/*.py` are standalone stdlib scripts copied into other repositories (no `git_cli`
        # there), so they spawn git themselves; the compensating guard below keeps them free of `factonio`.
        offenders = [m for m in MODULES if m != "foundation.git_cli" and not m.startswith("harness.templates.")
                     and raw_argv.search(_source(m))]
        self.assertEqual(offenders, [], "git/gh/glab argv must be built by git_cli")
        templates = sorted(m for m in MODULES if m.startswith("harness.templates."))
        self.assertIn("harness.templates.crap_check", templates)
        importing = {m: _factonio_imports(_source(m)) for m in templates}
        self.assertEqual(importing, dict.fromkeys(templates, []), "harness templates must not import factonio")
        self.assertTrue(raw_argv.search('run(["glab", "api"])'))
        self.assertEqual(_factonio_imports("import os\nimport factonio.x\nfrom . import y\nfrom factonio import z\n"
                                           "from os import path\n"), [2, 3, 4])

    def test_no_production_module_changes_process_wide_collector_state(self):
        # `gc` has no per-thread switch: disabling or retuning it in a read path stalls unrelated work's reclamation.
        mutators = re.compile(r"\bgc\.(?:disable|enable|freeze|unfreeze|set_threshold|set_debug)\b|\bfrom\s+gc\s+import\b")
        self.assertEqual(sorted(m for m in MODULES if mutators.search(_source(m))), [])
        for text in ("gc.disable()", "gc.set_threshold(1)", "from gc import disable", "gc.freeze()"):
            self.assertTrue(mutators.search(text), text)
        self.assertFalse(mutators.search("gc.isenabled() or gc.collect()"))

    def test_no_production_module_imports_an_unsafe_deserializer(self):
        # Persisted projections are strict JSON: nothing that can construct arbitrary objects is ever imported.
        self.assertEqual(sorted(m for m in MODULES if _all_imports(_source(m)) & UNSAFE_DESERIALIZERS), [])
        for text in ("import pickle", "from marshal import loads", "import shelve as s", "def f():\n    import dill",
                     "import cloudpickle", "from jsonpickle import decode"):
            self.assertTrue(_all_imports(text) & UNSAFE_DESERIALIZERS, text)
        self.assertFalse(_all_imports("import json\nimport pickletools_like") & UNSAFE_DESERIALIZERS)

    def test_schema_version_is_never_compared_to_an_integer_literal(self):
        # A hard-coded `schema_version == 3` silently drops every v3 gate for v4: "has v3 features" decisions go
        # through `vocabulary.is_v3_plus_manifest`, the single source of `V3_PLUS_SCHEMA_VERSIONS`.
        literal = re.compile(r"""(?:schema_version["']?\)?\]?|\bversion)\s*[!=]=\s*\d""")
        offenders = [m for m in MODULES if m != "foundation.vocabulary" and literal.search(_source(m))]
        self.assertEqual(offenders, [], "compare schema_version via vocabulary.is_v3_plus_manifest")
        for text in ('manifest.get("schema_version") == 3', 'm["schema_version"] != 3', "version == 3",
                     "schema_version==4"):
            self.assertTrue(literal.search(text), text)
        self.assertFalse(literal.search("version == V4_SCHEMA_VERSION"))

    def test_hermes_tenant_contract_confined_to_store_kanban(self):
        # Hermes still spells a card's Workstream `tenant` (`HERMES_TENANT`, `create_task(..., tenant=...)`);
        # `store_kanban.py` is the only module that translates it.
        env_readers = sorted(m for m in MODULES if "HERMES_TENANT" in _source(m))
        self.assertEqual(env_readers, ["foundation.store_kanban"])
        tenant_kwargs = sorted({
            m for m in MODULES for node in _walk(_parse(_source(m)))
            if isinstance(node, ast.Call) and any(k.arg == "tenant" for k in node.keywords)
        })
        self.assertEqual(tenant_kwargs, ["foundation.store_kanban"])

    def test_one_specialist_decision_through_one_evidence_reader(self):
        # #471: `land_gate.specialist_gate` decides the required specialist review; only `repos.specialist_gate`
        # calls it, and publication, every landing path, the owner countersign and `specialists status` call that
        # one reader. The specialist countersign coverage predicate is read only there too.
        def callers(name: str) -> list[str]:
            return sorted(m for m in MODULES if m != "verification.land_gate"
                          and any(n.rsplit(".", 1)[-1] == name for _, n in _resolved_calls(_source(m))))

        self.assertEqual(callers("specialist_gate"), ["repos.specialist_gate"])
        self.assertEqual(callers("specialist_reviewer_state"), ["repos.specialist_gate"])
        self.assertEqual(callers("specialist_review"), ["repos.countersign", "repos.publish_change",
                                                         "repos.publish_merge", "repos.specialist_gate"])
        self.assertEqual(callers("specialist_status"), ["entrypoints.commands_specialists"])
        # The `/v2` projection serves the same decision through the same reader (lent read snapshots).
        self.assertEqual(callers("specialist_reviews"), ["projections.specialists"])
        self.assertEqual(callers("countersign_expectation"), ["repos.countersign", "repos.specialist_gate"])
        self.assertEqual(callers("covering_specialist_countersign_id"), ["repos.countersign",
                                                                          "repos.specialist_gate"])
        merge = _source("repos.publish_merge")
        for shell in ("_merge_pr", "_authorization_refusal"):
            body = next(n for n in _walk(_parse(merge)) if isinstance(n, ast.FunctionDef) and n.name == shell)
            self.assertIn("specialist_review", {_dotted(c.func) for c in _walk(body) if isinstance(c, ast.Call)},
                          shell)


def _catches_recursion_error(handler: ast.ExceptHandler) -> bool:
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id == "RecursionError" for t in types)


def _unguarded_json_loads(source: str) -> list[int]:
    """Lines of ``json.loads`` calls not inside the body of a ``try`` (in the same function) catching
    ``RecursionError``: deeply nested JSON raises it, not ``ValueError``."""
    lines: list[int] = []

    def visit(node: ast.AST, guarded: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            guarded = False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "loads" \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "json" and not guarded:
            lines.append(node.lineno)
        if isinstance(node, ast.Try):
            catches = any(_catches_recursion_error(h) for h in node.handlers)
            for child in node.body:
                visit(child, guarded or catches)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, guarded)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, guarded)

    visit(_parse(source), False)
    return lines


class TestHarnessJsonDepth(unittest.TestCase):
    def test_harness_json_loads_calls_fail_closed_on_recursion_error(self):
        harness = [m for m in MODULES if m.startswith("harness.") and not m.startswith("harness.templates")]
        self.assertIn("harness.runtime", harness)
        offenders = {m: lines for m in harness if (lines := _unguarded_json_loads(_source(m)))}
        self.assertEqual(offenders, {}, "wrap json.loads in a try whose handlers catch RecursionError")

    def test_scanner_flags_json_loads_outside_a_recursion_error_guard(self):
        flagged = (
            "x = json.loads(t)",
            "try:\n    x = json.loads(t)\nexcept ValueError:\n    x = None",
            "try:\n    pass\nexcept (ValueError, RecursionError):\n    x = json.loads(t)",
            "try:\n    def f():\n        return json.loads(t)\nexcept RecursionError:\n    pass",
            "try:\n    pass\nexcept RecursionError:\n    pass\nelse:\n    json.loads(t)",
        )
        for source in flagged:
            with self.subTest(source=source):
                self.assertTrue(_unguarded_json_loads(source))
        guarded = (
            "try:\n    x = json.loads(t)\nexcept (ValueError, RecursionError):\n    x = None",
            "try:\n    if a:\n        x = json.loads(t)\nexcept OSError:\n    pass\nexcept RecursionError:\n    pass",
            "try:\n    x = loads(t)\nexcept ValueError:\n    pass",
        )
        for source in guarded:
            with self.subTest(source=source):
                self.assertEqual(_unguarded_json_loads(source), [])

# Hermes core hygiene: production code uses only public Hermes APIs (`ctx.llm`, public `hermes_cli` functions) and
# never writes `kanban.db` with raw DML (Hermes's `kanban_db` owns every Kanban state transition).
HERMES_CORE_PACKAGES = frozenset({"hermes_cli", "hermes_constants", "hermes_yaml", "agent", "tools", "gateway"})
FORBIDDEN_HERMES_MODULES = frozenset({"agent.auxiliary_client"})
KANBAN_TABLES = ("tasks", "task_events", "task_runs", "task_comments", "task_links", "kanban_notify_subs")
_KANBAN_DML = re.compile(
    r"\b(?:UPDATE(?:\s+OR\s+\w+)?|(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO|DELETE\s+FROM)\s+"
    rf"(?:{'|'.join(KANBAN_TABLES)})\b", re.IGNORECASE,
)


def _hermes_module_violations(module: str, line: int) -> list[str]:
    if module.split(".")[0] not in HERMES_CORE_PACKAGES:
        return []
    found = [f"{line}: private Hermes module {module}"] if any(_is_private(p) for p in module.split(".")) else []
    return found + ([f"{line}: forbidden import {module}"] if module in FORBIDDEN_HERMES_MODULES else [])


def _hermes_imports(tree: ast.AST) -> tuple[dict[str, str], list[str]]:
    """``(local alias -> Hermes module or symbol, violations)`` over every absolute import in ``tree``."""
    aliases: dict[str, str] = {}
    found: list[str] = []
    for node in _walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                found += _hermes_module_violations(a.name, node.lineno)
                aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            found += _hermes_module_violations(node.module, node.lineno)
            for a in node.names:
                full = f"{node.module}.{a.name}"
                found += _hermes_module_violations(full, node.lineno) if not _is_private(a.name) else []
                if _is_private(a.name) and node.module.split(".")[0] in HERMES_CORE_PACKAGES:
                    found.append(f"{node.lineno}: private Hermes symbol {full}")
                aliases[a.asname or a.name] = full
    return {k: v for k, v in aliases.items() if v.split(".")[0] in HERMES_CORE_PACKAGES}, found


def _root_name(node: ast.AST) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _scan_hermes_core_hygiene(source: str) -> list[str]:
    """Underscore-prefixed Hermes core imports / attribute reads, ``agent.auxiliary_client`` and raw Kanban DML."""
    tree = _parse(source)
    aliases, found = _hermes_imports(tree)
    for node in _walk(tree):
        if isinstance(node, ast.Attribute) and _is_private(node.attr) and _root_name(node) in aliases:
            found.append(f"{node.lineno}: private Hermes attribute {aliases[str(_root_name(node))]}...{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in FORBIDDEN_HERMES_MODULES:
                found.append(f"{node.lineno}: forbidden module string {node.value}")
            if _KANBAN_DML.search(node.value):
                found.append(f"{node.lineno}: raw kanban.db DML {node.value.strip()[:60]!r}")
    return found


_HERMES_HYGIENE_VIOLATIONS = (
    "from agent.auxiliary_task_config import _get_auxiliary_task_config",
    "def f():\n    from tools.kanban_tools import _maybe_auto_subscribe as sub",
    "import hermes_cli.kanban_db as kb\nkb._append_event(c, 't', 'x', None)",
    "from hermes_cli import kanban_db\nkanban_db._end_run(c, 't')",
    "import hermes_cli.kanban_db\nhermes_cli.kanban_db._write_txn",
    "from hermes_cli._internal import thing",
    "from agent.auxiliary_client import call_llm",
    "import agent.auxiliary_client",
    "from agent import auxiliary_client",
    "importlib.import_module('agent.auxiliary_client')",
    "conn.execute(\"UPDATE tasks SET status = 'archived'\")",
    "conn.execute('INSERT INTO task_events (task_id) VALUES (?)')",
    "conn.execute(f'DELETE FROM kanban_notify_subs WHERE task_id = {x}')",
    "conn.execute('insert or replace into task_runs values (?)')",
    "conn.execute('UPDATE OR IGNORE task_links SET parent_id = ?')",
)
_HERMES_HYGIENE_CLEAN = (
    "from hermes_cli.config import load_config_readonly",
    "from hermes_cli import kanban_db\nkanban_db.archive_task(conn, tid)",
    "from agent.plugin_llm import PluginLlmTrustError",
    "from .config import _read_aux_slot\nimport os\nos._exit(0)",
    "obj = helper()\nobj._private\nx = kanban_db.__name__",
    "conn.execute('SELECT id FROM tasks WHERE status = ?')",
    "conn.execute('UPDATE summaries SET status = ?')\nconn.execute('INSERT INTO decisions (id) VALUES (?)')",
    "conn.execute('UPDATE tasks_archive SET x = 1')\ndoc = 'agent.auxiliary_client is retired'",
)


class TestHermesCoreHygiene(unittest.TestCase):
    def test_production_modules_use_only_public_hermes_apis_and_no_raw_kanban_dml(self):
        found = {m or "__init__": v for m in MODULES if (v := _scan_hermes_core_hygiene(_source(m)))}
        self.assertEqual(found, {})

    def test_scanner_flags_every_forbidden_pattern(self):
        for snippet in _HERMES_HYGIENE_VIOLATIONS:
            self.assertTrue(_scan_hermes_core_hygiene(snippet), snippet)

    def test_scanner_passes_public_apis_internal_privates_and_other_tables(self):
        for snippet in _HERMES_HYGIENE_CLEAN:
            self.assertEqual(_scan_hermes_core_hygiene(snippet), [], snippet)


# One Card creation point (#476): only `store_kanban.create_workstream_task` reaches Hermes `kanban_db.create_task`
# (attribute, import, alias or a ``getattr`` string), so its spawn-lock and pause checks cannot be bypassed, and only
# `config.kanban_spawn_lock` marks a board's spawn lock as held.
CARD_CREATION_OWNERS: dict[str, frozenset[str]] = {
    "create_task": frozenset({"foundation.store_kanban"}),
    "mark_spawn_lock_held": frozenset({"foundation.store_kanban", "config.config"}),
}


def _uses(source: str, name: str) -> list[int]:
    return sorted({getattr(node, "lineno", 0) for node in _walk(_parse(source))
                   if (isinstance(node, ast.Attribute) and node.attr == name)
                   or (isinstance(node, ast.Name) and node.id == name)
                   or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
                   or (isinstance(node, ast.alias) and node.name.rpartition(".")[2] == name)
                   or (isinstance(node, ast.Constant) and node.value == name)})


# The pause state is read in one place (#476): only the gate's module and the owner actions read the Trail's pause rows,
# only these modules reach the gate's state read (Card creation, owner pause / resume, status and the /v2 reads through
# status's readers), and no hook `register()` installs is a pause callback, so nothing on a tick, claim or completion
# reads or acts on it.
PAUSE_STATE_READERS: dict[str, frozenset[str]] = {
    "trail.pause": frozenset({"orchestrator.pause", "orchestrator.pause_actions", "orchestrator.pause_owner",
                              "orchestrator.pause_resume"}),
    "orchestrator.pause": frozenset({"", "orchestrator.pause_actions", "orchestrator.pause_resume", "orchestrator.panel",
                                     "orchestrator.start", "orchestrator.verify"}),
}


class TestOneCardCreationPoint(unittest.TestCase):
    def test_only_the_gate_and_the_owner_actions_read_the_pause_state(self):
        for reader, allowed in PAUSE_STATE_READERS.items():
            importers = {m for m, scan in SCANS.items() if reader in scan.top | scan.lazy}
            self.assertEqual(sorted(importers - allowed), [], reader)
            self.assertTrue(importers, reader)

    def test_no_registered_hook_is_a_pause_callback(self):
        calls = [n for n in _walk(_parse(_source(""))) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "register_hook" and len(n.args) == 2]
        callbacks = [ast.unparse(call.args[1]) for call in calls]
        self.assertTrue(callbacks)
        self.assertEqual([c for c in callbacks if "pause" in c], [])
        self.assertNotIn("kanban_task_claimed", (ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    def test_only_store_kanban_calls_hermes_create_task(self):
        for name, owners in CARD_CREATION_OWNERS.items():
            found = {m or "__init__": lines for m in MODULES if m not in owners and (lines := _uses(_source(m), name))}
            self.assertEqual(found, {}, name)
            self.assertTrue(all(_uses(_source(m), name) for m in owners), name)

    def test_scanner_flags_every_spelling(self):
        for snippet in ("from hermes_cli import kanban_db\nkanban_db.create_task(c, title='x')",
                        "import hermes_cli.kanban_db as kb\nkb.create_task", "from hermes_cli.kanban_db import create_task",
                        "from hermes_cli.kanban_db import create_task as make", "getattr(kb, 'create_task')(c)"):
            self.assertTrue(_uses(snippet, "create_task"), snippet)
        for snippet in ("create_workstream_task(conn, workstream='w')", "doc = 'calls create_task once'"):
            self.assertEqual(_uses(snippet, "create_task"), [], snippet)


# Strict 5-layer DAG (spec "Shape A"): a module may import only from its own layer or below.
LAYER_ORDER: tuple[str, ...] = ("Foundation", "Config & Storage", "Pure Core", "Domain Operations", "Adapters")
LAYER_RANK: dict[str, int] = {name: i for i, name in enumerate(LAYER_ORDER)}
MODULE_LAYERS: dict[str, str] = {
    "foundation": "Foundation",
    **dict.fromkeys(("config", "trail", "summaries"), "Config & Storage"),
    **dict.fromkeys(("verification", "harness", "metrics", "setup", "arena", "evals"), "Pure Core"),
    **dict.fromkeys(("repos", "orchestrator", "runtime", "projections"), "Domain Operations"),
    **dict.fromkeys(("entrypoints", "adapters", "dashboard", ""), "Adapters"),
}


def _layer_name(mod: str) -> str:
    return MODULE_LAYERS[mod.split(".")[0]]


def _layer(mod: str) -> int:
    return LAYER_RANK[_layer_name(mod)]


# Numbered layers and leaked roadmap labels are retired in favour of the named layers above (shrink-only ratchet).
_RETIRED_LABEL_RE = re.compile(r"\bLayer [0-4]\b|Verification Stack Phase|\bWave \d+\b|\bIA v2\b|Calm Signal Spine|"
                               r"DESIGN\.md Part 2")
RETIRED_LABEL_RATCHET: frozenset[str] = frozenset()


def _label_surfaces() -> list[Path]:
    docs = [p for p in ROOT.glob("*.md") if p.name != "THIRD_PARTY_NOTICES.md"]
    desktop = [p for ext in ("*.ts", "*.tsx") for p in (ROOT / "src/desktop").rglob(ext)]
    return [*docs, *(ROOT / "docs").rglob("*.md"), *(ROOT / ".factonio").glob("*.*"), *desktop, *MODULES.values()]


class TestLayeredDag(unittest.TestCase):
    def test_every_production_module_has_a_layer(self):
        self.assertEqual(sorted(m for m in MODULES if m.split(".")[0] not in MODULE_LAYERS), [])

    def test_layer_order_ranks_every_named_layer(self):
        self.assertEqual(set(MODULE_LAYERS.values()), set(LAYER_ORDER))
        self.assertEqual([LAYER_RANK[n] for n in LAYER_ORDER], list(range(5)))

    def test_no_numbered_layer_or_roadmap_labels(self):
        found = {p.relative_to(ROOT).as_posix() for p in _label_surfaces()
                 if _RETIRED_LABEL_RE.search(p.read_text(encoding="utf-8"))}
        self.assertEqual(found - RETIRED_LABEL_RATCHET, set())
        self.assertEqual(RETIRED_LABEL_RATCHET - found, set(), "stale ratchet entry, tighten RETIRED_LABEL_RATCHET")

    def test_retired_label_pattern_catches_every_wave_number(self):
        for label in ("Wave 1", "Wave 6", "Wave 10", "(Wave 42)", "Layer 0", "Layer 4"):
            self.assertRegex(label, _RETIRED_LABEL_RE)
        for text in ("Wave", "Waves 2", "Wave two", "Wave1", "Wave 1x", "microwave 3"):
            self.assertNotRegex(text, _RETIRED_LABEL_RE)

    def test_imports_never_point_up_a_layer(self):
        upward = sorted(
            f"{mod} ({_layer_name(mod)}) -> {dep} ({_layer_name(dep)})"
            for mod, scan in SCANS.items()
            for dep in scan.top | scan.lazy
            if _layer(dep) > _layer(mod)
        )
        self.assertEqual(upward, [])

    def test_eval_skills_standalone_import_closure_is_stdlib_only(self):
        # `python3 -S` drops site-packages, so any non-stdlib import in eval_skills' closure fails here.
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "tools" / "eval_skills.py"), "bloat", "skills/build", "--json"],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsInstance(json.loads(proc.stdout), dict)


ROOT_DIRS = frozenset({".factonio", ".github", "dashboard", "desktop", "docs", "skills", "src", "tests", "tools"})


def _tracked_paths() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, timeout=60, check=True)
    return [p for p in out.stdout.split("\0") if p]


def _shim_violations(source: str) -> list[str]:
    """The root shim is exactly: docstring, ``from __future__ import annotations``,
    ``from .src.factonio import register`` and ``__all__ = ["register"]`` (no re-export, alias or other statement)."""
    body = _parse(source).body
    kinds = [type(s).__name__ for s in body]
    if kinds != ["Expr", "ImportFrom", "ImportFrom", "Assign"]:
        return [f"statements {kinds}"]
    doc, future, shim, exports = body
    found = [] if isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant) and isinstance(
        doc.value.value, str) else ["first statement is not a docstring"]
    if not (isinstance(future, ast.ImportFrom) and future.module == "__future__" and future.level == 0
            and [a.name for a in future.names] == ["annotations"]):
        found.append("second statement is not `from __future__ import annotations`")
    if not (isinstance(shim, ast.ImportFrom) and shim.level == 1 and shim.module == "src.factonio"
            and [(a.name, a.asname) for a in shim.names] == [("register", None)]):
        found.append("third statement is not `from .src.factonio import register`")
    targets = [t.id for t in exports.targets if isinstance(t, ast.Name)] if isinstance(exports, ast.Assign) else []
    value = exports.value if isinstance(exports, ast.Assign) else None
    if not (targets == ["__all__"] and isinstance(value, (ast.List, ast.Tuple))
            and [type(e).__name__ for e in value.elts] == ["Constant"]
            and [e.value for e in value.elts if isinstance(e, ast.Constant)] == ["register"]):
        found.append('last statement is not `__all__ = ["register"]`')
    return found


class TestRepositoryRoot(unittest.TestCase):
    def test_root_holds_only_the_shim_and_allowlisted_directories(self):
        tracked = _tracked_paths()
        self.assertEqual({p for p in tracked if "/" not in p and p.endswith(".py")}, {"__init__.py"})
        # The live filesystem too, so an untracked stray module fails before it is ever committed.
        self.assertEqual(sorted(p.name for p in ROOT.glob("*.py")), ["__init__.py"])
        self.assertEqual({p.split("/")[0] for p in tracked if "/" in p}, ROOT_DIRS)
        self.assertEqual({p.split("/")[1] for p in tracked if p.startswith("src/") and p.count("/") > 1},
                         {"desktop", "factonio"})
        self.assertFalse(any(p.startswith("src/") and p.count("/") == 1 for p in tracked), "no loose files in src/")

    def test_root_init_is_a_thin_shim(self):
        self.assertEqual(_shim_violations((ROOT / "__init__.py").read_text(encoding="utf-8")), [])

    def test_shim_scanner_rejects_path_mutation_and_extra_statements(self):
        ok = '"""d"""\nfrom __future__ import annotations\nfrom .src.factonio import register\n__all__ = ["register"]\n'
        self.assertEqual(_shim_violations(ok), [])
        for bad in (ok.replace("from .src.factonio", "import sys\nfrom .src.factonio"),
                    ok + "sys.path.insert(0, 'src')\n", ok.replace(".src.factonio", "..src.factonio"),
                    ok.replace(".src.factonio", ".commands"), ok.replace('"""d"""', "x = 1"),
                    ok.replace("annotations", "division"), ok.replace("__all__", "names")):
            self.assertTrue(_shim_violations(bad), bad)

    def test_shim_scanner_rejects_extra_re_exports_and_aliases(self):
        ok = '"""d"""\nfrom __future__ import annotations\nfrom .src.factonio import register\n__all__ = ["register"]\n'
        for bad in (ok.replace("import register", "import PLUGIN_DIR, register"),
                    ok.replace("import register", "import register as register"),
                    ok.replace("import register", "import register as reg"),
                    ok.replace("import register", "import *"),
                    ok.replace('["register"]', '["PLUGIN_DIR", "register"]'),
                    ok.replace('["register"]', '[]'), ok.replace('["register"]', '"register"'),
                    ok.replace('["register"]', '[*names]'), ok.replace('["register"]', '[register]')):
            self.assertTrue(_shim_violations(bad), bad)
        self.assertEqual(_shim_violations(ok.replace('["register"]', '("register",)')), [])


IO_IMPORTS = frozenset({
    "subprocess", "socket", "urllib", "http", "sqlite3", "ftplib", "smtplib", "ssl", "shutil", "tempfile",
    "fcntl", "multiprocessing", "asyncio", "webbrowser",
})
# Pure-core modules and their ratcheted legacy I/O imports: a new import fails, and so does a stale entry.
PURE_CORE_RATCHET: dict[str, frozenset[str]] = {
    "foundation.vocabulary": frozenset(),
    "foundation.validators": frozenset(),
    "trail.render": frozenset(),
    "harness.profiles": frozenset(),
    "harness.profiles_parts.manifest_scan": frozenset(),
    "harness.profiles_parts.manifest_deps": frozenset(),
    "harness.profiles_parts.arch_baseline": frozenset(),
    "harness.profiles_parts.scaffold_rows": frozenset(),
    "verification.panel": frozenset(),
    "verification.formal": frozenset(),
    "verification.formal_parts.contracts": frozenset(),
    "verification.panel_parts.stamps": frozenset(),
    "verification.panel_parts.consensus": frozenset(),
    "verification.panel_parts.refs": frozenset(),
    "harness.schema": frozenset(),
    "harness.schema_parts.constants": frozenset(),
    "harness.schema_parts.glob_fields": frozenset(),
    "harness.schema_parts.hook_rules": frozenset(),
    "harness.schema_parts.run_text": frozenset(),
    "harness.markdown": frozenset(),
    "summaries.core": frozenset(),
    "foundation.ports": frozenset(),
    "foundation.registries": frozenset(),
    "harness.dep_policy": frozenset(),
    "adapters.reports.junit": frozenset(),
    "adapters.reports.lcov": frozenset(),
    "adapters.reports.coverage_py": frozenset(),
    "adapters.reports.flag_audit": frozenset(),
    "adapters.reports.otel_traces": frozenset(),
    "adapters.reports.cobertura": frozenset(),
    "adapters.reports.jacoco": frozenset(),
    "projections.taxonomy": frozenset(),
    "harness.reports": frozenset(),
    "harness.gaps": frozenset(),
    "harness.flags": frozenset(),
    "harness.o11y_starter": frozenset(),
    "harness.arch_starter": frozenset(),
    "harness.structure_starter": frozenset(),
    "metrics.otlp": frozenset(),
    "metrics.build_progress": frozenset(),
    "verification.land_gate": frozenset(),
    "verification.deferred_criteria": frozenset(),
    "verification.findings_ledger": frozenset(),
    "verification.rounds": frozenset(),
    "verification.retry_assessment": frozenset(),
}


UNSAFE_DESERIALIZERS = frozenset({"pickle", "marshal", "shelve", "dill", "cloudpickle", "jsonpickle"})


def _all_imports(source: str) -> set[str]:
    """Top-level names of every absolute import in ``source`` (lazy imports included)."""
    found: set[str] = set()
    for node in _walk(_parse(source)):
        if isinstance(node, ast.Import):
            found.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            found.add(node.module.split(".")[0])
    return found


def _factonio_imports(source: str) -> list[int]:
    """Lines importing ``factonio`` absolutely or anything relatively (a relative import reaches the package)."""
    return sorted(node.lineno for node in _walk(_parse(source))
                  if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").split(".")[0] == "factonio")
                  or isinstance(node, ast.Import) and any(a.name.split(".")[0] == "factonio" for a in node.names))


def _io_imports(source: str) -> set[str]:
    """Top-level names of stdlib I/O modules imported anywhere in ``source`` (lazy imports included)."""
    return _all_imports(source) & IO_IMPORTS


# Report Parsers turn bytes into a summary: beyond the Pure Core I/O ban they import no filesystem or OS module.
REPORT_PARSER_EXTRA_IO_IMPORTS = frozenset({"os", "io", "pathlib", "glob", "builtins", "importlib", "pty"})
# The only non-Foundation modules an adapter package (and its submodules) may import.
ADAPTER_IMPORT_ALLOWLIST: dict[str, frozenset[str]] = {"adapters.formal": frozenset({"verification.formal"})}
_OS_SPAWN_NAME = re.compile(r"exec|spawn|posix_spawn|fork|system|popen")


def _adapter_import_allowlist(mod: str) -> frozenset[str]:
    return frozenset().union(*(deps for pkg, deps in ADAPTER_IMPORT_ALLOWLIST.items()
                               if mod == pkg or mod.startswith(f"{pkg}.")))


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> dotted name for each aliased or ``from`` import binding (``import os as o`` -> ``os``; ``from
    ..git_cli import run_git as g`` -> ``..git_cli.run_git``; relative names keep their leading dots)."""
    aliases: dict[str, str] = {}
    for node in _walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({a.asname: a.name for a in node.names if a.asname})
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (f"{node.module}." if node.module else "")
            aliases.update({a.asname or a.name: f"{prefix}{a.name}" for a in node.names})
    return aliases


@functools.cache
def _resolved_calls(source: str) -> tuple[tuple[ast.Call, str], ...]:
    """Every call in ``source`` with its callee's dotted name: the leading import alias resolved and any package
    prefix before a ``git_cli`` segment dropped (``factonio.git_cli.run_git`` -> ``git_cli.run_git``)."""
    tree = _parse(source)
    aliases = _import_aliases(tree)
    out = []
    for call in (n for n in _walk(tree) if isinstance(n, ast.Call)):
        head, dot, rest = _dotted(call.func).partition(".")
        parts = f"{aliases.get(head, head)}{dot}{rest}".split(".")
        out.append((call, ".".join(parts[parts.index("git_cli"):] if "git_cli" in parts else parts)))
    return tuple(out)


def _str_typed(node: ast.AST | None) -> bool:
    """A string literal, f-string, string concatenation / ``%`` format, ``str()`` / ``.format()`` / ``.join()``."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _str_typed(node.left) or _str_typed(node.right)
    if isinstance(node, ast.IfExp):
        return _str_typed(node.body) or _str_typed(node.orelse)
    if isinstance(node, ast.Call):
        return _dotted(node.func) in {"str", "shlex.join"} or (
            isinstance(node.func, ast.Attribute) and node.func.attr in {"format", "join"})
    return False


def _report_io_calls(source: str) -> list[str]:
    """File, process and `git_cli` launcher calls a zero-I/O Report Parser must not make (aliases resolved)."""
    banned = _FILE_CALLS | _PROCESS_CALLS | _GIT_CLI_LAUNCHERS
    return [f"{call.lineno}: {name}" for call, name in _resolved_calls(source)
            if name in banned or _dotted(call.func) in banned]


def _spawn_violations(source: str) -> list[str]:
    """Process spawns that bypass `git_cli`: ``from os import`` of a spawn function, a process / ``os`` spawn call
    (``os`` aliases resolved), any ``shell=`` keyword and a shell-mode (string) `git_cli.run_process_captured`."""
    tree = _parse(source)
    found = [f"{n.lineno}: from os import {a.name}" for n in _walk(tree)
             if isinstance(n, ast.ImportFrom) and n.module == "os" for a in n.names if _OS_SPAWN_NAME.match(a.name)]
    for call, name in _resolved_calls(source):
        if name in _PROCESS_CALLS or name.startswith(("os.exec", "os.spawn", "os.posix_spawn", "os.fork")):
            found.append(f"{call.lineno}: {name}")
        elif any(k.arg == "shell" for k in call.keywords):
            found.append(f"{call.lineno}: {name}(shell=...)")
        elif name == "git_cli.run_process_captured" and _str_typed(_arg(call, frozenset({"cmd", "command"}))):
            found.append(f"{call.lineno}: {name}(<shell string>)")
    return found


class TestPureCore(unittest.TestCase):
    def test_pure_core_modules_gain_no_io_imports(self):
        for mod, allowed in PURE_CORE_RATCHET.items():
            found = _io_imports(_source(mod))
            self.assertEqual(found - allowed, set(), f"{mod}: new I/O import")
            self.assertEqual(allowed - found, set(), f"{mod}: stale ratchet entry, tighten PURE_CORE_RATCHET")

    def test_summaries_core_imports_only_vocabulary(self):
        self.assertEqual(set(SCANS["summaries.core"].top) | set(SCANS["summaries.core"].lazy), {"foundation.vocabulary"})

    def test_otlp_core_imports_only_foundation_and_pure_stdlib(self):
        deps = set(SCANS["metrics.otlp"].top) | set(SCANS["metrics.otlp"].lazy)
        self.assertTrue(deps and all(d.startswith("foundation.") for d in deps), deps)
        self.assertLessEqual(_all_imports(_source("metrics.otlp")),
                             {"__future__", "hashlib", "ipaddress", "json", "re", "dataclasses", "datetime",
                              "typing"})

    def test_io_scanner_sees_lazy_and_dotted_imports(self):
        src = "import os\nfrom urllib import parse\n\ndef f():\n    import subprocess.x\n    from .sqlite3 import y\n"
        self.assertEqual(_io_imports(src), {"urllib", "subprocess"})


# `/v2` read models never write, spawn or kick: `projections/*` and every `@router.get("/v2...")` route (with the
# dashboard helpers it reaches) neither import the background refresh / drain workers nor name a write or kick callee.
V2_FORBIDDEN_IMPORTS = ("repos.gate_refresh", "summaries.worker")
_V2_DENIED_NAMES = frozenset({"refresh_change_gate", "record_transition", "audit_harness", "approve_harness"})
_V2_DENIED_PREFIXES = ("kick_", "log_decision", "enqueue")


def _v2_denied(name: str) -> bool:
    return name in _V2_DENIED_NAMES or name.lstrip("_").startswith(_V2_DENIED_PREFIXES)


def _v2_denied_refs(nodes: list[ast.AST]) -> set[str]:
    """Deny-listed names referenced (called or passed) anywhere under ``nodes``."""
    found = set()
    for node in (n for root in nodes for n in _walk(root)):
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
        if name is not None and _v2_denied(name):
            found.add(name)
    return found


def _v2_get_routes(tree: ast.Module) -> list[ast.FunctionDef]:
    def is_v2_get(dec: ast.expr) -> bool:
        return (isinstance(dec, ast.Call) and _dotted(dec.func) == "router.get" and bool(dec.args)
                and isinstance(dec.args[0], ast.Constant) and str(dec.args[0].value).startswith("/v2"))
    return [f for f in tree.body if isinstance(f, ast.FunctionDef) and any(is_v2_get(d) for d in f.decorator_list)]


def _v2_route_violations(source: str) -> dict[str, set[str]]:
    """``{route: deny-listed names}`` reached from each `/v2` GET route through same-module functions."""
    tree = _parse(source)
    local = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
    out = {}
    for route in _v2_get_routes(tree):
        seen, todo = {route.name}, [route]
        while todo:
            fn = todo.pop()
            for name in {n.id for n in _walk(fn) if isinstance(n, ast.Name)} & set(local) - seen:
                seen.add(name)
                todo.append(local[name])
        out[route.name] = _v2_denied_refs([local[n] for n in seen])
    return out


class TestV2ReadModelsHaveNoSideEffects(unittest.TestCase):
    def test_projections_import_no_refresh_drain_or_process_modules(self):
        mods = [m for m in MODULES if m == "projections" or m.startswith("projections.")]
        self.assertTrue({"projections.taxonomy", "projections.events", "projections.watermark", "projections.repos",
                         "projections.ledger", "projections.inbox"}
                        <= set(mods), mods)
        for mod in mods:
            with self.subTest(mod=mod):
                deps = SCANS[mod].top | SCANS[mod].lazy
                self.assertEqual(sorted(d for d in deps if d.startswith(V2_FORBIDDEN_IMPORTS)), [])
                self.assertNotIn("subprocess", _all_imports(_source(mod)))
                self.assertEqual(_v2_denied_refs([_parse(_source(mod))]), set())

    def test_only_the_status_read_imports_the_build_progress_git_gatherer(self):
        importers = sorted(m for m, s in SCANS.items() if "metrics.build_progress_evidence" in s.top | s.lazy)
        self.assertEqual(importers, ["orchestrator.panel"])

    def test_v2_get_routes_reach_no_write_or_kick_helper(self):
        violations = _v2_route_violations(_source("dashboard.plugin_api"))
        self.assertTrue({"v2_events", "v2_meta_taxonomy", "v2_repos", "v2_repo", "v2_repo_harness", "v2_policy",
                         "v2_trail", "v2_workstreams", "v2_workstream_detail", "v2_inbox", "v2_inbox_item"}
                        <= set(violations), violations)
        self.assertEqual({k: v for k, v in violations.items() if v}, {})

    def test_the_v2_scanners_flag_direct_and_transitive_side_effects(self):
        src = ('@router.get("/v2/x")\ndef a(request):\n    return _helper()\n\n'
               'def _helper():\n    _kick_summary_drainer()\n    return _trail.log_decision_idempotent\n\n'
               '@router.get("/v2/y")\ndef b(request):\n    return _repos.refresh_change_gate(1)\n\n'
               '@router.get("/cards")\ndef c():\n    _kick_gate_refresh()\n\n'
               '@router.post("/v2/z")\ndef d():\n    record_transition()\n')
        self.assertEqual(_v2_route_violations(src), {"a": {"_kick_summary_drainer", "log_decision_idempotent"},
                                                     "b": {"refresh_change_gate"}})
        for name in ("kick_gate_refresh_if_due", "_kick_gate_refresh", "log_decision", "enqueue_summary",
                     "_enqueue", "audit_harness", "approve_harness", "record_transition"):
            self.assertTrue(_v2_denied(name), name)
        for name in ("approve_harness_action", "kicker", "decision_log", "harness_audit", "read_watermark"):
            self.assertFalse(_v2_denied(name), name)


# The dep cache materializes and seals snapshots through copy-on-write clones only (FICLONE / clonefile): its shell
# writes nothing but `os.open` files (meta.json, .cow-probe) and copies no bytes.
_BYTE_COPY_CALLS = frozenset({"os.sendfile", "os.copy_file_range", "os.splice", "io.open", "open", "builtins.open"})
_BYTE_WRITE_METHODS = frozenset({"write_bytes", "write_text"})


def _byte_copy_calls(source: str) -> list[str]:
    """``<line>: <callee>`` of every ``shutil.*``, `_BYTE_COPY_CALLS`, ``Path.write_bytes`` / ``write_text`` and
    non-``os.open`` ``open`` call in ``source`` (import aliases resolved), in line order."""
    found = []
    for call, name in _resolved_calls(source):
        last = name.rsplit(".", 1)[-1]
        if name.startswith("shutil.") or name in _BYTE_COPY_CALLS or last in _BYTE_WRITE_METHODS \
                or (last == "open" and name != "os.open"):
            found.append((call.lineno, f"{call.lineno}: {name}"))
    return [text for _, text in sorted(found)]


class TestDepCacheNoByteCopy(unittest.TestCase):
    def test_dep_snapshot_contains_no_byte_copy_call(self):
        self.assertEqual(_byte_copy_calls(_source("harness.dep_snapshot")), [])

    def test_the_byte_copy_scanner_catches_every_form(self):
        src = ("import shutil\nimport io\nfrom shutil import copyfile as cf\nfrom pathlib import Path\n"
               "shutil.copytree(a, b)\ncf(a, b)\nos.sendfile(1, 2, 0, 9)\nos.copy_file_range(1, 2, 9)\n"
               "open(p, 'wb')\nio.open(p, 'w')\nPath(p).write_bytes(b'')\n(p / 'x').write_text('')\np.open('w')\n"
               "os.open(p, 0)\nos.write(fd, b'')\n")
        self.assertEqual(_byte_copy_calls(src), ["5: shutil.copytree", "6: shutil.copyfile", "7: os.sendfile",
                                                 "8: os.copy_file_range", "9: open", "10: io.open",
                                                 "11: write_bytes", "12: write_text", "13: p.open"])


def _instability(graph: dict[str, set[str]]) -> dict[str, tuple[int, int]]:
    """``{module: (Ce, Ca + Ce)}`` so ``I = Ce / (Ca + Ce)`` compares without float rounding."""
    afferent = {m: 0 for m in graph}
    for deps in graph.values():
        for dep in deps:
            afferent[dep] = afferent.get(dep, 0) + 1
    return {m: (len(graph.get(m, ())), len(graph.get(m, ())) + afferent.get(m, 0)) for m in afferent}


def _sdp_violations(graph: dict[str, set[str]], sources: set[str] | None = None) -> set[tuple[str, str]]:
    """Edges ``a -> b`` (``a`` in ``sources``) onto a less stable module: ``I(b) > I(a)``."""
    inst = _instability(graph)
    return {
        (a, b) for a, deps in graph.items() if sources is None or a in sources for b in deps
        if inst[b][0] * inst[a][1] > inst[a][0] * inst[b][1]
    }


# Per-module legacy SDP violations (none left: `metrics/` split into `kpi` / `cards` behind its facade).
SDP_RATCHET: frozenset[tuple[str, str]] = frozenset()


class TestStableDependencies(unittest.TestCase):
    def setUp(self):
        self.graph = {m: set(s.top) | set(s.lazy) for m, s in SCANS.items()}

    def test_component_graph_has_zero_sdp_violations(self):
        components: dict[str, set[str]] = {}
        for mod, deps in self.graph.items():
            comp = mod.split(".")[0]
            components.setdefault(comp, set()).update(d.split(".")[0] for d in deps if d.split(".")[0] != comp)
        self.assertEqual(set(components), set(MODULE_LAYERS))
        self.assertEqual(_sdp_violations(components), set())

    def test_module_graph_sdp_is_ratcheted(self):
        # Package facades (`__init__` re-export modules) depend on their own volatile submodules by design.
        non_facade = {m for m in self.graph if MODULES[m].name != "__init__.py"}
        found = _sdp_violations(self.graph, non_facade)
        self.assertEqual(found - SDP_RATCHET, set(), "new instability-inverting edge")
        self.assertEqual(SDP_RATCHET - found, set(), "stale SDP ratchet entry, tighten SDP_RATCHET")

    def test_sdp_detector_flags_a_dependency_on_a_less_stable_module(self):
        # `stable` (I = 1/3, two dependents) must not depend on `volatile` (I = 2/3): only that edge is reported.
        graph = {"x": {"stable"}, "y": {"stable"}, "stable": {"volatile"}, "volatile": {"p", "q"}, "p": set(),
                 "q": set()}
        self.assertEqual(_sdp_violations(graph), {("stable", "volatile")})
        self.assertEqual(_sdp_violations(graph, {"x", "y"}), set())


class TestQualityFloor(unittest.TestCase):
    def setUp(self):
        self.pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_ruff_selects_bugbear_and_complexity_with_a_bounded_threshold(self):
        lint = self.pyproject["tool"]["ruff"]["lint"]
        self.assertTrue({"E9", "F", "B", "C901"} <= set(lint["select"]), lint["select"])
        self.assertLessEqual(lint["mccabe"]["max-complexity"], 10)
        self.assertEqual(lint.get("ignore", []), [])
        # The only per-file ignore is FastAPI's Query(...)/Depends(...) default idiom.
        self.assertEqual(lint.get("per-file-ignores", {}), {"dashboard/plugin_api.py": ["B008"]})

    def test_mypy_files_exist_and_cover_the_typed_core(self):
        mypy = self.pyproject["tool"]["mypy"]
        files = mypy["files"]
        self.assertEqual([f for f in files if not (ROOT / f).exists()], [])
        self.assertEqual(mypy["mypy_path"], "src")
        self.assertEqual(files, ["__init__.py", "src/factonio", "dashboard", "tools"])
        self.assertTrue(mypy["check_untyped_defs"])
        self.assertTrue(mypy["warn_unused_ignores"])
        self.assertIs(mypy["explicit_package_bases"], True)
        self.assertIs(mypy["warn_redundant_casts"], True)

    def test_mypy_files_cover_every_production_module_and_verification_tool(self):
        files = set(self.pyproject["tool"]["mypy"]["files"])
        rels = {p.relative_to(ROOT).as_posix() for p in MODULES.values()}
        self.assertIn("__init__.py", files)
        self.assertTrue({"src/factonio/harness/__init__.py", "dashboard/plugin_api.py"} <= rels, rels)
        self.assertEqual(sorted(r for r in rels if not any(r.startswith(f"{f}/") for f in files)), [])
        self.assertIn("tools", files)
        tools = {p.relative_to(ROOT).as_posix() for p in (ROOT / "tools").glob("*.py")}
        self.assertTrue({"tools/capture_readme_media.py", "tools/check_repo_integrity.py",
                         "tools/code_health_check.py", "tools/eval_skills.py", "tools/formal_trace_check.py",
                         "tools/mutation_check.py"} <= tools, tools)
        self.assertEqual(sorted(t for t in tools if t not in files and t.split("/")[0] not in files), [])

    def test_full_verification_is_explicit_and_desktop_tests_stay_required(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.full_suite", ci)
        self.assertIn('suite+=(--full)', ci)
        self.assertIn('tools/run_tests.py "${suite[@]}"', ci)
        self.assertIn('cold_sidebar_probe.py --scale proposal', ci)
        self.assertIn('sidebar_history_probe.py measure --scale contract', ci)
        hooks = json.loads((ROOT / ".factonio/harness.json").read_text(encoding="utf-8"))["hooks"]
        self.assertTrue(any(h["command"] == "bun run desktop:test" and not h["optional"] for h in hooks))
        self.assertNotIn("run: bun run desktop:test", ci)

    def test_ci_and_required_harness_hooks_run_the_floor_without_extra_arguments(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for cmd in ("uvx ruff check .", "uvx mypy"):
            self.assertRegex(ci, rf"(?m)^\s+run: {re.escape(cmd)}$")
        self.assertNotIn("--select", ci)
        manifest = json.loads((ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        hooks = {h["name"]: h for h in manifest["hooks"]}
        for name, cmd in (("ruff-static", "uvx ruff check ."), ("mypy-core", "uvx mypy")):
            self.assertEqual(hooks[name]["command"], cmd)
            self.assertEqual(hooks[name]["kind"], "static_check")
            self.assertFalse(hooks[name]["optional"])
            self.assertIn(cmd, manifest["phases"]["drive"])

    def test_property_and_code_health_hooks_are_required_and_wired_into_ci(self):
        manifest = json.loads((ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        hooks = {h["name"]: h for h in manifest["hooks"]}
        prop = hooks["property-tests"]
        self.assertEqual((prop["kind"], prop["optional"]), ("property_test", False))
        self.assertEqual(prop["command"], "uv run --with hypothesis==6.131.9 --with ruamel.yaml==0.18.16 python3 -m unittest tests/property_tests.py -v")
        # Not `test_*.py`: plain `unittest discover -s tests` stays free of third-party dependencies.
        self.assertTrue((ROOT / "tests" / "property_tests.py").is_file())
        health = hooks["code-health"]
        self.assertEqual((health["kind"], health["optional"], health["command"]),
                         ("code_health", False, "python3 tools/code_health_check.py"))
        self.assertEqual((health["max_crap"], health["max_clone_percent"], health["changed_only"]), (10, 5, True))
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for needle in ("coverage==7.8.0", 'FACTONIO_COVERAGE_JSON="$COV_DIR/coverage.json"', "--run-hooks"):
            self.assertIn(needle, ci)
        self.assertIn("src/factonio", self.pyproject["tool"]["mypy"]["files"])

    def test_mutation_core_hook_and_manifest_are_required_and_wired_into_ci(self):
        manifest = json.loads((ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        hook = {h["name"]: h for h in manifest["hooks"]}["mutation-core"]
        self.assertEqual((hook["kind"], hook["optional"], hook["command"]),
                         ("mutation", False, "python3 tools/mutation_check.py"))
        self.assertEqual((hook["manifest_path"], hook["min_kill_rate"], hook["max_mutants"], hook["changed_only"]),
                         (".factonio/mutation_manifest.json", 80, 60, True))
        mutants = json.loads((ROOT / hook["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(sorted(t["path"] for t in mutants["targets"]),
                         sorted(MODULES[m].relative_to(ROOT).as_posix() for m in PURE_CORE_RATCHET))
        self.assertTrue((ROOT / "tests" / "test_mutation_hardening.py").is_file())
        self.assertTrue((ROOT / "tests" / "test_mutation_hardening_core.py").is_file())
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('--base "$BASE"', ci)
        self.assertIn("--run-hooks", ci)

    # Optional stdlib import fallbacks (`fcntl`, `tomllib`) are the only permitted type-ignore lines
    # in production Python (shrink-only ratchet; zero noqa suppressions allowed anywhere).
    TYPE_IGNORE_RATCHET: dict[str, int] = {
        "config.config": 1,
        "harness.approval": 1,
        "harness.runtime": 1,
        "summaries.store": 1,
        "trail.store": 1,
    }

    @staticmethod
    def _scan_suppressions(source: str) -> tuple[list[int], list[int]]:
        """Line numbers of real comment tokens carrying ``# noqa`` or ``# type: ignore`` (strings ignored)."""
        noqa, type_ignore = [], []
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            comment = tok.string.lower()
            if re.search(r"#\s*(?:(?:ruff|flake8)\s*:\s*)?noqa\b", comment):
                noqa.append(tok.start[0])
            if re.search(r"#\s*type:\s*ignore\b", comment):
                type_ignore.append(tok.start[0])
        return noqa, type_ignore

    def test_no_noqa_and_ratcheted_type_ignore_in_production_modules(self):
        noqa_found: dict[str, list[int]] = {}
        ti_counts: dict[str, int] = {}
        for mod in sorted(MODULES):
            noqa, ti = self._scan_suppressions(_source(mod))
            if noqa:
                noqa_found[mod or "__init__"] = noqa
            if ti:
                ti_counts[mod or "__init__"] = len(ti)
        self.assertEqual(noqa_found, {}, "split complex functions instead of adding # noqa")
        for mod, count in ti_counts.items():
            cap = self.TYPE_IGNORE_RATCHET.get(mod, 0)
            self.assertLessEqual(count, cap, f"{mod}: {count} `# type: ignore` exceeds ratchet {cap}")
        stale = [m for m, cap in self.TYPE_IGNORE_RATCHET.items() if ti_counts.get(m, 0) < cap]
        self.assertEqual(stale, [], f"stale TYPE_IGNORE_RATCHET entries, tighten: {stale}")

    def test_suppression_scanner_ignores_strings_and_catches_comments(self):
        src = (
            'x = "# noqa: C901"\n'
            'y = "# type: ignore"\n'
            "z = 1  # noqa: F401\n"
            "w = 2  # type: ignore[misc]\n"
            "# ruff: noqa: C901\n"
            "# flake8: noqa\n"
        )
        self.assertEqual(self._scan_suppressions(src), ([3, 5, 6], [4]))

    def test_ci_ruff_label_matches_pyproject_complexity(self):
        max_cc = self.pyproject["tool"]["ruff"]["lint"]["mccabe"]["max-complexity"]
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        labels = [int(m) for m in re.findall(r"C901<=(\d+)", ci)]
        self.assertTrue(labels, "ci.yml should name the C901 threshold")
        self.assertEqual(set(labels), {max_cc}, f"ci.yml C901 labels {labels} != pyproject max-complexity {max_cc}")

    MAX_AGENTS_MD_BYTES = 1500

    def test_agents_md_stays_within_minimal_byte_budget(self):
        agents = ROOT / "AGENTS.md"
        self.assertTrue(agents.is_file())
        size = agents.stat().st_size
        self.assertLessEqual(
            size, self.MAX_AGENTS_MD_BYTES,
            f"AGENTS.md is {size} bytes (ceiling {self.MAX_AGENTS_MD_BYTES} B); move rules into tests/lints, not prose",
        )


# Test-suite governance: every `tests/test_*.py` belongs to one `.factonio/harness.json` `feature_map` subsystem, and
# the ratchets below only ever shrink (a grown file, a new oversized file and a stale entry all fail).
TEST_DOMAINS = frozenset({
    "arena", "cli", "dashboard-api", "desktop-ui", "eval", "formal-verification", "foundation", "harness",
    "issue-intake", "observability", "orchestrator", "plugin", "repo-tooling", "repos", "setup", "skills", "summaries",
})


def _domain(name: str, *files: str) -> dict[str, str]:
    return {f"tests/test_{f}.py": name for f in files}


TEST_SUITE_DOMAIN: dict[str, str] = {
    **_domain("arena", "arena"),
    **_domain("cli", "cli_and_tools", "declarative_adapters", "owner_cli_e2e"),
    **_domain("dashboard-api", "dashboard_identity_and_settings", "mechanical_verify_dashboard", "v2_interventions",
              "mechanical_verify_live_progress", "v2_foundation", "v2_insights", "insights_observation",
              "insights_performance_summary", "insights_hook_isolation", "v2_taxonomy",
              "v2_repos_policy", "v2_trail_ledger", "v2_workstreams", "v2_inbox", "v2_evidence_draft",
              "v2_unit_rail", "projection_store", "v2_specialists", "v2_workstream_pause",
              "v2_retry_history", "v2_retry_rounds"),
    **_domain("desktop-ui", "desktop_plugin", "desktop_rail_chromium", "desktop_insights_chromium"),
    **_domain("eval", "eval_skills", "eval_portability", "eval_outcomes"),
    **_domain("formal-verification", "formal_verification", "formal_backend_contracts", "formal_starters"),
    **_domain("foundation", "architecture_invariants", "foundation_layer", "glossary_canonical_writers",
              "glossary_read_compat", "mutation_hardening", "mutation_hardening_core",
              "mutation_hardening_profiles", "mutation_hardening_dep_cache", "mutation_hardening_reports",
              "mutation_hardening_arch_rules", "mutation_hardening_land_gate", "mutation_hardening_cold_read"),
    **_domain("harness", "code_health_and_profiles", "harness_approval", "harness_gates_and_baselines",
              "harness_non_hook_failure_display", "large_repo_scan_truncation", "mechanical_checks",
              "mechanical_verify_git_edges", "mechanical_verify_setup_command", "mutation_and_sensitivity",
              "polyglot_adaptability", "stack_pack_contracts", "verify_harness", "harness_v3_and_migrate",
              "runner_contracts", "report_parser_contracts", "harness_report_gate", "harness_cache_env", "mypy_cache_slots",
              "harness_read_only_probes", "harness_exclusive_hooks", "mv_checkout_slots", "dep_cache",
              "storage_diagnostics", "harness_schema_v4", "harness_schema_v4_core", "starter_helpers",
              "stateful_core_audit", "harness_gap_report", "feature_flags",
              "o11y_starters", "python_architecture_rules", "journey_contracts", "journey_loosening",
              "harness_init_declared_starters", "host_contention", "mv_failure_evidence", "checked_directory"),
    **_domain("issue-intake", "issue_intake"),
    **_domain("observability", "build_progress", "historical_merge_pr_compat", "merged_pr_unit_settlement", "metrics_history",
              "pre_pr_sequential_unit_folding", "publish_promote_and_trail_path_scrub", "recall_and_principles",
              "tenant_first_cards_pagination", "otlp_core", "otlp_export", "trail", "trail_package", "unified_trail_recording", "watchdog_liveness", "watchdog_metrics_api",
              "status_watchdog_finding", "workstream_card_attention"),
    **_domain("orchestrator", "define_executable_tests", "define_use_cases", "journey_receipts", "mechanical_verify_gate",
              "orchestrator_and_repos", "orchestrator_facade", "orchestrator_unit_guards", "verify_panel",
              "workstream_modes", "workstream_done", "workstream_pause", "workstream_pause_state", "workstream_pause_stores", "workstream_pause_gate",
              "workstream_pause_resume", "workstream_pause_forge",
              "findings_ledger", "verify_reports", "retry_limit", "non_code_findings"),
    **_domain("plugin", "plugin_registration"),
    **_domain("repo-tooling", "repo_integrity", "run_tests", "journey_dogfood", "owner_release_policy",
              "owner_release_workflows"),
    **_domain("repos", "close_archive", "countersign", "generated_drift_restack", "local_and_ghes_repos",
              "land_gate_wiring", "local_landing_release", "deferred_criteria", "post_publication_criteria", "merge_method_and_ask_defaults", "overlap_rebase_policy", "pr_gate_and_git", "publish_pr", "registry_rulesets_and_clone_paths",
              "repos_facade", "stacked_prs", "superseded_checks", "worktree_audit", "worktree_housekeeping", "forge_contracts", "cache_gc",
              "specialist_examples"),
    **_domain("setup", "profile_and_models", "specialist_reviewers"),
    **_domain("skills", "skill_debias_behavior", "skill_debias_build_code", "skill_outcome_guidance"),
    **_domain("summaries", "summaries", "summary_api_enrichment", "summary_triggers"),
}
# Legacy single-PR / regression files: new tests go into the owning domain suite, so these never grow.
SINGLE_PR_TEST_RATCHET: dict[str, int] = {
    "tests/test_glossary_canonical_writers.py": 279,
    "tests/test_harness_non_hook_failure_display.py": 120,
    "tests/test_historical_merge_pr_compat.py": 316,
    "tests/test_large_repo_scan_truncation.py": 209,
    "tests/test_merged_pr_unit_settlement.py": 223,
    "tests/test_pre_pr_sequential_unit_folding.py": 126,
    "tests/test_publish_promote_and_trail_path_scrub.py": 205,
    "tests/test_skill_debias_behavior.py": 121,
    "tests/test_skill_debias_build_code.py": 117,
}
MAX_PYTHON_TEST_LOC = 2000
LARGE_TEST_FILE_RATCHET: dict[str, int] = {
    "tests/test_eval_skills.py": 2045,
    "tests/test_harness_gates_and_baselines.py": 3924,
    "tests/test_mechanical_verify_gate.py": 2312,
    "tests/test_mutation_hardening_core.py": 3478,
    "tests/test_verify_harness.py": 2117,
    "tests/test_watchdog_metrics_api.py": 3618,
}
MAX_DESKTOP_TEST_LOC = 1250
DESKTOP_LARGE_TEST_FILE_RATCHET: dict[str, int] = {}
DESKTOP_PLUGIN_TEST = "tests/test_desktop_plugin.py"
MAX_DESKTOP_PLUGIN_TEST_LOC = 250


def _check_domain_registry(on_disk: set[str], registry: dict[str, str], valid_domains: frozenset[str]) -> list[str]:
    """Unregistered files on disk, stale registry entries and entries naming an undeclared subsystem."""
    found = [f"{p}: unregistered test file, add it to TEST_SUITE_DOMAIN" for p in on_disk - set(registry)]
    found += [f"{p}: stale TEST_SUITE_DOMAIN entry, file is missing" for p in set(registry) - on_disk]
    found += [f"{p}: undeclared domain {d!r}" for p, d in registry.items() if d not in valid_domains]
    return sorted(found)


def _ratchet_entry_violation(path: str, cap: int, loc: int | None, ceiling: int) -> str | None:
    if loc is None:
        return f"{path}: stale ratchet entry, file is missing"
    if loc <= ceiling:
        return f"{path}: stale ratchet entry, {loc} LOC is within the {ceiling} LOC ceiling; remove it"
    if loc > cap:
        return f"{path}: grew to {loc} LOC past its ratcheted {cap} LOC"
    return None


def _check_loc_ratchet(counts: dict[str, int], *, ceiling: int, ratchet: dict[str, int]) -> list[str]:
    """Unratcheted files over ``ceiling`` plus missing, no-longer-oversized and grown ratchet entries."""
    found = [f"{p}: {loc} LOC exceeds the {ceiling} LOC ceiling" for p, loc in counts.items()
             if p not in ratchet and loc > ceiling]
    for path, cap in ratchet.items():
        violation = _ratchet_entry_violation(path, cap, counts.get(path), ceiling)
        if violation:
            found.append(violation)
    return sorted(found)


def _check_single_pr_ratchet(counts: dict[str, int], ratchet: dict[str, int], registry: dict[str, str]) -> list[str]:
    """Ratcheted 1-PR files that are missing (stale), unregistered or grown past their cap."""
    found: list[str] = []
    for path, cap in ratchet.items():
        loc = counts.get(path)
        if loc is None:
            found.append(f"{path}: stale SINGLE_PR_TEST_RATCHET entry, file is missing; remove it")
            continue
        if path not in registry:
            found.append(f"{path}: not registered in TEST_SUITE_DOMAIN")
        if loc > cap:
            found.append(f"{path}: grew to {loc} LOC past its ratcheted {cap} LOC")
    return sorted(found)


_SHELL_CALLS = frozenset({"os.system", "os.popen"})
_PROCESS_CALLS = frozenset({"subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.check_call",
                            "subprocess.call", *_SHELL_CALLS})
_FILE_CALLS = frozenset({"Path", "pathlib.Path", "open", "io.open", "os.path.join"})
_GIT_CLI_LAUNCHERS = frozenset(f"git_cli.{f}" for f in ("run_process_captured", "run_command", "run_git", "run_git_ro",
                                                        "run_gh", "run_glab"))
LIVE_ROOT_NAMES = frozenset({"PLUGIN_ROOT", "ROOT", "REPO_ROOT"})
_LIVE_ROOT_STRINGS = frozenset({".", "./"})
_DOGFOOD_TOOLS = ("mutation_check.py", "formal_trace_check.py")
_DOGFOOD_MAIN_RECEIVERS = frozenset({"mutation_check", "formal_trace_check", "tool"})
_ARGV_KEYWORDS = frozenset({"args", "command", "cmd"})


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _strings(node: ast.AST) -> list[str]:
    return [n.value for n in _walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _call_strings(call: ast.Call) -> list[str]:
    return [s for arg in [*call.args, *(k.value for k in call.keywords)] for s in _strings(arg)]


def _arg(call: ast.Call, keywords: frozenset[str]) -> ast.AST | None:
    """The first positional argument, else the first keyword argument named in ``keywords``."""
    return call.args[0] if call.args else next((k.value for k in call.keywords if k.arg in keywords), None)


def _argv_nodes(call: ast.Call) -> list[ast.AST]:
    """Positional arguments plus the ``args=`` / ``command=`` / ``cmd=`` argv keyword of a process call."""
    return [*call.args, *(k.value for k in call.keywords if k.arg in _ARGV_KEYWORDS)]


def _is_bundle(text: str) -> bool:
    return text == "plugin.js" or text.endswith("/plugin.js")


def _calls(source: str) -> list[ast.Call]:
    return [n for n in _walk(_parse(source)) if isinstance(n, ast.Call)]


def _bundle_path(node: ast.AST) -> bool:
    """``Path`` / ``open`` / ``os.path.join`` / ``/`` building a path to the Desktop bundle."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return any(isinstance(side, ast.Constant) and isinstance(side.value, str) and _is_bundle(side.value)
                   for side in (node.left, node.right))
    if isinstance(node, ast.Call) and _dotted(node.func) in _FILE_CALLS:
        return any(_is_bundle(s) for s in _call_strings(node))
    return False


def _spawns_node(call: ast.Call) -> bool:
    """An explicit argv whose program, after a leading ``env`` and its ``K=V`` args, is ``node`` / ``.../node``."""
    argv = _arg(call, _ARGV_KEYWORDS)
    elts = argv.elts if isinstance(argv, (ast.List, ast.Tuple)) else [argv]
    words = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in elts]
    if words[:1] == ["env"]:
        words = list(itertools.dropwhile(lambda w: w is not None and "=" in w, words[1:]))
    return bool(words) and isinstance(words[0], str) and (words[0] == "node" or words[0].endswith("/node"))


def _shell_process(call: ast.Call) -> bool:
    """``os.system`` / ``os.popen`` or a ``shell=`` keyword that is not a literal falsy value (fail closed)."""
    shell = next((k.value for k in call.keywords if k.arg == "shell"), None)
    return _dotted(call.func) in _SHELL_CALLS or (shell is not None and not (
        isinstance(shell, ast.Constant) and not shell.value))


def _bundle_process(call: ast.Call) -> bool:
    if _dotted(call.func) in ("shutil.which", "which"):
        return any(s == "node" for s in _call_strings(call))
    if _dotted(call.func) not in _PROCESS_CALLS:
        return False
    names = {n.id for n in _walk(call) if isinstance(n, ast.Name)}
    return _spawns_node(call) or "PLUGIN_JS" in names or any(_is_bundle(s) for s in _call_strings(call))


def _process_violation(call: ast.Call) -> str | None:
    if _dotted(call.func) in _PROCESS_CALLS and _shell_process(call):
        return "shell process (pass an explicit argv list, never shell=True / os.system / os.popen)"
    return "node / plugin.js process" if _bundle_process(call) else None


def _scan_desktop_bundle_refs(source: str) -> list[str]:
    """Lines building a `desktop/plugin.js` path, spawning ``node`` or running a shell string (AST only: plain
    string data is ignored)."""
    tree = _parse(source)
    found = {f"line {getattr(n, 'lineno', 0)}: desktop/plugin.js path" for n in _walk(tree) if _bundle_path(n)}
    found |= {f"line {c.lineno}: {v}" for c in _calls(source) if (v := _process_violation(c))}
    return sorted(found, key=lambda s: (int(s.split()[1].rstrip(":")), s))


def _live_root(node: ast.AST | None) -> bool:
    """``node`` names the live checkout (``PLUGIN_ROOT`` / ``ROOT`` / ``REPO_ROOT`` / ``"."``)."""
    if node is None:
        return False
    return any((isinstance(n, ast.Name) and n.id in LIVE_ROOT_NAMES)
               or (isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in _LIVE_ROOT_STRINGS)
               for n in _walk(node))


def _runs_dogfood(strings: list[str]) -> bool:
    text = " ".join(strings)
    tokens = set(text.split())
    return any(t in text for t in _DOGFOOD_TOOLS) or {"harness", "--run-hooks"} <= tokens


def _process_dogfood(call: ast.Call) -> bool:
    """A subprocess running a verification tool from the live checkout (``cwd`` omitted, live, or live argv)."""
    if _dotted(call.func) not in _PROCESS_CALLS or not _runs_dogfood(_call_strings(call)):
        return False
    cwd = next((k.value for k in call.keywords if k.arg == "cwd"), None)
    live_tokens = any(set(s.split()) & _LIVE_ROOT_STRINGS for s in _call_strings(call))
    return cwd is None or _live_root(cwd) or any(_live_root(a) for a in _argv_nodes(call)) or live_tokens


def _keyword_true(call: ast.Call, name: str) -> bool:
    return any(k.arg == name and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords)


def _in_process_dogfood(call: ast.Call) -> bool:
    """``check_harness(live, run_hooks=True)``, ``run_harness_hooks(live)``, ``os.chdir(live)``, ``x.main(live)``
    and CLI ``run("harness", "check", live, "--run-hooks")``."""
    name = _dotted(call.func)
    first = _arg(call, frozenset({"repo_spec", "repo_path", "path"}))
    last = name.rsplit(".", 1)[-1]
    if last == "check_harness":
        return _keyword_true(call, "run_hooks") and _live_root(first)
    if last == "run_harness_hooks" or name == "os.chdir":
        return _live_root(first)
    if isinstance(call.func, ast.Attribute) and last == "main":
        receiver = _dotted(call.func.value).rsplit(".", 1)[-1]
        return receiver in _DOGFOOD_MAIN_RECEIVERS and any(_live_root(a) for a in [*call.args, *call.keywords])
    cli = [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return {"harness", "--run-hooks"} <= set(cli) and any(_live_root(a) for a in call.args)


def _live_defaults(tree: ast.AST) -> list[int]:
    """Lines of function definitions defaulting a parameter to the live checkout (``cwd: Path = PLUGIN_ROOT``)."""
    lines = []
    for fn in _walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            defaults = [*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)]
            lines += [d.lineno for d in defaults if isinstance(d, ast.Name) and d.id in LIVE_ROOT_NAMES]
    return lines


def _scan_live_dogfood_calls(source: str) -> list[str]:
    """Lines running `tools/mutation_check.py`, `tools/formal_trace_check.py` or `harness check --run-hooks`
    against the live checkout instead of a temp fixture."""
    found = {f"line {c.lineno}: live-checkout verification tool run" for c in _calls(source)
             if _process_dogfood(c) or _in_process_dogfood(c)}
    found |= {f"line {n}: live-checkout default argument" for n in _live_defaults(_parse(source))}
    return sorted(found, key=lambda s: (int(s.split()[1].rstrip(":")), s))


_REAL_HOME_CALLS = frozenset({"Path.home", "pathlib.Path.home", "os.path.expanduser", "expanduser"})


def _import_alias_map(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in _walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                aliases[a.asname or a.name.split(".")[0]] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    return aliases


def _resolve_dotted(dotted: str, aliases: dict[str, str]) -> str:
    head, sep, tail = dotted.partition(".")
    mapped = aliases.get(head)
    return f"{mapped}{sep}{tail}" if mapped else dotted


def _scan_real_home_calls(source: str) -> list[str]:
    """Lines calling ``Path.home()`` or ``os.path.expanduser()`` (even via import aliases) in tests instead of
    ``tests._env.isolated_hermes_home()``."""
    tree = _parse(source)
    aliases = _import_alias_map(tree)
    found = set()
    for node in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        raw = _dotted(node.func)
        resolved = _resolve_dotted(raw, aliases)
        if raw in _REAL_HOME_CALLS or resolved in _REAL_HOME_CALLS:
            found.add(f"line {node.lineno}: direct home lookup ({resolved})")
    return sorted(found, key=lambda s: (int(s.split()[1].rstrip(":")), s))


def _loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _python_tests() -> dict[str, Path]:
    return {p.relative_to(ROOT).as_posix(): p for p in sorted((ROOT / "tests").glob("test_*.py"))}


def _desktop_tests() -> dict[str, Path]:
    paths = [*(ROOT / "src/desktop").rglob("*.test.ts"), *(ROOT / "src/desktop").rglob("*.test.tsx")]
    return {p.relative_to(ROOT).as_posix(): p for p in sorted(paths) if "node_modules" not in p.parts}


class TestTestSuiteGovernance(unittest.TestCase):
    def test_every_test_file_is_registered_to_a_declared_domain(self):
        self.assertEqual(_check_domain_registry(set(_python_tests()), TEST_SUITE_DOMAIN, TEST_DOMAINS), [])
        self.assertEqual(set(TEST_SUITE_DOMAIN.values()), set(TEST_DOMAINS), "every declared domain owns a suite")

    def test_domains_are_harness_feature_map_ids(self):
        manifest = json.loads((ROOT / ".factonio" / "harness.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(TEST_DOMAINS - {f["id"] for f in manifest["feature_map"]}), [])

    def test_python_test_files_respect_the_loc_ceiling_and_ratchet(self):
        counts = {rel: _loc(p) for rel, p in _python_tests().items()}
        self.assertEqual(_check_loc_ratchet(counts, ceiling=MAX_PYTHON_TEST_LOC, ratchet=LARGE_TEST_FILE_RATCHET), [])

    def test_desktop_test_files_respect_the_loc_ceiling_and_ratchet(self):
        counts = {rel: _loc(p) for rel, p in _desktop_tests().items()}
        self.assertGreater(len(counts), 0)
        self.assertEqual(_check_loc_ratchet(counts, ceiling=MAX_DESKTOP_TEST_LOC,
                                            ratchet=DESKTOP_LARGE_TEST_FILE_RATCHET), [])

    def test_single_pr_test_files_never_grow(self):
        counts = {rel: _loc(p) for rel, p in _python_tests().items()}
        self.assertEqual(_check_single_pr_ratchet(counts, SINGLE_PR_TEST_RATCHET, TEST_SUITE_DOMAIN), [])

    def test_domain_registry_flags_unregistered_stale_and_undeclared_entries(self):
        registry = {"tests/test_a.py": "harness", "tests/test_gone.py": "harness", "tests/test_b.py": "bogus"}
        found = _check_domain_registry({"tests/test_a.py", "tests/test_b.py", "tests/test_new.py"}, registry,
                                       frozenset({"harness"}))
        self.assertEqual(found, ["tests/test_b.py: undeclared domain 'bogus'",
                                 "tests/test_gone.py: stale TEST_SUITE_DOMAIN entry, file is missing",
                                 "tests/test_new.py: unregistered test file, add it to TEST_SUITE_DOMAIN"])
        self.assertEqual(_check_domain_registry({"tests/test_a.py"}, {"tests/test_a.py": "harness"},
                                                frozenset({"harness"})), [])

    def test_loc_ratchet_flags_every_failure_path(self):
        ratchet = {"big.py": 30, "grown.py": 30, "shrunk.py": 30, "gone.py": 30}
        counts = {"ok.py": 10, "edge.py": 20, "new.py": 21, "big.py": 30, "grown.py": 31, "shrunk.py": 20}
        self.assertEqual(_check_loc_ratchet(counts, ceiling=20, ratchet=ratchet), [
            "gone.py: stale ratchet entry, file is missing",
            "grown.py: grew to 31 LOC past its ratcheted 30 LOC",
            "new.py: 21 LOC exceeds the 20 LOC ceiling",
            "shrunk.py: stale ratchet entry, 20 LOC is within the 20 LOC ceiling; remove it",
        ])
        self.assertEqual(_check_loc_ratchet({"big.py": 25, "ok.py": 20}, ceiling=20, ratchet={"big.py": 30}), [])

    def test_single_pr_ratchet_flags_missing_unregistered_and_grown_files(self):
        ratchet = {"tests/test_gone.py": 50, "tests/test_grown.py": 50, "tests/test_stray.py": 50,
                   "tests/test_ok.py": 50}
        counts = {"tests/test_grown.py": 51, "tests/test_stray.py": 10, "tests/test_ok.py": 50}
        registry = {"tests/test_grown.py": "harness", "tests/test_ok.py": "harness"}
        self.assertEqual(_check_single_pr_ratchet(counts, ratchet, registry), [
            "tests/test_gone.py: stale SINGLE_PR_TEST_RATCHET entry, file is missing; remove it",
            "tests/test_grown.py: grew to 51 LOC past its ratcheted 50 LOC",
            "tests/test_stray.py: not registered in TEST_SUITE_DOMAIN",
        ])


_BUNDLE_VIOLATIONS = (
    'p = ROOT / "desktop" / "plugin.js"',
    'p = ROOT / "desktop/plugin.js"',
    'p = Path("desktop/plugin.js")',
    'f = open(os.path.join(ROOT, "desktop", "plugin.js"))',
    'x = os.path.join(ROOT, "desktop/plugin.js")',
    'subprocess.run(["node", "--check", str(js)])',
    'subprocess.check_output(("/usr/bin/node", "-e", "1"))',
    'subprocess.Popen("node --version", shell=True)',
    'subprocess.run(["bun", "x", "desktop/plugin.js"])',
    'subprocess.call([exe, PLUGIN_JS])',
    'os.system("cd desktop && node plugin.js")',
    'os.popen("node -v")',
    'NODE = shutil.which("node")',
    'subprocess.check_call(args=["node", "x.js"])',
    'subprocess.run(args=["node", "--check", str(js)])',
    'f = open(file="desktop/plugin.js")',
    'subprocess.run("node; echo done", shell=True)',
    'subprocess.run(\'"node" --version\', shell=True)',
    'subprocess.run("\'node\' --version", shell=True)',
    'subprocess.run("env node --version", shell=True)',
    'subprocess.run("echo hi", shell=True)',
    'subprocess.check_output(["ls"], shell=use_shell)',
    'subprocess.run("ls", shell=1)',
    'os.system("node --version")',
    'os.popen("node --version")',
    'os.system(command="echo a")',
    'subprocess.run(["env", "node", "--version"])',
    'subprocess.run(["env", "FOO=1", "/usr/bin/node", "x.js"])',
    'subprocess.run(args=("env", "node"))',
)
_DOGFOOD_VIOLATIONS = (
    'subprocess.run([sys.executable, "tools/mutation_check.py"])',
    'subprocess.run([sys.executable, "tools/formal_trace_check.py", "--json"], cwd=PLUGIN_ROOT)',
    'subprocess.run(["python3", str(ROOT / "tools" / "mutation_check.py")], cwd=tmp)',
    'subprocess.check_output(["hermes", "factonio", "harness", "check", ".", "--run-hooks"], cwd=tmp)',
    'os.system("hermes factonio harness check . --run-hooks")',
    'subprocess.run(["python3", "tools/formal_trace_check.py"], cwd=REPO_ROOT / "x")',
    'check_harness(str(PLUGIN_ROOT), run_hooks=True)',
    'harness.check_harness(".", run_doctor=True, run_hooks=True)',
    'run_harness_hooks(ROOT)',
    'run("harness", "check", str(PLUGIN_ROOT), "--run-hooks")',
    'mutation_check.main(["--root", str(PLUGIN_ROOT)])',
    'tool.main(["--config", str(ROOT / "c.json")])',
    'os.chdir(PLUGIN_ROOT)',
    'def run(*argv, cwd: Path = PLUGIN_ROOT):\n    pass',
    'def run(*argv, cwd=REPO_ROOT):\n    pass',
    'check_harness(repo_spec=str(ROOT), run_hooks=True)',
    'run_harness_hooks(repo_path=PLUGIN_ROOT)',
    'subprocess.run(args=["hermes", "factonio", "harness", "check", str(ROOT), "--run-hooks"], cwd=fixture)',
    'subprocess.run(args=[sys.executable, "tools/mutation_check.py", str(PLUGIN_ROOT)], cwd=tmp)',
    'formal_trace_check.main(argv=["--root", str(ROOT)])',
    'os.chdir(path=REPO_ROOT)',
)
_CLEAN_SOURCE = '''
self.assertIn("node --check desktop/plugin.js", transcript)
manifest = {"command": "node --check desktop/plugin.js", "covers": ["desktop/plugin.js"]}
hooks.append(_hook("desktop-syntax", "node --check desktop/plugin.js"))
self.assertEqual(paths, ["desktop/plugin.js", "tools/mutation_check.py"])
text = "harness check . --run-doctor --run-hooks --run-read-only-probes --json"
subprocess.run([sys.executable, "tools/mutation_check.py", "--json"], cwd=repo, check=True)
subprocess.run([sys.executable, "tools/formal_trace_check.py", *argv], cwd=fixture)
subprocess.run(["git", "status"], cwd=PLUGIN_ROOT)
subprocess.run([sys.executable, "-S", str(ROOT / "tools" / "eval_skills.py")], cwd=ROOT)
chk = check_harness(str(repo), run_doctor=True, run_hooks=True)
chk = check_harness(str(PLUGIN_ROOT))
run_harness_hooks(repo, kinds=["static_check"])
run("harness", "check", str(repo), "--run-hooks")
run("harness", "check", str(PLUGIN_ROOT))
code = tool.main([*argv, "--json"])
os.chdir(tmp)
manifest = json.loads((PLUGIN_ROOT / ".factonio" / "harness.json").read_text())
cfg = PLUGIN_ROOT / ".factonio" / "formal" / "panel_consensus_trace.json"
shutil.which("npx")
subprocess.run(["npx", "quint", "--version"])
subprocess.run(["echo", "node"])
subprocess.run(["env", "FOO=1", "echo", "node"], shell=False)
subprocess.run(["nodemon", "--version"], shell=None)
self.assertIn("os.system('git show HEAD')", text)
subprocess.run(args=["git", "log", "node"])
f = open(file="desktop/README.md")
unrelated.main([str(ROOT)])
parser.main(argv=[str(PLUGIN_ROOT)])
check_harness(repo_spec=str(fixture), run_hooks=True)
run_harness_hooks(repo_path=tmp)
subprocess.run(args=["hermes", "factonio", "harness", "check", str(fixture), "--run-hooks"], cwd=fixture)
def run(*argv, cwd: Path, tmp: str = ""):
    pass
'''


class TestTestRuntimeAndDogfoodBoundaries(unittest.TestCase):
    def test_desktop_plugin_test_stays_within_its_loc_cap(self):
        loc = _loc(ROOT / DESKTOP_PLUGIN_TEST)
        self.assertLessEqual(loc, MAX_DESKTOP_PLUGIN_TEST_LOC,
                             f"{DESKTOP_PLUGIN_TEST}: {loc} LOC exceeds its {MAX_DESKTOP_PLUGIN_TEST_LOC} LOC cap")
        self.assertNotEqual(_scan_desktop_bundle_refs((ROOT / DESKTOP_PLUGIN_TEST).read_text(encoding="utf-8")), [],
                            "the scanner sees the Desktop suite's real bundle checks")

    def test_only_the_desktop_suite_touches_the_bundle_or_node(self):
        found = {rel: hits for rel, p in _python_tests().items() if rel != DESKTOP_PLUGIN_TEST
                 if (hits := _scan_desktop_bundle_refs(p.read_text(encoding="utf-8")))}
        self.assertEqual(found, {})

    def test_no_test_runs_verification_tools_against_the_live_checkout(self):
        found = {rel: hits for rel, p in _python_tests().items()
                 if (hits := _scan_live_dogfood_calls(p.read_text(encoding="utf-8")))}
        self.assertEqual(found, {})

    def test_bundle_scanner_catches_every_forbidden_pattern(self):
        for snippet in _BUNDLE_VIOLATIONS:
            self.assertEqual(len(_scan_desktop_bundle_refs(snippet)), 1, snippet)
        self.assertEqual(_scan_desktop_bundle_refs('x = 1\np = Path("desktop/plugin.js")\n'),
                         ["line 2: desktop/plugin.js path"])

    def test_dogfood_scanner_catches_every_forbidden_pattern(self):
        for snippet in _DOGFOOD_VIOLATIONS:
            self.assertEqual(len(_scan_live_dogfood_calls(snippet)), 1, snippet)
        self.assertEqual(_scan_live_dogfood_calls("x = 1\nos.chdir(ROOT)\n"),
                         ["line 2: live-checkout verification tool run"])

    def test_synthetic_string_data_and_temp_fixtures_pass_both_scanners(self):
        self.assertEqual(_scan_desktop_bundle_refs(_CLEAN_SOURCE), [])
        self.assertEqual(_scan_live_dogfood_calls(_CLEAN_SOURCE), [])

    def test_no_test_calls_real_home_directory_helpers(self):
        targets = dict(_python_tests())
        for extra in sorted((ROOT / "tests").rglob("*.py")):
            rel = extra.relative_to(ROOT).as_posix()
            if rel != "tests/_env.py" and rel not in targets:
                targets[rel] = extra
        found = {rel: hits for rel, p in sorted(targets.items())
                 if (hits := _scan_real_home_calls(p.read_text(encoding="utf-8")))}
        self.assertEqual(found, {}, "use tests._env.isolated_hermes_home() instead of Path.home()/expanduser()")

    def test_real_home_scanner_catches_calls_and_ignores_strings(self):
        bad = (
            "import pathlib as pl\n"
            "from os.path import expanduser as exp\n"
            "p = Path.home()\n"
            "q = os.path.expanduser('~/.hermes')\n"
            "r = pl.Path.home()\n"
            "s = exp('~/.hermes')\n"
        )
        self.assertEqual(_scan_real_home_calls(bad), [
            "line 3: direct home lookup (Path.home)",
            "line 4: direct home lookup (os.path.expanduser)",
            "line 5: direct home lookup (pathlib.Path.home)",
            "line 6: direct home lookup (os.path.expanduser)",
        ])
        self.assertEqual(_scan_real_home_calls('s = "Path.home() ~/.hermes"\n'), [])


# --- file names are served through `served.serve_path` alone, never a prose helper --------------------------------

FILE_NAME_MODULES = ("src/factonio/projections/interventions.py", "src/factonio/projections/intervention_reads.py",
                     "src/factonio/foundation/git_cli.py", "dashboard/control_actions.py")
PROSE_HELPERS = frozenset({"served_text", "clip_line", "served_lines", "trim_utf8", "safe_lines", "message_lines",
                           "_served_all", "_line"})
FILE_NAME_WORDS = frozenset({"files", "names", "paths"})


def _flows(func: ast.AST) -> list[tuple[ast.AST, ast.AST]]:
    """``(target, value)`` of every binding in ``func``: assignments, loops, comprehensions and walrus."""
    out: list[tuple[ast.AST, ast.AST]] = []
    for n in _walk(func):
        if isinstance(n, ast.Assign):
            out += [(t, n.value) for t in n.targets]
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)) and n.value is not None:
            out.append((n.target, n.value))
        elif isinstance(n, (ast.For, ast.comprehension)):
            out.append((n.target, n.iter))
    return out


def _scan_prose_file_names(source: str) -> list[str]:
    """Each prose-helper call fed (through any chain of local bindings) by a file-name list or key (`FILE_NAME_WORDS`
    as an identifier or string constant), and each ``facts`` / ``files`` field whose value calls a prose helper."""
    found = []
    for func in (n for n in _walk(_parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        tainted = set(FILE_NAME_WORDS)

        def fed(node: ast.AST, tainted: set[str] = tainted) -> bool:
            return any(isinstance(n, ast.Name) and n.id in tainted or isinstance(n, ast.Constant)
                       and n.value in FILE_NAME_WORDS for n in _walk(node))

        changed = True
        while changed:
            new = {n.id for target, value in _flows(func) if fed(value) for n in _walk(target)
                   if isinstance(n, ast.Name)} - tainted
            tainted |= new
            changed = bool(new)
        for call in (n for n in _walk(func) if isinstance(n, ast.Call)):
            name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
            if name in PROSE_HELPERS and any(fed(a) for a in (*call.args, *(k.value for k in call.keywords))):
                found.append(f"line {call.lineno}: {func.name} serves a file name through {name}")
        fields = [(k.value, v) for d in _walk(func) if isinstance(d, ast.Dict) for k, v in zip(d.keys, d.values, strict=True)
                  if isinstance(k, ast.Constant)]
        fields += [(k.arg, k.value) for c in _walk(func) if isinstance(c, ast.Call) for k in c.keywords]
        found += [f"line {v.lineno}: {func.name} builds {key} from a prose helper" for key, v in fields
                  if key in ("facts", "files") and any(isinstance(c, ast.Call) and getattr(
                      c.func, "id", getattr(c.func, "attr", "")) in PROSE_HELPERS for c in _walk(v))]
    return found


class TestFileNamesNeverProse(unittest.TestCase):
    def test_no_file_name_field_is_built_from_a_prose_helper(self):
        for rel in FILE_NAME_MODULES:
            with self.subTest(module=rel):
                self.assertEqual(_scan_prose_file_names((ROOT / rel).read_text(encoding="utf-8")), [])

    def test_the_scanner_catches_direct_chained_and_field_routes(self):
        bad = ("def a(names, roots):\n    return [served_text(n, 9, roots) for n in names]\n"
               "def b(row):\n    got = row['files']\n    first = got[0]\n    return clip_line(first, 5)\n"
               "def c(x):\n    return {'facts': [served_text(x)], 'repo': served_text(x)}\n"
               "def d(x):\n    out.update(files=sv.served_lines(x))\n")
        self.assertEqual(_scan_prose_file_names(bad), [
            "line 2: a serves a file name through served_text", "line 6: b serves a file name through clip_line",
            "line 8: c builds facts from a prose helper", "line 10: d builds files from a prose helper"])
        self.assertEqual(_scan_prose_file_names("def e(repo, roots):\n    return served_text(repo, 9, roots)\n"), [])


if __name__ == "__main__":
    unittest.main()
