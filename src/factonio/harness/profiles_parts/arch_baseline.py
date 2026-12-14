"""The stdlib-only Python architecture baseline (ADP cycles, Pure Core I/O imports and SDP violations) and the
scaffolded architecture-check paths.
"""

from __future__ import annotations

import ast
import json
from typing import Any, Iterable, Mapping, Optional


DEFAULT_IO_IMPORTS: frozenset[str] = frozenset({
    "subprocess", "socket", "urllib", "http", "sqlite3", "ftplib", "smtplib", "ssl", "shutil", "tempfile",
    "fcntl", "multiprocessing", "asyncio", "webbrowser",
})


PURE_CORE_NAMES: frozenset[str] = frozenset({"domain", "core", "validators", "vocabulary", "models", "rules", "policy"})


ARCHITECTURE_TEST = "tests/test_architecture_invariants.py"


ARCHITECTURE_CHECK = ".factonio/architecture_check.py"


ARCHITECTURE_BASELINE = ".factonio/architecture_baseline.json"


ARCHITECTURE_SARIF = "build/factonio/architecture-python.sarif"


# The scaffolded required `architecture` hook (`--base` defaults to `FACTONIO_BASE_REF`, so it ratchets in Verify).
ARCHITECTURE_COMMAND = f"mkdir -p build/factonio && python3 {ARCHITECTURE_CHECK} --sarif {ARCHITECTURE_SARIF}"


def module_of(path: str) -> tuple[str, bool]:
    """``(dotted module, is_package)`` for a repo-relative ``.py`` path (a leading ``src/`` is dropped)."""
    parts = path[:-3].split("/")
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    is_pkg = parts[-1] == "__init__"
    return ".".join(parts[:-1] if is_pkg else parts), is_pkg


def resolve(name: str, modules: set[str]) -> Optional[str]:
    """Longest internal module prefix of a dotted import ``name``."""
    parts = name.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in modules:
            return candidate
    return None


def from_targets(node: ast.ImportFrom, package: list[str], modules: set[str]) -> list[Optional[str]]:
    if node.level:
        base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
        target = ".".join(base + ([node.module] if node.module else []))
    else:
        target = node.module or ""
    subs = [f"{target}.{a.name}" if target else a.name for a in node.names]
    return [sub if sub in modules else resolve(target, modules) if target else None for sub in subs]


def imports(tree: ast.AST, mod: str, is_pkg: bool, modules: set[str]) -> tuple[set[str], set[str]]:
    """``(internal module edges, top-level external import names)`` of one module, lazy imports included."""
    package = (mod.split(".") if mod else []) if is_pkg else mod.split(".")[:-1]
    edges: set[Optional[str]] = set()
    external: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            edges.update(resolve(a.name, modules) for a in node.names)
            external.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            edges.update(from_targets(node, package, modules))
            if not node.level and node.module:
                external.add(node.module.split(".")[0])
    return {e for e in edges if e is not None and e != mod}, external


def cycles(graph: Mapping[str, set[str]]) -> list[list[str]]:
    """Strongly connected components with more than one module (Tarjan), each sorted, in sorted order."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    out: list[list[str]] = []

    def visit(v: str) -> None:
        index[v] = low[v] = len(index)
        stack.append(v)
        for w in sorted(graph.get(v, ())):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = stack[stack.index(v):]
            del stack[stack.index(v):]
            if len(comp) > 1:
                out.append(sorted(comp))

    for v in sorted(graph):
        if v not in index:
            visit(v)
    return sorted(out)


def sdp_violations(graph: Mapping[str, set[str]]) -> list[list[str]]:
    """Edges ``a -> b`` where ``b`` is less stable than ``a`` (``I = Ce / (Ca + Ce)``), sorted."""
    afferent: dict[str, int] = {m: 0 for m in graph}
    for deps in graph.values():
        for dep in deps:
            afferent[dep] = afferent.get(dep, 0) + 1

    def ratio(m: str) -> tuple[int, int]:
        ce = len(graph.get(m, ()))
        return ce, ce + afferent.get(m, 0)

    out = []
    for a in sorted(graph):
        ce_a, total_a = ratio(a)
        for b in sorted(graph[a]):
            ce_b, total_b = ratio(b)
            if ce_b * total_a > ce_a * total_b:  # I(b) > I(a) without float rounding
                out.append([a, b])
    return out


def is_pure_core(mod: str) -> bool:
    return bool(set(mod.split(".")) & PURE_CORE_NAMES)


def compute_python_architecture_baseline(
    sources: Mapping[str, str], *, pure_core_modules: Iterable[str] = (), enforce_sdp: bool = False,
    auto_discover_pure_core: Optional[bool] = None,
) -> dict[str, Any]:
    """The ratchet baseline of ``sources`` (repo-relative ``.py`` path -> text, tests excluded by the caller).

    Records every pre-existing import cycle, I/O import of a pure-core module and SDP violation, so legacy debt
    passes while new debt fails. Pure-core modules are the pinned ``pure_core_modules`` plus, when
    ``auto_discover_pure_core`` (default: no modules pinned), every module named like a pure core, so a core
    module added later is checked too. A file that does not parse is skipped. Mirrors
    `src/factonio/harness/templates/python_architecture_invariants.py`."""
    pinned = set(pure_core_modules)
    auto = not pinned if auto_discover_pure_core is None else bool(auto_discover_pure_core)
    names = {path: module_of(path) for path in sorted(sources) if path.endswith(".py")}
    modules = {mod for mod, _ in names.values()}
    graph: dict[str, set[str]] = {mod: set() for mod in modules}
    external: dict[str, set[str]] = {mod: set() for mod in modules}
    for path, (mod, is_pkg) in names.items():
        try:
            tree = ast.parse(sources[path])
        except (SyntaxError, ValueError):
            continue
        edges, ext = imports(tree, mod, is_pkg, modules)
        graph[mod] |= edges
        external[mod] |= ext
    pure = sorted((pinned & modules) | (set(filter(is_pure_core, modules)) if auto else set()))
    pure_io = {m: sorted(external[m] & DEFAULT_IO_IMPORTS) for m in pure if external[m] & DEFAULT_IO_IMPORTS}
    return {
        "schema_version": 1,
        "cycles": cycles(graph),
        "auto_discover_pure_core": auto,
        "pure_core_modules": pure,
        "pure_core_io": pure_io,
        "enforce_sdp": bool(enforce_sdp),
        "sdp_violations": sdp_violations(graph),
    }


def plan_python_architecture(planned: dict[str, str], sources: Mapping[str, str], template: str) -> None:
    """Plan the stdlib checker ``template`` as `ARCHITECTURE_CHECK` and the ratchet baseline of ``sources``
    (`compute_python_architecture_baseline`) as `ARCHITECTURE_BASELINE`."""
    planned[ARCHITECTURE_CHECK] = template
    baseline = compute_python_architecture_baseline(sources)
    planned[ARCHITECTURE_BASELINE] = json.dumps(baseline, indent=2, sort_keys=True) + "\n"
