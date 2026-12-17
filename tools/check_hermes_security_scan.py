#!/usr/bin/env python3
"""Fail unless the Hermes plugin install scanner rates the committed ``HEAD`` of a repository ``safe``.

Usage: ``python3 tools/check_hermes_security_scan.py [--repo-dir DIR] [--hermes-dir DIR] [--json]``.

Only the ``git archive HEAD`` snapshot is scanned (staged, local and cached files are invisible), staged in a
temporary directory removed on every exit. ``--repo-dir`` alone selects the repository: inherited ``GIT_*``
variables, global/system Git config and attributes and the checkout's ``info/attributes`` cannot change it. Hermes owns classification: ``scan_plugin`` runs without reviewed
exceptions and only ``verdict == "safe"`` passes. Exit 0 safe, 1 any other verdict, 2 the scanner, archive or
scan failed. ``--hermes-dir`` imports the scanner from that checkout only; without it the Python environment's
``hermes_cli`` is used. Stdlib only.
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

SEVERITIES = ("critical", "high", "medium", "low")
BLOCKING = ("critical", "high")
MAX_MATCH = 160


class ScanError(Exception):
    """The scan did not complete: no verdict may be reported."""


def _clean(value: object, limit: int = MAX_MATCH) -> str:
    """Untrusted scanner text made safe for a log line: non-printable characters escaped, length capped."""
    text = "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in str(value))
    return text if len(text) <= limit else text[:limit] + "..."


def _shown_match(category: object, match: object) -> str:
    """The finding's match, with a possible credential value masked so the report never discloses it."""
    text = str(match)
    if category == "credential_exposure":
        return f"{_clean(text[:4])}...[{len(text)} chars redacted]"
    return _clean(text)


def project(scanner_version: object, result: Any) -> tuple[dict[str, Any], bool]:
    """The report of a completed scan and whether it passes (``verdict == "safe"``); `ScanError` when the
    result is malformed (no verdict string, a non-list of findings, an unknown severity)."""
    verdict = getattr(result, "verdict", None)
    findings = getattr(result, "findings", None)
    if not isinstance(verdict, str) or not isinstance(findings, list):
        raise ScanError("scanner returned a malformed result")
    counts = dict.fromkeys(SEVERITIES, 0)
    blocking = []
    for f in findings:
        severity = getattr(f, "severity", None)
        if not isinstance(severity, str) or severity not in counts:
            raise ScanError(f"scanner returned an unknown severity {_clean(severity, 40)!r}")
        counts[severity] += 1
        line = getattr(f, "line", None)
        if severity in BLOCKING and (not isinstance(line, int) or isinstance(line, bool)):
            raise ScanError("scanner returned a finding without an integer line")
        if severity in BLOCKING:
            blocking.append({"severity": severity, "pattern_id": _clean(getattr(f, "pattern_id", ""), 80),
                             "file": _clean(getattr(f, "file", ""), 240), "line": line,
                             "match": _shown_match(getattr(f, "category", ""), getattr(f, "match", ""))})
    blocking.sort(key=lambda b: (BLOCKING.index(b["severity"]), b["file"], b["line"], b["pattern_id"]))
    report = {"scanner_version": _clean(scanner_version, 80), "verdict": _clean(verdict, 40), "counts": counts,
              "findings": blocking}
    return report, verdict == "safe"


def render_text(report: dict[str, Any], ok: bool) -> str:
    counts = " ".join(f"{s}={report['counts'][s]}" for s in SEVERITIES)
    lines = [f"Hermes install scan ({report['scanner_version']}): {report['verdict']}", f"counts: {counts}"]
    lines += [f"{b['severity'].upper()} {b['pattern_id']} {b['file']}:{b['line']}: {b['match']}"
              for b in report["findings"]]
    lines.append("PASS: safe" if ok else f"FAIL: verdict {report['verdict']} is not safe")
    return "\n".join(lines)


