"""A task without criteria takes no works, on a live database (M-71).

Both routes that take a student's file, over HTTP; the storage and the queue
are doubles. No model is called.

Locks:

* closed means 409 ``criteria_not_ready`` and nothing left behind: no
  submission, no stored file, no job, no student row;
* the model's list opens a task, and so does the author's edit without one; a
  list or an edit of another text or type does not;
* a test, a material and a type today's Mentor serves are never closed;
* who may not see the task still reads the 404 it read before.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from httpx import Response
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_student, get_current_tenant
from course_supporter.auth.context import StudentContext, TenantContext
from course_supporter.homework.criteria_door import reviewed_by_criteria, task_is_closed
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    TaskCriteriaList,
    TaskCriteriaOverride,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.criteria import CRITERIA, give_criteria
from tests._helpers.path_config import shipped_with_todays_mentor_for
from tests.integration import test_student_note_doors_db as doors

pytestmark = pytest.mark.requires_db

world = doors.world
doubles = doors.doubles

Doubles = tuple[AsyncMock, AsyncMock]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]

FILE_ENTRIES = ["channel-file", "portal-file"]
REVIEWED = ["task", "short_task", "project"]
"""The types a criteria list is composed for and the new path reviews."""

_OTHER_TEXT = "e2" + "0" * 62


async def _set_task(session_factory: Factory, world: World, **values: Any) -> None:
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == world["file_task_id"])
            .values(**values)
        )
        await session.commit()


async def _without_criteria(session_factory: Factory, world: World) -> None:
    async with session_factory() as session:
        for layer in (TaskCriteriaList, TaskCriteriaOverride):
            await session.execute(
                delete(layer).where(layer.authored_document_id == world["file_task_id"])
            )
        await session.commit()


async def _edited(session_factory: Factory, world: World) -> None:
    """The author's own criteria of the task as it now is."""
    async with session_factory() as session:
        task = await session.get_one(AuthoredDocument, world["file_task_id"])
        assert task.content_hash is not None and task.task_type is not None
        await TaskCriteriaOverrideRepository(session).replace(
            authored_document_id=task.id,
            source_content_hash=task.content_hash,
            source_task_type=task.task_type,
            criteria=CRITERIA,
        )
        await session.commit()


async def _closed(session_factory: Factory, world: World) -> bool:
    async with session_factory() as session:
        task = await session.get_one(AuthoredDocument, world["file_task_id"])
        return await task_is_closed(session, task)


def _refused(response: Response) -> bool:
    return (response.status_code, response.json()) == (
        409,
        {"detail": {"code": "criteria_not_ready", "details": {}}},
    )


class TestTheRule:
    @pytest.mark.parametrize("task_type", REVIEWED)
    async def test_each_layer_opens_a_task_of_each_type(
        self, session_factory: Factory, world: World, task_type: str
    ) -> None:
        await _without_criteria(session_factory, world)
        await _set_task(session_factory, world, task_type=task_type)
        assert await _closed(session_factory, world)

        # The author's edit alone, and the reset of it with no list under it.
        await _edited(session_factory, world)
        assert not await _closed(session_factory, world)
        await _without_criteria(session_factory, world)
        assert await _closed(session_factory, world)

        async with session_factory() as session:
            await give_criteria(
                session, await session.get_one(AuthoredDocument, world["file_task_id"])
            )
            await session.commit()
        assert not await _closed(session_factory, world)

    async def test_a_changed_text_closes_it_and_the_old_one_opens_it_again(
        self, session_factory: Factory, world: World
    ) -> None:
        async with session_factory() as session:
            task = await session.get_one(AuthoredDocument, world["file_task_id"])
            text = task.content_hash

        await _set_task(session_factory, world, content_hash=_OTHER_TEXT)
        assert await _closed(session_factory, world)
        await _set_task(session_factory, world, content_hash=text)
        assert not await _closed(session_factory, world)
        await _set_task(session_factory, world, task_type="short_task")
        assert await _closed(session_factory, world)

    @pytest.mark.parametrize("task_type", ["test", None])
    async def test_a_test_and_a_material_are_never_closed(
        self, session_factory: Factory, world: World, task_type: str | None
    ) -> None:
        await _without_criteria(session_factory, world)
        await _set_task(session_factory, world, task_type=task_type)

        assert not await _closed(session_factory, world)

    @pytest.mark.parametrize("task_type", REVIEWED)
    def test_a_type_todays_mentor_serves_needs_no_criteria(
        self, task_type: str
    ) -> None:
        todays = shipped_with_todays_mentor_for(AssignmentType(task_type))

        assert reviewed_by_criteria(task_type)
        assert not reviewed_by_criteria(task_type, config=todays)


@pytest.mark.parametrize("entry", FILE_ENTRIES)
class TestTheDoor:
    async def test_a_closed_task_takes_nothing(
        self,
        doubles: Doubles,
        world: World,
        session_factory: Factory,
        entry: str,
    ) -> None:
        s3, arq = doubles
        await _without_criteria(session_factory, world)
        before = await doors._traces(session_factory, world["tenant_id"])

        response = await doors._submit(entry, world, None)

        assert _refused(response), response.text
        assert await doors._traces(session_factory, world["tenant_id"]) == before
        s3.upload_smart.assert_not_awaited()
        arq.enqueue_job.assert_not_awaited()

    async def test_the_authors_edit_opens_it(
        self,
        doubles: Doubles,
        world: World,
        session_factory: Factory,
        entry: str,
    ) -> None:
        await _without_criteria(session_factory, world)
        await _edited(session_factory, world)

        response = await doors._submit(entry, world, None)

        assert response.status_code == 202, response.text

    async def test_a_form_open_since_before_the_change_is_refused(
        self,
        doubles: Doubles,
        world: World,
        session_factory: Factory,
        entry: str,
    ) -> None:
        """The list of the earlier text is there and does not count."""
        await _set_task(session_factory, world, content_hash=_OTHER_TEXT)

        response = await doors._submit(entry, world, None)

        assert _refused(response), response.text

    async def test_a_stranger_reads_the_404_of_a_task_that_is_not_theirs(
        self,
        doubles: Doubles,
        world: World,
        session_factory: Factory,
        entry: str,
    ) -> None:
        await _without_criteria(session_factory, world)
        stranger = uuid.uuid4()
        app.dependency_overrides[get_current_tenant] = lambda: TenantContext(
            tenant_id=stranger,
            tenant_name="stranger",
            scopes=["check"],
            plan_id="basic",
            key_prefix="cs_other",
        )
        app.dependency_overrides[get_current_student] = lambda: StudentContext(
            student_id=stranger, tenant_id=stranger, login="other", display_name=None
        )

        response = await doors._submit(entry, world, None)

        assert response.status_code == 404, response.text

    async def test_todays_mentor_takes_works_without_criteria(
        self,
        doubles: Doubles,
        world: World,
        session_factory: Factory,
        entry: str,
    ) -> None:
        await _without_criteria(session_factory, world)

        with patch(
            "course_supporter.homework.criteria_door.get_path_config",
            return_value=shipped_with_todays_mentor_for(AssignmentType.TASK),
        ):
            response = await doors._submit(entry, world, None)

        assert response.status_code == 202, response.text
