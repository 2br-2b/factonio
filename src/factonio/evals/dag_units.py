"""Stdlib count of the top-level list items in a Markdown section, or ``None`` (unknown) outside a supported subset.

Supported, from the document start to the end of the section: ATX headings; ordered and unordered list items with
content and the paragraphs, nested items, ATX headings and fenced code indented into them; plain paragraphs with
lazy continuation lines; blank lines. Any other block construct (block quotes, HTML, setext underlines, thematic
breaks, link reference definitions, indented code, empty items, tabs outside fences, and tables inside the section)
makes the count ``None``: the counter never guesses. Lexing follows CommonMark: only ASCII space and tab are
whitespace, only ``0-9`` are marker digits, and lines end at ``\n``, ``\r\n`` or ``\r``; any other line or paragraph
separator, and other Unicode whitespace or digits at a block start, also make the count ``None``.
``tests/test_eval_outcomes.py`` checks it against markdown-it-py.
"""

from __future__ import annotations

import re
from typing import Optional

_MARKER_RE = re.compile(r"(?:[-+*]|([0-9]{1,9})[.)])(?= |$)")
_ATX_RE = re.compile(r"(#{1,6})(?: +(.*?))?(?: +#+)? *$")
_FENCE_RE = re.compile(r"(`{3,})[^`]*$|(~{3,})")
_LINE_END_RE = re.compile(r"\r\n?|\n")
# Separators Python treats as line breaks but CommonMark does not.
_SEPARATOR_RE = re.compile("[\v\f\x1c-\x1e\x85\u2028\u2029]")
# Non-ASCII whitespace or digits starting a block or right after a block marker.
_LEXICAL_RE = re.compile(r"(?:#+|[-+*>]|[0-9]+[.)])?(?:[^\S \t]|(?![0-9])\d)")
# Block starts outside the subset (``|`` table rows only inside the section): quotes, HTML, setext underlines,
# thematic breaks, a link reference definition or a bracket that may open one, and fence-like backtick runs.
_UNSUPPORTED_RE = re.compile(r"[><]|(=+|-+) *$|([-*_])(?: *\2){2,} *$|\[(?:[^\]]*$|.*\]:)|```")


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" "))


def _kind(text: str, table_bad: bool) -> str:
    if _LEXICAL_RE.match(text):
        return "bad"
    if _ATX_RE.match(text):
        return "atx"
    if _FENCE_RE.match(text):
        return "fence"
    if _UNSUPPORTED_RE.match(text) or (table_bad and text.startswith("|")):
        return "bad"
    return "item" if _MARKER_RE.match(text) else "text"


class _Unsupported(Exception):
    pass


class _Section:
    def __init__(self, title: re.Pattern[str]) -> None:
        self.title = title
        self.items: list[tuple[int, int]] = []  # open list items, outermost first: (marker column, content column)
        self.para = False  # a paragraph is open in the innermost container
        self.fence: Optional[str] = None  # the open fence's marker run
        self.level: Optional[int] = None  # the section heading's level once found
        self.count = 0

    def feed(self, raw: str) -> bool:
        """Takes one line; ``True`` once the section has ended."""
        line = raw.expandtabs(4) if self.fence else raw
        if _SEPARATOR_RE.search(raw):
            raise _Unsupported
        blank = not line.strip(" ")
        depth = 0
        while depth < len(self.items) and (blank or _indent(line) >= self.items[depth][1]):
            depth += 1
        pos = self.items[depth - 1][1] if depth else 0
        rest = line[pos:]
        if self.fence:
            if depth == len(self.items):
                text = rest.strip(" ")
                if _indent(rest) < 4 and text.startswith(self.fence) and not text.strip(self.fence[0]):
                    self.fence = None
                return False
            self.fence = None
        if "\t" in raw:
            raise _Unsupported
        if blank:
            self.para = False
            return False
        return self._block(rest, pos, depth)

    def _block(self, rest: str, pos: int, depth: int) -> bool:
        text, indent = rest.strip(" "), _indent(rest)
        kind = _kind(text, self.level is not None)
        lazy = self.para and depth < len(self.items)
        if (self.para and kind == "text") or (self.para and not lazy and indent >= 4):
            return False  # paragraph continuation
        if kind == "bad" or indent >= 4:  # indented code, or a block start indented 4+ on a lazy line
            raise _Unsupported
        if kind == "item" and self.para and (
                pos + indent >= self.items[-1][0] + 4 if lazy else not self._may_interrupt(text)):
            raise _Unsupported
        del self.items[depth:]
        self.para = False
        return self._leaf(text, pos + indent)

    @staticmethod
    def _may_interrupt(text: str) -> bool:
        marker = _MARKER_RE.match(text)
        return marker is not None and marker.group(1) in (None, "1")

    def _leaf(self, text: str, col: int) -> bool:
        """Opens the list items ``text`` starts at column ``col``, then the leaf block after them."""
        while (marker := _MARKER_RE.match(text)) is not None and _kind(text, self.level is not None) == "item":
            after = text[marker.end():]
            spaces = _indent(after)
            if not after.strip(" ") or spaces > 4:
                raise _Unsupported  # an empty item or an item starting with indented code
            if not self.items and self.level is not None:
                self.count += 1
            self.items.append((col, col + marker.end() + spaces))
            col, text = col + marker.end() + spaces, after[spaces:]
        kind = _kind(text, self.level is not None)
        if kind == "bad":
            raise _Unsupported
        if kind == "fence":
            fence = _FENCE_RE.match(text)
            assert fence is not None
            self.fence = fence.group(1) or fence.group(2)
        elif kind == "atx":
            heading = _ATX_RE.match(text)
            assert heading is not None
            return not self.items and self._heading(len(heading.group(1)), heading.group(2) or "")
        else:
            self.para = True
        return False

    def _heading(self, level: int, text: str) -> bool:
        if self.level is None:
            if self.title.search(text):
                self.level = level
            return False
        return level <= self.level


def section_top_items(text: str, title: re.Pattern[str]) -> Optional[int]:
    """Top-level list items in the first section whose top-level ATX heading matches ``title``, up to the next
    top-level heading of the same or a higher level (0 without such a section); ``None`` when the document uses a
    block construct outside the supported subset before the section ends."""
    section = _Section(title)
    try:
        for line in _LINE_END_RE.split(text):
            if section.feed(line):
                break
    except _Unsupported:
        return None
    return section.count
