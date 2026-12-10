"""The administrator's ``mark-scope`` run over stored lists (task 13b, step 1).

Everything is real but the model: the shipped ladder, registry and prompt of
the stage ``criteria_scope_marking``, the router that writes the register, the
two list tables and the jobs table. The provider of the stage's first rung is
the double, answering what a recorded model would.

* Every judged item of a list marked: only the marks are written, into the
  same row; one register row, under the list's own job; no billing movement.
* An answer that leaves an item unmarked: the list is skipped whole and its
  row is not touched.
* A dry run calls nothing and writes nothing, not even a job.
* A second run finds nothing and calls nothing.
* ``--remark`` (addendum 3, 2026-12-07) asks about every judged item again and
  writes the new marks over the old ones — the same rows, ids and texts;
  without it a marked item is never asked about or touched.
* An author's edit keeps its row — the address its verdicts point at.
* ``write_scopes`` of both repositories writes over what the caller read and
  nothing else: a document changed between the read and the write, a row
  deleted, a model's list not ``ready`` — False, nothing written; a list
  changed while its marks were asked for is skipped by the run as
  ``changed_meanwhile`` (the gap the sum's run #184 found, 2026-12-07).

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from scripts import criteria_admin
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework import criteria_scope_marking as scope_marking
from course_supporter.homework.criteria_form import criteria_from_document
from course_supporter.homework.criteria_scope_marking import (
    STAGE_NAME,
    Outcome,
    find_unmarked,
    mark_scope,
)
from course_supporter.jobs.job_type import JobType
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse
from course_supporter.llm.stage_router import StageRouter
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    CourseNode,
    ExternalServiceCall,
    Job,
    TaskCriteriaList,
    TaskCriteriaOverride,
    Tenant,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

_CONFIG = Path("config")
_HASH = "2" * 64

# A list composed by v2 and an author's edit stored before task 13a: neither
# has a mark, and the edit has no ``must_by_author`` either.
_MODEL_LIST: list[dict[str, Any]] = [
    {
        "id": "c1",
        "text": "Функція рекурсивна",
        "evidence": "Виклик самої себе в тілі",
        "weight": "must",
        "check_method": "model_verdict",
        "soft_descent": False,
        "concepts": ["рекурсія"],
        "mandatory_points": [],
    },
    {
        "id": "c2",
        "text": "Краї оброблено",
        "evidence": "Гілки для країв",
        "weight": "should",
        "check_method": "mandatory_points",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": [
            {"id": "c2.p1", "text": "n = 0 повертає 1"},
            {"id": "c2.p2", "text": "Жодного циклу в рішенні"},
        ],
    },
]
_MODEL_ANSWER = {"c1": "place", "c2.p1": "place", "c2.p2": "work"}

_AUTHOR_EDIT: list[dict[str, Any]] = [
    {
        "id": "c1",
        "text": "Рівно три тести",
        "evidence": "Три функції test_",
        "weight": "must",
        "check_method": "model_verdict",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": [],
    },
]
_AUTHOR_ANSWER = {"c1": "work"}
_TEXTS = ("Функція", "Краї", "Жодного", "Рівно", "test_", "рекурсія")


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A tenant with two tasks: one with a model's list, one with an edit."""
    async with session_factory() as session:
        tenant = Tenant(name=f"scope-marking-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        root = make_root_course_node(tenant_id=tenant.id, title="Python", order=0)
        session.add(root)
        await session.flush()
        node = CourseNode(
            tenant_id=tenant.id, title="Recursion", order=0, parent_id=root.id
        )
        session.add(node)
        await session.flush()
        tasks = []
        for n in range(2):
            task = AuthoredDocument(
                course_node_id=node.id,
                course_root_id=root.id,
                source_type="web",
                source_url=f"https://example.com/task-{n}",
                task_type=AssignmentType.TASK.value,
                language="ukr",
                content_hash=_HASH,
            )
            session.add(task)
            tasks.append(task)
        await session.flush()
        model_list = TaskCriteriaList(
            authored_document_id=tasks[0].id,
            source_content_hash=_HASH,
            source_task_type=AssignmentType.TASK.value,
            state=CriteriaListState.READY.value,
            form_version=2,
            criteria=copy.deepcopy(_MODEL_LIST),
            contradictions=[],
            concepts_in_input=True,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        edit = TaskCriteriaOverride(
            authored_document_id=tasks[1].id,
            source_content_hash=_HASH,
            source_task_type=AssignmentType.TASK.value,
            criteria=copy.deepcopy(_AUTHOR_EDIT),
        )
        session.add_all([model_list, edit])
        await session.commit()
        ids: dict[str, Any] = {
            "tenant": tenant.id,
            "tenant_name": tenant.name,
            "root": root.id,
            "node": node.id,
            "model_task": tasks[0].id,
            "author_task": tasks[1].id,
            "model_list": model_list.id,
            "edit": edit.id,
        }

    yield ids

    async with session_factory() as session:
        jobs = select(Job.id).where(Job.tenant_id == ids["tenant"])
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id.in_(jobs))
        )
        await session.execute(delete(Job).where(Job.tenant_id == ids["tenant"]))
        await session.execute(
            delete(AuthoredDocument).where(
                AuthoredDocument.course_root_id == ids["root"]
            )
        )
        await session.execute(delete(CourseNode).where(CourseNode.id == ids["node"]))
        await session.execute(delete(CourseNode).where(CourseNode.id == ids["root"]))
        await session.execute(delete(Tenant).where(Tenant.id == ids["tenant"]))
        await session.commit()


