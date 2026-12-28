"""Text processor for MD, DOCX, HTML, and plain text files."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from course_supporter.cost_estimate.hooks import shadow_parsed_document
from course_supporter.ingestion.base import (
    CategorisedProcessingError,
    MaterialProcessor,
    UnsupportedFormatError,
)
from course_supporter.ingestion.paragraph_anchors import compute_paragraph_anchors
from course_supporter.ingestion.schemas import (
    DocumentSegmentDraft,
    DocumentSummaryDraft,
)
from course_supporter.ingestion.text_mapping import map_text_document
from course_supporter.models.source import (
    ChunkType,
    ContentChunk,
    SourceDocument,
    SourceType,
)
from course_supporter.security.charset_recovery import recover_text
from course_supporter.security.exceptions import ErrorCategory

if TYPE_CHECKING:
    from course_supporter.llm.stage_router import StageRouter
    from course_supporter.storage.orm import AuthoredDocument

logger = structlog.get_logger()

SUPPORTED_EXTENSIONS = {".md", ".markdown", ".docx", ".html", ".htm", ".txt"}

# Chunk types that count as paragraphs for the Phase 3.3a anchor (HEADING
# chunks are skipped — they do not advance the paragraph ordinal).
_TEXT_PARAGRAPH_TYPES = frozenset({ChunkType.PARAGRAPH})


def _read_text_file(path: Path, *, languages: Sequence[str]) -> tuple[str, str | None]:
    """The file's text, whatever encoding it was saved in.

    Returns the text to parse and, when the file is not UTF-8, the recovered
    text exactly as it was read (``None`` for a UTF-8 file).

    The same recovery the upload check accepted the file with
    (:func:`~course_supporter.security.charset_recovery.recover_text`):
    UTF-8 is read as is, anything else only when the recovered text is
    verified as written in one of ``languages``.

    In the text to parse line endings become ``\\n``, as text-mode reading
    makes them: the heading pattern and the numbered lines of Pass 2a count
    on it.

    Raises:
        CategorisedProcessingError: ``CHARSET_VIOLATION`` -- the encoding
            could not be established, so the author is told the reason.
    """
    raw = path.read_bytes()
    recovered = recover_text(raw, languages=languages)
    if not recovered.verified:
        logger.warning(
            "text_file_not_read",
            size_bytes=len(raw),
            reason=recovered.reason,
            languages=list(languages),
        )
        raise CategorisedProcessingError(
            ErrorCategory.CHARSET_VIOLATION,
            "The file is not UTF-8 and its encoding could not be recognised; "
            "save it as UTF-8 and upload it again",
        )
    if recovered.encoding != "utf-8":
        logger.info(
            "text_file_charset_recovered",
            size_bytes=len(raw),
            encoding=recovered.encoding,
        )
    return (
        recovered.text.replace("\r\n", "\n").replace("\r", "\n"),
        None if recovered.encoding == "utf-8" else recovered.text,
    )


class TextProcessor(MaterialProcessor):
    """Process text documents (MD, DOCX, HTML, TXT).

    Extracts headings and paragraphs without LLM. A file in an old
    single-byte encoding (cp1251, KOI8-U …) is read back against the
    material's language, or refused with ``CHARSET_VIOLATION``.
    """

    def __init__(self) -> None:
        super().__init__()
        self._recovered_text: str | None = None

    @property
    def recovered_text(self) -> str | None:
        """The whole text of the last file read, if it was not UTF-8.

        Set by ``process_raw``; ``None`` for a UTF-8 file and for ``.docx``.
        Line endings and markup are the file's own. ``arq_ingest_material``
        reads it to store the copy the portal shows
        (``ingestion/text_copy.py``).
        """
        return self._recovered_text

    async def process_raw(
        self,
        source: AuthoredDocument,
    ) -> SourceDocument:
        self._recovered_text = None
        if source.source_type != SourceType.TEXT:
            raise UnsupportedFormatError(
                f"TextProcessor expects 'text', got '{source.source_type}'"
            )

        path = Path(source.source_url)
        ext = path.suffix.lower()

        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFormatError(
                f"Unsupported text format: {ext}. "
                f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )

        logger.info(
            "text_processing_start",
            source_url=source.source_url,
            format=ext,
        )

        if ext == ".docx":
            chunks = self._process_docx(path)
        else:
            # The same languages as ``ingestion/code.py``: the material's own,
            # inherited from the course root before processing starts.
            languages = [source.language] if source.language else []
            # Off the event loop: recovering a large file is seconds of CPU.
            text, self._recovered_text = await asyncio.to_thread(
                _read_text_file, path, languages=languages
            )
            if ext in {".md", ".markdown"}:
                chunks = self._parse_markdown_text(text)
            elif ext in {".html", ".htm"}:
                chunks = self._parse_html_text(text)
            else:  # .txt
                chunks = self._parse_plain_text(text)

        logger.info(
            "text_processing_done",
            source_url=source.source_url,
            chunk_count=len(chunks),
        )

        doc = SourceDocument(
            source_type=SourceType.TEXT,
            source_url=source.source_url,
            title=source.filename or path.stem,
            chunks=chunks,
        )
        # Shadow price estimate (BIL-D); the safety check after process_raw is
        # the first paid step. Never raises.
        await shadow_parsed_document(doc, kind="text", source=source)
        return doc

    @staticmethod
    def _parse_markdown_text(content: str) -> list[ContentChunk]:
        """Parse Markdown text into heading/paragraph chunks.

        Headings: lines starting with # (1-6 levels).
        Paragraphs: non-empty text between headings.
        """
        chunks: list[ContentChunk] = []
        heading_pattern = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)

        idx = 0
        last_end = 0

        for match in heading_pattern.finditer(content):
            # Text before this heading → paragraph
            before = content[last_end : match.start()].strip()
            if before:
                chunks.append(
                    ContentChunk(
                        chunk_type=ChunkType.PARAGRAPH,
                        text=before,
                        index=idx,
                    )
                )
                idx += 1

            # Heading itself
            level = len(match.group(1))
            heading_text = match.group(2).strip()
            chunks.append(
                ContentChunk(
                    chunk_type=ChunkType.HEADING,
                    text=heading_text,
                    index=idx,
                    metadata={"level": level},
                )
            )
            idx += 1
            last_end = match.end()

        # Remaining text after last heading
        remaining = content[last_end:].strip()
        if remaining:
            chunks.append(
                ContentChunk(
                    chunk_type=ChunkType.PARAGRAPH,
                    text=remaining,
                    index=idx,
                )
            )

        return chunks

    @staticmethod
    def _process_docx(path: Path) -> list[ContentChunk]:
        """Parse DOCX file into heading/paragraph chunks.

        Detects heading styles (Heading 1..6) and maps to levels.
        """
        from docx import Document

        doc = Document(str(path))
        chunks: list[ContentChunk] = []
        idx = 0

        for para in doc.paragraphs:
            text = para.text.strip()
            if not text:
                continue

            style_name = para.style.name if para.style else ""

            if style_name.startswith("Heading"):
                # Extract level from "Heading 1", "Heading 2", etc.
                try:
                    level = int(style_name.split()[-1])
                except (ValueError, IndexError):
                    level = 1

                chunks.append(
                    ContentChunk(
                        chunk_type=ChunkType.HEADING,
                        text=text,
                        index=idx,
                        metadata={"level": level},
                    )
                )
            else:
                chunks.append(
                    ContentChunk(
                        chunk_type=ChunkType.PARAGRAPH,
                        text=text,
                        index=idx,
                    )
                )
            idx += 1

        return chunks

    @staticmethod
    def _parse_html_text(html: str) -> list[ContentChunk]:
        """Parse HTML text into heading/paragraph chunks.

        Uses BeautifulSoup to extract <h1>..<h6> and <p> elements.
        """
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        chunks: list[ContentChunk] = []
        idx = 0

        for element in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p"]):
            text = element.get_text(strip=True)
            if not text:
                continue

            if element.name.startswith("h"):
                level = int(element.name[1])
                chunks.append(
                    ContentChunk(
                        chunk_type=ChunkType.HEADING,
                        text=text,
                        index=idx,
                        metadata={"level": level},
                    )
                )
            else:
                chunks.append(
                    ContentChunk(
                        chunk_type=ChunkType.PARAGRAPH,
                        text=text,
                        index=idx,
                    )
                )
            idx += 1

        return chunks

    @staticmethod
    def _parse_plain_text(text: str) -> list[ContentChunk]:
        """The whole plain text as a single paragraph chunk."""
        content = text.strip()
        if not content:
            return []
        return [
            ContentChunk(
                chunk_type=ChunkType.PARAGRAPH,
                text=content,
                index=0,
            )
        ]

    async def process_macro(
        self,
        doc: SourceDocument,
        router: StageRouter,
    ) -> DocumentSummaryDraft:
        """Pass 2a -- LLM maps the document into segments (KD-2.1-A).

        Shared by TextProcessor and WebProcessor: see
        :func:`~course_supporter.ingestion.text_mapping.map_text_document`
        (numbered-line prompt, line ranges converted to char offsets
        server-side, concepts aggregated over segments).
        """
        return await map_text_document(doc, router)

    async def process_detail(
        self,
        doc: SourceDocument,
        summary_draft: DocumentSummaryDraft,
    ) -> list[DocumentSegmentDraft]:
        """Pass 2b -- algorithmic slice over Pass 2a offsets (KD-2.1-O).

        Zero LLM calls. For each ``DocumentSegmentDraft`` in
        ``summary_draft.segments`` (Pass 2a output), materialises
        ``content`` by slicing ``doc.assemble_text()`` with the
        ``start_pos`` / ``end_pos`` offsets Pass 2a derived from the
        model's line ranges.

        Reference text is assembled via the canonical
        :meth:`SourceDocument.assemble_text` helper -- the string Pass 2a
        numbered for the mapping prompt (the model sees its numbered-line
        rendering) and converted line ranges over, and the one Stage 2's
        safety check reads.

        Drafts that already carry a non-None ``content`` are passed through
        verbatim (defensive: not expected in text/web canonical path).
        Offset bounds are validated by ``DocumentSegmentRepository.create_batch``
        downstream so a single source of truth handles boundary errors.
        """
        reference_text = doc.assemble_text()
        # Paragraph anchors (Phase 3.3a): the emitted chunks line up with
        # assemble_text; PARAGRAPH chunks carry the ordinal, HEADING chunks
        # are skipped.
        emitted = [c for c in doc.chunks if c.text]
        filled: list[DocumentSegmentDraft] = []
        for draft in summary_draft.segments:
            start_para, end_para = compute_paragraph_anchors(
                emitted, _TEXT_PARAGRAPH_TYPES, draft.start_pos, draft.end_pos
            )
            update: dict[str, object] = {
                "start_paragraph": start_para,
                "end_paragraph": end_para,
            }
            if draft.content is None:
                update["content"] = reference_text[draft.start_pos : draft.end_pos]
            filled.append(draft.model_copy(update=update))
        return filled
