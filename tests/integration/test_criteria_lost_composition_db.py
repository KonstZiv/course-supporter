"""Where a task stands without its criteria, and who brings them (M-71).

The author's routes over HTTP on a live database, the queued work run by the
real task body with the model's place taken. No model is called.

Locks:

* a composition nobody carries out any more — a killed worker, a job that never
  reached the queue, a claim the earlier code left — stops being "composing" by
  itself, and the button works without a restart of the worker;
* a job that only waits its turn, or runs within its time, is not taken for one;
* the call is cut off at the work's own time limit, and a job run again after it
  calls no model;
* the works that wait are continued once, each, by any way criteria come;
* ``submissions_closed`` and ``message`` tell the author what students see.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.homework.criteria_edit_service import CriteriaReasonCode
from course_supporter.homework.criteria_list_service import (
    COMPOSITION_LOST_AFTER,
    COMPOSITION_TIME_LIMIT,
    DISPATCH_LIMIT,
)
from course_supporter.homework.path_continuation import (
    resume_if_criteria_came,
    sweep_frozen_revisions,
)
from course_supporter.llm.error_categories import LadderStop
from course_supporter.storage.orm import (
    AuthoredDocument,
    HomeworkSubmission,
    Job,
    TaskCriteriaList,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests.integration import test_criteria_compose_again_db as one
from tests.integration import test_criteria_routes_db as routes

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client
queue = routes.queue

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]

_A_MINUTE = timedelta(minutes=1)
_SILENT = timedelta(minutes=6)


async def _get(client: Client, task_id: uuid.UUID) -> dict[str, Any]:
    response = await client[0].get(routes._read(task_id))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _ask(client: Client, task_id: uuid.UUID, *, again: bool = False) -> None:
    query = "?again=true" if again else ""
    response = await client[0].post(routes._compose_path(task_id) + query)
    assert response.status_code == 202, response.text


async def _age(
    session_factory: Factory, task_id: uuid.UUID, *, by: timedelta, started: bool
) -> uuid.UUID:
    """The task's job in flight, queued ``by`` ago — and started then, or not."""
    [job] = [
        job
        for job in await routes._composition_jobs(session_factory, task_id)
        if job.status in ("queued", "active")
    ]
    values: dict[str, Any] = {"queued_at": func.now() - by}
    if started:
        values |= {"status": "active", "started_at": func.now() - by}
    async with session_factory() as session:
        await session.execute(update(Job).where(Job.id == job.id).values(**values))
        await session.commit()
    return job.id


async def _claimed(
    session_factory: Factory, task_id: uuid.UUID, *, ago: timedelta
) -> None:
    """A claim of the task's list, last heard of ``ago``."""
    async with session_factory() as session:
        task = await session.get_one(AuthoredDocument, task_id)
        assert task.content_hash is not None
        claim = await TaskCriteriaListRepository(session).claim(
            authored_document_id=task_id,
            source_content_hash=task.content_hash,
            source_task_type="task",
            form_version=2,
        )
        assert claim is not None
        await session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.id == claim.id)
            .values(claimed_at=func.now() - ago)
        )
        await session.commit()


async def _composed_yesterday(
    session_factory: Factory, task_id: uuid.UUID
) -> uuid.UUID:
    """A list in force that is older than any request the test ages."""
    list_id = await one._composed(session_factory, task_id)
    async with session_factory() as session:
        await session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.id == list_id)
            .values(created_at=func.now() - timedelta(days=1))
        )
        await session.commit()
    return list_id


def _is_lost(body: dict[str, Any]) -> bool:
    return (body["status"], body["reason_code"]) == (
        "not_composed",
        "models_unavailable",
    )


async def _composes_again(
    client: Client,
    session_factory: Factory,
    queue: MagicMock,
    task_id: uuid.UUID,
) -> None:
    """The button works: a new job, and it brings the list."""
    await _ask(client, task_id)
    assert (await _get(client, task_id))["status"] == "composing"
    await routes._run_the_work(session_factory, queue, task_id, routes._Composer())
    body = await _get(client, task_id)
    assert (body["status"], body["submissions_closed"]) == ("ready", False)