def _answering(*answers: dict[str, str]) -> AsyncMock:
    """The first rung's provider, answering each call in turn as a model would."""
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                content=json.dumps(answer),
                provider="deepseek_thinking",
                model_id="deepseek-v4-pro",
                tokens_in=400,
                tokens_out=30,
                finish_reason=FinishReason.STOP,
            )
            for answer in answers
        ]
    )
    return provider


def _router(
    session_factory: async_sessionmaker[AsyncSession], provider: AsyncMock
) -> StageRouter:
    """The shipped ladder, registry and prompt; only the model is a double."""
    return StageRouter(
        load_ladder_config(_CONFIG),
        {"deepseek_thinking": provider},
        registry=load_registry(_CONFIG / "external_services.yaml"),
        session_factory=session_factory,
    )


async def _model_row(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID
) -> TaskCriteriaList:
    async with session_factory() as session:
        [row] = (
            await session.scalars(
                select(TaskCriteriaList).where(
                    TaskCriteriaList.authored_document_id == task_id
                )
            )
        ).all()
        return row


async def _edit_rows(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID
) -> list[TaskCriteriaOverride]:
    async with session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(TaskCriteriaOverride).where(
                        TaskCriteriaOverride.authored_document_id == task_id
                    )
                )
            ).all()
        )


