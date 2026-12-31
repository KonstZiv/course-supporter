"""Is a task closed to students for want of criteria (M-71).

Purpose:
    Composing a criteria list costs the author units, so only the author starts
    it, and a work is reviewed by criteria. Until the task's present version has
    some, a student's work could only wait — so it is not taken, and the student
    sees why. This module says which tasks are closed.

Interface:
    :func:`is_closed` — the rule, on rows already read. The one place it lives:
    the course's tree of the portal, the author's readings and the door below
    all ask it.
    :func:`task_is_closed` — the same for one task, its rows read here.
    :func:`refuse_without_criteria` — the door of the routes that take a file,
    **409** ``criteria_not_ready``.
    :func:`reviewed_by_criteria` — does a type need criteria at all.

The rule:
    A task is closed while neither the author's edit nor the model's list is of
    its present text and type (``criteria_list_service.has_list_in_force``). A
    reading material and a test never are, and neither is a type today's Mentor
    serves (``served_by`` in ``config/submission_paths.yaml``): that review does
    without a list.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from fastapi import HTTPException

from course_supporter.homework.criteria_list_service import (
    CRITERIA_TASK_TYPES,
    has_list_in_force,
)
from course_supporter.homework.path_config import (
    PathConfig,
    ServedBy,
    get_path_config,
)
from course_supporter.models.source import AssignmentType
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.storage.orm import (
        AuthoredDocument,
        TaskCriteriaList,
        TaskCriteriaOverride,
    )

CRITERIA_NOT_READY: Final = "criteria_not_ready"
"""The code of a submission refused for want of criteria."""


def reviewed_by_criteria(
    task_type: str | None, *, config: PathConfig | None = None
) -> bool:
    """Does a work of this type need its task's criteria to be reviewed?

    ``config`` is the path configuration; ``None`` reads the one the process
    serves.
    """
    if task_type not in CRITERIA_TASK_TYPES:
        return False
    declared = (config or get_path_config()).task_types.get(AssignmentType(task_type))
    return declared is not None and declared.served_by is ServedBy.NEW_PATH


def is_closed(
    document: AuthoredDocument,
    *,
    machine: TaskCriteriaList | None,
    override: TaskCriteriaOverride | None,
    config: PathConfig | None = None,
) -> bool:
    """Does the task take no works for want of criteria?

    Args:
        document: The document, a reading material or a test included.
        machine: Its live ``task_criteria_lists`` row, if any; the criteria
            themselves need not be loaded.
        override: Its live ``task_criteria_overrides`` row, if any.
        config: See :func:`reviewed_by_criteria`.
    """
    return reviewed_by_criteria(
        document.task_type, config=config
    ) and not has_list_in_force(document, machine=machine, override=override)


async def task_is_closed(
    session: AsyncSession, task: AuthoredDocument, *, config: PathConfig | None = None
) -> bool:
    """:func:`is_closed` of one task; asks the database only if its type needs to."""
    if not reviewed_by_criteria(task.task_type, config=config):
        return False
    return is_closed(
        task,
        machine=await TaskCriteriaListRepository(session).get_live(task.id),
        override=await TaskCriteriaOverrideRepository(session).get_live(task.id),
        config=config,
    )


async def refuse_without_criteria(
    session: AsyncSession, task: AuthoredDocument
) -> None:
    """Refuse a work for a closed task, before anything is stored or charged.

    Raises:
        HTTPException: **409** ``{"code": "criteria_not_ready", "details": {}}``.
    """
    if await task_is_closed(session, task):
        raise HTTPException(
            status_code=409, detail={"code": CRITERIA_NOT_READY, "details": {}}
        )
