"""Whose scope mark it is, over stored lists (task 13b, step 3, 2026-12-09).

Everything is real but the model, as in ``test_criteria_scope_marking_db.py``:
the shipped ladder, registry and prompt, the router that writes the register,
the two list tables. The provider of the first rung is the double.

* ``mark-scope`` writes a model's ``place`` on "each of the three tasks" as
  ``work`` — with ``--remark`` too; an author's mark (``scope_by_author``) is
  neither asked about nor written over by ``--remark``.
* ``normalize-scope`` writes ``work`` where a stored ``place`` is read as
  ``work`` by the net, on items without ``scope_by_author`` alone, into the
  same row; ``--dry-run`` counts and writes nothing; a second run finds
  nothing; no model, no job, no register row.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from scripts import criteria_admin
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.criteria_form import (
    ItemScope,
    criteria_from_document,
)
from course_supporter.homework.criteria_scope_marking import (
    Outcome,
    mark_scope,
    normalize_scope,
)
from course_supporter.homework.criteria_verdicts import item_scopes
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse
from course_supporter.llm.stage_router import StageRouter
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
    Job,
    TaskCriteriaList,
    TaskCriteriaOverride,
    Tenant,
)
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

_CONFIG = Path("config")
_HASH = "3" * 64

EACH = "У кожній із трьох задач присутня секція Goal."
ONE = "Задача для побажання 1 стосується роботи з файлами."
NONE_OF = "У коді немає жодного виклику print()."


def _criterion(
    cid: str,
    text: str,
    scope: str | None = None,
    *,
    by_author: bool = False,
    points: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A criterion as a row stores it."""
    criterion: dict[str, Any] = {
        "id": cid,
        "text": text,
        "evidence": f"What shows {cid}",
        "weight": "must",
        "check_method": "mandatory_points" if points else "model_verdict",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": points or [],
    }
    if scope is not None:
        criterion["scope"] = scope
    if by_author:
        criterion["scope_by_author"] = True
    return criterion


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A tenant with two tasks; each test stores the lists it reads."""
    async with session_factory() as session:
        tenant = Tenant(name=f"scope-step3-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        root = make_root_course_node(tenant_id=tenant.id, title="Python", order=0)
        session.add(root)
        await session.flush()
        node = CourseNode(
            tenant_id=tenant.id, title="Tasks", order=0, parent_id=root.id
        )
        session.add(node)
        await session.flush()
        tasks = []
        for n in range(2):
            task = AuthoredDocument(
                course_node_id=node.id,
                course_root_id=root.id,
                source_type="web",
                source_url=f"https://example.com/step3-{n}",
                task_type=AssignmentType.TASK.value,
                language="ukr",
                content_hash=_HASH,
            )
            session.add(task)
            tasks.append(task)
        await session.commit()
        ids: dict[str, Any] = {
            "tenant": tenant.id,
            "tenant_name": tenant.name,
            "root": root.id,
            "node": node.id,
            "model_task": tasks[0].id,
            "author_task": tasks[1].id,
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


async def _store(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    *,
    model: list[dict[str, Any]],
    author: list[dict[str, Any]],
) -> tuple[uuid.UUID, uuid.UUID]:
    """A ready model's list on one task and a live author's edit on the other."""
    async with session_factory() as session:
        model_list = TaskCriteriaList(
            authored_document_id=world["model_task"],
            source_content_hash=_HASH,
            source_task_type=AssignmentType.TASK.value,
            state=CriteriaListState.READY.value,
            form_version=3,
            criteria=copy.deepcopy(model),
            contradictions=[],
            concepts_in_input=True,
            dropped_concept_count=0,
            input_fingerprint="e" * 64,
        )
        edit = TaskCriteriaOverride(
            authored_document_id=world["author_task"],
            source_content_hash=_HASH,
            source_task_type=AssignmentType.TASK.value,
            criteria=copy.deepcopy(author),
        )
        session.add_all([model_list, edit])
        await session.commit()
        return model_list.id, edit.id


async def _rows(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> tuple[TaskCriteriaList, TaskCriteriaOverride]:
    async with session_factory() as session:
        [model] = (
            await session.scalars(
                select(TaskCriteriaList).where(
                    TaskCriteriaList.authored_document_id == world["model_task"]
                )
            )
        ).all()
        [edit] = (
            await session.scalars(
                select(TaskCriteriaOverride).where(
                    TaskCriteriaOverride.authored_document_id == world["author_task"]
                )
            )
        ).all()
        return model, edit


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
    return StageRouter(
        load_ladder_config(_CONFIG),
        {"deepseek_thinking": provider},
        registry=load_registry(_CONFIG / "external_services.yaml"),
        session_factory=session_factory,
    )


def _asked(provider: AsyncMock, call: int) -> list[str]:
    """The ids of the items the ``call``-th request showed the model."""
    request: LLMRequest = provider.complete.await_args_list[call].args[0]
    shown = request.prompt.split("<items>\n", 1)[1].split("\n</items>", 1)[0]
    return [item["id"] for item in json.loads(shown)]


def _scopes(document: list[dict[str, Any]] | None) -> dict[str, tuple[Any, Any]]:
    """Each judged item's ``(scope, scope_by_author)`` as stored."""
    assert document is not None
    found: dict[str, tuple[Any, Any]] = {}
    for criterion in document:
        for item in criterion["mandatory_points"] or [criterion]:
            found[item["id"]] = (item.get("scope"), item.get("scope_by_author"))
    return found


