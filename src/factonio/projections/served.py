"""Served free text of the `/v2` read models (pure, zero I/O): one clipped, host-path / barrier-checked line
(`served_text`), a multi-line text withheld line by line (`served_lines`, shared with the report viewer) or one file
name served whole and losslessly (`serve_path`: never through a prose helper)."""

from __future__ import annotations

import codecs
import functools
import re
from typing import Any, Iterable, NamedTuple, Optional, Sequence

from ..foundation.vocabulary import HOLDOUT_REDACTED, contains_holdout_reference, is_host_path_value
from ..metrics.workstream_summary.core import clip_line

TITLE_MAX_CHARS = 200
TEXT_MAX_CHARS = 200
RUNS_MARKER = "plugin-data/factonio/runs"
PATH_MAX_CHARS = 4096  # a served file name longer than this is withheld whole, never cut
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")  # every Unicode ``Cc`` character
_PATH_ESCAPE_RE = re.compile(r"(\\\\|\\x[0-9a-f]{2})")


def served_text(value: Any, limit: int = TEXT_MAX_CHARS, roots: Sequence[str] = ()) -> Optional[str]:
    """One served line of free text (whitespace / controls folded, ellipsized above ``limit``), or ``None`` when it
    is not a string, blank, already redacted or any of its lines is withheld (`withholds_line` with the host
    ``roots``, the active `HERMES_HOME` and registered checkout paths: `workstreams.host_roots`)."""
    if not isinstance(value, str) or HOLDOUT_REDACTED in value:
        return None
    markers = _served_markers(tuple(roots))
    if any(withholds_line(line, markers, host_paths=True) for line in value.split("\n")):
        return None
    return clip_line(value, limit)


class ServedLines(NamedTuple):
    text: str
    truncated: bool  # the input was longer than ``max_bytes`` of UTF-8 or read incomplete
    withheld_lines: int  # served lines replaced by `HOLDOUT_REDACTED` (every line when a reference spans lines)


def trim_utf8(value: str | bytes, max_bytes: int) -> tuple[str, bool]:
    """Cut to at most ``max_bytes`` of UTF-8 on a character boundary; returns ``(text, trimmed)``. A multi-byte
    sequence split by the cut is dropped, never turned into U+FFFD."""
    raw = value.encode("utf-8") if isinstance(value, str) else value
    trimmed = len(raw) > max_bytes
    text = codecs.getincrementaldecoder("utf-8")("replace").decode(raw[:max_bytes], final=not trimmed)
    return text, trimmed


def path_markers(paths: Iterable[Any]) -> tuple[str, ...]:
    """``paths`` folded for `withholds_line` (``/`` separators, casefolded); blank or root-only ones dropped."""
    return tuple(sorted({p.replace("\\", "/").casefold() for p in paths if isinstance(p, str) and p.strip(" /\\.")}))


@functools.lru_cache(maxsize=16)
def _served_markers(roots: tuple[str, ...]) -> tuple[str, ...]:
    return path_markers([*roots, RUNS_MARKER])


_TERMINAL_CONTROL_RE = re.compile("[\x00-\x08\x0a-\x0c\x0e-\x1f\x7f-\x9f]")  # C0 but tab / CR, DEL, C1


def _has_terminal_control(line: str) -> bool:
    return _TERMINAL_CONTROL_RE.search(line) is not None


def withholds_line(line: str, markers: Sequence[str], host_paths: bool = False) -> bool:
    """Fail-closed line policy (prose is never parsed for paths): a line naming holdout, carrying a raw terminal
    control character (which could disguise anything) or containing a `path_markers` entry; with ``host_paths``
    also a line that names any host path (`is_host_path_value`)."""
    folded = line.replace("\\", "/").casefold()
    return contains_holdout_reference(line) or _has_terminal_control(line) or any(m in folded for m in markers) \
        or (host_paths and is_host_path_value(line))