async def _count(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> tuple[int, int]:
    """(jobs, register rows) of the tenant."""
    async with session_factory() as session:
        jobs = await session.scalar(
            select(func.count()).select_from(Job).where(Job.tenant_id == tenant_id)
        )
        calls = await session.scalar(
            select(func.count())
            .select_from(ExternalServiceCall)
            .join(Job, Job.id == ExternalServiceCall.job_id)
            .where(Job.tenant_id == tenant_id)
        )
    return jobs or 0, calls or 0


async def _movements(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Every movement of the billing journal: a run adds none to anyone's."""
    async with session_factory() as session:
        return await session.scalar(select(func.count(BillingMovement.id))) or 0


def _marked(document: list[dict[str, Any]], answer: dict[str, str]) -> list[Any]:
    """``document`` with ``answer`` added as ``scope`` keys and nothing else."""
    marked = copy.deepcopy(document)
    for criterion in marked:
        if criterion["id"] in answer:
            criterion["scope"] = answer[criterion["id"]]
        for point in criterion["mandatory_points"]:
            if point["id"] in answer:
                point["scope"] = answer[point["id"]]
    return marked


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    router: StageRouter,
    world: dict[str, Any],
    *,
    dry_run: bool = False,
    remark: bool = False,
) -> Any:
    return await mark_scope(
        session_factory,
        router,
        tenant_id=world["tenant"],
        dry_run=dry_run,
        remark=remark,
    )


class TestFullCoverage:
    async def test_the_marks_are_written_into_the_same_rows_and_nothing_else(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        before = await _model_row(session_factory, world["model_task"])
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)

        report = await _run(session_factory, _router(session_factory, provider), world)

        assert [(r.layer, r.list_id, r.outcome) for r in report.lists] == [
            (CriteriaLayer.MODEL, world["model_list"], Outcome.MARKED),
            (CriteriaLayer.AUTHOR, world["edit"], Outcome.MARKED),
        ]
        assert [(r.place, r.work) for r in report.lists] == [(2, 1), (0, 1)]
        after = await _model_row(session_factory, world["model_task"])
        assert after.id == before.id
        assert after.criteria == _marked(_MODEL_LIST, _MODEL_ANSWER)
        assert (
            after.form_version,
            after.source_content_hash,
            after.source_task_type,
            after.state,
            after.input_fingerprint,
            after.deleted_at,
        ) == (
            before.form_version,
            before.source_content_hash,
            before.source_task_type,
            before.state,
            before.input_fingerprint,
            None,
        )
        assert criteria_from_document(after.criteria)[1].scope is None

    async def test_an_authors_edit_keeps_its_row_and_its_keys(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)

        await _run(session_factory, _router(session_factory, provider), world)

        [edit] = await _edit_rows(session_factory, world["author_task"])
        assert edit.id == world["edit"], "the address of the author's list"
        assert edit.deleted_at is None
        assert edit.criteria == _marked(_AUTHOR_EDIT, _AUTHOR_ANSWER)
        assert "must_by_author" not in edit.criteria[0]

    async def test_each_call_has_its_row_under_its_own_job_and_nothing_is_charged(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)
        movements = await _movements(session_factory)

        report = await _run(session_factory, _router(session_factory, provider), world)

        assert await _count(session_factory, world["tenant"]) == (2, 2)
        assert await _movements(session_factory) == movements
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(ExternalServiceCall, Job)
                    .join(Job, Job.id == ExternalServiceCall.job_id)
                    .where(Job.tenant_id == world["tenant"])
                    .order_by(ExternalServiceCall.created_at)
                )
            ).all()
        for (call, job), entry, task in zip(
            rows,
            report.lists,
            (world["model_task"], world["author_task"]),
            strict=True,
        ):
            assert call.id == entry.call_id
            assert call.action == STAGE_NAME
            assert call.prompt_ref == "prompts/criteria_scope_marking/v2.md"
            assert call.cost_usd is not None and call.cost_usd > 0
            assert entry.cost_usd == call.cost_usd
            assert job.job_type == JobType.CRITERIA_SCOPE_MARKING.value
            assert (job.subject_type, job.subject_id) == ("authored_document", task)
            assert job.status == "complete"

    async def test_the_request_carries_the_items_and_their_texts(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)

        await _run(session_factory, _router(session_factory, provider), world)

        request: LLMRequest = provider.complete.await_args_list[0].args[0]
        shown = request.prompt.split("<items>\n", 1)[1].split("\n</items>", 1)[0]
        assert json.loads(shown) == [
            {
                "id": "c1",
                "text": "Функція рекурсивна",
                "evidence": "Виклик самої себе в тілі",
            },
            {"id": "c2.p1", "text": "n = 0 повертає 1"},
            {"id": "c2.p2", "text": "Жодного циклу в рішенні"},
        ]