class TestACompositionNobodyCarriesOut:
    async def test_a_worker_killed_at_the_model_leaves_a_silent_claim(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        lost = await _age(session_factory, task_id, by=_SILENT, started=True)
        await _claimed(session_factory, task_id, ago=_SILENT)

        body = await _get(client, task_id)
        assert _is_lost(body), body
        assert body["submissions_closed"] is True

        await _composes_again(client, session_factory, queue, task_id)
        async with session_factory() as session:
            closed = await session.get_one(Job, lost)
        assert (closed.status, closed.error_category) == ("failed", None)

    async def test_a_worker_killed_before_the_claim_is_known_by_its_time(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        await _age(
            session_factory,
            task_id,
            by=COMPOSITION_LOST_AFTER - _A_MINUTE,
            started=True,
        )
        assert (await _get(client, task_id))["status"] == "composing"

        await _age(session_factory, task_id, by=COMPOSITION_LOST_AFTER, started=True)

        assert _is_lost(await _get(client, task_id))
        await _composes_again(client, session_factory, queue, task_id)

    async def test_a_job_that_never_reached_the_queue(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        job_id = await _age(session_factory, task_id, by=DISPATCH_LIMIT, started=False)
        async with session_factory() as session:
            await session.execute(
                update(Job).where(Job.id == job_id).values(arq_job_id=None)
            )
            await session.commit()

        assert _is_lost(await _get(client, task_id))
        await _composes_again(client, session_factory, queue, task_id)

    async def test_a_job_that_waits_its_turn_is_not_lost(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """A section's worth of compositions is ahead of it for hours."""
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        await _age(session_factory, task_id, by=timedelta(hours=5), started=False)

        assert (await _get(client, task_id))["status"] == "composing"
        await _ask(client, task_id)
        assert len(await routes._composition_jobs(session_factory, task_id)) == 1

    async def test_a_claim_without_a_job_falls_silent(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """What the earlier code leaves: a submission composed, and was killed."""
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _claimed(session_factory, task_id, ago=_SILENT)

        assert _is_lost(await _get(client, task_id))
        await _composes_again(client, session_factory, queue, task_id)

    async def test_a_lost_new_list_leaves_the_old_one_and_says_so(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        old = await _composed_yesterday(session_factory, task_id)
        await _ask(client, task_id, again=True)
        await _age(session_factory, task_id, by=COMPOSITION_LOST_AFTER, started=True)

        body = await _get(client, task_id)
        assert (body["status"], body["submissions_closed"]) == ("ready", False)
        assert body["composing_again"] is False
        assert body["again_reason_code"] == "models_unavailable"

        await _ask(client, task_id, again=True)
        assert (await _get(client, task_id))["composing_again"] is True
        await routes._run_the_work(
            session_factory, queue, task_id, one._SecondComposer()
        )
        async with session_factory() as session:
            live = await TaskCriteriaListRepository(session).get_live(task_id)
        assert live is not None and live.id != old
        assert (await _get(client, task_id))["again_reason_code"] is None

    async def test_a_section_composes_a_lost_one_too(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        await _age(session_factory, task_id, by=COMPOSITION_LOST_AFTER, started=True)
        path = f"/api/v1/nodes/{world['node']}/criteria"

        body = (await client[0].get(path)).json()
        [row] = [r for r in body["tasks"] if r["document_id"] == str(task_id)]
        assert _is_lost(row), row
        assert (body["composing"], body["missing"]["count"]) == (0, 1)
        pressed = (await client[0].post(f"{path}/compose?scope=missing")).json()

        assert pressed["queued"] == [str(task_id)]
        jobs = await routes._composition_jobs(session_factory, task_id)
        assert sorted(job.status for job in jobs) == ["failed", "queued"]


class _Hangs(routes._Composer):
    """A model that never answers."""

    async def compose(self, **kwargs: Any) -> Any:
        self.calls += 1
        await asyncio.Event().wait()


class TestTheTimeOfTheWork:
    async def test_a_call_without_an_end_is_cut_off_and_said(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "course_supporter.workers.criteria_compose.COMPOSITION_TIME_LIMIT",
            timedelta(seconds=1),
        )
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask(client, task_id)
        model = _Hangs()

        async with asyncio.timeout(20):  # a call nobody cuts off fails, not hangs
            job = await routes._run_the_work(session_factory, queue, task_id, model)

        assert (job.status, model.calls) == ("complete", 1)
        assert _is_lost(await _get(client, task_id))
        await _composes_again(client, session_factory, queue, task_id)

    @pytest.mark.parametrize("again", [False, True])
    async def test_a_job_run_again_too_late_calls_no_model(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        again: bool,
    ) -> None:
        """The queue gives a dead worker's job to the next one, hours later."""
        task_id = world["text_task"]
        if again:
            await _composed_yesterday(session_factory, task_id)
        else:
            await routes._processed(session_factory, task_id)
        await _ask(client, task_id, again=again)
        await _age(session_factory, task_id, by=COMPOSITION_TIME_LIMIT, started=True)
        model = routes._Composer()

        await routes._run_the_work(session_factory, queue, task_id, model)

        assert model.calls == 0
        body = await _get(client, task_id)
        said = body["again_reason_code"] if again else body["reason_code"]
        assert said == "models_unavailable"


async def _homework_jobs(session_factory: Factory, works: list[uuid.UUID]) -> list[int]:
    return [len(await routes._jobs_of(session_factory, work)) for work in works]


class TestTheWorksThatWait:
    """Handed in a moment before the text was changed; two students."""

    @pytest.mark.parametrize("way", ["compose", "keep", "edit"])
    async def test_each_way_criteria_come_continues_each_work_once(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        way: str,
    ) -> None:
        task_id = world["text_task"]
        await one._composed(session_factory, task_id)
        works = await routes._waiting(session_factory, world, task_id, count=2)
        await one._new_text(session_factory, task_id, "9")
        # Nobody but the author can end this wait: a worker's start finds no
        # criteria, and does not wake a work to find none itself.
        assert await sweep_frozen_revisions(session_factory, queue) == 0
        assert await _homework_jobs(session_factory, works) == [0, 0]

        if way == "keep":
            kept = await client[0].post(one._keep_path(task_id))
            assert kept.status_code == 200, kept.text
        else:
            await _ask(client, task_id)
            await routes._run_the_work(
                session_factory, queue, task_id, routes._Composer()
            )
        if way == "edit":
            put = await client[0].put(
                routes._write(task_id), json={"criteria": [routes._new()]}
            )
            assert put.status_code == 200, put.text

        assert await _homework_jobs(session_factory, works) == [1, 1]
        await sweep_frozen_revisions(session_factory, queue)
        assert await _homework_jobs(session_factory, works) == [1, 1]

    async def test_a_run_that_ends_waiting_looks_for_criteria_once_more(
        self, world: World, session_factory: Factory, queue: MagicMock
    ) -> None:
        """The list came after the run looked for one and before it ended."""
        task_id = world["text_task"]
        [work] = await routes._waiting(session_factory, world, task_id)
        assert await resume_if_criteria_came(session_factory, queue, work) == 0

        await one._composed(session_factory, task_id)

        assert await resume_if_criteria_came(session_factory, queue, work) == 1
        assert await resume_if_criteria_came(session_factory, queue, work) == 0
        assert await _homework_jobs(session_factory, [work]) == [1]

    async def test_a_run_of_a_task_without_a_type_is_not_continued_for_ever(
        self, world: World, session_factory: Factory, queue: MagicMock
    ) -> None:
        """Such a task is not closed, yet its run finds no list and waits again."""
        task_id = world["text_task"]
        await one._composed(session_factory, task_id)
        [work] = await routes._waiting(session_factory, world, task_id)
        async with session_factory() as session:
            task = await session.get_one(AuthoredDocument, task_id)
            task.task_type = None
            await session.commit()

        assert await resume_if_criteria_came(session_factory, queue, work) == 0
        assert await _homework_jobs(session_factory, [work]) == [0]

    async def test_a_run_that_ended_otherwise_is_left_alone(
        self, world: World, session_factory: Factory, queue: MagicMock
    ) -> None:
        task_id = world["text_task"]
        await one._composed(session_factory, task_id)
        [work] = await routes._waiting(
            session_factory, world, task_id, status="delivered"
        )

        assert await resume_if_criteria_came(session_factory, queue, work) == 0
        async with session_factory() as session:
            status = await session.scalar(
                select(HomeworkSubmission.status).where(HomeworkSubmission.id == work)
            )
        assert status == "delivered"


class TestWhatTheAuthorReads:
    async def test_a_changed_text_closes_the_task_and_offers_to_keep(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        task_id = world["text_task"]
        await one._composed(session_factory, task_id)
        opened = await _get(client, task_id)
        assert (opened["submissions_closed"], opened["message"]) == (False, None)
        await one._new_text(session_factory, task_id, "9")

        body = await _get(client, task_id)

        assert body["previous_criteria"] is True
        assert body["submissions_closed"] is True
        assert body["message"] == routes._TEXT_CHANGED_MESSAGE
        kept = (await client[0].post(one._keep_path(task_id))).json()
        assert (kept["submissions_closed"], kept["message"]) == (False, None)

    async def test_a_failure_is_told_before_the_change_of_the_text(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """Asked for after the change, and it gave out: the reason, not the offer."""
        task_id = world["text_task"]
        await one._composed(session_factory, task_id)
        await one._new_text(session_factory, task_id, "9")
        await _ask(client, task_id)
        await routes._run_the_work(
            session_factory, queue, task_id, one._gave_up(LadderStop.EXHAUSTED)
        )

        body = await _get(client, task_id)

        assert _is_lost(body)
        assert body["previous_criteria"] is True
        assert body["message"] == routes._ADVICE[CriteriaReasonCode.MODELS_UNAVAILABLE]
