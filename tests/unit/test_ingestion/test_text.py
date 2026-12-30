"""Tests for TextProcessor."""

import hashlib
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from docx import Document

from course_supporter.ingestion.base import (
    CategorisedProcessingError,
    UnsupportedFormatError,
)
from course_supporter.ingestion.text import TextProcessor
from course_supporter.models.source import (
    ChunkType,
    ContentChunk,
    SourceDocument,
    SourceType,
)
from course_supporter.security.charset_recovery import MIN_RECOVERABLE_BYTES
from course_supporter.security.exceptions import ErrorCategory


def _make_source(
    source_type: str = "text",
    url: str = "file:///doc.md",
    filename: str = "doc.md",
) -> MagicMock:
    """Create a mock AuthoredDocument."""
    source = MagicMock()
    source.source_type = source_type
    source.source_url = url
    source.filename = filename
    return source


class TestMarkdownProcessing:
    async def test_markdown_headings(self) -> None:
        """# H1 → HEADING chunk with level=1."""
        md_content = "# Title\n\nSome text\n\n## Section\n\nMore text"

        with patch("pathlib.Path.read_bytes", return_value=md_content.encode()):
            proc = TextProcessor()
            doc = await proc.process_raw(_make_source())

        assert isinstance(doc, SourceDocument)
        headings = [c for c in doc.chunks if c.chunk_type == ChunkType.HEADING]
        assert len(headings) == 2
        assert headings[0].text == "Title"
        assert headings[0].metadata["level"] == 1
        assert headings[1].text == "Section"
        assert headings[1].metadata["level"] == 2

    async def test_markdown_paragraphs(self) -> None:
        """Text between headings → PARAGRAPH chunks."""
        md_content = "# Title\n\nParagraph one\n\n## Sub\n\nParagraph two"

        with patch("pathlib.Path.read_bytes", return_value=md_content.encode()):
            proc = TextProcessor()
            doc = await proc.process_raw(_make_source())

        paragraphs = [c for c in doc.chunks if c.chunk_type == ChunkType.PARAGRAPH]
        assert len(paragraphs) == 2


class TestDocxProcessing:
    async def test_docx_heading_styles(self, tmp_path: Path) -> None:
        """'Heading 1' style → level=1, 'Heading 3' → level=3."""
        document = Document()
        document.add_heading("H1", level=1)
        document.add_paragraph("Body text")
        document.add_heading("H3", level=3)
        path = tmp_path / "d.docx"
        document.save(str(path))

        doc = await TextProcessor().process_raw(
            _make_source(url=str(path), filename="d.docx")
        )

        assert [(c.chunk_type, c.text) for c in doc.chunks] == [
            (ChunkType.HEADING, "H1"),
            (ChunkType.PARAGRAPH, "Body text"),
            (ChunkType.HEADING, "H3"),
        ]
        assert doc.chunks[0].metadata["level"] == 1
        assert doc.chunks[2].metadata["level"] == 3


async def test_word_and_html_are_parsed_beside_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A big file takes seconds: the worker's other jobs go on meanwhile."""
    threads: list[int] = []

    def parsing(_: object) -> list[ContentChunk]:
        threads.append(threading.get_ident())
        return []

    for name in ("_process_docx", "_parse_html_text"):
        monkeypatch.setattr(TextProcessor, name, staticmethod(parsing))
    page = tmp_path / "d.html"
    page.write_text("<p>a</p>", encoding="utf-8")
    for path in (tmp_path / "d.docx", page):
        await TextProcessor().process_raw(
            _make_source(url=str(path), filename=path.name)
        )

    assert len(threads) == 2
    assert threading.get_ident() not in threads


class TestHTMLProcessing:
    async def test_html_extraction(self) -> None:
        """BS4 parses headings and paragraphs."""
        html = "<html><body><h1>Title</h1><p>Text</p><h2>Sub</h2></body></html>"

        with patch("pathlib.Path.read_bytes", return_value=html.encode()):
            proc = TextProcessor()
            doc = await proc.process_raw(
                _make_source(url="file:///p.html", filename="p.html")
            )

        assert len(doc.chunks) == 3
        assert doc.chunks[0].chunk_type == ChunkType.HEADING
        assert doc.chunks[0].metadata["level"] == 1
        assert doc.chunks[1].chunk_type == ChunkType.PARAGRAPH
        assert doc.chunks[2].chunk_type == ChunkType.HEADING
        assert doc.chunks[2].metadata["level"] == 2


class TestPlainTextProcessing:
    async def test_plain_text(self) -> None:
        """.txt → single PARAGRAPH chunk."""
        with patch("pathlib.Path.read_bytes", return_value=b"Just plain text"):
            proc = TextProcessor()
            doc = await proc.process_raw(
                _make_source(url="file:///f.txt", filename="f.txt")
            )

        assert len(doc.chunks) == 1
        assert doc.chunks[0].chunk_type == ChunkType.PARAGRAPH

    async def test_empty_file(self) -> None:
        """Empty content → empty chunks."""
        with patch("pathlib.Path.read_bytes", return_value=b""):
            proc = TextProcessor()
            doc = await proc.process_raw(
                _make_source(url="file:///f.txt", filename="f.txt")
            )

        assert doc.chunks == []


