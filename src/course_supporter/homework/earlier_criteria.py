"""The criteria an earlier version of a task was reviewed by (M-67).

Purpose:
    A correction of one letter in a task's text makes a new version of it, and
    no list is carried to a new version. The author may keep the criteria they
    had, for nothing: this module says which those were.

Interface:
    :func:`load_earlier_criteria` — the address of the last earlier list of
    each task, in one query for any number of tasks.
    :class:`EarlierCriteria` — that address; :func:`read_earlier_criteria` —
    the criteria behind it, as an edit of the author's stores them.

The rule:
    The last earlier version that had criteria decides, a version between it
    and the present one without any being passed over. There the author's edit
    is taken, if one was in force, else the model's list. An edit the author
    reset was no longer in force; one replaced by a later edit was, until then
    — the two are told apart by the later edit's time, since both leave the row
    soft-deleted. If that version was of another assignment type there is
    nothing to keep: the criteria of one type are not those of another.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Any

from sqlalchemy import Row, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.criteria_form import (
    Criterion,
    author_criteria_from_document,
    criteria_from_document,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    TaskCriteriaList,
    TaskCriteriaOverride,
)


@dataclass(frozen=True, slots=True)
class EarlierCriteria:
    """Where the criteria of the last earlier version stand."""

    layer: CriteriaLayer
    source_id: uuid.UUID


async def load_earlier_criteria(
    session: AsyncSession, documents: Collection[AuthoredDocument]
) -> dict[uuid.UUID, EarlierCriteria]:
    """The last earlier list of each task that has one to keep, by task.

    No documents, no query.
    """
    if not documents:
        return {}
    ids = [document.id for document in documents]
    history = union_all(
        *(
            select(
                literal(layer.value).label("layer"),
                table.id.label("id"),
                table.authored_document_id.label("task_id"),
                table.source_content_hash.label("content_hash"),
                table.source_task_type.label("task_type"),
                table.created_at.label("created_at"),
                table.deleted_at.label("deleted_at"),
            ).where(table.authored_document_id.in_(ids), *ready)
            for layer, table, ready in (
                (
                    CriteriaLayer.MODEL,
                    TaskCriteriaList,
                    (TaskCriteriaList.state == CriteriaListState.READY.value,),
                ),
                (CriteriaLayer.AUTHOR, TaskCriteriaOverride, ()),
            )
        )
    ).subquery()
    rows = await session.execute(
        select(history).order_by(history.c.task_id, history.c.created_at, history.c.id)
    )
    by_id = {document.id: document for document in documents}
    found: dict[uuid.UUID, EarlierCriteria] = {}
    for task_id, group in groupby(rows, key=lambda row: row.task_id):
        earlier = _last_in_force(by_id[task_id], list(group))
        if earlier is not None:
            found[task_id] = earlier
    return found


def _last_in_force(
    document: AuthoredDocument, rows: Sequence[Row[Any]]
) -> EarlierCriteria | None:
    """The rule of the module over one task's rows, oldest first."""
    edits = [row for row in rows if row.layer == CriteriaLayer.AUTHOR]
    later = [*edits[1:], None]
    kept_to_the_end = {
        edit.id
        for edit, after in zip(edits, later, strict=False)
        if _outlived(edit, after)
    }
    in_force = [
        row
        for row in rows
        if (row.layer == CriteriaLayer.MODEL or row.id in kept_to_the_end)
        and _version(row) != (document.content_hash, document.task_type)
    ]
    if not in_force or in_force[-1].task_type != document.task_type:
        return None
    of_version = [row for row in in_force if _version(row) == _version(in_force[-1])]
    # The sort is stable: the author's edit, if there is one, else the last list.
    chosen = sorted(of_version, key=lambda row: row.layer == CriteriaLayer.AUTHOR)[-1]
    return EarlierCriteria(CriteriaLayer(chosen.layer), chosen.id)


def _version(row: Row[Any]) -> tuple[str, str]:
    return row.content_hash, row.task_type


def _outlived(edit: Row[Any], later: Row[Any] | None) -> bool:
    """Was ``edit`` in force when its version ended; ``later`` — the next edit?"""
    if later is not None and _version(later) == _version(edit):
        return False
    if edit.deleted_at is None:
        return True
    # Replaced by the next version's edit, in one transaction — not reset.
    return later is not None and later.created_at <= edit.deleted_at


async def read_earlier_criteria(
    session: AsyncSession, earlier: EarlierCriteria
) -> tuple[Criterion, ...]:
    """The criteria at ``earlier``; the author's each with ``must_by_author``.

    Raises:
        pydantic.ValidationError: The stored document does not read.
    """
    if earlier.layer is CriteriaLayer.AUTHOR:
        edit = await session.get_one(TaskCriteriaOverride, earlier.source_id)
        return author_criteria_from_document(edit.criteria)
    machine = await session.get_one(TaskCriteriaList, earlier.source_id)
    return criteria_from_document(machine.criteria or [])
