#!/usr/bin/env python3
"""Changed-file code health gate: McCabe complexity + CRAP per function and a pinned jscpd DRY check.

CRAP = CC^2 * (1 - coverage)^3 + CC, with per-function line coverage from a coverage.py JSON report
(`--coverage-json` / `FACTONIO_COVERAGE_JSON`); without a report (or for a file it does not measure) CRAP is the
static floor `CC`. A function over `max_crap` fails unless it is a single flat dispatch: at most one top-level
`if/elif/else` chain or unguarded `match`, with no loops, comprehensions, `try`, nested branches or boolean operators.

Only production Python files are checked (no `tests/` or hidden directories). With `changed_only` (default) the
scope is the functions touched since the merge-base of `FACTONIO_BASE_REF` (default `HEAD`: working-tree edits)
plus untracked files (paths read NUL-delimited, so Git-quoted names are never dropped), so an empty diff exits 0.
`--all` checks every production file and `--files PATH...` every function of the named `.py` files instead.
The DRY check (`--no-dry` / `--skip-dry` skip it) runs `npx --yes jscpd@4.0.5` over the checked files against
`max_clone_percent`. Strictly read-only
(every git probe uses `--no-optional-locks`).

Exit 0 when healthy, 1 on a violation, 2 when the scope cannot be computed or a `--files` path is not an
existing `.py` file (fail closed).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

JSCPD = ("npx", "--yes", "jscpd@4.0.5")
_TEST_DIRS = frozenset({"tests", "test", "spec", "__tests__"})
_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Match, ast.IfExp, ast.BoolOp,
             ast.comprehension, ast.ExceptHandler)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_TRY_STAR = getattr(ast, "TryStar", ast.Try)


class ScopeError(RuntimeError):
    """The changed-file scope could not be computed (a broken git command)."""


def complexity(node: ast.AST) -> int:
    """McCabe cyclomatic complexity of a function exactly as Ruff's C901 counts it: +1 per `if` / `elif` / loop
    and nested function, +1 per `except` handler and `try` `else`, +1 per `match` case."""
    score = 1
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            score += 1
        elif isinstance(child, (ast.Try, _TRY_STAR)):
            score += len(getattr(child, "handlers", ())) + bool(getattr(child, "orelse", ()))
        elif isinstance(child, ast.Match):
            score += len(child.cases)
        elif child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            score += 1
    return score


def _chain_bodies(stmt: ast.stmt) -> Optional[list[list[ast.stmt]]]:
    """Branch bodies of one flat `if/elif/else` chain or `match`, else None."""
    if isinstance(stmt, ast.Match):
        return [case.body for case in stmt.cases]
    bodies: list[list[ast.stmt]] = []
    node: Any = stmt
    while isinstance(node, ast.If):
        bodies.append(node.body)
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            node = node.orelse[0]
        else:
            bodies.append(node.orelse)
            node = None
    return bodies


def is_flat_dispatch(func: ast.AST) -> bool:
    """At most one top-level `if/elif/else` chain or unguarded `match` whose branches, tests (and the rest of the
    body) hold no other branch, loop, comprehension, `try` or boolean operator."""
    body = getattr(func, "body", [])
    chains = [s for s in body if isinstance(s, (ast.If, ast.Match))]
    if len(chains) > 1 or any(case.guard is not None for c in chains if isinstance(c, ast.Match) for case in c.cases):
        return False
    rest = [s for s in body if s not in chains]
    if chains:
        rest += [s for branch in _chain_bodies(chains[0]) or [] for s in branch]
        tests = [chains[0].subject] if isinstance(chains[0], ast.Match) else _chain_tests(chains[0])
        rest += [ast.Expr(value=t) for t in tests]
    return not any(isinstance(n, _BRANCHES) for s in rest for n in ast.walk(s))


def _chain_tests(stmt: ast.If) -> list[ast.expr]:
    tests: list[ast.expr] = []
    node: Any = stmt
    while isinstance(node, ast.If):
        tests.append(node.test)
        node = node.orelse[0] if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If) else None
    return tests


def functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Outermost functions and methods (a nested function counts toward its enclosing function)."""
    out: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(child)
            else:
                stack.append(child)
    return sorted(out, key=lambda f: f.lineno)


def crap(cc: int, coverage: Optional[float]) -> float:
    return float(cc) if coverage is None else cc * cc * (1 - coverage) ** 3 + cc