class TestTextProcessorValidation:
    async def test_unsupported_extension(self) -> None:
        """.rtf → UnsupportedFormatError."""
        proc = TextProcessor()
        with pytest.raises(UnsupportedFormatError, match="Unsupported text format"):
            await proc.process_raw(_make_source(url="file:///f.rtf", filename="f.rtf"))

    async def test_invalid_source_type(self) -> None:
        """Non-text source_type → UnsupportedFormatError."""
        proc = TextProcessor()
        with pytest.raises(UnsupportedFormatError, match="expects 'text'"):
            await proc.process_raw(_make_source(source_type="video"))

    async def test_chunk_ordering(self) -> None:
        """Chunks indexed sequentially."""
        md_content = "# H1\n\nPara\n\n## H2\n\nPara2"

        with patch("pathlib.Path.read_bytes", return_value=md_content.encode()):
            proc = TextProcessor()
            doc = await proc.process_raw(_make_source())

        indices = [c.index for c in doc.chunks]
        assert indices == list(range(len(indices)))

    async def test_source_document_type(self) -> None:
        """Output source_type is SourceType.TEXT."""
        with patch("pathlib.Path.read_bytes", return_value=b"text"):
            proc = TextProcessor()
            doc = await proc.process_raw(
                _make_source(url="file:///f.txt", filename="f.txt")
            )

        assert doc.source_type == SourceType.TEXT


# Ordinary course prose, well over ``MIN_RECOVERABLE_BYTES`` in cp1251.
_UKRAINIAN = (
    "Функція — це іменований блок коду, який виконує одну задачу. Її можна "
    "викликати з будь-якого місця програми, передати їй аргументи й отримати "
    "результат. Якщо функція нічого не повертає, то її результатом є None. "
    "Коли код повторюється у кількох місцях, його варто винести в окрему "
    "функцію: так його легше перевірити, пояснити й змінити, бо зміна "
    "потрібна лише в одному місці, а не в усіх, де цей код було скопійовано."
)


def _file_source(path: Path, *, language: str | None = "ukr") -> MagicMock:
    """A mock AuthoredDocument whose bytes are a real file on disk."""
    source = _make_source(url=str(path), filename=path.name)
    source.language = language
    return source


class TestOldEncoding:
    """An author's file that is not UTF-8 is read back, or refused by reason."""

    async def test_txt_in_cp1251_is_read_back(self, tmp_path: Path) -> None:
        path = tmp_path / "lecture.txt"
        path.write_bytes(_UKRAINIAN.encode("cp1251"))

        doc = await TextProcessor().process_raw(_file_source(path))

        assert [c.text for c in doc.chunks] == [_UKRAINIAN]

    @pytest.mark.parametrize("name", ["lecture.md", "lecture.markdown"])
    async def test_markdown_in_cp1251_is_read_back(
        self, tmp_path: Path, name: str
    ) -> None:
        path = tmp_path / name
        path.write_bytes(f"# Функції\n\n{_UKRAINIAN}\n".encode("cp1251"))

        doc = await TextProcessor().process_raw(_file_source(path))

        assert [(c.chunk_type, c.text) for c in doc.chunks] == [
            (ChunkType.HEADING, "Функції"),
            (ChunkType.PARAGRAPH, _UKRAINIAN),
        ]

    @pytest.mark.parametrize("name", ["lecture.html", "lecture.htm"])
    async def test_html_in_cp1251_is_read_back(self, tmp_path: Path, name: str) -> None:
        path = tmp_path / name
        path.write_bytes(
            '<html><head><meta charset="windows-1251"></head><body>'
            f"<h1>Функції</h1><p>{_UKRAINIAN}</p></body></html>".encode("cp1251")
        )

        doc = await TextProcessor().process_raw(_file_source(path))

        assert [(c.chunk_type, c.text) for c in doc.chunks] == [
            (ChunkType.HEADING, "Функції"),
            (ChunkType.PARAGRAPH, _UKRAINIAN),
        ]

    @pytest.mark.parametrize("ext", ["txt", "md", "markdown", "html", "htm"])
    async def test_unreadable_file_is_refused_with_its_reason(
        self, tmp_path: Path, ext: str
    ) -> None:
        raw = b"".join(hashlib.sha256(bytes([i])).digest() for i in range(30))
        assert len(raw) >= MIN_RECOVERABLE_BYTES
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")
        path = tmp_path / f"noise.{ext}"
        path.write_bytes(raw)

        with pytest.raises(CategorisedProcessingError) as exc_info:
            await TextProcessor().process_raw(_file_source(path))

        assert exc_info.value.category is ErrorCategory.CHARSET_VIOLATION

    async def test_without_a_language_nothing_is_guessed(self, tmp_path: Path) -> None:
        path = tmp_path / "lecture.txt"
        path.write_bytes(_UKRAINIAN.encode("cp1251"))

        with pytest.raises(CategorisedProcessingError) as exc_info:
            await TextProcessor().process_raw(_file_source(path, language=None))

        assert exc_info.value.category is ErrorCategory.CHARSET_VIOLATION

    async def test_utf8_needs_no_language(self, tmp_path: Path) -> None:
        path = tmp_path / "lecture.txt"
        path.write_bytes(_UKRAINIAN.encode())

        doc = await TextProcessor().process_raw(_file_source(path, language=None))

        assert [c.text for c in doc.chunks] == [_UKRAINIAN]

    @pytest.mark.parametrize("encoding", ["utf-8", "cp1251"])
    @pytest.mark.parametrize("newline", ["\r\n", "\r"])
    async def test_line_endings_are_normalised(
        self, tmp_path: Path, encoding: str, newline: str
    ) -> None:
        """As text-mode reading did: the parser sees ``\\n`` only."""
        text = f"# Функції\n\nПерший рядок.\nДругий рядок.\n\n## Опис\n\n{_UKRAINIAN}"
        path = tmp_path / "lecture.md"
        path.write_bytes(text.replace("\n", newline).encode(encoding))

        doc = await TextProcessor().process_raw(_file_source(path))

        assert [c.text for c in doc.chunks] == [
            "Функції",
            "Перший рядок.\nДругий рядок.",
            "Опис",
            _UKRAINIAN,
        ]
