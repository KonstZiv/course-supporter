"""The text of an author's HTML file, block by block, as a browser shows it.

:func:`html_blocks` gives the blocks in the order of the document: a heading,
a paragraph, a text lying in a ``<div>`` or in ``<body>`` — and a list, a table
or a ``<pre>`` as one block each, whatever is inside it. Nothing is given
twice, and nothing the page shows is left out. Styles are not read, so a text
the page hides (``hidden``, ``<noscript>``) is in the blocks too.

White space follows the browser: inline tags neither glue words nor add a
space, ``<br>`` is a line break. A block whose text is one piece, not
split by a tag, stays as written, its own line breaks included: paragraphs
without nested tags read the same as before lists and tables were read.

The file is walked without recursion: ``html.parser`` does not close an
omitted ``</p>`` or ``</li>``, so an honest page may nest thousands deep.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import NamedTuple

from course_supporter.document_text import table_text, trim_blank_edges

_NOT_TEXT = frozenset({"script", "style", "template", "title"})
"""Never shown. ``<head>`` itself is walked: without its optional end tag the
parser puts the whole page inside it."""

_HEADINGS = {f"h{level}": level for level in range(1, 7)}
_LISTS = frozenset({"ul", "ol", "menu"})
_ROWS = frozenset({"tr", "caption"})
_CELLS = frozenset({"td", "th"})
_OTHER_BLOCKS = """
address article aside blockquote body center dd details dialog dir div dl dt fieldset
figcaption figure footer form head header hgroup hr html legend li main nav optgroup
option p pre search section summary table tbody tfoot thead
"""
_BLOCKS = _HEADINGS.keys() | _LISTS | _ROWS | _CELLS | set(_OTHER_BLOCKS.split())
"""The tags that begin and end a line; any other tag is part of its line."""

_SPACES = re.compile(r"[ \t\n\r\f]+")
"""What a browser shows as one space (a non-breaking space is not in it)."""


class HtmlBlock(NamedTuple):
    """One block: its text, and its level when it is a heading."""

    text: str
    level: int | None = None


def html_blocks(html: str) -> list[HtmlBlock]:
    """The blocks of an HTML file, in the order of the document."""
    from bs4 import BeautifulSoup
    from bs4.element import CData, NavigableString, PreformattedString, Tag

    page = _Page()
    soup = BeautifulSoup(html, "html.parser")
    open_tags: list[tuple[str, Iterator[object]]] = [("html", iter(soup.contents))]
    while open_tags:
        name, children = open_tags[-1]
        node = next(children, None)
        if node is None:
            page.close(name)
            open_tags.pop()
        elif isinstance(node, Tag):
            if node.name not in _NOT_TEXT:
                page.open(node.name)
                open_tags.append((node.name, iter(node.contents)))
        elif isinstance(node, CData) or (
            # The others of its kind are comments, a doctype, a declaration.
            isinstance(node, NavigableString)
            and not isinstance(node, PreformattedString)
        ):
            page.text(str(node))
    return page.blocks


class _List:
    """A list with the lists inside it: a line ``- …`` an item, by depth.

    The other lines of an item stand under its text.
    """

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.depth = 0
        self.new_item = False

    def add(self, text: str) -> None:
        indent = "  " * (self.depth + 1)
        marker = "  " * self.depth + "- " if self.new_item else indent
        self.lines.append(marker + text.replace("\n", "\n" + indent))
        self.new_item = False

    def as_text(self) -> str:
        return "\n".join(self.lines)


class _Table:
    """A table: rows of cells, each cell the texts found in it."""

    def __init__(self) -> None:
        self.rows: list[list[list[str]]] = []

    def add_row(self) -> None:
        self.rows.append([])

    def add_cell(self) -> None:
        if not self.rows:
            self.add_row()
        self.rows[-1].append([])

    def add(self, text: str) -> None:
        if not self.rows or not self.rows[-1]:
            self.add_cell()
        self.rows[-1][-1].append(text)

    def as_text(self) -> str:
        return table_text(["\n".join(cell) for cell in row] for row in self.rows)


class _Page:
    """Takes the tags and texts of a page in order, gathers its blocks."""

    def __init__(self) -> None:
        self.blocks: list[HtmlBlock] = []
        # The line being read: its pieces, a new list after each <br>.
        self._line: list[list[str]] = [[]]
        # The levels of the open headings: a text is of the innermost.
        self._levels: list[int] = []
        # Open lists and tables: a text goes to the innermost.
        self._inside: list[_List | _Table] = []
        self._pre: list[str] = []
        self._pre_depth = 0

    def text(self, text: str) -> None:
        (self._pre if self._pre_depth else self._line[-1]).append(text)

    def open(self, name: str) -> None:
        if name == "br":
            if self._pre_depth:
                self._pre.append("\n")
            else:
                self._line.append([])
        if name not in _BLOCKS:
            return
        self._end_line()
        if name == "pre":
            self._pre_depth += 1
        if self._pre_depth:
            return
        inside = self._inside[-1] if self._inside else None
        if name in _LISTS:
            if isinstance(inside, _List):
                inside.depth += 1
            else:
                self._inside.append(_List())
        elif name == "table":
            self._inside.append(_Table())
        elif name == "li" and isinstance(inside, _List):
            inside.new_item = True
        elif name in _ROWS and isinstance(inside, _Table):
            inside.add_row()
        elif name in _CELLS and isinstance(inside, _Table):
            inside.add_cell()
        elif name in _HEADINGS:
            self._levels.append(_HEADINGS[name])

    def close(self, name: str) -> None:
        if name not in _BLOCKS:
            return
        self._end_line()
        if self._pre_depth:
            if name == "pre":
                self._pre_depth -= 1
                if not self._pre_depth:
                    self._add(trim_blank_edges("".join(self._pre)))
                    self._pre = []
        elif name in _LISTS or name == "table":
            inside = self._inside[-1]
            if isinstance(inside, _List) and inside.depth:
                inside.depth -= 1
            else:
                self._inside.pop()
                self._add(inside.as_text())
        elif name in _HEADINGS:
            self._levels.pop()

    def _end_line(self) -> None:
        """A block begins or ends here: what was read before it is a text."""
        if self._pre_depth:
            if self._pre and not self._pre[-1].endswith("\n"):
                self._pre.append("\n")
            return
        lines, self._line = self._line, [[]]
        if len(lines) == 1 and len(lines[0]) == 1 and not self._inside:
            text = lines[0][0].strip()
        else:
            shown = (_SPACES.sub(" ", "".join(pieces)).strip() for pieces in lines)
            text = "\n".join(shown).strip()
        self._add(text, self._levels[-1] if self._levels else None)

    def _add(self, text: str, level: int | None = None) -> None:
        if not text:
            return
        if self._inside:
            self._inside[-1].add(text)
        else:
            self.blocks.append(HtmlBlock(text, level))