def function_coverage(lines: range, file_cov: Optional[dict[str, Any]]) -> Optional[float]:
    """Executed / measured statements inside ``lines`` (``None`` when the report does not measure the file)."""
    if file_cov is None:
        return None
    executed = {n for n in file_cov.get("executed_lines") or [] if n in lines}
    missing = {n for n in file_cov.get("missing_lines") or [] if n in lines}
    total = len(executed | missing)
    return 1.0 if total == 0 else len(executed) / total


def analyze_source(path: str, source: str, *, max_crap: float, changed: Optional[set[int]] = None,
                   file_cov: Optional[dict[str, Any]] = None) -> dict[str, list[dict[str, Any]]]:
    """``{"checked": [...], "violations": [...], "exempt": [...]}`` for the functions of one file; ``changed``
    limits the scope to functions touching those line numbers (None: every function)."""
    report: dict[str, list[dict[str, Any]]] = {"checked": [], "violations": [], "exempt": []}
    for func in functions(ast.parse(source, filename=path)):
        lines = range(func.lineno, (func.end_lineno or func.lineno) + 1)
        if changed is not None and not changed.intersection(lines):
            continue
        cc = complexity(func)
        cov = function_coverage(lines, file_cov)
        entry: dict[str, Any] = {"path": path, "function": func.name, "line": func.lineno, "complexity": cc,
                 "coverage": None if cov is None else round(cov, 4), "crap": round(crap(cc, cov), 2)}
        report["checked"].append(entry)
        if entry["crap"] > max_crap:
            report["exempt" if is_flat_dispatch(func) else "violations"].append(entry)
    return report


def hunk_lines(diff: str) -> set[int]:
    """Added / modified new-side line numbers of one file's ``git diff -U0`` (its ``@@`` hunk headers only).

    A deletion-only hunk (``+N,0``: removed after new line ``N``) contributes both surviving neighbours ``N`` and
    ``N + 1``, so the function a statement was deleted from stays in the changed-function scope."""
    lines: set[int] = set()
    for start, count in _HUNK_RE.findall(diff):
        first, n = int(start), 1 if count == "" else int(count)
        lines.update(range(first, first + n) if n else (max(1, first), first + 1))
    return lines


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "--no-optional-locks", *args], cwd=root, capture_output=True, text=True,
                          timeout=120)
    if proc.returncode != 0:
        raise ScopeError(f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()[-500:]}")
    return proc.stdout


def changed_lines(root: Path, base: str) -> dict[str, Optional[set[int]]]:
    """Lines changed in the working tree since ``merge-base(base, HEAD)``; an untracked file maps to None (whole).

    Paths come NUL-delimited (``-z``), so Git's quoting of Unicode / tab / quote characters never hides a file;
    line numbers come from each changed production file's own literal-pathspec ``git diff -U0``."""
    if base.startswith("-"):
        raise ScopeError(f"base ref must not start with '-': {base!r}")
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    names = _git(root, "diff", "--name-only", "-z", "--diff-filter=ACMR", merge_base, "--").split("\0")
    changed: dict[str, Optional[set[int]]] = {}
    for rel in production_python(names, root):
        lines = hunk_lines(_git(root, "--literal-pathspecs", "diff", "-U0", "--no-renames", "--no-color",
                                "--no-ext-diff", merge_base, "--", rel))
        if lines:
            changed[rel] = lines
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return {**changed, **{rel: None for rel in untracked if rel}}


def production_python(paths: Iterable[str], root: Path) -> list[str]:
    return sorted(
        p for p in paths
        if p.endswith(".py") and p.split("/", 1)[0] not in _TEST_DIRS
        and not any(part.startswith(".") for part in p.split("/")) and (root / p).is_file()
    )


def all_python(root: Path) -> list[str]:
    return production_python(_git(root, "ls-files", "-z").split("\0"), root)


def explicit_python(paths: Iterable[str], root: Path) -> list[str]:
    """``--files`` paths (relative to ``root`` or absolute) as report keys: root-relative POSIX inside ``root``,
    absolute otherwise. Raises `ScopeError` for a path that is not an existing ``.py`` file (fail closed)."""
    out: list[str] = []
    for raw in paths:
        full = (root / raw).resolve()
        if full.suffix != ".py" or not full.is_file():
            raise ScopeError(f"--files {raw!r} is not an existing .py file")
        out.append(full.relative_to(root).as_posix() if full.is_relative_to(root) else full.as_posix())
    return sorted(set(out))


