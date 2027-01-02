"""What the course tree tells of a step before it is opened.

Purpose:
    The page of a lesson shows what each step is: what the task is about, the
    score it needs, how long a video lasts, how many slides or questions there
    are. :func:`load_step_facts` collects this for the documents of one tree.

Interface:
    :class:`StepFacts` — one document's facts; ``None`` in a field means the
    server does not know, and the portal shows nothing.
    :func:`load_step_facts` — the facts of many documents by their ids.
    :func:`steps_with_files` — the steps of one section, each task with its
    data files.

Reads:
    One query for each kind of fact, over the documents it applies to, whatever
    the size of the course — and none when it applies to no document. What the
    published tests ask is read by the caller, who needs it to choose which
    tests are shown at all.

A task's description is its author's paragraph only
(:mod:`~course_supporter.homework.task_brief`): the one a model wrote of the
task can hint at the answer.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Final

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.homework.criteria_door import is_closed
from course_supporter.homework.criteria_form import author_musts
from course_supporter.homework.criteria_list_service import (
    CRITERIA_TASK_TYPES,
    author_edit_in_force,
)
from course_supporter.homework.criteria_verdicts import (
    PASS_THRESHOLD_AUTHOR_MUSTS,
    PASS_THRESHOLD_NO_AUTHOR_MUSTS,
)
from course_supporter.homework.task_brief import brief_of
from course_supporter.homework.task_context import load_task_openings
from course_supporter.models.source import AssignmentType, SourceType
from course_supporter.models.stored_read import problems_without_values
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import AuthoredDocument, TaskCriteriaOverride
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from course_supporter.storage.test_object_repository import PublishedTest

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class StepFacts:
    """What is known of one document; the fields are ``PortalMaterialItem``'s."""

    brief: str | None = None
    pass_threshold: int | None = None
    has_required_criteria: bool = False
    accepts_submissions: bool = True
    duration_sec: int | None = None
    slide_count: int | None = None
    question_count: int | None = None


NO_FACTS: Final = StepFacts()


async def load_step_facts(
    session: AsyncSession,
    documents: Collection[AuthoredDocument],
    published: Mapping[uuid.UUID, PublishedTest],
) -> dict[uuid.UUID, StepFacts]:
    """The facts of each of ``documents``, by its id.

    ``published`` — the latest version of each published test among them.
    """
    # A test is not judged by criteria: it is counted by its own pass mark.
    judged = {d.id for d in documents if d.task_type in CRITERIA_TASK_TYPES}
    texts = {d.id for d in documents if d.source_type == SourceType.TEXT.value}
    videos = {d.id for d in documents if d.source_type == SourceType.VIDEO.value}

    openings = await load_task_openings(session, judged & texts)
    edits = await TaskCriteriaOverrideRepository(session).live_among(judged)
    lists = await TaskCriteriaListRepository(session).live_heads(judged)
    durations = await JobRepository(session).latest_ingest_durations(videos)

    facts: dict[uuid.UUID, StepFacts] = {}
    for document in documents:
        found = NO_FACTS
        if document.id in judged:
            found = _pass_rule(document, edits.get(document.id))
        elif (test := published.get(document.id)) is not None:
            found = StepFacts(
                pass_threshold=test.pass_threshold, question_count=test.question_count
            )
        duration = durations.get(document.id)
        slides = (
            document.slide_keys
            if document.source_type == SourceType.PRESENTATION.value
            else None
        )
        facts[document.id] = replace(
            found,
            brief=brief_of(openings.get(document.id, "")),
            duration_sec=None if duration is None else round(duration),
            slide_count=len(slides) if slides else None,
            accepts_submissions=not is_closed(
                document,
                machine=lists.get(document.id),
                override=edits.get(document.id),
            ),
        )
    return facts


def steps_with_files(
    documents: Iterable[AuthoredDocument],
    *,
    shown: Callable[[AuthoredDocument], bool],
) -> list[tuple[AuthoredDocument, list[AuthoredDocument]]]:
    """The steps of a section in their order, each task with its data files.

    A data file belongs to the nearest task before it that is answered with a
    file: a test is passed over. The link is made anew every time and stored
    nowhere, so moving or deleting a task moves its files. It is made over the
    documents not ``shown`` too: the files of a hidden task are hidden with it.
    A data file with no task before it is a step, for its author to notice.
    """
    steps: list[tuple[AuthoredDocument, list[AuthoredDocument]]] = []
    files: list[AuthoredDocument] | None = None
    for document in sorted(
        (d for d in documents if d.deleted_at is None),
        key=lambda d: (d.order, d.created_at, d.id),
    ):
        if document.source_type == SourceType.DATA.value and files is not None:
            if shown(document):
                files.append(document)
            continue
        own: list[AuthoredDocument] = []
        if document.task_type not in (None, AssignmentType.TEST.value):
            files = own
        if shown(document):
            steps.append((document, own))
    return steps


def _pass_rule(
    document: AuthoredDocument, edit: TaskCriteriaOverride | None
) -> StepFacts:
    """The score the task needs, and whether the author made criteria mandatory.

    The threshold ``criteria_verdicts.pass_decision`` will use: the lower one
    only when the author's edit in force has a "must" of the author's own. An
    edit that does not read leaves the threshold unknown, and is logged.
    """
    try:
        in_force = author_edit_in_force(document, edit)
    except ValidationError as exc:
        logger.error(
            "criteria_override_invalid",
            authored_document_id=str(document.id),
            problems=problems_without_values(exc),
        )
        return NO_FACTS
    if in_force is not None and author_musts(in_force.criteria):
        return StepFacts(
            pass_threshold=PASS_THRESHOLD_AUTHOR_MUSTS, has_required_criteria=True
        )
    return StepFacts(pass_threshold=PASS_THRESHOLD_NO_AUTHOR_MUSTS)
