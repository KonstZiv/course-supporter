"""Seed the author's guide of a section: a methodological material with its text.

What ``homework/author_guide.py`` reads for the Mentor (M-66). One ingested
document with a ready summary and its active segments; every condition of the
selection — the role, the type, the state, the order — is an argument.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSegment,
    DocumentSummary,
)

GUIDE_MARK = "ПОЗНАЧКА-МЕТОДИЧКИ"
GUIDE_TEXT = (
    f"{GUIDE_MARK}: не вимагайте type hints — їх ще не вчили.\n\n"
    "Тон — теплий, без оцінок особистості."
)


async def add_material(
    session: AsyncSession,
    *,
    node_id: uuid.UUID,
    root_id: uuid.UUID,
    text: str | Sequence[str] = GUIDE_TEXT,
    title: str | None = "Методичка",
    summary_title: str = "Назва з розбору",
    role: str = "methodological",
    source_type: str = "text",
    order: int = 0,
    deleted: bool = False,
    **columns: Any,
) -> AuthoredDocument:
    """A processed material of ``node_id``; ``text`` as one segment or several."""
    document = AuthoredDocument(
        course_node_id=node_id,
        course_root_id=root_id,
        source_type=source_type,
        source_url=f"https://example.com/{uuid.uuid4().hex}",
        material_role=role,
        title=title,
        order=order,
        deleted_at=datetime.now(UTC) if deleted else None,
        **columns,
    )
    session.add(document)
    await session.flush()
    parts = [text] if isinstance(text, str) else list(text)
    summary = DocumentSummary(
        authored_document_id=document.id,
        course_root_id=root_id,
        title=summary_title,
        status="ready",
        content_char_count=sum(len(part) for part in parts),
    )
    session.add(summary)
    await session.flush()
    start = 0
    for number, part in enumerate(parts):
        session.add(
            DocumentSegment(
                document_summary_id=summary.id,
                course_root_id=root_id,
                order=number,
                start_pos=start,
                end_pos=start + len(part),
                content=part,
            )
        )
        start += len(part)
    await session.flush()
    return document
