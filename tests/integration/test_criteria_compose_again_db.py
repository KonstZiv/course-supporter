"""The author decides when a list is composed again (M-67), against a live database.

What the author reads about it, the new list in the place of the old one, and
the criteria kept for a corrected text — all through HTTP, the queued work run
by the real task body; the model alone is a double. The money and the swap
itself are in ``test_criteria_compose_worker_db.py``.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.billing import admin, charging
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.enqueue import enqueue_criteria_composition
from course_supporter.homework import author_guide
from course_supporter.homework.author_guide import MAX_GUIDE_CHARS
from course_supporter.homework.criteria_form import CriteriaComposition
from course_supporter.homework.criteria_list_service import (
    CriteriaInForce,
    CriteriaListService,
)
from course_supporter.homework.criteria_verdicts import score_percent
from course_supporter.jobs.job_type import JobType
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    HomeworkSubmission,
    Job,
    NodeSummaryFinal,
    TaskCriteriaList,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests._helpers.author_guide import add_material
from tests.integration import test_criteria_evaluation_stage_db as stage
from tests.integration import test_criteria_routes_db as routes

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client
queue = routes.queue
task_on_the_new_path = routes.task_on_the_new_path

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]

_AGAIN = {"again": "true"}
_SECOND = "Names the base case"
_PRICE = 54  # P of an E of $0.05


class _SecondComposer(routes._Composer):
    """A later answer of the model: another text under the same id."""

    async def compose(self, **kwargs: Any) -> CriteriaComposition:
        first = await super().compose(**kwargs)
        [criterion] = first.criteria
        return CriteriaComposition(
            criteria=(criterion.model_copy(update={"text": _SECOND}),),
            contradictions=(),
            dropped_concept_count=0,
        )


def _gave_up(stop: LadderStop) -> routes._Composer:
    """A model that does not answer: its ladder ends in ``stop``."""
    return routes._Composer(
        error=LadderExhaustedError("criteria_decomposition", [], stop=stop)
    )


def _keep_path(document_id: uuid.UUID) -> str:
    return f"/api/v1/documents/{document_id}/criteria/keep"


async def _composed(
    session_factory: Factory,
    task_id: uuid.UUID,
    composer: routes._Composer | None = None,
) -> uuid.UUID:
    """A processed task and its list, composed by the service itself."""
    await routes._processed(session_factory, task_id)
    outcome = await CriteriaListService(
        session_factory, composer or routes._Composer()
    ).get_or_compose(task_id)
    assert isinstance(outcome, CriteriaInForce)
    return outcome.source_id


async def _add_guide(session_factory: Factory, world: World, **material: Any) -> None:
    async with session_factory() as session:
        await add_material(
            session, node_id=world["node"], root_id=world["root"], **material
        )
        await session.commit()


async def _change_section(
    session_factory: Factory, node_id: uuid.UUID, **values: Any
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(NodeSummaryFinal)
            .where(NodeSummaryFinal.course_node_id == node_id)
            .values(**values)
        )
        await session.commit()


async def _new_text(
    session_factory: Factory, task_id: uuid.UUID, digit: str, **values: Any
) -> None:
    """The author changed the task's text: its version is another."""
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == task_id)
            .values(content_hash=digit * 64, **values)
        )
        await session.commit()


async def _get(client: Client, task_id: uuid.UUID) -> dict[str, Any]:
    resp = await client[0].get(routes._read(task_id))
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _ask_again(client: Client, task_id: uuid.UUID) -> dict[str, Any]:
    resp = await client[0].post(routes._compose_path(task_id), params=_AGAIN)
    assert resp.status_code == 202, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _lists(
    session_factory: Factory, task_id: uuid.UUID
) -> list[TaskCriteriaList]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(TaskCriteriaList)
            .where(TaskCriteriaList.authored_document_id == task_id)
            .order_by(TaskCriteriaList.created_at, TaskCriteriaList.id)
        )
        return list(rows)


def _texts(criteria: list[dict[str, Any]]) -> list[str]:
    return [criterion["text"] for criterion in criteria]


