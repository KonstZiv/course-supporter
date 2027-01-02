"""The criteria of a whole section: what is missing, what has changed, what it costs.

M-67, the contract's fourth part, through HTTP against a live database. The
queue is a double; where the queued work is run, it is the real task body with
the model alone a double.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.billing import admin, charging, ledger
from course_supporter.billing.kinds import MovementKind
from course_supporter.enqueue import enqueue_criteria_composition
from course_supporter.homework.criteria_list_service import CriteriaListService
from course_supporter.jobs.job_type import JobType
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.security.exceptions import ErrorCategory
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    CourseNode,
    ExternalServiceCall,
    Job,
)
from tests._helpers.author_guide import add_material
from tests.integration import test_criteria_compose_again_db as one
from tests.integration import test_criteria_compose_worker_db as work
from tests.integration import test_criteria_routes_db as routes

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client
queue = routes.queue

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]

_ENQUEUE = "course_supporter.api.routes.criteria.enqueue_criteria_composition"


def _path(node_id: uuid.UUID) -> str:
    return f"/api/v1/nodes/{node_id}/criteria"


async def _get(client: Client, node_id: uuid.UUID) -> dict[str, Any]:
    resp = await client[0].get(_path(node_id))
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _post(
    client: Client, node_id: uuid.UUID, scope: str, **params: Any
) -> Response:
    return await client[0].post(
        f"{_path(node_id)}/compose", params={"scope": scope, **params}
    )


async def _press(client: Client, node_id: uuid.UUID, scope: str) -> dict[str, Any]:
    resp = await _post(client, node_id, scope)
    assert resp.status_code == 202, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _section(
    session_factory: Factory,
    world: World,
    *,
    tasks: int = 0,
    parent: str | uuid.UUID = "root",
    order: int = 1,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A section of its own and its processed tasks, in their order."""
    async with session_factory() as session:
        node = CourseNode(
            tenant_id=world["owner_id"],
            title="A section",
            order=order,
            parent_id=world[parent] if isinstance(parent, str) else parent,
        )
        session.add(node)
        await session.flush()
        root = await session.get_one(CourseNode, world["root"])
        ids = []
        for number in range(tasks):
            task = await routes._make_task(
                session, node, root, content_hash=f"{number + 10:064d}"
            )
            task.order = number
            task.title = f"Task {number}"
            ids.append(task.id)
        node_id = node.id
        await session.commit()
    for task_id in ids:
        await routes._processed(session_factory, task_id)
    return node_id, ids


async def _listed(
    session_factory: Factory, task_id: uuid.UUID, composer: Any = None
) -> None:
    """The task's list, composed from what its section gives now."""
    await CriteriaListService(
        session_factory, composer or routes._Composer()
    ).get_or_compose(task_id)


async def _guide(
    session_factory: Factory, world: World, node_id: uuid.UUID, **material: Any
) -> None:
    async with session_factory() as session:
        await add_material(session, node_id=node_id, root_id=world["root"], **material)
        await session.commit()


async def _set_task(
    session_factory: Factory, task_id: uuid.UUID, **values: Any
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == task_id)
            .values(**values)
        )
        await session.commit()


async def _again_of(session_factory: Factory, *tasks: uuid.UUID) -> list[bool]:
    """Whether each task's one queued composition is a new list for the old."""
    marks = []
    for task_id in tasks:
        [job] = await routes._composition_jobs(session_factory, task_id)
        marks.append((job.input_params or {})["again"])
    return marks


async def _failed_again(
    session_factory: Factory, world: World, task_id: uuid.UUID
) -> None:
    """A request for a new list that broke on a defect."""
    async with session_factory() as session:
        task = await session.get_one(AuthoredDocument, task_id)
        session.add(
            Job(
                tenant_id=world["owner_id"],
                job_type=JobType.CRITERIA_COMPOSITION.value,
                subject_type="authored_document",
                subject_id=task_id,
                status="failed",
                error_category=ErrorCategory.PIPELINE_FAILURE.value,
                input_params={
                    "again": True,
                    "content_hash": task.content_hash,
                    "task_type": task.task_type,
                },
            )
        )
        await session.commit()


def _ids(tasks: list[uuid.UUID]) -> list[str]:
    return [str(task_id) for task_id in tasks]


@contextmanager
def _statements(engine: AsyncEngine) -> Iterator[list[str]]:
    """Every statement sent to the database meanwhile."""
    seen: list[str] = []

    def note(_c: Any, _u: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)


