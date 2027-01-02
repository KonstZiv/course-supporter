"""A criteria list in force for a fixture's task (M-71).

A task without criteria takes no works, so a test that submits one needs a list
beside its task. This one says as little as a ready list may.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.criteria_form import (
    CRITERIA_FORM_VERSION,
    Criterion,
    criteria_to_document,
)
from course_supporter.storage.orm import AuthoredDocument, TaskCriteriaList

CRITERIA: Final[list[dict[str, Any]]] = criteria_to_document(
    [
        Criterion.model_validate(
            {
                "id": "c1",
                "text": "The answer solves the task.",
                "evidence": "The answer itself.",
                "weight": "must",
                "check_method": "model_verdict",
                "soft_descent": False,
                "concepts": (),
                "mandatory_points": (),
            }
        )
    ]
)
"""The stored form of the one criterion of the list."""


async def give_criteria(
    session: AsyncSession,
    task: AuthoredDocument,
    *,
    criteria: list[dict[str, Any]] = CRITERIA,
) -> uuid.UUID:
    """Store a ready list for the task's present version; returns its id.

    A task the fixture left without a content hash gets one: a list belongs to a
    version. Flushes; the caller commits.
    """
    if task.content_hash is None:
        task.content_hash = uuid.uuid4().hex * 2
    await session.flush()
    assert task.task_type is not None
    row = TaskCriteriaList(
        authored_document_id=task.id,
        source_content_hash=task.content_hash,
        source_task_type=task.task_type,
        state=CriteriaListState.READY.value,
        form_version=CRITERIA_FORM_VERSION,
        criteria=criteria,
        contradictions=[],
        concepts_in_input=False,
        dropped_concept_count=0,
        input_fingerprint="0" * 64,
    )
    session.add(row)
    await session.flush()
    return row.id
