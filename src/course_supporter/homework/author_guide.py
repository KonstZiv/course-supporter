"""The author's guide of a section, as the Mentor is given it (M-66).

Purpose:
    A course author writes, beside a section's tasks, a methodological material
    for whoever reviews work there: what is acceptable, what has not been taught
    yet, which mistakes are typical, the tone. The Mentor is shown it word for
    word when it composes a task's criteria list and when it writes the text of
    a review — never when it judges: verdicts and the score rest on the list
    alone, which the author sees and edits.

Interface:
    :func:`load_author_guide` — the one selection. The composition
    (``criteria_list_service``), the explanation (``review_explanation``) and
    every place that prices a review (``billing/quotes.py``,
    ``path_runner.py``) call it, so what is priced is what is sent; the size is
    :attr:`AuthorGuide.chars` of the same value, never a count of its own.
    :func:`load_section_guides` — the same selection for several sections at
    once: the author's reading of their tasks' criteria (M-67).

What is taken:
    The materials of the task's own section — not of its parent, not of its
    neighbours — with the role ``methodological`` and the source type ``text``
    or ``web`` that are not tasks and are ready by the Methodist's rule
    (``storage/document_text.py``). A material being processed again is not
    ready, so until that ends the Mentor works without it. They go in the
    author's order, each under its name, :data:`MAX_GUIDE_CHARS` together.

When it cannot be read:
    One WARNING ``author_guide_unreadable``, and the work goes on as if the
    section had no guide — the same in the price and in the run. The read has a
    savepoint of its own, so a failed one leaves the caller's session usable.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

import structlog
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.models.source import MaterialRole, SourceType
from course_supporter.storage.document_text import READY_DOCUMENT, load_full_texts
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    DocumentSummary,
)

logger = structlog.get_logger(__name__)

MAX_GUIDE_CHARS: Final = 30_000
"""The most the Mentor is given of a section's guide, the names included.

The money ceilings of the explanation stages (``config/submission_paths.yaml``)
are counted on it: raising it means counting them again.
"""

_GUIDE_SOURCES: Final = (SourceType.TEXT.value, SourceType.WEB.value)


@dataclass(frozen=True, slots=True)
class AuthorGuide:
    """What the Mentor is given of a section's guide; empty when there is none.

    Attributes:
        text: The materials one after another, each under its name.
        cut: The section has more than :data:`MAX_GUIDE_CHARS`; ``text`` ends
            where the last paragraph that fits does.
        unread: It could not be read, so whether there is one is not known.
    """

    text: str = ""
    cut: bool = False
    unread: bool = False

    @property
    def chars(self) -> int:
        """The size of what is sent — what a review is priced on."""
        return len(self.text)


async def load_author_guide(
    session: AsyncSession, authored_document_id: uuid.UUID, *, tenant_id: uuid.UUID
) -> AuthorGuide:
    """The guide of the section the task ``authored_document_id`` stands in.

    Args:
        session: Where the materials are read; nothing is written.
        authored_document_id: The task.
        tenant_id: Whose course it is; a section of another tenant has no
            guide for the caller.

    Returns:
        The guide — empty, without a warning, when the section has none, and
        with one when it could not be read (see the module). Never raises for
        a failed read.
    """
    section = (
        select(AuthoredDocument.course_node_id)
        .where(AuthoredDocument.id == authored_document_id)
        .scalar_subquery()
    )
    try:
        async with session.begin_nested():
            found = await _materials(session, CourseNode.id == section, tenant_id)
    except Exception as exc:
        logger.warning(
            "author_guide_unreadable",
            authored_document_id=str(authored_document_id),
            error=type(exc).__name__,
        )
        return AuthorGuide(unread=True)
    materials = next(iter(found.values()), [])
    return _guide_of(materials, authored_document_id=str(authored_document_id))


async def load_section_guides(
    session: AsyncSession,
    course_node_ids: Collection[uuid.UUID],
    *,
    tenant_id: uuid.UUID,
) -> dict[uuid.UUID, AuthorGuide]:
    """The guide of each of these sections — two queries, however many there are.

    What :func:`load_author_guide` gives the tasks of the section, each guide
    read once. A section without one is absent; when they cannot be read, each
    is ``unread``, with one WARNING.
    """
    if not course_node_ids:
        return {}
    try:
        async with session.begin_nested():
            found = await _materials(
                session, CourseNode.id.in_(course_node_ids), tenant_id
            )
    except Exception as exc:
        logger.warning(
            "author_guide_unreadable",
            course_node_ids=[str(node_id) for node_id in course_node_ids],
            error=type(exc).__name__,
        )
        return dict.fromkeys(course_node_ids, AuthorGuide(unread=True))
    return {
        node_id: _guide_of(materials, course_node_id=str(node_id))
        for node_id, materials in found.items()
    }


def _guide_of(materials: Sequence[str], **whose: str) -> AuthorGuide:
    """The materials as one text, cut at the limit; ``whose`` names it in the log."""
    text = "\n\n".join(materials)
    if len(text) <= MAX_GUIDE_CHARS:
        return AuthorGuide(text)
    kept = _cut(text)
    logger.warning(
        "author_guide_cut",
        **whose,
        materials=len(materials),
        chars=len(text),
        kept_chars=len(kept),
    )
    return AuthorGuide(kept, cut=True)


async def _materials(
    session: AsyncSession, sections: ColumnElement[bool], tenant_id: uuid.UUID
) -> dict[uuid.UUID, list[str]]:
    """The materials of these sections, by section, each under its name.

    A material without a text is left out; so is a section without materials.
    """
    rows = (
        await session.execute(
            select(
                DocumentSummary.id,
                AuthoredDocument.course_node_id,
                AuthoredDocument.source_type,
                AuthoredDocument.title,
                DocumentSummary.title.label("summary_title"),
                AuthoredDocument.filename,
            )
            .join(
                AuthoredDocument,
                AuthoredDocument.id == DocumentSummary.authored_document_id,
            )
            .join(CourseNode, CourseNode.id == AuthoredDocument.course_node_id)
            .where(
                sections,
                CourseNode.tenant_id == tenant_id,
                AuthoredDocument.material_role == MaterialRole.METHODOLOGICAL.value,
                AuthoredDocument.source_type.in_(_GUIDE_SOURCES),
                AuthoredDocument.task_type.is_(None),
                *READY_DOCUMENT,
            )
            .order_by(AuthoredDocument.order, AuthoredDocument.id)
        )
    ).all()
    texts = await load_full_texts(session, {row.id: row.source_type for row in rows})
    found: dict[uuid.UUID, list[str]] = {}
    for row in rows:
        text = texts.get(row.id, "").strip()
        if text:
            # The name the author gave it, else the one its processing found.
            name = (row.title or row.summary_title or row.filename or "").strip()
            found.setdefault(row.course_node_id, []).append(f"{name}\n\n{text}".strip())
    return found


def _cut(text: str) -> str:
    """``text`` up to the last paragraph that ends within the limit.

    A text without a blank line is cut at a line; one whose only boundary would
    throw away more than half of what fits — a single endless paragraph — at
    the limit itself.
    """
    for boundary in ("\n\n", "\n"):
        end = text.rfind(
            boundary, MAX_GUIDE_CHARS // 2, MAX_GUIDE_CHARS + len(boundary)
        )
        if end != -1:
            return text[:end]
    return text[:MAX_GUIDE_CHARS]