class TestTheReading:
    async def test_a_section_without_tasks_is_empty(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, _ = await _section(session_factory, world)

        assert await _get(client, node_id) == {
            "tasks": [],
            "missing": {"count": 0, "price_units": 0},
            "changed": {"count": 0, "price_units": 0},
            "composing": 0,
            "charging_enabled": False,
            "available_units": None,
        }

    async def test_the_shape_is_the_one_agreed(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, [task_id] = await _section(session_factory, world, tasks=1)

        body = await _get(client, node_id)

        price = body["missing"]["price_units"]
        assert price > 0
        assert body == {
            "tasks": [
                {
                    "document_id": str(task_id),
                    "node_id": str(node_id),
                    "title": "Task 0",
                    "task_type": "task",
                    "status": "awaiting_first_submission",
                    "reason_code": None,
                    "input_changed": None,
                    "previous_criteria": False,
                    "author_edit": False,
                    "composing_again": False,
                    "again_reason_code": None,
                    "submissions_closed": True,
                    "compose_price_units": price,
                }
            ],
            "missing": {"count": 1, "price_units": price},
            "changed": {"count": 0, "price_units": 0},
            "composing": 0,
            "charging_enabled": False,
            "available_units": None,
        }

    async def test_a_task_reads_the_same_here_and_on_its_own_page(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """One set of rules: a task in every state, each field of the two."""
        node_id, tasks = await _section(session_factory, world, tasks=7)
        current, changed, edited, again, failed, corrected, waited = tasks
        for task_id in (changed, edited, again, corrected):
            await _listed(session_factory, task_id)
        await _guide(session_factory, world, node_id)
        await _listed(session_factory, current)
        put = await client[0].put(
            routes._write(edited), json={"criteria": [routes._new()]}
        )
        assert put.status_code == 200, put.text
        await one._ask_again(client, again)
        stop = LadderExhaustedError("x", [], stop=LadderStop.MONEY_CEILING)
        await _listed(session_factory, failed, routes._Composer(error=stop))
        await one._new_text(session_factory, corrected, "9")
        await routes._waiting(session_factory, world, waited)

        rows = (await _get(client, node_id))["tasks"]

        assert [row["document_id"] for row in rows] == _ids(tasks)
        for row, task_id in zip(rows, tasks, strict=True):
            own = await one._get(client, task_id)
            shared = row.keys() & own.keys()
            assert len(shared) == 8
            assert {key: row[key] for key in shared} == {
                key: own[key] for key in shared
            }
            assert row["author_edit"] is (own["author"] is not None)
        assert [(row["status"], row["input_changed"]) for row in rows] == [
            ("ready", False),
            ("ready", True),
            ("ready", True),
            ("ready", True),
            ("not_composed", None),
            ("awaiting_first_submission", None),
            ("not_composed", None),
        ]
        assert rows[3]["composing_again"] is True
        assert rows[5]["previous_criteria"] is True

    async def test_each_task_says_why_its_own_new_list_did_not_come(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=5)
        for task_id in tasks:
            await _listed(session_factory, task_id)
        await _guide(session_factory, world, node_id)
        pressed = await _press(client, node_id, "changed")
        composers = [
            one._gave_up(LadderStop.EXHAUSTED),
            one._gave_up(LadderStop.OUTPUT_CEILING),
            routes._Composer(error=RuntimeError("a defect")),
            routes._Composer(),
        ]

        for task_id, composer in zip(tasks[:4], composers, strict=True):
            await routes._run_the_work(session_factory, queue, task_id, composer)
        body = await _get(client, node_id)

        assert pressed["queued"] == _ids(tasks)
        assert [
            (row["again_reason_code"], row["composing_again"]) for row in body["tasks"]
        ] == [
            ("models_unavailable", False),
            ("limit_reached", False),
            ("composition_error", False),
            (None, False),
            (None, True),
        ]
        # Still outdated, so the section's button takes them once more.
        assert body["changed"]["count"] == 3
        for row, task_id in zip(body["tasks"], tasks, strict=True):
            own = await one._get(client, task_id)
            assert own["again_reason_code"] == row["again_reason_code"]

    async def test_nested_sections_are_read_in_the_order_of_the_tree(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """A section's own tasks, then its children's; the root — the course."""
        outer, own = await _section(session_factory, world, tasks=2)
        second, last = await _section(
            session_factory, world, tasks=1, parent=outer, order=2
        )
        _, first = await _section(
            session_factory, world, tasks=1, parent=outer, order=1
        )
        gone, _ = await _section(session_factory, world, tasks=1, parent=outer, order=3)
        await _section(session_factory, world, tasks=1, parent=gone)
        async with session_factory() as session:
            node = await session.get_one(CourseNode, gone)
            node.deleted_at = datetime.now(UTC)
            await session.commit()

        section = await _get(client, outer)
        course = await _get(client, world["root"])

        listed = [row["document_id"] for row in section["tasks"]]
        assert listed == _ids([*own, *first, *last])
        assert section["tasks"][-1]["node_id"] == str(second)
        in_course = [row["document_id"] for row in course["tasks"]]
        assert in_course == [
            # The section of the fixture: its text tasks alone, no test.
            *_ids([world["text_task"], world["project_task"], world["unprocessed"]]),
            *listed,
        ]

    async def test_what_has_no_criteria_is_not_listed_and_what_is_not_ready_is(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """A test, a material and a deleted task have none; a task not processed
        will have, but not now: it is in neither sum."""
        await routes._processed(session_factory, world["text_task"])
        await _set_task(
            session_factory, world["project_task"], deleted_at=datetime.now(UTC)
        )

        body = await _get(client, world["node"])

        ready, unprocessed = body["tasks"]
        assert ready["document_id"] == str(world["text_task"])
        assert unprocessed["document_id"] == str(world["unprocessed"])
        assert (unprocessed["status"], unprocessed["reason_code"]) == (
            "not_composed",
            "task_not_processed",
        )
        assert unprocessed["compose_price_units"] is None
        assert body["missing"] == {
            "count": 1,
            "price_units": ready["compose_price_units"],
        }

    async def test_a_task_is_in_one_of_the_two_at_most(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=8)
        listed, edited, again, busy_list = tasks[:4]
        missing, composing, busy, unready = tasks[4:]
        for task_id in tasks[:4]:
            await _listed(session_factory, task_id)
        await _guide(session_factory, world, node_id)
        await client[0].put(routes._write(edited), json={"criteria": [routes._new()]})
        await one._ask_again(client, again)
        await client[0].post(routes._compose_path(composing))
        for task_id in (busy, busy_list):
            await routes._other_job(session_factory, world, task_id)
        # Its text is being processed anew: a version, and no ready summary.
        async with session_factory() as session:
            node = await session.get_one(CourseNode, node_id)
            root = await session.get_one(CourseNode, world["root"])
            extra = await routes._make_task(session, node, root)
            extra_id = extra.id
            await session.commit()

        body = await _get(client, node_id)
        prices = {
            row["document_id"]: row["compose_price_units"] for row in body["tasks"]
        }
        changed = await _press(client, node_id, "changed")
        rest = await _press(client, node_id, "missing")

        assert body["changed"] == {"count": 1, "price_units": prices[str(listed)]}
        assert body["missing"] == {
            "count": 2,
            "price_units": prices[str(missing)] + prices[str(unready)],
        }
        assert body["composing"] == 2
        # The buttons do exactly that, and say of the others why not.
        assert changed == {
            "queued": [str(listed)],
            "skipped": [
                {"document_id": str(edited), "reason": "author_edit"},
                {"document_id": str(again), "reason": "composing"},
                {"document_id": str(busy_list), "reason": "task_busy"},
            ],
            "price_units": body["changed"]["price_units"],
        }
        assert rest["queued"] == _ids([missing, unready])
        assert rest["price_units"] == body["missing"]["price_units"]
        assert {row["document_id"]: row["reason"] for row in rest["skipped"]} == {
            str(composing): "composing",
            str(busy): "task_busy",
            str(extra_id): "task_not_ready",
        }

    async def test_a_price_that_cannot_be_made_leaves_the_sum_without_one(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node_id, _ = await _section(session_factory, world, tasks=2)
        prices = iter([Decimal("0.05"), None])
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: next(prices),
        )

        assert (await _get(client, node_id))["missing"] == {
            "count": 2,
            "price_units": None,
        }

    @pytest.mark.parametrize("which", ["stranger", "missing", "deleted"])
    async def test_a_section_that_is_not_the_authors_is_a_404(
        self, client: Client, world: World, session_factory: Factory, which: str
    ) -> None:
        node_id, _ = await _section(session_factory, world, tasks=1)
        if which == "stranger":
            client[1](routes._key_context(world["stranger_id"], "prep"))
        elif which == "missing":
            node_id = uuid.uuid4()
        else:
            async with session_factory() as session:
                node = await session.get_one(CourseNode, node_id)
                node.deleted_at = datetime.now(UTC)
                await session.commit()

        answers = [
            await client[0].get(_path(node_id)),
            await _post(client, node_id, "missing"),
        ]

        assert [resp.status_code for resp in answers] == [404, 404]
        assert {resp.json()["detail"] for resp in answers} == {"Node not found"}

    async def test_only_the_authors_scope_may_knock(
        self, client: Client, world: World
    ) -> None:
        client[1](routes._key_context(world["owner_id"], "check"))

        assert (await client[0].get(_path(world["node"]))).status_code == 403
        assert (await _post(client, world["node"], "missing")).status_code == 403


class TestHowMuchIsRead:
    async def test_the_queries_do_not_grow_with_the_tasks(
        self, client: Client, world: World, session_factory: Factory, async_engine: Any
    ) -> None:
        """Five tasks or forty: the same queries, and each guide read once."""
        counts: dict[int, tuple[int, int]] = {}
        for number in (5, 40):
            node_id, tasks = await _section(session_factory, world, tasks=number)
            await _guide(session_factory, world, node_id)
            # A list of the old format, an edit of an earlier text, no list.
            await routes._compose(session_factory, tasks[0], content_hash="7" * 64)
            await routes._compose(session_factory, tasks[1])
            # A failed "again" of every second task, to say the reason of.
            for task_id in tasks[::2]:
                await _failed_again(session_factory, world, task_id)
            with _statements(async_engine) as seen:
                body = await _get(client, node_id)
            assert len(body["tasks"]) == number
            told = [row["again_reason_code"] for row in body["tasks"]]
            assert told == ["composition_error", None] * (number // 2) + (
                ["composition_error"] if number % 2 else []
            )
            guides = sum("authored_documents.material_role =" in text for text in seen)
            counts[number] = (len(seen), guides)

        assert counts[5] == counts[40]
        assert counts[40][1] == 1
        assert counts[40][0] <= 30


class TestTheButton:
    async def test_missing_leaves_the_outdated_alone(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=4)
        outdated, missing = tasks[:2], tasks[2:]
        for task_id in outdated:
            await _listed(session_factory, task_id)
        await _guide(session_factory, world, node_id)

        pressed = await _press(client, node_id, "missing")

        assert pressed["queued"] == _ids(missing)
        assert pressed["skipped"] == []
        assert await _again_of(session_factory, *missing) == [False, False]
        for task_id in outdated:
            assert await routes._composition_jobs(session_factory, task_id) == []

    async def test_changed_leaves_the_missing_alone(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=4)
        outdated, missing = tasks[:2], tasks[2:]
        for task_id in outdated:
            await _listed(session_factory, task_id)
        await _guide(session_factory, world, node_id)

        pressed = await _press(client, node_id, "changed")

        assert pressed["queued"] == _ids(outdated)
        assert await _again_of(session_factory, *outdated) == [True, True]
        for task_id in missing:
            assert await routes._composition_jobs(session_factory, task_id) == []

    async def test_a_second_press_queues_nothing(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=2)
        await _press(client, node_id, "missing")

        second = await _press(client, node_id, "missing")

        assert second == {
            "queued": [],
            "skipped": [
                {"document_id": task_id, "reason": "composing"}
                for task_id in _ids(tasks)
            ],
            "price_units": 0,
        }
        assert queue.enqueue_job.await_count == len(tasks)
        assert (await _get(client, node_id))["composing"] == 2

    async def test_with_nothing_to_compose_nothing_is_queued(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, _ = await _section(session_factory, world, tasks=1)

        assert await _press(client, node_id, "changed") == {
            "queued": [],
            "skipped": [],
            "price_units": 0,
        }

    async def test_an_unknown_scope_is_refused(
        self, client: Client, world: World
    ) -> None:
        assert (await _post(client, world["node"], "all")).status_code == 422
        bare = await client[0].post(f"{_path(world['node'])}/compose")
        assert bare.status_code == 422

    async def test_forty_tasks_are_queued_by_one_press(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=40)
        before = await _get(client, node_id)

        pressed = await _press(client, node_id, "missing")

        assert pressed["queued"] == _ids(tasks)
        assert before["missing"] == {
            "count": 40,
            "price_units": pressed["price_units"],
        }
        assert (await _get(client, node_id))["composing"] == 40

    async def test_one_that_fails_does_not_stop_the_rest(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=3)
        await _press(client, node_id, "missing")
        stop = LadderExhaustedError("x", [], stop=LadderStop.EXHAUSTED)
        composers = [
            routes._Composer(),
            routes._Composer(error=stop),
            routes._Composer(),
        ]

        for task_id, composer in zip(tasks, composers, strict=True):
            await routes._run_the_work(session_factory, queue, task_id, composer)

        body = await _get(client, node_id)
        assert [row["status"] for row in body["tasks"]] == [
            "ready",
            "not_composed",
            "ready",
        ]
        assert body["composing"] == 0
        assert body["missing"]["count"] == 1


class TestWhereARepeatDoesNotHelp:
    """The section's button would fail for them each time; the list still shows them."""

    async def test_such_a_task_is_left_to_its_own_button(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=4)
        price = (await _get(client, node_id))["tasks"][0]["compose_price_units"]
        ended = {
            tasks[0]: "output_ceiling: cut",
            tasks[1]: "error: KeyError",
            tasks[2]: "exhausted: busy",
        }
        for task_id, reason in ended.items():
            async with session_factory() as session:
                task = await session.get_one(AuthoredDocument, task_id)
            await routes._failed_attempt(
                session_factory, task_id, reason, content_hash=task.content_hash or ""
            )

        body = await _get(client, node_id)
        pressed = await _press(client, node_id, "missing")
        own = await client[0].post(routes._compose_path(tasks[0]))

        assert [(row["status"], row["reason_code"]) for row in body["tasks"]] == [
            ("not_composed", "limit_reached"),
            ("not_composed", "composition_error"),
            ("not_composed", "models_unavailable"),
            ("awaiting_first_submission", None),
        ]
        assert body["missing"] == {"count": 2, "price_units": 2 * price}
        assert (pressed["queued"], pressed["skipped"]) == (_ids(tasks[2:]), [])
        assert pressed["price_units"] == 2 * price
        assert own.status_code == 202, own.text
        assert own.json()["status"] == "composing"


class TestTheThreshold:
    """On the whole sum, before the first start."""

    @pytest.fixture(autouse=True)
    def _charged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)

    @pytest.mark.parametrize("short_of", [0, 1])
    async def test_the_whole_sum_is_the_threshold(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        short_of: int,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=3)
        price = (await _get(client, node_id))["missing"]["price_units"]
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, price - short_of)

        body = await _get(client, node_id)
        resp = await _post(client, node_id, "missing")

        assert (body["charging_enabled"], body["available_units"]) == (
            True,
            price - short_of,
        )
        assert price == sum(row["compose_price_units"] for row in body["tasks"])
        if not short_of:
            assert resp.status_code == 202, resp.text
            assert resp.json()["queued"] == _ids(tasks)
            return
        assert resp.status_code == 402, resp.text
        assert resp.json()["detail"] == {
            "code": "insufficient_units",
            "details": {
                "price_units": price,
                "available_units": price - 1,
                "missing_units": 1,
            },
        }
        queue.enqueue_job.assert_not_awaited()
        assert (await _get(client, node_id))["composing"] == 0

    async def test_a_task_without_a_price_does_not_lift_it_from_the_others(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node_id, _ = await _section(session_factory, world, tasks=3)
        await routes._author_account(session_factory, world)
        prices = iter([Decimal("0.05"), None, Decimal("0.05")])
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: next(prices),
        )

        resp = await _post(client, node_id, "missing")

        assert resp.status_code == 402, resp.text
        assert resp.json()["detail"]["details"]["price_units"] == 2 * charging.price_of(
            Decimal("0.05")
        )
        queue.enqueue_job.assert_not_awaited()

    async def test_an_author_with_credit_is_not_stopped(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=2)
        await routes._author_account(session_factory, world)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["owner_id"], actor="test-admin", credit_allowed=True
            )
            await session.commit()

        body = await _get(client, node_id)

        assert body["available_units"] == 0
        assert (await _press(client, node_id, "missing"))["queued"] == _ids(tasks)

    async def test_with_charging_off_the_price_is_the_same_and_stops_nobody(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=2)
        on = await _get(client, node_id)
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)

        off = await _get(client, node_id)

        assert off["missing"] == on["missing"]
        assert (off["charging_enabled"], off["available_units"]) == (False, None)
        assert (await _press(client, node_id, "missing"))["queued"] == _ids(tasks)


class TestThePriceShown:
    """The sum beside the button: what is compared, and what is charged."""

    @pytest.fixture(autouse=True)
    def _charged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)

    @pytest.mark.parametrize(("less_by", "status"), [(0, 202), (1, 409)])
    async def test_the_sum_is_compared_and_not_one_price(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        less_by: int,
        status: int,
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=3)
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, 1000)
        price = (await _get(client, node_id))["missing"]["price_units"]

        resp = await _post(
            client, node_id, "missing", shown_price_units=price - less_by
        )

        assert resp.status_code == status, resp.text
        if status == 202:
            assert resp.json()["queued"] == _ids(tasks)
            return
        assert resp.json()["detail"] == {
            "code": "price_changed",
            "details": {
                "price_units": price,
                "shown_price_units": price - 1,
                "available_units": 1000,
            },
        }
        queue.enqueue_job.assert_not_awaited()
        assert (await _get(client, node_id))["composing"] == 0

    async def test_the_want_of_units_is_said_first(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, _ = await _section(session_factory, world, tasks=2)
        await routes._author_account(session_factory, world)

        resp = await _post(client, node_id, "missing", shown_price_units=1)

        assert resp.status_code == 402, resp.text

    @pytest.mark.parametrize("why", ["not_charged", "nothing_to_do"])
    async def test_nothing_is_compared_without_a_charge_or_a_task(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
        why: str,
    ) -> None:
        node_id, _ = await _section(
            session_factory, world, tasks=0 if why == "nothing_to_do" else 2
        )
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, 1000)
        if why == "not_charged":
            monkeypatch.setattr(
                charging, "charging_enabled", lambda settings=None: False
            )

        resp = await _post(client, node_id, "missing", shown_price_units=0)

        assert resp.status_code == 202, resp.text

    @pytest.mark.parametrize("shown", [True, False])
    async def test_one_unknown_price_starts_none_of_what_was_shown(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        shown: bool,
    ) -> None:
        """The guide of one task's section cannot be read at the press. A press
        that names no price is what it was: the others' threshold, no more."""
        node_id, tasks = await _section(session_factory, world, tasks=2)
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, 1000)
        price = (await _get(client, node_id))["missing"]["price_units"]
        prices = iter([Decimal("0.05"), None])
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: next(prices),
        )

        sent = {"shown_price_units": price} if shown else {}
        resp = await _post(client, node_id, "missing", **sent)

        if not shown:
            assert resp.status_code == 202, resp.text
            assert resp.json()["queued"] == _ids(tasks)
            return
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {
            "code": "price_changed",
            "details": {
                "price_units": None,
                "shown_price_units": price,
                "available_units": 1000,
            },
        }
        queue.enqueue_job.assert_not_awaited()

    async def test_each_task_costs_no_more_than_its_price_of_the_press(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Pressed with exactly the sum on the account; the models' prices rise
        before the queue gets to the tasks, and each costs more than its price."""
        monkeypatch.setattr(work, "FACT", "0.20")  # 180 units
        node_id, tasks = await _section(session_factory, world, tasks=3)
        # The prices differ: the second task is in a section with a guide.
        nested, [guided] = await _section(
            session_factory, world, tasks=1, parent=node_id
        )
        await _guide(session_factory, world, nested, text="а" * 20_000)
        tasks = [*tasks, guided]
        work._the_models_are(monkeypatch, work._CHEAP)
        shown = await _get(client, node_id)
        prices = [row["compose_price_units"] for row in shown["tasks"]]
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, sum(prices))

        pressed = await _post(
            client,
            node_id,
            "missing",
            shown_price_units=shown["missing"]["price_units"],
        )
        assert pressed.status_code == 202, pressed.text
        work._the_models_are(monkeypatch, work._DEAR)
        dearer = await _get(client, node_id)
        for task_id in tasks:
            composer: Any = work._PaidComposer(session_factory)
            await routes._run_the_work(session_factory, queue, task_id, composer)

        assert len(set(prices)) == 2
        for row, price in zip(dearer["tasks"], prices, strict=True):
            assert row["compose_price_units"] > price
        async with session_factory() as session:
            movements = list(
                await session.scalars(
                    select(BillingMovement).where(BillingMovement.account_id == account)
                )
            )
            left = await ledger.balance(session, account)
            await session.execute(
                delete(ExternalServiceCall).where(
                    ExternalServiceCall.job_id.in_(
                        select(Job.id).where(Job.subject_id.in_(tasks))
                    )
                )
            )
            await session.commit()
        for kind in ("reserve", MovementKind.DEBIT.value):
            moved = {
                movement.action_key.split(":")[0]: movement.units
                for movement in movements
                if movement.kind == kind and movement.action_key
            }
            assert moved == dict(zip(_ids(tasks), prices, strict=True)), kind
        assert left.available == 0


class TestAtTheSameTime:
    async def test_two_presses_queue_each_task_once(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=5)

        pressed = await asyncio.gather(
            *(_press(client, node_id, "missing") for _ in range(2))
        )

        queued = [task_id for body in pressed for task_id in body["queued"]]
        assert sorted(queued) == sorted(_ids(tasks))
        assert len(await self._jobs(session_factory, tasks)) == len(tasks)
        for body in pressed:
            left_out = {row["document_id"] for row in body["skipped"]}
            assert left_out == set(_ids(tasks)) - set(body["queued"])
            assert {row["reason"] for row in body["skipped"]} <= {"composing"}

    async def test_the_sections_button_and_the_tasks_own(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        node_id, tasks = await _section(session_factory, world, tasks=3)

        section, own = await asyncio.gather(
            _press(client, node_id, "missing"),
            client[0].post(routes._compose_path(tasks[1])),
        )

        assert own.status_code == 202, own.text
        assert own.json()["status"] == "composing"
        assert {*section["queued"], str(tasks[1])} == set(_ids(tasks))
        assert len(await self._jobs(session_factory, tasks)) == len(tasks)

    @pytest.mark.parametrize(
        ("job_type", "reason"),
        [
            (JobType.CRITERIA_COMPOSITION, "composing"),
            (JobType.DOCUMENT_PROCESSING, "task_busy"),
        ],
    )
    async def test_a_slot_taken_since_the_reading_is_passed_over(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        job_type: JobType,
        reason: str,
    ) -> None:
        """The refused insert voids its transaction, not the tasks after it."""
        node_id, tasks = await _section(session_factory, world, tasks=3)
        price = (await _get(client, node_id))["missing"]["price_units"]

        async def after_another(**kwargs: Any) -> Job:
            if kwargs["authored_document_id"] == tasks[1]:
                await routes._other_job(
                    session_factory, world, tasks[1], job_type=job_type
                )
            return await enqueue_criteria_composition(**kwargs)

        with patch(_ENQUEUE, after_another):
            pressed = await _press(client, node_id, "missing")

        assert pressed["queued"] == _ids([tasks[0], tasks[2]])
        assert pressed["skipped"] == [{"document_id": str(tasks[1]), "reason": reason}]
        assert pressed["price_units"] < price

    @staticmethod
    async def _jobs(session_factory: Factory, tasks: list[uuid.UUID]) -> list[Job]:
        async with session_factory() as session:
            return list(
                await session.scalars(select(Job).where(Job.subject_id.in_(tasks)))
            )


async def test_a_new_list_of_the_section_replaces_the_old(
    client: Client, world: World, session_factory: Factory, queue: MagicMock
) -> None:
    """From the button to the list in force: ``changed`` empties as they come."""
    node_id, tasks = await _section(session_factory, world, tasks=2)
    for task_id in tasks:
        await _listed(session_factory, task_id)
    await _guide(session_factory, world, node_id)
    await _press(client, node_id, "changed")
    meanwhile = await _get(client, node_id)

    for task_id in tasks:
        await routes._run_the_work(
            session_factory, queue, task_id, one._SecondComposer()
        )
    after = await _get(client, node_id)

    assert [row["status"] for row in meanwhile["tasks"]] == ["ready", "ready"]
    assert (meanwhile["composing"], meanwhile["changed"]["count"]) == (2, 0)
    assert (after["composing"], after["changed"]["count"]) == (0, 0)
    assert [row["input_changed"] for row in after["tasks"]] == [False, False]
    for task_id in tasks:
        in_force = (await one._get(client, task_id))["in_force"]
        assert one._texts(in_force["criteria"]) == [one._SECOND]