class TestPartialAnswer:
    async def test_an_unmarked_item_skips_the_whole_list(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        partial = {"c1": "place", "c2.p1": "place"}
        provider = _answering(partial, _AUTHOR_ANSWER)

        report = await _run(session_factory, _router(session_factory, provider), world)

        skipped = report.lists[0]
        assert skipped.outcome is Outcome.ANSWER_REFUSED
        assert skipped.reason == "unmarked: ['c2.p2']; not asked about: none"
        assert skipped.call_id is not None
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST, "nothing of a partial answer is written"
        assert report.lists[1].outcome is Outcome.MARKED
        async with session_factory() as session:
            job = await session.scalar(
                select(Job).where(Job.subject_id == world["model_task"])
            )
        assert job is not None and job.status == "failed"

    async def test_the_skipped_list_is_asked_again_next_time(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        first = _answering({"c1": "place"}, _AUTHOR_ANSWER)
        await _run(session_factory, _router(session_factory, first), world)

        second = _answering(_MODEL_ANSWER)
        report = await _run(session_factory, _router(session_factory, second), world)

        assert [(r.list_id, r.outcome) for r in report.lists] == [
            (world["model_list"], Outcome.MARKED)
        ]
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _marked(_MODEL_LIST, _MODEL_ANSWER)


class TestDryRun:
    async def test_it_counts_and_prices_and_calls_and_writes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)

        report = await mark_scope(
            session_factory,
            _router(session_factory, provider),
            tenant_id=world["tenant"],
            dry_run=True,
            stage=load_ladder_config(_CONFIG).get_stage(STAGE_NAME),
            registry=load_registry(_CONFIG / "external_services.yaml"),
        )

        provider.complete.assert_not_awaited()
        assert (report.found_lists, report.found_items, report.lists) == (2, 4, [])
        assert report.estimate_usd is not None and report.estimate_usd > 0
        assert await _count(session_factory, world["tenant"]) == (0, 0)
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST

    async def test_the_command_line_prints_counts_and_no_texts(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        out, code = await asyncio.to_thread(
            lambda: asyncio.run(
                criteria_admin.run(
                    criteria_admin.build_parser().parse_args(
                        ["mark-scope", "--tenant", world["tenant_name"], "--dry-run"]
                    )
                )
            )
        )

        assert code == 0
        assert "dry run: nothing sent, nothing written" in out
        assert "lists to mark: 2" in out and "items to mark: 4" in out
        assert not any(text in out for text in _TEXTS)
        assert await _count(session_factory, world["tenant"]) == (0, 0)


class TestRerun:
    async def test_a_second_run_finds_nothing_and_calls_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)
        await _run(session_factory, _router(session_factory, provider), world)

        report = await _run(session_factory, _router(session_factory, provider), world)

        assert (report.found_lists, report.lists) == (0, [])
        assert provider.complete.await_count == 2
        assert await _count(session_factory, world["tenant"]) == (2, 2)


# The marks of a second opinion: every item of the model's list the other way.
_MODEL_REMARK = {"c1": "work", "c2.p1": "work", "c2.p2": "place"}
_AUTHOR_REMARK = {"c1": "place"}
# As written (step 3): a ``place`` on "Жодного циклу…" and on "Рівно три…" —
# texts with a sign of the whole work — goes through the net as ``work``.
_MODEL_REMARK_WRITTEN = {"c1": "work", "c2.p1": "work", "c2.p2": "work"}
_AUTHOR_REMARK_WRITTEN = {"c1": "work"}


def _asked(provider: AsyncMock, call: int) -> list[str]:
    """The ids of the items the ``call``-th request showed the model."""
    request: LLMRequest = provider.complete.await_args_list[call].args[0]
    shown = request.prompt.split("<items>\n", 1)[1].split("\n</items>", 1)[0]
    return [item["id"] for item in json.loads(shown)]


class TestRemark:
    """``mark-scope --remark``: the marks of an earlier run written over."""

    async def test_remark_writes_over_the_marks_and_keeps_texts_and_address(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        first = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)
        await _run(session_factory, _router(session_factory, first), world)
        before = await _model_row(session_factory, world["model_task"])
        again = _answering(_MODEL_REMARK, _AUTHOR_REMARK)

        report = await _run(
            session_factory, _router(session_factory, again), world, remark=True
        )

        assert [(r.list_id, r.outcome, r.place, r.work) for r in report.lists] == [
            (world["model_list"], Outcome.MARKED, 0, 3),
            (world["edit"], Outcome.MARKED, 0, 1),
        ]
        assert _asked(again, 0) == ["c1", "c2.p1", "c2.p2"]
        assert _asked(again, 1) == ["c1"]
        after = await _model_row(session_factory, world["model_task"])
        assert after.id == before.id, "the address the verdicts point at"
        assert after.criteria == _marked(_MODEL_LIST, _MODEL_REMARK_WRITTEN)
        assert (
            after.form_version,
            after.source_content_hash,
            after.state,
            after.input_fingerprint,
        ) == (
            before.form_version,
            before.source_content_hash,
            before.state,
            before.input_fingerprint,
        )
        [edit] = await _edit_rows(session_factory, world["author_task"])
        assert edit.id == world["edit"]
        assert edit.criteria == _marked(_AUTHOR_EDIT, _AUTHOR_REMARK_WRITTEN)
        assert await _count(session_factory, world["tenant"]) == (4, 4)

    async def test_without_remark_a_marked_item_is_not_touched(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        """The prod run's mark on ``c1`` stays; only the unmarked are asked."""
        partly = _marked(_MODEL_LIST, {"c1": "place"})
        async with session_factory() as session:
            await session.execute(
                update(TaskCriteriaList)
                .where(TaskCriteriaList.id == world["model_list"])
                .values(criteria=partly)
            )
            await session.commit()
        provider = _answering({"c2.p1": "work", "c2.p2": "work"}, _AUTHOR_ANSWER)

        await _run(session_factory, _router(session_factory, provider), world)

        assert _asked(provider, 0) == ["c2.p1", "c2.p2"]
        after = await _model_row(session_factory, world["model_task"])
        assert after.criteria == _marked(
            _MODEL_LIST, {"c1": "place", "c2.p1": "work", "c2.p2": "work"}
        )

    async def test_a_dry_remark_counts_and_prices_every_item_and_sends_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        first = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)
        await _run(session_factory, _router(session_factory, first), world)
        again = _answering()

        report = await mark_scope(
            session_factory,
            _router(session_factory, again),
            tenant_id=world["tenant"],
            dry_run=True,
            remark=True,
            stage=load_ladder_config(_CONFIG).get_stage(STAGE_NAME),
            registry=load_registry(_CONFIG / "external_services.yaml"),
        )

        again.complete.assert_not_awaited()
        assert (report.found_lists, report.found_items, report.lists) == (2, 4, [])
        assert report.estimate_usd is not None and report.estimate_usd > 0
        assert await _count(session_factory, world["tenant"]) == (2, 2)

    async def test_the_command_line_takes_remark(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        first = _answering(_MODEL_ANSWER, _AUTHOR_ANSWER)
        await _run(session_factory, _router(session_factory, first), world)

        def dry(*flags: str) -> tuple[str, int]:
            args = criteria_admin.build_parser().parse_args(
                ["mark-scope", "--tenant", world["tenant_name"], *flags, "--dry-run"]
            )
            return asyncio.run(criteria_admin.run(args))

        plain, _ = await asyncio.to_thread(dry)
        remark, code = await asyncio.to_thread(dry, "--remark")

        assert "lists to mark: 0" in plain and "items to mark: 0" in plain
        assert code == 0
        assert "lists to mark: 2" in remark and "items to mark: 4" in remark
        assert not any(text in remark for text in _TEXTS)


class TestSelection:
    async def test_a_list_with_a_job_of_its_task_in_flight_is_left_for_later(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        async with session_factory() as session:
            session.add(
                Job(
                    tenant_id=world["tenant"],
                    course_node_id=world["node"],
                    job_type=JobType.CRITERIA_COMPOSITION.value,
                    status="active",
                    subject_type="authored_document",
                    subject_id=world["model_task"],
                )
            )
            await session.commit()
        provider = _answering(_AUTHOR_ANSWER)

        report = await _run(session_factory, _router(session_factory, provider), world)

        assert [(r.list_id, r.outcome) for r in report.lists] == [
            (world["model_list"], Outcome.TASK_BUSY),
            (world["edit"], Outcome.MARKED),
        ]
        assert provider.complete.await_count == 1
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST

    async def test_the_limit_and_the_live_rows_only(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        async with session_factory() as session:
            assert [
                u.list_id
                for u in await find_unmarked(
                    session, tenant_id=world["tenant"], limit=1
                )
            ] == [world["model_list"]]
            edit = await session.get(TaskCriteriaOverride, world["edit"])
            assert edit is not None
            edit.deleted_at = func.now()
            await session.commit()
            assert [
                u.list_id
                for u in await find_unmarked(session, tenant_id=world["tenant"])
            ] == [world["model_list"]]


class TestFailures:
    async def test_no_rung_answering_skips_the_list_and_ends_its_job(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        provider = _answering()
        provider.complete = AsyncMock(side_effect=TimeoutError("no answer"))

        report = await mark_scope(
            session_factory,
            _router(session_factory, provider),
            tenant_id=world["tenant"],
            limit=1,
            dry_run=False,
        )

        [skipped] = report.lists
        assert skipped.outcome is Outcome.LADDER_EXHAUSTED
        assert skipped.call_id is None
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST
        async with session_factory() as session:
            job = await session.scalar(
                select(Job).where(Job.subject_id == world["model_task"])
            )
        assert job is not None and job.status == "failed"

    async def test_a_defect_ends_the_job_and_is_raised(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The job does not stay in flight: it would hold the task's one slot."""

        def broken(*_: object) -> None:
            raise RuntimeError("a defect")

        monkeypatch.setattr(scope_marking, "read_answer", broken)
        provider = _answering(_MODEL_ANSWER)

        with pytest.raises(RuntimeError, match="a defect"):
            await mark_scope(
                session_factory,
                _router(session_factory, provider),
                tenant_id=world["tenant"],
                limit=1,
                dry_run=False,
            )

        async with session_factory() as session:
            job = await session.scalar(
                select(Job).where(Job.subject_id == world["model_task"])
            )
        assert job is not None
        assert (job.status, job.error_message) == ("failed", "RuntimeError")
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST


# ── write_scopes: the write over what was read (task 13b, step 1) ──

# A document the row holds by the time the marks come: one text recomposed.
_CHANGED_MODEL_LIST: list[dict[str, Any]] = [
    {**_MODEL_LIST[0], "text": "Функція рекурсивна, без циклів"},
    _MODEL_LIST[1],
]
_CHANGED_EDIT: list[dict[str, Any]] = [
    {**_AUTHOR_EDIT[0], "text": "Рівно чотири тести"}
]


async def _set_list(
    session_factory: async_sessionmaker[AsyncSession],
    list_id: uuid.UUID,
    **values: Any,
) -> None:
    """Change the model's list row behind the caller's back."""
    async with session_factory() as session:
        await session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.id == list_id)
            .values(**values)
        )
        await session.commit()


async def _set_edit(
    session_factory: async_sessionmaker[AsyncSession],
    edit_id: uuid.UUID,
    **values: Any,
) -> None:
    """Change the author's edit row behind the caller's back."""
    async with session_factory() as session:
        await session.execute(
            update(TaskCriteriaOverride)
            .where(TaskCriteriaOverride.id == edit_id)
            .values(**values)
        )
        await session.commit()


async def _write_list(
    session_factory: async_sessionmaker[AsyncSession], list_id: uuid.UUID
) -> bool:
    """The run's write: over ``_MODEL_LIST`` as read, with the marks."""
    async with session_factory() as session:
        written = await TaskCriteriaListRepository(session).write_scopes(
            list_id, seen=_MODEL_LIST, marked=_marked(_MODEL_LIST, _MODEL_ANSWER)
        )
        await session.commit()
    return written


async def _write_edit(
    session_factory: async_sessionmaker[AsyncSession], edit_id: uuid.UUID
) -> bool:
    """The run's write: over ``_AUTHOR_EDIT`` as read, with the marks."""
    async with session_factory() as session:
        written = await TaskCriteriaOverrideRepository(session).write_scopes(
            edit_id, seen=_AUTHOR_EDIT, marked=_marked(_AUTHOR_EDIT, _AUTHOR_ANSWER)
        )
        await session.commit()
    return written


class TestWriteScopesOfTheModelsList:
    """``TaskCriteriaListRepository.write_scopes``: live, ready, and holding
    the document read — each condition alone refuses the write."""

    async def test_it_writes_over_the_document_read(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        assert await _write_list(session_factory, world["model_list"]) is True
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _marked(_MODEL_LIST, _MODEL_ANSWER)

    async def test_a_list_changed_between_the_read_and_the_write_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _set_list(
            session_factory, world["model_list"], criteria=_CHANGED_MODEL_LIST
        )

        assert await _write_list(session_factory, world["model_list"]) is False
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _CHANGED_MODEL_LIST, "nothing is written"

    async def test_a_deleted_list_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _set_list(
            session_factory, world["model_list"], deleted_at=datetime.now(UTC)
        )

        assert await _write_list(session_factory, world["model_list"]) is False
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST, "nothing is written"

    async def test_a_list_not_ready_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _set_list(
            session_factory, world["model_list"], state=CriteriaListState.PENDING.value
        )

        assert await _write_list(session_factory, world["model_list"]) is False
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _MODEL_LIST, "nothing is written"


class TestWriteScopesOfAnEdit:
    """``TaskCriteriaOverrideRepository.write_scopes``: live and holding the
    document read — each condition alone refuses the write."""

    async def test_it_writes_over_the_document_read(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        assert await _write_edit(session_factory, world["edit"]) is True
        [row] = await _edit_rows(session_factory, world["author_task"])
        assert row.criteria == _marked(_AUTHOR_EDIT, _AUTHOR_ANSWER)

    async def test_an_edit_changed_between_the_read_and_the_write_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _set_edit(session_factory, world["edit"], criteria=_CHANGED_EDIT)

        assert await _write_edit(session_factory, world["edit"]) is False
        [row] = await _edit_rows(session_factory, world["author_task"])
        assert row.criteria == _CHANGED_EDIT, "nothing is written"

    async def test_a_deleted_edit_is_left_alone(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _set_edit(session_factory, world["edit"], deleted_at=datetime.now(UTC))

        assert await _write_edit(session_factory, world["edit"]) is False
        [row] = await _edit_rows(session_factory, world["author_task"])
        assert row.criteria == _AUTHOR_EDIT, "nothing is written"


class TestChangedMeanwhile:
    """The run: a list changed while its marks were asked for is skipped,
    with its reason, and nothing is written into it."""

    async def test_lists_changed_during_their_requests_are_skipped(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        answers = iter((_MODEL_ANSWER, _AUTHOR_ANSWER))
        changes = iter(
            (
                _set_list(
                    session_factory, world["model_list"], criteria=_CHANGED_MODEL_LIST
                ),
                _set_edit(session_factory, world["edit"], criteria=_CHANGED_EDIT),
            )
        )

        async def changed_then_answered(_request: LLMRequest) -> LLMResponse:
            await next(changes)  # the author recomposes while the model answers
            return LLMResponse(
                content=json.dumps(next(answers)),
                provider="deepseek_thinking",
                model_id="deepseek-v4-pro",
                tokens_in=400,
                tokens_out=30,
                finish_reason=FinishReason.STOP,
            )

        provider = _answering()
        provider.complete = AsyncMock(side_effect=changed_then_answered)

        report = await _run(session_factory, _router(session_factory, provider), world)

        assert [(r.list_id, r.outcome, r.reason) for r in report.lists] == [
            (
                world["model_list"],
                Outcome.CHANGED_MEANWHILE,
                "the list changed while its marks were asked for",
            ),
            (
                world["edit"],
                Outcome.CHANGED_MEANWHILE,
                "the list changed while its marks were asked for",
            ),
        ]
        assert Outcome.CHANGED_MEANWHILE.value == "changed_meanwhile"
        assert all(r.call_id is not None for r in report.lists)
        row = await _model_row(session_factory, world["model_task"])
        assert row.criteria == _CHANGED_MODEL_LIST, "nothing is written"
        [edit] = await _edit_rows(session_factory, world["author_task"])
        assert edit.criteria == _CHANGED_EDIT, "nothing is written"
        async with session_factory() as session:
            statuses = (
                await session.scalars(
                    select(Job.status).where(Job.tenant_id == world["tenant"])
                )
            ).all()
        assert sorted(statuses) == ["failed", "failed"]
