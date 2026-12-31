"""Whether two criteria lists of a task are the same list (M-71, part 3).

Purpose:
    A verdict names its criterion by the ADDRESS of the list — its layer and
    its row — together with the criterion's id. An author who corrects a letter
    in the task and keeps the criteria they had gets the same criteria in a new
    row. For what the Mentor remembers of the student's earlier attempts these
    are one list: a "met" that stood still stands, a remark goes on, a hint
    climbs from where it was.

Interface:
    :func:`same_criteria` — the rule, on the criteria of two lists: pure.
    :func:`same_lists` — the addresses of a task's lists that are the same as
    the one named, that one among them. The readers of the memory take this
    set, so none of them compares lists by a rule of its own.
    :func:`address_of` — the address a verdict row carries.

The rule:
    The same address, or all the criteria equal: ids, texts, how the work
    shows them, weights, check methods, mandatory points, what the author made
    mandatory, and where in the work each item is seen. The ids are part of it,
    so an item id names one item in every list of the set. The order and the
    concepts are not: neither says what is asked of the work. "Not said" and
    "not the author's" are one: the model's list has no such marks, and the
    author's edit that keeps it says "no" to each.

What it is not for:
    The copy of a review given to an unchanged work (``attempt_dedup.py``)
    compares the address alone. Criteria kept for a corrected text have another
    one, and rightly: the review of the earlier attempt was of another task. An
    edit saved at the same text has another one too, even with nothing changed
    in it: there the copy is only not given, the work is reviewed anew — and
    what the Mentor remembers of the earlier attempt goes on by the rule here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from pydantic import ValidationError
from sqlalchemy import select

from course_supporter.criteria_kinds import CriteriaLayer, ListAddress
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.criteria_form import Criterion, criteria_from_document
from course_supporter.storage.orm import TaskCriteriaList, TaskCriteriaOverride

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)


class AddressedRow(Protocol):
    """A verdict row, as far as the address of its list goes."""

    @property
    def criteria_layer(self) -> str: ...

    @property
    def criteria_source_id(self) -> uuid.UUID: ...


def address_of(row: AddressedRow) -> ListAddress:
    """The address of the list ``row`` was judged against."""
    return CriteriaLayer(row.criteria_layer), row.criteria_source_id


def same_criteria(one: Sequence[Criterion], other: Sequence[Criterion]) -> bool:
    """Do the two lists ask the same of a work? See the module for the rule."""
    return _asked(one) == _asked(other)


def _asked(criteria: Sequence[Criterion]) -> dict[str, dict[str, Any]]:
    """What each criterion asks, by its id, with the absent marks read as "no"."""
    asked = {}
    for criterion in criteria:
        said = criterion.model_dump(exclude={"concepts", "mandatory_points"})
        said["must_by_author"] = bool(criterion.must_by_author)
        said["scope"] = criterion.scope
        said["scope_by_author"] = bool(criterion.scope_by_author)
        said["points"] = {
            point.id: (point.text, point.scope, bool(point.scope_by_author))
            for point in criterion.mandatory_points
        }
        asked[criterion.id] = said
    return asked


async def same_lists(
    session: AsyncSession, authored_document_id: uuid.UUID, address: ListAddress
) -> frozenset[ListAddress]:
    """The addresses of the task's lists that are the same as ``address``'s.

    Over all the task's lists, of every version of its text, the replaced ones
    among them; ``address`` itself is always there. A list that does not read
    is the same as itself alone, and is logged: the memory is no reason to fail
    a review. Two queries.
    """
    lists: dict[ListAddress, tuple[Criterion, ...]] = {}
    machine = await session.execute(
        select(TaskCriteriaList.id, TaskCriteriaList.criteria).where(
            TaskCriteriaList.authored_document_id == authored_document_id,
            TaskCriteriaList.state == CriteriaListState.READY.value,
        )
    )
    author = await session.execute(
        select(TaskCriteriaOverride.id, TaskCriteriaOverride.criteria).where(
            TaskCriteriaOverride.authored_document_id == authored_document_id
        )
    )
    for layer, rows in (
        (CriteriaLayer.MODEL, machine),
        (CriteriaLayer.AUTHOR, author),
    ):
        for list_id, document in rows:
            try:
                lists[layer, list_id] = criteria_from_document(document or [])
            except ValidationError:
                logger.warning(
                    "criteria_list_unreadable_for_memory",
                    task_id=str(authored_document_id),
                    layer=layer.value,
                    list_id=str(list_id),
                )
    named = lists.get(address)
    if named is None:
        return frozenset({address})
    return frozenset(
        {address}
        | {other for other, listed in lists.items() if same_criteria(named, listed)}
    )
