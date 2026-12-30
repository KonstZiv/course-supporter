"""Shared task-context loader for the homework pipeline (sprint-mentor T7).

Both the sanity gate (T7) and the review graph (T6) need the task's
title/description/text, derived the same way — from the task's active, ready
``DocumentSummary`` and its ordered segments. Extracted here so there is one
source of truth for "what is the task?" rather than two copies of the query.

A test is read differently: :func:`load_task_source_text` gives the text a
test's questions are parsed from, joined without the separator the models get
(mentor-rebuild task 07). :func:`load_task_openings` gives the beginning of
that text for many tasks at once, :func:`load_task_contexts` what
:func:`load_task_context` gives.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.homework.task_text import TaskTextStitcher
from course_supporter.storage.orm import DocumentSegment, DocumentSummary

TASK_OPENING_CHARS: Final = 8000
"""How much of each task :func:`load_task_openings` reads.

What the author says of a task before its text proper stands at its beginning;
a course's tree is read on every visit and must not carry the whole course.
"""


async def load_task_context(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> tuple[str, str, str]:
    """Task title/description/text from the active ready DocumentSummary.

    Returns ``("", "", "")`` when the task is not ingested yet (degrade — the
    consumer still runs with minimal grounding, never hard-fails). The submit
    route enforces readiness up front (KD15 §1319), so by the time the worker
    reaches here the summary normally exists; this stays tolerant as
    defense-in-depth.
    """
    found = await load_task_contexts(session, [authored_document_id])
    return found.get(authored_document_id, ("", "", ""))


async def load_task_contexts(
    session: AsyncSession, authored_document_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, str, str]]:
    """:func:`load_task_context` for many tasks at once — two queries for all.

    A task that is not ingested yet is absent: having an entry here is having a
    ready summary. No ids, no query.
    """
    if not authored_document_ids:
        return {}
    summaries = (
        await session.execute(
            select(
                DocumentSummary.id,
                DocumentSummary.authored_document_id,
                DocumentSummary.title,
                DocumentSummary.description,
            ).where(
                DocumentSummary.authored_document_id.in_(authored_document_ids),
                DocumentSummary.deleted_at.is_(None),
                DocumentSummary.status == "ready",
            )
        )
    ).all()
    # Budgeted stitch (task-code-materials commit 6): code segments are verbatim
    # source files — the unguarded join would blow the mentor stages' context
    # windows on project-sized tasks. Streamed: a course's worth of them is not
    # held in memory, only what fits each task's budget.
    texts = {row.id: TaskTextStitcher() for row in summaries}
    segments = await session.stream(
        select(DocumentSegment.document_summary_id, DocumentSegment.content)
        .where(
            DocumentSegment.document_summary_id.in_(texts),
            DocumentSegment.deleted_at.is_(None),
        )
        .order_by(DocumentSegment.document_summary_id, DocumentSegment.order)
    )
    async for summary_id, content in segments:
        texts[summary_id].add(content)
    return {
        row.authored_document_id: (
            row.title or "",
            row.description or "",
            texts[row.id].stitched(),
        )
        for row in summaries
    }


async def load_task_source_text(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> str:
    """The task's source text: its active segments joined WITHOUT a separator.

    Same summary, same segments, same order as :func:`load_task_context`, but
    not stitched. The segments of a text document are slices of one reference
    text, contiguous and covering it whole (the draft validators of
    ``ingestion/schemas.py`` refuse anything else), so joining them back with
    nothing between restores that text exactly — measured on the polygon's test
    (probe of task 07, section 3). The stitched text is for a model's context
    and puts a blank line at every boundary; the boundaries are chosen by a
    model and fall in the middle of a line, which cuts a question's text in two
    and could cut ``12.`` into ``1`` and ``2.``. A test is read from this text
    (``homework/test_text.py``), and so are its question numbers.

    No budget here. The caller decides what an over-long text means —
    ``reference_key.parse_question_numbers`` refuses it as truncated.

    The query is deliberately not shared with :func:`load_task_context`: that
    function feeds today's Mentor, which is not to be edited while it serves
    production (``TASK.md`` stop condition).

    Returns:
        The text, or ``""`` when the task has no active ready summary yet.
    """
    summary_id = (
        await session.execute(
            select(DocumentSummary.id).where(
                DocumentSummary.authored_document_id == authored_document_id,
                DocumentSummary.deleted_at.is_(None),
                DocumentSummary.status == "ready",
            )
        )
    ).scalar_one_or_none()
    if summary_id is None:
        return ""
    contents = await session.scalars(
        select(DocumentSegment.content)
        .where(
            DocumentSegment.document_summary_id == summary_id,
            DocumentSegment.deleted_at.is_(None),
        )
        .order_by(DocumentSegment.order)
    )
    return "".join(contents.all())


async def load_task_openings(
    session: AsyncSession, authored_document_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """The first :data:`TASK_OPENING_CHARS` of each task's source text, by task.

    The text of :func:`load_task_source_text` — the same segments, joined
    without a separator — cut in the database, one query for a whole tree. A
    task with no active ready summary, or with no text, is absent. No ids, no
    query.
    """
    if not authored_document_ids:
        return {}
    text = func.string_agg(
        DocumentSegment.content, aggregate_order_by(literal(""), DocumentSegment.order)
    )
    stmt = (
        select(
            DocumentSummary.authored_document_id, func.left(text, TASK_OPENING_CHARS)
        )
        .join(
            DocumentSegment, DocumentSegment.document_summary_id == DocumentSummary.id
        )
        .where(
            DocumentSummary.authored_document_id.in_(authored_document_ids),
            DocumentSummary.deleted_at.is_(None),
            DocumentSummary.status == "ready",
            DocumentSegment.deleted_at.is_(None),
        )
        .group_by(DocumentSummary.authored_document_id)
    )
    rows = await session.execute(stmt)
    return {task_id: opening for task_id, opening in rows if opening}
