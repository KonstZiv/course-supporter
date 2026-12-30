"""The text of a Word document, and how a table is written as text.

One reading of a ``.docx`` for both sides: the author's material
(``ingestion/text.py``) and the student's work (``normalizer/extract.py``), so
the summary, the criteria and the Mentor read the same text. It is the body's
paragraphs and tables: form fields, text boxes, footnotes and suggested
insertions are not read.
:func:`table_text` is also how a table of an author's HTML file is written
(``ingestion/html_text.py``).

The text of a document without tables is a contract: the student's work is
known by it (``homework/attempts.py``), and the same file sent again is free
only while its text is the same.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from typing import IO, TYPE_CHECKING

if TYPE_CHECKING:
    from docx.table import Table
    from docx.text.paragraph import Paragraph

CELL_SEPARATOR = " | "


def trim_blank_edges(text: str) -> str:
    """``text`` without blank lines around it; the first line keeps its indent.

    >>> trim_blank_edges("\\n  \\n    x = 1\\n\\n    y = 2\\n\\n")
    '    x = 1\\n\\n    y = 2'
    """
    text = text.rstrip()
    indent = len(text) - len(text.lstrip())
    return text[text.rfind("\n", 0, indent) + 1 :]


def table_text(rows: Iterable[Sequence[str]]) -> str:
    """A table as lines: a row each, its cells through `` | ``.

    An empty cell keeps its place; a row without any text is left out. A cell
    of several lines (code, a list, a table inside it) keeps its line breaks.

    >>> table_text([["n", "answer"], ["1", ""], ["", ""]])
    'n | answer\\n1 | '
    """
    return "\n".join(
        CELL_SEPARATOR.join(cells) for cells in rows if any(c.strip() for c in cells)
    )


def docx_blocks(source: str | IO[bytes]) -> Iterator[tuple[str, Paragraph | None]]:
    """The body of a ``.docx``: its paragraphs and tables, in their order.

    A paragraph comes as its text exactly as python-docx gives it, empty ones
    too, with the paragraph itself for its style; a table as
    :func:`table_text` with ``None``, unless it has no text.
    """
    from docx import Document
    from docx.table import Table

    for block in Document(source).iter_inner_content():
        if not isinstance(block, Table):
            yield block.text, block
        elif text := _docx_table_text(block):
            yield text, None


def _docx_table_text(table: Table) -> str:
    """A Word table's text, the tables inside its cells included.

    Reads the cells the file holds, not ``row.cells``: that one gives a merged
    cell once for every place it covers, and raises on a damaged merge. Here a
    cell merged down the rows has its text once, then an empty place.
    """
    from docx.table import Table, _Cell

    def cell_text(cell: _Cell) -> str:
        return trim_blank_edges(
            "\n".join(
                _docx_table_text(block) if isinstance(block, Table) else block.text
                for block in cell.iter_inner_content()
            )
        )

    return table_text(
        [cell_text(_Cell(tc, table)) for tc in row.tc_lst] for row in table._tbl.tr_lst
    )