def load_coverage(path: Optional[str], root: Path) -> dict[str, dict[str, Any]]:
    """coverage.py JSON ``files`` keyed by repo-relative POSIX path (``{}`` without a report)."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    for name, info in (data.get("files") or {}).items():
        full = Path(name) if Path(name).is_absolute() else root / name
        try:
            out[full.resolve().relative_to(root.resolve()).as_posix()] = info
        except ValueError:
            continue
    return out


def jscpd_command(files: list[str], max_clone_percent: float) -> list[str]:
    return [*JSCPD, "--min-lines", "10", "--min-tokens", "70", "--threshold", f"{max_clone_percent:g}", "--silent",
            "--reporters", "console", "--", *files]


def dry_check(root: Path, files: list[str], max_clone_percent: float) -> dict[str, Any]:
    if not files:
        return {"ran": False, "ok": True, "files": 0}
    cmd = jscpd_command(files, max_clone_percent)
    try:
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ran": True, "ok": False, "files": len(files), "output": f"jscpd could not run: {exc}"}
    output = (proc.stdout + proc.stderr).strip()[-2000:]
    return {"ran": True, "ok": proc.returncode == 0, "files": len(files), "exit_code": proc.returncode, "output": output}


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw else default


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Changed-file CRAP / complexity and DRY code-health gate.")
    parser.add_argument("--root", default=".")
    parser.add_argument("--base", default=os.environ.get("FACTONIO_BASE_REF") or "HEAD")
    parser.add_argument("--max-crap", type=float, default=_env_number("FACTONIO_MAX_CRAP", 10))
    parser.add_argument("--max-clone-percent", type=float, default=_env_number("FACTONIO_MAX_CLONE_PERCENT", 5))
    parser.add_argument("--all", action="store_true", default=os.environ.get("FACTONIO_CHANGED_ONLY") == "0",
                        help="check every production file instead of the changed functions")
    parser.add_argument("--coverage-json", default=os.environ.get("FACTONIO_COVERAGE_JSON") or None)
    parser.add_argument("--files", nargs="+", default=None, metavar="PATH",
                        help="check every function of these .py files (relative to --root or absolute)")
    parser.add_argument("--no-dry", "--skip-dry", dest="no_dry", action="store_true", help="skip the jscpd clone check")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> dict[str, Any]:
    root = Path(args.root).resolve()
    whole = bool(args.all or args.files)
    scope = None if whole else changed_lines(root, args.base)
    if args.files:
        files = explicit_python(args.files, root)
    else:
        files = all_python(root) if scope is None else production_python(scope, root)
    coverage = load_coverage(args.coverage_json, root)
    report: dict[str, Any] = {"base": None if whole else args.base, "files": files, "checked": [],
                              "violations": [], "exempt": [], "errors": []}
    for rel in files:
        try:
            part = analyze_source(rel, (root / rel).read_text(encoding="utf-8"), max_crap=args.max_crap,
                                  changed=None if scope is None else scope[rel], file_cov=coverage.get(rel))
        except (SyntaxError, ValueError, OSError) as exc:
            report["errors"].append(f"{rel}: {exc}")
            continue
        for key in ("checked", "violations", "exempt"):
            report[key] += part[key]
    report["dry"] = {"ran": False, "ok": True, "files": 0} if args.no_dry else dry_check(
        root, files, args.max_clone_percent)
    report["ok"] = not report["violations"] and not report["errors"] and report["dry"]["ok"]
    return report


def _text(report: dict[str, Any], max_crap: float) -> str:
    lines = [f"code_health: {len(report['files'])} file(s), {len(report['checked'])} function(s) checked "
             f"(max_crap {max_crap:g}, base {report['base'] or 'all files'})"]
    lines += [f"FAIL {v['path']}:{v['line']} {v['function']} CRAP {v['crap']} (CC {v['complexity']}, "
              f"coverage {v['coverage']})" for v in report["violations"]]
    lines += [f"ERROR {e}" for e in report["errors"]]
    if report["dry"]["ran"] and not report["dry"]["ok"]:
        lines.append("FAIL DRY clone check:\n" + report["dry"].get("output", ""))
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
    except (ScopeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        print(f"code_health: cannot compute the file scope: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _text(report, args.max_crap))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