def load_scanner(hermes_dir: Path | None) -> tuple[str, Any]:
    """``(PLUGIN_SCANNER_VERSION, scan_plugin)`` from ``hermes_dir`` only (never a fallback install), else from
    the environment."""
    if hermes_dir is not None:
        root = hermes_dir.resolve()
        if not (root / "hermes_cli" / "plugins_install_scan.py").is_file():
            raise ScanError(f"--hermes-dir {_clean(hermes_dir, 240)} has no hermes_cli/plugins_install_scan.py")
        sys.path.insert(0, str(root))
    try:
        module = importlib.import_module("hermes_cli.plugins_install_scan")
        version, scan = module.PLUGIN_SCANNER_VERSION, module.scan_plugin
    except Exception as exc:  # any import-time failure means no scanner: fail closed with the reason
        raise ScanError(f"cannot load the Hermes scanner: {_clean(exc, 400)}") from exc
    origin = Path(getattr(module, "__file__", "") or "").resolve()
    if hermes_dir is not None and not origin.is_relative_to(root):
        raise ScanError(f"hermes_cli was imported from {_clean(origin, 240)}, not --hermes-dir")
    return version, scan


def _git(where: tuple[str, ...], *args: str) -> bytes:
    """``git <where> *args`` (``where`` is ``-C <dir>`` or ``--git-dir=<dir>``) with every inherited ``GIT_*``
    variable dropped and no global/system config or attributes, so only the argv selects the repository."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    proc = subprocess.run(["git", *where, "-c", f"core.attributesFile={os.devnull}", *args], capture_output=True,
                          stdin=subprocess.DEVNULL, env=env, timeout=300, check=False)
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ScanError(f"git {args[0]} failed in {_clean(where[-1], 240)}: {_clean(detail, 400)}")
    return proc.stdout


def stage_head(repo: Path, dest: Path) -> Path:
    """Extract the committed ``HEAD`` tree of the repository containing ``repo`` into ``dest/tree/<repo name>``;
    `ScanError` on no repository, no ``HEAD`` or any entry escaping the target (``tarfile`` ``data`` filter).

    ``git archive`` runs in an empty bare repository borrowing only the selected object store (``alternates``):
    committed ``.gitattributes`` keep their archive meaning, the checkout's ``info/attributes``, config and
    replace refs cannot hide or rewrite committed files."""
    here = ("-C", str(repo))
    out = _git(here, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-path", "objects",
               "--show-object-format", "--verify", "HEAD^{commit}").decode("utf-8", "surrogateescape").split("\n")
    if len(out) != 5 or out[4]:  # a path holding a newline cannot be named in alternates: refuse it
        raise ScanError(f"git rev-parse returned an unexpected answer in {_clean(repo, 240)}")
    top, objects, object_format, commit = Path(out[0]), out[1], out[2], out[3]
    isolated = dest / "git"
    _git(("-C", str(dest)), "init", "-q", "--bare", "--template=", f"--object-format={object_format}", str(isolated))
    (isolated / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (isolated / "objects" / "info" / "alternates").write_text(objects + "\n", "utf-8", "surrogateescape")
    archive = _git((f"--git-dir={isolated}",), "archive", "--format=tar", commit)
    target = dest / "tree" / (top.name or "repo")
    target.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            tar.extractall(target, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise ScanError(f"cannot stage the HEAD archive: {_clean(exc, 400)}") from exc
    return target


def run(repo: Path, hermes_dir: Path | None) -> tuple[dict[str, Any], bool]:
    version, scan = load_scanner(hermes_dir)
    with tempfile.TemporaryDirectory(prefix="hermes-scan-") as tmp:
        staged = stage_head(repo, Path(tmp))
        try:
            result = scan(staged)
        except Exception as exc:  # a crashed scan has no verdict: fail closed with the reason
            raise ScanError(f"scan failed: {type(exc).__name__}: {_clean(exc, 400)}") from exc
        return project(version, result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-dir", type=Path, default=Path("."), help="repository to scan (default: current)")
    parser.add_argument("--hermes-dir", type=Path, help="Hermes checkout providing the scanner")
    parser.add_argument("--json", action="store_true", help="write one JSON report object to stdout")
    args = parser.parse_args(argv)
    try:
        report, ok = run(args.repo_dir, args.hermes_dir)
    except ScanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render_text(report, ok))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
