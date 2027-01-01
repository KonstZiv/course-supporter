"""The text of a Word document: the student's side and the author's, one reading."""

from __future__ import annotations

import io
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from course_supporter.homework.attempts import AttemptWork, attempt_snapshotter_for
from course_supporter.homework.path_runner import read_text_work
from course_supporter.ingestion.text import TextProcessor
from course_supporter.models.source import ChunkType
from course_supporter.normalizer.extract import DefaultTextExtractor
from course_supporter.normalizer.models import EntryClass


def _saved(document: Any) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _filled(table: Any, rows: list[list[str]]) -> Any:
    for row, texts in zip(table.rows, rows, strict=True):
        for cell, text in zip(row.cells, texts, strict=True):
            cell.text = text
    return table


def _student(raw: bytes) -> str:
    text = DefaultTextExtractor().extract(EntryClass.DOCUMENT, raw)
    assert text is not None
    return text


async def _author(raw: bytes, tmp_path: Path) -> list[tuple[ChunkType, str]]:
    path = tmp_path / "lesson.docx"
    path.write_bytes(raw)
    source: Any = SimpleNamespace(
        source_type="text", source_url=str(path), filename=path.name, language="ukr"
    )
    doc = await TextProcessor().process_raw(source)
    assert [c.index for c in doc.chunks] == list(range(len(doc.chunks)))
    return [(c.chunk_type, c.text) for c in doc.chunks]


def _before(raw: bytes) -> str:
    """The student's text as it was read before tables were."""
    return "\n".join(p.text for p in Document(io.BytesIO(raw)).paragraphs)


def _answers_in_a_table() -> bytes:
    document = Document()
    document.add_heading("Робота", level=1)
    document.add_paragraph("Перед таблицею")
    _filled(
        document.add_table(rows=3, cols=2),
        [["Питання", "Відповідь"], ["Що таке while?", "Цикл з умовою"], ["for?", ""]],
    )
    document.add_paragraph("Після таблиці")
    return _saved(document)


TABLE = "Питання | Відповідь\nЩо таке while? | Цикл з умовою\nfor? | "


class TestATableIsRead:
    def test_in_its_place_in_the_students_work(self) -> None:
        assert _student(_answers_in_a_table()) == (
            f"Робота\nПеред таблицею\n{TABLE}\nПісля таблиці"
        )

    async def test_as_one_paragraph_of_the_authors_material(
        self, tmp_path: Path
    ) -> None:
        assert await _author(_answers_in_a_table(), tmp_path) == [
            (ChunkType.HEADING, "Робота"),
            (ChunkType.PARAGRAPH, "Перед таблицею"),
            (ChunkType.PARAGRAPH, TABLE),
            (ChunkType.PARAGRAPH, "Після таблиці"),
        ]

    def test_a_table_inside_a_cell(self) -> None:
        document = Document()
        outer = _filled(document.add_table(rows=1, cols=2), [["зовні", "перед"]])
        _filled(outer.cell(0, 1).add_table(rows=2, cols=2), [["a", "b"], ["c", "d"]])
        assert _student(_saved(document)) == "зовні | перед\na | b\nc | d"

    def test_a_merged_cell_comes_once_and_keeps_the_columns(self) -> None:
        document = Document()
        table = document.add_table(rows=3, cols=3)
        table.cell(0, 0).merge(table.cell(0, 2)).text = "на всю ширину"
        table.cell(1, 0).merge(table.cell(2, 0)).text = "на два рядки"
        for row, column, text in ((1, 1, "b"), (1, 2, "c"), (2, 1, "e"), (2, 2, "f")):
            table.cell(row, column).text = text
        assert _student(_saved(document)) == (
            "на всю ширину\nна два рядки | b | c\n | e | f"
        )

    def test_a_damaged_merge_is_still_read(self) -> None:
        """A cell that continues one above it, in the first row of the table."""
        document = Document()
        table = _filled(document.add_table(rows=1, cols=2), [["a", "b"]])
        merge = OxmlElement("w:vMerge")
        merge.set(qn("w:val"), "continue")
        table.cell(0, 0)._tc.get_or_add_tcPr().append(merge)
        assert _student(_saved(document)) == "a | b"

    def test_code_in_a_cell_keeps_its_lines_and_indents(self) -> None:
        document = Document()
        cell = document.add_table(rows=1, cols=1).cell(0, 0)
        cell.text = "def f():"
        for line in ("    if x:", "", "        return 1", ""):
            cell.add_paragraph(line)
        assert _student(_saved(document)) == ("def f():\n    if x:\n\n        return 1")

    async def test_a_table_without_text_is_nothing(self, tmp_path: Path) -> None:
        document = Document()
        document.add_paragraph("a")
        _filled(document.add_table(rows=2, cols=2), [["", " "], ["", ""]])
        document.add_paragraph("b")
        raw = _saved(document)
        assert _student(raw) == "a\nb"
        assert await _author(raw, tmp_path) == [
            (ChunkType.PARAGRAPH, "a"),
            (ChunkType.PARAGRAPH, "b"),
        ]


def _plain() -> bytes:
    document = Document()
    document.add_heading("Заголовок", level=2)
    document.add_paragraph("  Відступ і пробіли в кінці  ")
    document.add_paragraph("")
    paragraph = document.add_paragraph("Жирний ")
    paragraph.add_run("далі").bold = True
    paragraph.add_run("\nз нового рядка\tі табуляція")
    document.add_paragraph("пункт", style="List Bullet")
    document.add_paragraph("")
    return _saved(document)


def _fingerprint(raw: bytes) -> str:
    reading = read_text_work(
        filename="work.docx", file_bytes=raw, languages=("ukr",), note_flags=()
    )
    return (
        attempt_snapshotter_for("task")
        .snapshot(AttemptWork(reading=reading))
        .fingerprint
    )


class TestAWorkWithoutATableIsTheSameWork:
    """An unchanged text keeps its fingerprint: sent again, it stays free."""

    def test_its_text(self) -> None:
        raw = _plain()
        assert _student(raw) == _before(raw)

    @pytest.mark.parametrize(
        ("work", "same"), [(_plain, True), (_answers_in_a_table, False)]
    )
    def test_its_fingerprint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        work: Callable[[], bytes],
        same: bool,
    ) -> None:
        raw = work()
        now = _fingerprint(raw)
        monkeypatch.setattr(
            "course_supporter.normalizer.extract._extract_docx", _before
        )
        assert (_fingerprint(raw) == now) is same