class TestWhatHasChanged:
    """``input_changed`` and ``author_guide_cut``."""

    async def test_a_changed_guide_is_shown_to_the_author(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"])
        before = await _get(client, world["text_task"])

        await _add_guide(session_factory, world)

        assert before["input_changed"] is False
        assert (await _get(client, world["text_task"]))["input_changed"] is True

    @pytest.mark.parametrize(
        "field",
        [
            {"description": "Another description."},
            {"learning_objectives": ["To stop a recursion"]},
            {"success_criteria": ["Every base case is met"]},
            {"common_mistakes": ["No base case"]},
        ],
        ids=lambda field: next(iter(field)),
    )
    async def test_a_changed_field_of_the_section_is_shown(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        field: dict[str, Any],
    ) -> None:
        await _composed(session_factory, world["text_task"])

        await _change_section(session_factory, world["node"], **field)

        assert (await _get(client, world["text_task"]))["input_changed"] is True

    async def test_what_a_composition_is_not_given_changes_nothing(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """Concepts move with any edit of the course; the root's own fields and
        another section's guide are not this task's input."""
        await _composed(session_factory, world["text_task"])

        await _change_section(
            session_factory, world["node"], main_concepts=["Something else"]
        )
        await _change_section(
            session_factory, world["root"], common_mistakes=["Of the course"]
        )
        async with session_factory() as session:
            await add_material(session, node_id=world["root"], root_id=world["root"])
            await session.commit()

        assert (await _get(client, world["text_task"]))["input_changed"] is False

    @pytest.mark.parametrize(
        ("given", "changed"),
        [
            ({}, False),
            ({"description": "Only a description."}, False),
            ({"common_mistakes": ["  "]}, False),
            ({"learning_objectives": ["To stop a recursion"]}, True),
            ({"success_criteria": ["Every base case is met"]}, True),
            ({"common_mistakes": ["No base case"]}, True),
        ],
    )
    async def test_a_list_of_the_old_format_is_judged_by_what_is_given_now(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        given: dict[str, Any],
        changed: bool,
    ) -> None:
        """Its fingerprint cannot be compared: a composition of that time was
        shown the description, and never the guide or the three fields."""
        await routes._compose(session_factory, world["text_task"])
        if given:
            await _change_section(session_factory, world["node"], **given)

        body = await _get(client, world["text_task"])

        assert body["input_changed"] is changed

    async def test_a_list_of_the_old_format_beside_a_guide_has_changed(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await routes._compose(session_factory, world["text_task"])
        await _add_guide(session_factory, world)

        assert (await _get(client, world["text_task"]))["input_changed"] is True

    async def test_without_a_models_list_there_is_nothing_to_compare(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """Null before any list, and null beside the author's edit alone."""
        nothing = await _get(client, world["text_task"])
        await _composed(session_factory, world["text_task"])
        await _new_text(session_factory, world["text_task"], "2")
        kept = await client[0].post(_keep_path(world["text_task"]))

        assert nothing["input_changed"] is None
        assert kept.json()["author"] is not None
        assert kept.json()["input_changed"] is None

    @pytest.mark.parametrize(("over", "cut"), [(0, False), (1, True)])
    async def test_a_guide_longer_than_the_mentor_reads_is_said_to_be_cut(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        over: int,
        cut: bool,
    ) -> None:
        assert MAX_GUIDE_CHARS == 30_000
        title = "Г"
        text = "а" * (MAX_GUIDE_CHARS - len(f"{title}\n\n") + over)
        await _add_guide(session_factory, world, title=title, text=text)

        body = await _get(client, world["text_task"])

        assert body["author_guide_cut"] is cut

    async def test_a_guide_that_cannot_be_read_is_neither_a_change_nor_a_price(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Taken for a section without one, it would make the list outdated and
        its composition cheap."""
        await _add_guide(session_factory, world, text="а" * 20_000)
        await _composed(session_factory, world["text_task"])
        before = await _get(client, world["text_task"])

        async def broken(session: AsyncSession, _sources: Any) -> Any:
            await session.execute(text("SELECT * FROM no_such_table"))

        monkeypatch.setattr(author_guide, "load_full_texts", broken)
        body = await _get(client, world["text_task"])

        assert before["input_changed"] is False
        assert before["compose_price_units"] > 0
        assert body["status"] == "ready"
        assert body["input_changed"] is False
        assert body["compose_price_units"] is None


class TestThePriceShown:
    """``compose_price_units`` and ``charging_enabled``."""

    async def test_the_price_is_the_same_whether_or_not_it_is_charged(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _composed(session_factory, world["text_task"])
        off = await _get(client, world["text_task"])
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
        on = await _get(client, world["text_task"])

        assert off["compose_price_units"] == on["compose_price_units"] > 0
        assert (off["charging_enabled"], on["charging_enabled"]) == (False, True)

    async def test_a_guide_is_in_the_price(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await routes._processed(session_factory, world["text_task"])
        before = await _get(client, world["text_task"])
        await _add_guide(session_factory, world, text="а" * 20_000)

        after = await _get(client, world["text_task"])

        assert after["compose_price_units"] > before["compose_price_units"]

    async def test_what_cannot_be_priced_has_no_price(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The estimate failed; and a task not processed has nothing to price."""
        unprocessed = await _get(client, world["project_task"])
        await routes._processed(session_factory, world["text_task"])
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: None,
        )
        failed = await _get(client, world["text_task"])

        assert unprocessed["compose_price_units"] is None
        assert failed["compose_price_units"] is None


class TestReviewedSubmissions:
    async def test_the_live_reviews_by_the_list_in_force_are_counted(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        task_id = world["text_task"]
        list_id = await _composed(session_factory, task_id)

        async def judged(
            source_id: uuid.UUID,
            *,
            layer: CriteriaLayer = CriteriaLayer.MODEL,
            status: str = "delivered",
            deleted: bool = False,
        ) -> None:
            [submission_id] = await routes._waiting(
                session_factory, world, task_id, status=status, deleted=deleted
            )
            async with session_factory() as session:
                submission = await session.get_one(HomeworkSubmission, submission_id)
                source = CriteriaInForce(
                    criteria=stage._CRITERIA, layer=layer, source_id=source_id
                )
                await stage._evaluate(
                    session,
                    stage._Router(stage._ALL_STAND),
                    submission,
                    source=stage._Source(source),
                )
                await session.commit()

        await judged(list_id)
        await judged(list_id, status="completed")
        await judged(list_id, deleted=True)
        await judged(list_id, status="failed")
        await judged(uuid.uuid4())
        await judged(list_id, layer=CriteriaLayer.AUTHOR)
        await routes._waiting(session_factory, world, task_id, status="delivered")

        by_the_model = await _get(client, task_id)
        [criterion] = by_the_model["model"]
        put = await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new()]}
        )

        assert criterion["id"] == "c1"
        assert by_the_model["reviewed_submissions"] == 2
        # The edit is another list: nothing was reviewed by it yet.
        assert put.json()["reviewed_submissions"] == 0


class TestComposeAgain:
    async def test_the_old_list_is_in_force_until_the_new_one_is_stored(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        old_id = await _composed(session_factory, task_id)
        await _add_guide(session_factory, world)

        asked = await _ask_again(client, task_id)
        composer = _SecondComposer()
        job = await routes._run_the_work(session_factory, queue, task_id, composer)
        after = await _get(client, task_id)

        assert asked["status"] == "ready"
        assert asked["composing_again"] is True
        assert _texts(asked["in_force"]["criteria"]) == ["Has a base case"]
        assert (job.input_params or {})["again"] is True
        assert composer.calls == 1
        assert _texts(after["in_force"]["criteria"]) == [_SECOND]
        assert after["composing_again"] is False
        assert after["input_changed"] is False
        old, new = await _lists(session_factory, task_id)
        assert old.id == old_id
        assert old.deleted_at is not None
        assert (new.state, new.deleted_at) == ("ready", None)
        assert new.input_fingerprint != old.input_fingerprint

    async def test_without_again_a_list_in_force_answers_200(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        await _composed(session_factory, world["text_task"])

        resp = await client[0].post(routes._compose_path(world["text_task"]))

        assert resp.status_code == 200, resp.text
        assert resp.json()["composing_again"] is False
        queue.enqueue_job.assert_not_awaited()

    async def test_a_second_press_queues_nothing_more(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"])
        await _ask_again(client, world["text_task"])

        second = await _ask_again(client, world["text_task"])
        # The first composition's button, pressed meanwhile: the list is there.
        plain = await client[0].post(routes._compose_path(world["text_task"]))

        assert second["composing_again"] is True
        assert (plain.status_code, plain.json()["composing_again"]) == (200, True)
        jobs = await routes._composition_jobs(session_factory, world["text_task"])
        assert len(jobs) == 1

    async def test_the_loser_of_a_race_is_answered_by_the_winner(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another press takes the slot between this one's read and its insert."""
        task_id = world["text_task"]
        await _composed(session_factory, task_id)

        async def after_another(**kwargs: Any) -> Job:
            async with session_factory() as other:
                await enqueue_criteria_composition(**{**kwargs, "session": other})
            return await enqueue_criteria_composition(**kwargs)

        monkeypatch.setattr(
            "course_supporter.api.routes.criteria.enqueue_criteria_composition",
            after_another,
        )

        body = await _ask_again(client, task_id)

        assert body["composing_again"] is True
        assert len(await routes._composition_jobs(session_factory, task_id)) == 1

    @pytest.mark.parametrize(
        "job_type", [JobType.DOCUMENT_PROCESSING, JobType.CRITERIA_COMPOSITION]
    )
    async def test_another_work_of_the_task_is_a_409(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        job_type: JobType,
    ) -> None:
        """A request made before the list was there is one too: its work finds
        the list and composes nothing, so nothing is being composed."""
        await _composed(session_factory, world["text_task"])
        await routes._other_job(
            session_factory, world, world["text_task"], job_type=job_type
        )

        resp = await client[0].post(
            routes._compose_path(world["text_task"]), params=_AGAIN
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "GENERATION_IN_PROGRESS"
        assert (await _get(client, world["text_task"]))["composing_again"] is False
        queue.enqueue_job.assert_not_awaited()

    async def test_a_task_that_is_not_processed_is_refused(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        await routes._compose(session_factory, world["text_task"])

        resp = await client[0].post(
            routes._compose_path(world["text_task"]), params=_AGAIN
        )

        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == "TASK_NOT_READY"
        queue.enqueue_job.assert_not_awaited()

    async def test_without_a_list_it_is_the_first_composition(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await routes._processed(session_factory, world["text_task"])

        body = await _ask_again(client, world["text_task"])

        assert (body["status"], body["composing_again"]) == ("composing", False)
        [job] = await routes._composition_jobs(session_factory, world["text_task"])
        assert (job.input_params or {})["again"] is False

    async def test_the_authors_edit_stays_in_force_over_the_new_list(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        await _composed(session_factory, task_id)
        put = await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new(text="Mine")]}
        )
        assert put.status_code == 200, put.text

        asked = await _ask_again(client, task_id)
        await routes._run_the_work(session_factory, queue, task_id, _SecondComposer())
        after = await _get(client, task_id)
        reset = await client[0].delete(routes._write(task_id))

        assert asked["composing_again"] is True
        assert after["author"] == put.json()["author"]
        assert after["in_force"]["layer"] == "author"
        assert _texts(after["model"]) == [_SECOND]
        assert reset.json()["in_force"]["layer"] == "model"
        assert _texts(reset.json()["in_force"]["criteria"]) == [_SECOND]

    async def test_a_version_with_the_authors_edit_alone_gets_a_list_behind_it(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """The criteria were kept, the model never asked: it is now."""
        task_id = world["text_task"]
        await _composed(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        kept = (await client[0].post(_keep_path(task_id))).json()

        asked = await _ask_again(client, task_id)
        await routes._run_the_work(session_factory, queue, task_id, _SecondComposer())
        after = await _get(client, task_id)

        assert (kept["model"], asked["composing_again"]) == (None, True)
        assert after["in_force"]["layer"] == "author"
        assert _texts(after["model"]) == [_SECOND]
        assert after["composing_again"] is False

    async def test_a_model_that_gave_up_leaves_the_old_list(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        old_id = await _composed(session_factory, task_id)
        before = await _get(client, task_id)
        await _ask_again(client, task_id)

        job = await routes._run_the_work(
            session_factory, queue, task_id, _gave_up(LadderStop.EXHAUSTED)
        )

        assert job.status == "complete"
        assert job.result_data == {
            "state": "unavailable",
            "reason": "composition_failed",
            "stop": "exhausted",
        }
        assert await _get(client, task_id) == {
            **before,
            "again_reason_code": "models_unavailable",
        }
        [row] = await _lists(session_factory, task_id)
        assert (row.id, row.deleted_at) == (old_id, None)

    async def test_a_foreign_task_is_the_same_404(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"])
        ac, use_key = client
        use_key(routes._key_context(world["stranger_id"], "prep"))

        for path in (
            routes._compose_path(world["text_task"]),
            _keep_path(world["text_task"]),
        ):
            foreign = await ac.post(path, params=_AGAIN)
            missing = await ac.post(
                path.replace(str(world["text_task"]), str(uuid.uuid4()))
            )
            assert foreign.status_code == missing.status_code == 404
            assert foreign.json() == missing.json()


class TestWhyNotAgain:
    """``again_reason_code``: why the last "compose again" changed nothing."""

    @pytest.fixture()
    async def pressed(
        self, client: Client, world: World, session_factory: Factory, queue: MagicMock
    ) -> Callable[[routes._Composer], Awaitable[Job]]:
        """A task with a list; the button is pressed and the work runs."""
        task_id = world["text_task"]
        await _composed(session_factory, task_id)

        async def press(composer: routes._Composer) -> Job:
            await _ask_again(client, task_id)
            return await routes._run_the_work(session_factory, queue, task_id, composer)

        return press

    @pytest.mark.parametrize(
        ("error", "status", "reason"),
        [
            (LadderStop.EXHAUSTED, "complete", "models_unavailable"),
            (LadderStop.OUTPUT_CEILING, "complete", "limit_reached"),
            (LadderStop.MONEY_CEILING, "complete", "limit_reached"),
            (RuntimeError("a defect"), "failed", "composition_error"),
        ],
    )
    async def test_the_reason_is_said_beside_the_list_that_stayed(
        self,
        client: Client,
        world: World,
        pressed: Callable[[routes._Composer], Awaitable[Job]],
        error: LadderStop | Exception,
        status: str,
        reason: str,
    ) -> None:
        composer = (
            _gave_up(error)
            if isinstance(error, LadderStop)
            else routes._Composer(error=error)
        )

        job = await pressed(composer)

        assert job.status == status
        body = await _get(client, world["text_task"])
        assert body["again_reason_code"] == reason
        assert (body["status"], body["reason_code"]) == ("ready", None)
        assert _texts(body["in_force"]["criteria"]) == ["Has a base case"]

    async def test_the_next_request_takes_the_reason_away_and_its_list_for_good(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        pressed: Callable[[routes._Composer], Awaitable[Job]],
    ) -> None:
        task_id = world["text_task"]
        await pressed(_gave_up(LadderStop.EXHAUSTED))

        asked = await _ask_again(client, task_id)
        await routes._run_the_work(session_factory, queue, task_id, _SecondComposer())
        after = await _get(client, task_id)

        assert (asked["composing_again"], asked["again_reason_code"]) == (True, None)
        assert _texts(after["in_force"]["criteria"]) == [_SECOND]
        assert after["again_reason_code"] is None

    async def test_a_later_failure_is_the_one_that_is_said(
        self,
        client: Client,
        world: World,
        pressed: Callable[[routes._Composer], Awaitable[Job]],
    ) -> None:
        await pressed(_SecondComposer())
        await pressed(_gave_up(LadderStop.EXHAUSTED))
        await pressed(_gave_up(LadderStop.MONEY_CEILING))

        body = await _get(client, world["text_task"])

        assert body["again_reason_code"] == "limit_reached"

    @pytest.mark.parametrize("change", ["text", "type"])
    async def test_another_version_of_the_task_has_nothing_to_explain(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        pressed: Callable[[routes._Composer], Awaitable[Job]],
        change: str,
    ) -> None:
        await pressed(_gave_up(LadderStop.EXHAUSTED))

        if change == "text":
            await _new_text(session_factory, world["text_task"], "2")
        else:
            await _new_text(
                session_factory, world["text_task"], "1", task_type="project"
            )

        assert (await _get(client, world["text_task"]))["again_reason_code"] is None

    async def test_a_cancelled_request_has_nothing_to_explain(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
    ) -> None:
        await _composed(session_factory, world["text_task"])
        await _ask_again(client, world["text_task"])
        async with session_factory() as session:
            await session.execute(
                update(Job)
                .where(Job.subject_id == world["text_task"])
                .values(status="cancelled")
            )
            await session.commit()

        assert (await _get(client, world["text_task"]))["again_reason_code"] is None

    async def test_the_first_compositions_failure_is_not_said_twice(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """No list yet, so no "again": ``reason_code`` alone says why."""
        task_id = world["text_task"]
        await routes._processed(session_factory, task_id)
        await _ask_again(client, task_id)
        await routes._run_the_work(
            session_factory, queue, task_id, _gave_up(LadderStop.EXHAUSTED)
        )

        body = await _get(client, task_id)

        assert (body["status"], body["reason_code"]) == (
            "not_composed",
            "models_unavailable",
        )
        assert body["again_reason_code"] is None

    @pytest.mark.parametrize(
        ("composer", "reason"),
        [
            (lambda: _gave_up(LadderStop.OUTPUT_CEILING), "limit_reached"),
            (lambda: routes._Composer(error=RuntimeError("x")), "composition_error"),
        ],
        ids=["ceiling", "defect"],
    )
    async def test_under_the_authors_edit_the_reason_waits_for_a_models_list(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        composer: Callable[[], routes._Composer],
        reason: str,
    ) -> None:
        """The criteria were kept, so the edit alone is in force and the list is
        composed by a claim; saving the edit once more explains nothing away,
        and a list a submission composes later does."""
        task_id = world["text_task"]
        await _composed(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        await client[0].post(_keep_path(task_id))
        await _ask_again(client, task_id)
        await routes._run_the_work(session_factory, queue, task_id, composer())

        failed = await _get(client, task_id)
        put = await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new(text="Mine")]}
        )
        await client[0].delete(routes._write(task_id))
        await CriteriaListService(session_factory, routes._Composer()).get_or_compose(
            task_id
        )
        after = await _get(client, task_id)

        assert (failed["status"], failed["again_reason_code"]) == ("ready", reason)
        assert put.json()["again_reason_code"] == reason
        assert after["in_force"]["layer"] == "model"
        assert after["again_reason_code"] is None


async def _broken_query(session: AsyncSession, *_: Any) -> Any:
    """One read of the request fails; the others go on."""
    await session.execute(text("SELECT * FROM no_such_table"))


def _no_price(monkeypatch: pytest.MonkeyPatch) -> None:
    """The estimate of a composition cannot be made."""
    monkeypatch.setattr(
        "course_supporter.homework.criteria_edit_service.preparation_e_usd",
        lambda **_: None,
    )


class TestAPriceThatGrew:
    """``shown_price_units``: a dearer work is not started without a word."""

    @pytest.fixture(autouse=True)
    def _charged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: Decimal("0.05"),
        )

    async def _press(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        *,
        shown: int | None,
        units: int = 500,
    ) -> Response:
        await _composed(session_factory, world["text_task"])
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, units)
        params = {**_AGAIN}
        if shown is not None:
            params["shown_price_units"] = str(shown)
        return await client[0].post(
            routes._compose_path(world["text_task"]), params=params
        )

    @pytest.mark.parametrize("shown", [None, _PRICE, _PRICE + 1])
    async def test_a_price_that_did_not_grow_starts_the_work_and_is_its_cap(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        shown: int | None,
    ) -> None:
        resp = await self._press(client, world, session_factory, shown=shown)

        assert resp.status_code == 202, resp.text
        assert resp.json()["compose_price_units"] == _PRICE
        [job] = await routes._composition_jobs(session_factory, world["text_task"])
        assert (job.input_params or {})["price_units"] == _PRICE

    async def test_a_price_that_grew_is_a_409_and_starts_nothing(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        resp = await self._press(client, world, session_factory, shown=_PRICE - 1)

        assert resp.status_code == 409, resp.text
        assert resp.json() == {
            "detail": {
                "code": "price_changed",
                "details": {
                    "price_units": _PRICE,
                    "shown_price_units": _PRICE - 1,
                    "available_units": 500,
                },
            }
        }
        queue.enqueue_job.assert_not_awaited()
        assert not await routes._composition_jobs(session_factory, world["text_task"])

    async def test_the_want_of_units_is_said_first(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        resp = await self._press(
            client, world, session_factory, shown=_PRICE - 1, units=_PRICE - 1
        )

        assert resp.status_code == 402, resp.text
        assert resp.json()["detail"]["code"] == "insufficient_units"

    async def test_an_author_with_credit_is_asked_too(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """Credit lifts the threshold; the price on the button still grew."""
        await routes._author_account(session_factory, world)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["owner_id"], actor="test-admin", credit_allowed=True
            )
            await session.commit()

        resp = await self._press(
            client, world, session_factory, shown=_PRICE - 1, units=1
        )

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "price_changed"

    async def test_nothing_is_compared_without_a_charge(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)

        resp = await self._press(client, world, session_factory, shown=0)

        assert resp.status_code == 202, resp.text

    @pytest.mark.parametrize("why", ["no_estimate", "guide_not_read"])
    async def test_a_price_that_cannot_be_told_now_starts_nothing(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        why: str,
    ) -> None:
        """The author agreed to a number; without one the charge has no bound."""
        if why == "no_estimate":
            _no_price(monkeypatch)
        else:
            await _add_guide(session_factory, world, text="а" * 3000)
            monkeypatch.setattr(author_guide, "load_full_texts", _broken_query)

        resp = await self._press(client, world, session_factory, shown=_PRICE)

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {
            "code": "price_changed",
            "details": {
                "price_units": None,
                "shown_price_units": _PRICE,
                "available_units": 500,
            },
        }
        queue.enqueue_job.assert_not_awaited()
        assert not await routes._composition_jobs(session_factory, world["text_task"])

    async def test_an_unknown_price_nobody_was_shown_starts_as_before(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _no_price(monkeypatch)

        resp = await self._press(client, world, session_factory, shown=None)

        assert resp.status_code == 202, resp.text
        [job] = await routes._composition_jobs(session_factory, world["text_task"])
        assert (job.input_params or {})["price_units"] is None

    async def test_a_negative_price_is_no_price(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        resp = await self._press(client, world, session_factory, shown=-1)

        assert resp.status_code == 422, resp.text


class TestTheThresholdOfAgain:
    @pytest.fixture(autouse=True)
    def _charged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
        monkeypatch.setattr(
            "course_supporter.homework.criteria_edit_service.preparation_e_usd",
            lambda **_: Decimal("0.05"),
        )

    @pytest.mark.parametrize(("short_of", "status"), [(1, 402), (0, 202)])
    async def test_the_price_shown_is_the_threshold(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        short_of: int,
        status: int,
    ) -> None:
        await _composed(session_factory, world["text_task"])
        price = (await _get(client, world["text_task"]))["compose_price_units"]
        account = await routes._author_account(session_factory, world)
        await routes._units(session_factory, account, price - short_of)

        resp = await client[0].post(
            routes._compose_path(world["text_task"]), params=_AGAIN
        )

        assert resp.status_code == status, resp.text
        if status == 402:
            assert resp.json()["detail"] == {
                "code": "insufficient_units",
                "details": {
                    "price_units": price,
                    "available_units": price - 1,
                    "missing_units": 1,
                },
            }
            queue.enqueue_job.assert_not_awaited()

    async def test_an_author_with_credit_is_not_stopped(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"])
        await routes._author_account(session_factory, world)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["owner_id"], actor="test-admin", credit_allowed=True
            )
            await session.commit()

        assert (await _ask_again(client, world["text_task"]))["composing_again"]


class TestKeep:
    """The criteria of the earlier text, for the corrected one."""

    async def test_the_models_criteria_become_the_authors_edit(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        before = await _get(client, task_id)

        resp = await client[0].post(_keep_path(task_id))

        assert (before["status"], before["previous_criteria"]) == (
            "awaiting_first_submission",
            True,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # A "must" the model put stays one the author did not make mandatory.
        marked = [{**c, "must_by_author": False} for c in routes._MODEL_SHOWN]
        assert body["status"] == "ready"
        assert body["in_force"] == {"layer": "author", "criteria": marked}
        assert body["model"] is None
        assert body["previous_criteria"] is False
        assert body == await _get(client, task_id)
        queue.enqueue_job.assert_not_awaited()
        assert await routes._composition_jobs(session_factory, task_id) == []
        async with session_factory() as session:
            moved = await session.scalars(
                select(BillingMovement).where(
                    BillingMovement.action_key.startswith(str(task_id))
                )
            )
            assert list(moved) == []

    async def test_the_authors_edit_is_kept_with_its_marks_and_ids(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        first, second, _ = routes._MODEL
        put = await client[0].put(
            routes._write(task_id),
            json={
                "criteria": [
                    routes._edited(second, weight="must"),
                    routes._edited(first, must_by_author=True, scope="work"),
                    routes._new(),
                ]
            },
        )
        assert put.status_code == 200, put.text
        await _new_text(session_factory, task_id, "2")

        kept = (await client[0].post(_keep_path(task_id))).json()

        assert kept["author"] == put.json()["author"]
        assert [c["id"] for c in kept["author"]] == ["c2", "c1", "c4"]
        assert [c["must_by_author"] for c in kept["author"]] == [True, True, False]
        assert kept["author"][1]["scope_by_author"] is True

    async def test_a_second_change_in_a_row_keeps_the_last_criteria_there_were(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """The text between had none: it is passed over."""
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        await _new_text(session_factory, task_id, "3")

        assert (await _get(client, task_id))["previous_criteria"] is True
        kept = await client[0].post(_keep_path(task_id))

        assert routes._ids(kept.json()["author"]) == ["c1", "c2", "c3"]

    async def test_criteria_kept_once_are_kept_again(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """Kept, the edit replaced the one of the earlier text; then a new text."""
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new(text="Mine")]}
        )
        for digit in "234":
            await _new_text(session_factory, task_id, digit)
            kept = await client[0].post(_keep_path(task_id))
            assert _texts(kept.json()["author"]) == ["Mine"], digit

        # Reset, the text is without criteria again — and they can be kept again.
        reset = await client[0].delete(routes._write(task_id))
        again = await client[0].post(_keep_path(task_id))

        assert (reset.json()["in_force"], reset.json()["previous_criteria"]) == (
            None,
            True,
        )
        assert _texts(again.json()["author"]) == ["Mine"]

    async def test_the_last_text_that_had_criteria_decides(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """The older text's edit is still the live row, and not the last."""
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new(text="Old")]}
        )
        await _new_text(session_factory, task_id, "2")
        await routes._compose(
            session_factory,
            task_id,
            [{**routes._MODEL[0], "text": "Later"}],
            content_hash="2" * 64,
        )
        await _new_text(session_factory, task_id, "3")

        kept = await client[0].post(_keep_path(task_id))

        assert _texts(kept.json()["author"]) == ["Later"]

    async def test_an_edit_the_author_reset_is_not_kept(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await client[0].put(
            routes._write(task_id), json={"criteria": [routes._new(text="Mine")]}
        )
        await client[0].delete(routes._write(task_id))
        await _new_text(session_factory, task_id, "2")

        kept = await client[0].post(_keep_path(task_id))

        assert routes._ids(kept.json()["author"]) == ["c1", "c2", "c3"]

    async def _nothing(self, client: Client, task_id: uuid.UUID) -> None:
        body = await _get(client, task_id)
        resp = await client[0].post(_keep_path(task_id))

        assert body["previous_criteria"] is False
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == "NOTHING_TO_KEEP"
        after = await _get(client, task_id)
        assert after == body

    async def test_there_is_nothing_to_keep_without_earlier_criteria(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """Never composed; and a composition that failed is not criteria."""
        await self._nothing(client, world["text_task"])
        await routes._failed_attempt(session_factory, world["text_task"], "exhausted")
        await _new_text(session_factory, world["text_task"], "2")
        await self._nothing(client, world["text_task"])

    async def test_there_is_nothing_to_keep_beside_criteria_in_force(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await routes._compose(session_factory, world["text_task"])
        await _new_text(session_factory, world["text_task"], "2")
        await routes._compose(
            session_factory, world["text_task"], content_hash="2" * 64
        )
        await self._nothing(client, world["text_task"])

    async def test_criteria_of_another_assignment_type_are_not_kept(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """With the text changed, and with the type alone."""
        await routes._compose(session_factory, world["text_task"])
        await _new_text(session_factory, world["text_task"], "1", task_type="project")
        await self._nothing(client, world["text_task"])
        await _new_text(session_factory, world["text_task"], "2")
        await self._nothing(client, world["text_task"])

    @pytest.mark.parametrize(
        ("task", "code"),
        [("test_task", "NOT_A_TEXT_TASK"), ("unprocessed", "TASK_NOT_READY")],
    )
    async def test_a_task_without_criteria_of_its_own_is_refused_as_it_is_read(
        self, client: Client, world: World, task: str, code: str
    ) -> None:
        resp = await client[0].post(_keep_path(world[task]))

        assert (resp.status_code, resp.json()["detail"]["code"]) == (422, code)

    @pytest.mark.usefixtures("task_on_the_new_path")
    async def test_the_works_that_waited_go_on(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        task_id = world["text_task"]
        await routes._compose(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        waiting = await routes._waiting(session_factory, world, task_id, count=2)

        resp = await client[0].post(_keep_path(task_id))

        assert resp.status_code == 200, resp.text
        assert queue.enqueue_job.await_count == len(waiting)


class TestTheStudentMeanwhile:
    async def test_a_submission_during_a_composition_is_reviewed_by_the_old_list(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """It asks while the model is answering — and gets the list at once."""
        task_id = world["text_task"]
        old_id = await _composed(session_factory, task_id)
        students = routes._Composer()
        seen: list[Any] = []

        async def submit() -> None:
            seen.append(
                await CriteriaListService(session_factory, students).get_or_compose(
                    task_id
                )
            )
            seen.append((await _get(client, task_id))["composing_again"])

        await _ask_again(client, task_id)
        await routes._run_the_work(
            session_factory, queue, task_id, _Interrupted(submit)
        )

        in_force, composing_again = seen
        assert isinstance(in_force, CriteriaInForce)
        assert in_force.source_id == old_id
        assert composing_again is True
        assert students.calls == 0

    async def test_the_second_attempt_starts_over_on_the_new_list(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
    ) -> None:
        """Remarks from zero — new, the first hint — and the score of the new list.

        The same work, the same version of the task, the same item id: only
        the list is another.
        """
        task_id = world["text_task"]
        await _composed(session_factory, task_id)
        async with session_factory() as session:
            version = (await session.get_one(AuthoredDocument, task_id)).content_hash
        # One student's two attempts.
        first, second = await routes._waiting(session_factory, world, task_id, count=2)
        async with session_factory() as session:
            student = (await session.get_one(HomeworkSubmission, first)).student_id
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id.in_([first, second]))
                .values(student_id=student, task_version=version)
            )
            await session.commit()

        async def attempt(submission_id: uuid.UUID, verdict: dict[str, Any]) -> Any:
            async with session_factory() as session:
                submission = await session.get_one(HomeworkSubmission, submission_id)
                await stage._evaluate(
                    session,
                    stage._Router(stage._answer(verdict)),
                    submission,
                    source=CriteriaListService(session_factory, routes._Composer()),  # type: ignore[arg-type]
                )
                submission.status = "delivered"
                await session.commit()
                return (await stage._rows(session, submission))["c1"]

        one = await attempt(first, stage._met("c1", stage._C1_QUOTE))
        await _ask_again(client, task_id)
        await routes._run_the_work(session_factory, queue, task_id, _SecondComposer())
        two = await attempt(second, stage._not_met("c1", "Базовий випадок не названо."))

        assert (one.verdict, score_percent([one])) == ("met", 100)
        assert two.criteria_source_id != one.criteria_source_id
        # On the old list the safeguard would have kept the "met" of this work.
        assert (two.verdict, two.safeguard_fired) == ("not_met", False)
        assert (two.remark_state, two.hint_rung) == ("new", 1)
        assert score_percent([two]) == 0
        assert (await _get(client, task_id))["reviewed_submissions"] == 1

    async def test_a_new_summary_of_the_section_starts_no_composition(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """No composition of a list there is, but at its author's request."""
        nodes = [world["node"], world["root"]]
        async with session_factory() as session:
            await session.execute(
                delete(NodeSummaryFinal).where(
                    NodeSummaryFinal.course_node_id.in_(nodes)
                )
            )
            await session.commit()
        composer = routes._Composer()
        await _composed(session_factory, world["text_task"], composer)
        async with session_factory() as session:
            session.add(
                NodeSummaryFinal(
                    course_node_id=world["node"],
                    main_concepts=["Recursion"],
                    learning_objectives=["To stop a recursion"],
                )
            )
            await session.commit()

        # The next student's submission asks for the list in force.
        await CriteriaListService(session_factory, composer).get_or_compose(
            world["text_task"]
        )

        assert composer.calls == 1
        assert (await _get(client, world["text_task"]))["input_changed"] is True


class _Interrupted(_SecondComposer):
    """Something else happens while the model is answering."""

    def __init__(self, meanwhile: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self._meanwhile = meanwhile

    async def compose(self, **kwargs: Any) -> CriteriaComposition:
        await self._meanwhile()
        return await super().compose(**kwargs)


class TestAnAbandonedClaim:
    async def test_beside_an_edit_a_dead_claim_does_not_hold_the_button(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        """The criteria were kept while a composition was claimed; it is gone."""
        task_id = world["text_task"]
        earlier = await _composed(session_factory, task_id)
        await _new_text(session_factory, task_id, "2")
        async with session_factory() as session:
            await TaskCriteriaListRepository(session).release(earlier)
            await session.commit()
        await routes._claim_silent_for(session_factory, task_id, timedelta(seconds=1))
        composing = (await client[0].post(_keep_path(task_id))).json()
        async with session_factory() as session:
            await session.execute(
                update(TaskCriteriaList)
                .where(
                    TaskCriteriaList.authored_document_id == task_id,
                    TaskCriteriaList.deleted_at.is_(None),
                )
                .values(claimed_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await session.commit()

        silent = await _get(client, task_id)
        asked = await _ask_again(client, task_id)

        assert composing["composing_again"] is True
        assert silent["composing_again"] is False
        assert asked["composing_again"] is True
