"""What the composition of a task's criteria list is given (task 08, M-66).

Purpose:
    A list is composed from the task in its course: its texts, the description
    and the concepts of its section and, since M-66, what the author gives the
    Mentor beside them — the guide of the section and the three fields of its
    description ("Learning objectives", "Success criteria", "Common mistakes").
    Three readers need that input: the composition
    (``criteria_list_service``), the threshold of the author's button
    (``criteria_edit_service.require_units_to_compose``) and the recorder of a
    composition for a measurement (``scripts/record_explanation_input.py``).
    They read it here, so the price asked is the price of what is sent.

Interface:
    :func:`load_composition_input` — the input, from the rows of the course.
    :func:`composition_input_of` — the same, from what is already read: the
    author's reading prices many tasks at once (M-67).
    :class:`CompositionInput` — its fields are the arguments of the composer
    (``CriteriaComposer.compose``).
    :func:`input_fingerprint` — what the author gave, in one short string.
    :func:`composed_from_current_input` — was a stored list composed from what
    the author gives now; :func:`input_changed` — the answer the author is
    shown, for a row of the old recipe too (M-67).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.homework.author_guide import AuthorGuide, load_author_guide
from course_supporter.homework.task_context import load_task_context
from course_supporter.language import display_name
from course_supporter.storage.node_summary_final_repository import (
    NodeSummaryFinalRepository,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    NodeSummaryFinal,
)

FINGERPRINT_PREFIX: Final = "a1:"
"""The recipe of :func:`input_fingerprint`, first in every value it makes.

A colon is no hexadecimal digit, so a row written before M-66 — 64 of them —
is never taken for one of this recipe. Another recipe takes another prefix.
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class CompositionInput:
    """What one composition is given, by the names of the composer's arguments."""

    task_title: str
    task_description: str
    task_text: str
    task_type: str
    language: str | None
    node_description: str
    node_concepts: tuple[str, ...]
    root_concepts: tuple[str, ...]
    author_guide: str
    learning_objectives: tuple[str, ...]
    success_criteria: tuple[str, ...]
    common_mistakes: tuple[str, ...]


async def load_finals(
    session: AsyncSession, document: AuthoredDocument
) -> tuple[NodeSummaryFinal | None, NodeSummaryFinal | None]:
    """The author's summaries of the task's section and of the course root.

    A task attached to the root has one summary, not two: the second is None.
    """
    return (await load_finals_among(session, [document]))[document.id]


async def load_finals_among(
    session: AsyncSession, documents: Collection[AuthoredDocument]
) -> dict[uuid.UUID, tuple[NodeSummaryFinal | None, NodeSummaryFinal | None]]:
    """:func:`load_finals` of many tasks, by task — one query for all."""
    finals = await NodeSummaryFinalRepository(session).among_course_nodes(
        {
            node_id
            for document in documents
            for node_id in (document.course_node_id, document.course_root_id)
        }
    )
    return {
        document.id: (
            finals.get(document.course_node_id),
            finals.get(document.course_root_id)
            if document.course_root_id != document.course_node_id
            else None,
        )
        for document in documents
    }


async def load_composition_input(
    session: AsyncSession,
    document: AuthoredDocument,
    *,
    node_final: NodeSummaryFinal | None,
    root_final: NodeSummaryFinal | None,
) -> CompositionInput:
    """Read the input of ``document``'s composition, with :func:`load_finals`'s two.

    The language is the course's, by name: criteria are shared by every
    student, so no one student's preference decides (decision 18).
    """
    title, description, text = await load_task_context(session, document.id)
    tenant_id = (
        await session.execute(
            select(CourseNode.tenant_id).where(CourseNode.id == document.course_node_id)
        )
    ).scalar_one()
    return composition_input_of(
        document,
        context=(title, description, text),
        guide=await load_author_guide(session, document.id, tenant_id=tenant_id),
        node_final=node_final,
        root_final=root_final,
    )


def composition_input_of(
    document: AuthoredDocument,
    *,
    context: tuple[str, str, str],
    guide: AuthorGuide,
    node_final: NodeSummaryFinal | None,
    root_final: NodeSummaryFinal | None,
) -> CompositionInput:
    """The input of ``document``'s composition; ``context`` is its title,
    description and text (``task_context.load_task_context``)."""
    title, description, text = context
    return CompositionInput(
        task_title=title,
        task_description=description,
        task_text=text,
        task_type=document.task_type or "",
        language=display_name(document.language) if document.language else None,
        node_description=node_description_of(node_final),
        node_concepts=_main_concepts(node_final),
        root_concepts=_main_concepts(root_final),
        author_guide=guide.text,
        learning_objectives=_lines(
            node_final.learning_objectives if node_final else ()
        ),
        success_criteria=_lines(node_final.success_criteria if node_final else ()),
        common_mistakes=_lines(node_final.common_mistakes if node_final else ()),
    )


def node_description_of(final: NodeSummaryFinal | None) -> str:
    """The description the review reads; an author's empty module has its own."""
    if final is None:
        return ""
    return (final.manual_description if final.is_manual else final.description) or ""


def _main_concepts(final: NodeSummaryFinal | None) -> tuple[str, ...]:
    return tuple(final.main_concepts or ()) if final is not None else ()


def _lines(field: Sequence[str] | None) -> tuple[str, ...]:
    """The filled lines of a field; an empty one the author left says nothing."""
    return tuple(line for line in field or () if line.strip())


def input_fingerprint(given: CompositionInput) -> str:
    """What the author gave a composition: ``a1:`` and 61 digits of a SHA-256.

    Only that: the guide as it was sent, the section's description and its
    three fields. Not the task's text — its version is in the row's own
    columns; not the concepts, which any edit of the course moves; not the
    prompt, whose hash is in the log line ``criteria_list_composed``. So a
    difference means one thing: the author has changed what the list should
    follow. Never a version key: a list is current by its task version alone.

    The column's comment (``task_criteria_lists.input_fingerprint``) still
    describes the recipe before M-66 — the task's content hash, the
    description, the concepts and the prompt's hash, 64 digits without a
    prefix; correcting it takes a migration.
    """
    canonical = json.dumps(
        {
            "author_guide": given.author_guide,
            "node_description": given.node_description,
            "learning_objectives": given.learning_objectives,
            "success_criteria": given.success_criteria,
            "common_mistakes": given.common_mistakes,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return (FINGERPRINT_PREFIX + digest)[:64]


def composed_from_current_input(
    stored: str | None, given: CompositionInput
) -> bool | None:
    """Was the list with the fingerprint ``stored`` composed from ``given``?

    ``None`` — it cannot be told: the row was written before M-66, by another
    recipe, or holds no fingerprint. Not "no": nothing says the author has
    changed anything since.
    """
    if stored is None or not stored.startswith(FINGERPRINT_PREFIX):
        return None
    return stored == input_fingerprint(given)


def input_changed(stored: str | None, given: CompositionInput) -> bool:
    """Has what the author gives changed since the list with ``stored`` (M-67)?

    Where it cannot be told (:func:`composed_from_current_input`), yes if the
    author gives now what a composition before M-66 was never shown: a guide,
    or one of the three fields.
    """
    same = composed_from_current_input(stored, given)
    if same is not None:
        return not same
    return bool(
        given.author_guide
        or given.learning_objectives
        or given.success_criteria
        or given.common_mistakes
    )
