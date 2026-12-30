"""The text of an ingested document, rebuilt from its active segments.

One reading for everybody who shows a model an author's document whole: the
Methodist (``agents/methodist.py``) and the author's guide the Mentor is given
(``homework/author_guide.py``).

:data:`READY_DOCUMENT` — which documents may be read at all.
:func:`load_full_texts` — their texts, by summary.
:func:`join_segment_texts` — the rule the segments of one document join by.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Final

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.models.source import SourceType
from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSegment,
    DocumentSummary,
)

READY_DOCUMENT: Final[tuple[ColumnElement[bool], ...]] = (
    AuthoredDocument.deleted_at.is_(None),
    AuthoredDocument.error_message.is_(None),
    AuthoredDocument.job_id.is_(None),
    DocumentSummary.deleted_at.is_(None),
)
"""A live, processed document with its live summary, for a query over both.

``error_message IS NULL AND job_id IS NULL`` mirrors ``MaterialState.READY``: a
document being processed again is not ready until that ends.
"""

_CONTIGUOUS_SLICE_SOURCES: Final[frozenset[str]] = frozenset(
    {SourceType.TEXT.value, SourceType.WEB.value}
)
"""Source types whose segments are contiguous slices of one reference text.

Their segments join back with nothing between (``homework/task_context.py``
``load_task_source_text``); every other source type's segments are separate
pieces of text and are joined with a blank line.
"""


def join_segment_texts(contents: list[str], source_type: str) -> str:
    """Rebuild a document's text from its active segments in position order."""
    separator = "" if source_type in _CONTIGUOUS_SLICE_SOURCES else "\n\n"
    return separator.join(contents)


async def load_full_texts(
    session: AsyncSession, source_types: Mapping[uuid.UUID, str]
) -> dict[uuid.UUID, str]:
    """Full text per DocumentSummary id, rebuilt from active segments.

    Args:
        session: Where the segments are read.
        source_types: The source type of each document, by its summary's id.

    Returns:
        The texts by summary id; a summary without active segments is absent.
        No ids, no query.
    """
    if not source_types:
        return {}
    result = await session.execute(
        select(DocumentSegment.document_summary_id, DocumentSegment.content)
        .where(DocumentSegment.document_summary_id.in_(list(source_types)))
        .where(DocumentSegment.deleted_at.is_(None))
        .order_by(DocumentSegment.document_summary_id, DocumentSegment.start_pos)
    )
    contents: dict[uuid.UUID, list[str]] = {}
    for summary_id, content in result.all():
        contents.setdefault(summary_id, []).append(content or "")
    return {
        summary_id: join_segment_texts(parts, source_types[summary_id])
        for summary_id, parts in contents.items()
    }