def _without_scope(document: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """``document`` without its ``scope`` keys, the order of the rest kept."""
    assert document is not None
    return [
        {
            **{key: value for key, value in criterion.items() if key != "scope"},
            "mandatory_points": [
                {key: value for key, value in point.items() if key != "scope"}
                for point in criterion["mandatory_points"]
            ],
        }
        for criterion in document
    ]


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


class TestMarkScopeWritesThroughTheNet:
    async def test_place_on_each_of_three_is_written_as_work(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _store(
            session_factory,
            world,
            model=[_criterion("c1", EACH), _criterion("c2", ONE)],
            author=[
                _criterion("c1", EACH, "place", by_author=True),
                _criterion("c2", NONE_OF),
            ],
        )
        provider = _answering({"c1": "place", "c2": "place"}, {"c2": "place"})

        report = await mark_scope(
            session_factory,
            _router(session_factory, provider),
            tenant_id=world["tenant"],
            dry_run=False,
        )

        assert [(r.outcome, r.place, r.work) for r in report.lists] == [
            (Outcome.MARKED, 1, 1),
            (Outcome.MARKED, 0, 1),
        ]
        assert _asked(provider, 1) == ["c2"]
        model, edit = await _rows(session_factory, world)
        assert _scopes(model.criteria) == {
            "c1": ("work", None),
            "c2": ("place", None),
        }
        assert _scopes(edit.criteria) == {
            "c1": ("place", True),
            "c2": ("work", None),
        }

    async def test_remark_writes_through_the_net_and_leaves_the_authors_mark(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        model_id, edit_id = await _store(
            session_factory,
            world,
            model=[_criterion("c1", EACH, "work"), _criterion("c2", ONE, "place")],
            author=[
                _criterion("c1", EACH, "place", by_author=True),
                _criterion(
                    "c2",
                    "Points",
                    points=[
                        {"id": "c2.p1", "text": NONE_OF, "scope": "work"},
                        {
                            "id": "c2.p2",
                            "text": ONE,
                            "scope": "work",
                            "scope_by_author": True,
                        },
                    ],
                ),
            ],
        )
        provider = _answering({"c1": "place", "c2": "work"}, {"c2.p1": "place"})

        report = await mark_scope(
            session_factory,
            _router(session_factory, provider),
            tenant_id=world["tenant"],
            dry_run=False,
            remark=True,
        )

        assert [r.outcome for r in report.lists] == [Outcome.MARKED] * 2
        assert _asked(provider, 0) == ["c1", "c2"]
        assert _asked(provider, 1) == ["c2.p1"], "the author's marks are not asked"
        model, edit = await _rows(session_factory, world)
        assert (model.id, edit.id) == (model_id, edit_id)
        assert _scopes(model.criteria) == {
            "c1": ("work", None),
            "c2": ("work", None),
        }
        assert _scopes(edit.criteria) == {
            "c1": ("place", True),
            "c2.p1": ("work", None),
            "c2.p2": ("work", True),
        }
        assert item_scopes(criteria_from_document(edit.criteria))["c1"] is (
            ItemScope.PLACE
        )


_NORMALIZE_MODEL = [
    _criterion("c1", EACH, "place"),
    _criterion("c2", ONE, "place"),
    _criterion(
        "c3",
        "Points",
        points=[
            {"id": "c3.p1", "text": NONE_OF, "scope": "place"},
            {"id": "c3.p2", "text": ONE, "scope": "place"},
        ],
    ),
    _criterion("c4", EACH, "work"),
]
# c2: an edit stored before the flag existed — a ``place`` nobody can
# tell from a model's, so it is aligned (step 3's open question).
_NORMALIZE_AUTHOR = [
    _criterion("c1", EACH, "place", by_author=True),
    _criterion("c2", NONE_OF, "place"),
    _criterion("c3", ONE, "work"),
]


class TestNormalizeScope:
    async def _dry(self, session_factory: async_sessionmaker[AsyncSession]) -> Any:
        return await normalize_scope(session_factory, dry_run=True)

    async def test_the_dry_run_counts_and_writes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        before = await self._dry(session_factory)
        await _store(
            session_factory, world, model=_NORMALIZE_MODEL, author=_NORMALIZE_AUTHOR
        )
        stored = await _rows(session_factory, world)

        report = await self._dry(session_factory)

        assert report.dry_run
        assert (report.lists - before.lists, report.items - before.items) == (2, 3)
        assert report.changed_meanwhile == []
        model, edit = await _rows(session_factory, world)
        assert (model.criteria, edit.criteria) == (
            stored[0].criteria,
            stored[1].criteria,
        )

    async def test_only_the_models_place_read_as_work_is_written(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        model_id, edit_id = await _store(
            session_factory, world, model=_NORMALIZE_MODEL, author=_NORMALIZE_AUTHOR
        )

        report = await normalize_scope(session_factory, dry_run=False)

        assert not report.dry_run and report.lists >= 2 and report.items >= 3
        model, edit = await _rows(session_factory, world)
        assert (model.id, edit.id) == (model_id, edit_id), "the same rows"
        assert _scopes(model.criteria) == {
            "c1": ("work", None),
            "c2": ("place", None),
            "c3.p1": ("work", None),
            "c3.p2": ("place", None),
            "c4": ("work", None),
        }
        assert _scopes(edit.criteria) == {
            "c1": ("place", True),
            "c2": ("work", None),
            "c3": ("work", None),
        }
        # Nothing but the marks: texts, ids and every other key as stored.
        assert _without_scope(model.criteria) == _without_scope(_NORMALIZE_MODEL)
        assert _without_scope(edit.criteria) == _without_scope(_NORMALIZE_AUTHOR)
        assert (model.form_version, model.state) == (3, CriteriaListState.READY.value)
        assert await _count(session_factory, world["tenant"]) == (0, 0)

        again = await self._dry(session_factory)
        assert (again.lists, again.items) == (0, 0)

    async def test_the_command_line(
        self, session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
    ) -> None:
        await _store(
            session_factory, world, model=_NORMALIZE_MODEL, author=_NORMALIZE_AUTHOR
        )

        def run(*flags: str) -> tuple[str, int]:
            args = criteria_admin.build_parser().parse_args(["normalize-scope", *flags])
            return asyncio.run(criteria_admin.run(args))

        dry, dry_code = await asyncio.to_thread(run, "--dry-run")
        real, real_code = await asyncio.to_thread(run)
        after, _ = await asyncio.to_thread(run, "--dry-run")

        assert dry_code == real_code == 0
        assert dry.startswith("dry run: nothing written")
        assert real.startswith("lists aligned: ")
        assert "lists to align: 0" in after and "items to align: 0" in after
        for out in (dry, real):
            assert not any(text in out for text in (EACH, ONE, NONE_OF))
        model, edit = await _rows(session_factory, world)
        assert _scopes(model.criteria)["c1"] == ("work", None)
        assert _scopes(edit.criteria)["c1"] == ("place", True)