def served_lines(value: str | bytes, markers: Sequence[str], *, max_bytes: int, host_paths: bool = False,
                 complete: bool = True) -> ServedLines:
    """Multi-line text with every `withholds_line` source line replaced by `HOLDOUT_REDACTED`, then cut to
    ``max_bytes`` of UTF-8: each line is judged whole before any cut, so no part of a withheld line is served.
    ``complete=False`` (the caller read a bounded prefix) withholds the final line too: it was never seen whole. The
    whole text is withheld when a holdout reference survives across the line joins. A cut that splits a placeholder
    drops that fragment, and ``withheld_lines`` counts only lines with at least one served character."""
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    lines = text.split("\n")
    withheld = [withholds_line(line, markers, host_paths) for line in lines]
    withheld[-1] = withheld[-1] or not complete
    out = "\n".join(HOLDOUT_REDACTED if w else line for w, line in zip(withheld, lines, strict=True))
    served, trimmed = trim_utf8(out, max_bytes)
    if contains_holdout_reference(out) or contains_holdout_reference(served):
        return ServedLines(HOLDOUT_REDACTED, trimmed or not complete, len(lines))
    head, sep, tail = served.rpartition("\n")
    if trimmed and withheld[served.count("\n")] and tail != HOLDOUT_REDACTED:
        served, tail = head + sep, ""  # a cut placeholder fragment is never served
    shown = served.count("\n") + (1 if tail or not trimmed else 0)  # lines with a served character
    return ServedLines(served, trimmed or not complete, sum(withheld[:shown]))


def safe_lines(served: ServedLines) -> str:
    """The lines of ``served`` that no policy withheld (placeholders dropped), for one-line previews."""
    return "\n".join(line for line in served.text.split("\n") if line != HOLDOUT_REDACTED)


def encode_path(raw: bytes) -> str:
    """The lossless, injective display form of a raw file name: ``\\`` doubled, every control character (tab,
    newline and CR included) and every byte that is not UTF-8 as ``\\xNN`` per byte, every other character (each
    space too) unchanged. `path_bytes` inverts it."""
    out = []
    for ch in raw.decode("utf-8", "surrogateescape"):
        if ch == "\\":
            out.append("\\\\")
        elif _CONTROL_RE.match(ch) or "\udc80" <= ch <= "\udcff":
            out.append("".join(f"\\x{b:02x}" for b in ch.encode("utf-8", "surrogateescape")))
        else:
            out.append(ch)
    return "".join(out)


def path_bytes(served: Any) -> Optional[bytes]:
    """The raw file name whose `encode_path` form is exactly ``served``, else ``None`` (not a string, or not that
    canonical form: a stray backslash, a raw control character, an escape of a printable character)."""
    if not isinstance(served, str):
        return None
    try:
        raw = b"".join((b"\\" if p == "\\\\" else bytes.fromhex(p[2:])) if n % 2 else p.encode("utf-8")
                       for n, p in enumerate(_PATH_ESCAPE_RE.split(served)))
    except UnicodeEncodeError:
        return None
    return raw if encode_path(raw) == served else None


def serve_path(raw: Any, roots: Sequence[str] = ()) -> Optional[str]:
    """The one served form of a file name (`encode_path`), or ``None`` when it is withheld: not non-empty bytes, its
    raw name withheld by the information barrier or a host path (`withholds_line` with the host ``roots``, judged on
    every control-separated segment and on the name with controls removed), or served longer than `PATH_MAX_CHARS`.
    Never clipped, folded or stripped: distinct raw names stay distinct."""
    if not isinstance(raw, bytes) or not raw:
        return None
    text = raw.decode("utf-8", "surrogateescape")
    markers = path_markers([*roots, RUNS_MARKER])
    if HOLDOUT_REDACTED in text or contains_holdout_reference(text) or any(
            withholds_line(part, markers, host_paths=True) for part in (_CONTROL_RE.sub("", text),
                                                                         *_CONTROL_RE.split(text))):
        return None
    served = encode_path(raw)
    return served if len(served) <= PATH_MAX_CHARS else None
