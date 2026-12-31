"""The author orders a test's explanations in another language (31.12), live database.

Everything goes through HTTP — ``GET`` and ``POST /tests/{id}/explanations`` —
and the ordered work is run by its real body, the model alone being a double:

- the reading: every state of a language, the version in force and no other,
  the price only where an order would be paid for, and nothing written by it;
- the order: one job per press, two presses at once included; what is ready or
  being written is not paid for twice; a failed and a stuck version are written
  again; every refusal creates nothing;
- the money: the price read is the threshold and the most charged, though the
  work starts at a higher one; a failed work costs nothing; an account that is
  not charged is not touched.

What a submission does not order any more is in ``test_new_path_pipeline.py``
and ``test_test_submission_e2e_db.py``.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import AsyncGenerator, Callable
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.billing import admin, charging, ledger
from course_supporter.billing.kinds import ActionKind
from course_supporter.cost_estimate.shadow import preparation_key
from course_supporter.funds_port import FundsRefusalReason
from course_supporter.homework.explanation_queue import ArqExplanationQueue
from course_supporter.homework.reference_service import (
    ReferenceService,
    funds_refused_reason,
)
from course_supporter.jobs import JobType
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    BillingReservation,
    Job,
    TaskReference,
)
from course_supporter.storage.task_reference_repository import TaskReferenceRepository
from course_supporter.workers.key_explain import arq_explain_key
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests.integration import test_criteria_routes_db as criteria
from tests.integration import test_test_object_routes_db as routes
from tests.integration.test_key_explain_worker_db import _RouterDouble

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = routes.World

_E = Decimal("0.05")
_PRICE = 54  # P of an E of $0.05
_DEARER = Decimal("0.07")  # P of it is 76
_WRITTEN = {"1": "Ein Test prüft, ob der Stoff sitzt."}


def _path(test: uuid.UUID) -> str:
    return f"/api/v1/tests/{test}/explanations"


async def _read(client: Client, test: uuid.UUID) -> dict[str, Any]:
    response = await client[0].get(_path(test))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _order(
    client: Client, test: uuid.UUID, language: str = "eng", shown: int | None = None
) -> Response:
    params: dict[str, str] = {"language": language}
    if shown is not None:
        params["shown_price_units"] = str(shown)
    return await client[0].post(_path(test), params=params)


def _of(body: dict[str, Any], language: str) -> dict[str, Any]:
    """One language's line of a reading."""
    (line,) = (one for one in body["languages"] if one["language"] == language)
    found: dict[str, Any] = line
    return found


async def _references(session_factory: Factory, test: uuid.UUID) -> list[TaskReference]:
    return await routes._explanations(session_factory, test)


async def _states(
    session_factory: Factory, test: uuid.UUID, language: str
) -> list[str]:
    """The states of the versions in ``language``, oldest first."""
    return [
        reference.state
        for reference in await _references(session_factory, test)
        if reference.language == language
    ]


async def _publish(client: Client, test: uuid.UUID) -> None:
    published = await client[0].post(f"/api/v1/tests/{test}/publish")
    assert published.status_code in (200, 201), published.text


async def _closed(
    session_factory: Factory, test: uuid.UUID, reason: str = "the model gave up"
) -> None:
    """The work ended without explanations: its job over, its version failed."""
    async with session_factory() as session:
        await routes._the_jobs_end(session, test, "complete")
        for reference in await routes._pending(session, test):
            await TaskReferenceRepository(session).mark_failed(reference.id, reason)
        await session.commit()


async def _brought_to(
    client: Client, session_factory: Factory, test: uuid.UUID, state: str
) -> None:
    """The English explanations left in ``state``, as the work would leave them."""
    if state == "none":
        return
    ordered = await _order(client, test)
    assert ordered.status_code == 202, ordered.text
    if state == "ready":
        await routes._the_work_is_done(session_factory, test, _WRITTEN, {})
    elif state == "failed":
        await _closed(session_factory, test)
    elif state == "short_of_units":
        await _closed(
            session_factory,
            test,
            funds_refused_reason(FundsRefusalReason.INSUFFICIENT_FUNDS),
        )
    elif state == "stuck":
        await routes._the_job_dies(session_factory, test)


@pytest.fixture()
async def german(
    client: Client, world: World, session_factory: Factory
) -> AsyncGenerator[uuid.UUID]:
    """A test of a course in German, published and explained in German."""
    await routes._course_speaks(session_factory, world.course, "deu")
    await _publish(client, world.test)
    await routes._the_work_is_done(session_factory, world.test, _WRITTEN, {})
    yield world.test
    await drop_billing_of_tenant(session_factory, world.owner)


@pytest.fixture()
def priced(monkeypatch: pytest.MonkeyPatch) -> Callable[[Decimal | None], None]:
    """Set the present estimate of the explanations — of the order and of the work."""

    def _set(e_usd: Decimal | None) -> None:
        for module in ("homework.test_explanations", "workers.key_explain"):
            monkeypatch.setattr(
                f"course_supporter.{module}.preparation_e_usd", lambda **_: e_usd
            )

    _set(_E)
    return _set


@pytest.fixture()
def charged(
    monkeypatch: pytest.MonkeyPatch, priced: Callable[[Decimal | None], None]
) -> None:
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)


async def _give(session_factory: Factory, world: World, units: int) -> uuid.UUID:
    """The author's account with ``units`` more; its id."""
    account = await criteria._author_account(session_factory, {"owner_id": world.owner})
    if units:
        await criteria._units(session_factory, account, units)
    return account


async def _run(
    session_factory: Factory, test: uuid.UUID, *, cost_usd: float, fails: bool = False
) -> _RouterDouble:
    """The queued work, run by its real body over a double of the model."""
    (job,) = [
        job
        for job in await routes._jobs(session_factory, test)
        if job.status == "queued"
    ]
    model = _RouterDouble(
        session_factory,
        content=json.dumps({"explanations": _WRITTEN, "doubts": {"1": False}}),
        cost_usd=cost_usd,
    )
    if fails:
        model.raise_instead = RuntimeError("the provider is gone")
    assert job.input_params is not None
    await arq_explain_key(
        {"session_factory": session_factory, "stage_router": model, "job_try": 1},
        str(job.id),
        str(job.input_params["reference_id"]),
    )
    return model


async def _moved(session_factory: Factory, account: uuid.UUID) -> dict[str, int]:
    """What moved on the account, its purchases aside: kind → units."""
    async with session_factory() as session:
        rows = await session.execute(
            select(BillingMovement.kind, func.sum(BillingMovement.units))
            .where(
                BillingMovement.account_id == account, BillingMovement.kind != "credit"
            )
            .group_by(BillingMovement.kind)
        )
        return {kind: int(units) for kind, units in rows.tuples()}


class TestTheReading:
    @pytest.mark.usefixtures("priced")
    @pytest.mark.parametrize(
        ("state", "status", "failure_code", "price"),
        [
            ("none", "none", None, _PRICE),
            ("in_progress", "in_progress", None, None),
            ("ready", "ready", None, None),
            ("failed", "failed", None, _PRICE),
            ("short_of_units", "failed", "insufficient_units", _PRICE),
            # Nothing will ever write it: "in progress" would be for good.
            ("stuck", "failed", None, _PRICE),
        ],
    )
    async def test_each_language_in_its_state(
        self,
        client: Client,
        german: uuid.UUID,
        session_factory: Factory,
        state: str,
        status: str,
        failure_code: str | None,
        price: int | None,
    ) -> None:
        await _brought_to(client, session_factory, german, state)

        assert await _read(client, german) == {
            "version": 1,
            "explained_by_author": False,
            "languages": [
                {
                    "language": "deu",
                    "course_language": True,
                    "status": "ready",
                    "failure_code": None,
                    "price_units": None,
                },
                {
                    "language": "ukr",
                    "course_language": False,
                    "status": "none",
                    "failure_code": None,
                    "price_units": _PRICE,
                },
                {
                    "language": "eng",
                    "course_language": False,
                    "status": status,
                    "failure_code": failure_code,
                    "price_units": price,
                },
            ],
            "charging_enabled": False,
            "available_units": None,
        }

    @pytest.mark.parametrize(
        ("course", "languages"),
        [("ukr", ["ukr", "eng"]), ("eng", ["eng", "ukr"])],
    )
    async def test_the_version_language_is_first_and_is_said_once(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        course: str,
        languages: list[str],
    ) -> None:
        await routes._course_speaks(session_factory, world.course, course)
        await _publish(client, world.test)

        body = await _read(client, world.test)

        assert [one["language"] for one in body["languages"]] == languages
        assert [one["course_language"] for one in body["languages"]] == [True, False]
        assert body["languages"][0]["status"] == "in_progress"

    async def test_a_stuck_version_is_failed_beside_another_work_of_the_test(
        self, client: Client, german: uuid.UUID, session_factory: Factory
    ) -> None:
        """The job in flight is Ukrainian's: it will not write the English."""
        await _brought_to(client, session_factory, german, "stuck")
        assert (await _order(client, german, "ukr")).status_code == 202

        body = await _read(client, german)

        assert _of(body, "eng")["status"] == "failed"
        assert _of(body, "ukr")["status"] == "in_progress"

    async def test_a_test_not_published_has_no_languages(
        self, client: Client, world: World
    ) -> None:
        body = await _read(client, world.test)

        assert (body["version"], body["explained_by_author"]) == (None, False)
        assert body["languages"] == []

    async def test_what_the_author_explained_has_no_price(
        self, client: Client, german: uuid.UUID
    ) -> None:
        await _author_explains(client, german)

        body = await _read(client, german)

        assert (body["version"], body["explained_by_author"]) == (2, True)
        assert [one["price_units"] for one in body["languages"]] == [None] * 3

    async def test_a_price_that_cannot_be_told_is_null(
        self,
        client: Client,
        german: uuid.UUID,
        priced: Callable[[Decimal | None], None],
    ) -> None:
        priced(None)

        assert _of(await _read(client, german), "eng")["price_units"] is None

    @pytest.mark.usefixtures("charged")
    async def test_an_account_that_is_charged_says_what_it_has(
        self, client: Client, german: uuid.UUID, world: World, session_factory: Factory
    ) -> None:
        await _give(session_factory, world, 1200)

        body = await _read(client, german)

        assert (body["charging_enabled"], body["available_units"]) == (True, 1200)

    @pytest.mark.parametrize(
        "state", ["none", "in_progress", "ready", "failed", "stuck"]
    )
    async def test_it_writes_and_orders_nothing(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        state: str,
    ) -> None:
        await _brought_to(client, session_factory, german, state)
        costs = await routes._costs(session_factory, world.owner)
        layer = await routes._machine_layer(session_factory, german)

        await _read(client, german)

        assert await routes._costs(session_factory, world.owner) == costs
        assert await routes._machine_layer(session_factory, german) == layer


async def _author_explains(client: Client, test: uuid.UUID) -> None:
    """Every question explained by the author, and published."""
    explained = copy.deepcopy(routes._JSON)
    explained["questions"][0]["explanation"] = "Weil er prüft."
    assert (await routes._put(client[0], test, explained)).status_code == 200
    await _publish(client, test)


class TestANewVersion:
    async def test_new_questions_have_no_explanations_yet(
        self, client: Client, german: uuid.UUID, session_factory: Factory
    ) -> None:
        await _brought_to(client, session_factory, german, "ready")
        changed = copy.deepcopy(routes._JSON)
        changed["questions"][0]["text"] = "Was ist ein Test?"
        assert (await routes._put(client[0], german, changed)).status_code == 200
        before = await _read(client, german)

        await _publish(client, german)

        assert _of(before, "eng")["status"] == "ready", "the draft is not in force"
        after = await _read(client, german)
        assert (after["version"], _of(after, "eng")["status"]) == (2, "none")

    async def test_a_new_pass_mark_keeps_them(
        self, client: Client, german: uuid.UUID, session_factory: Factory
    ) -> None:
        await _brought_to(client, session_factory, german, "ready")
        stricter = {**routes._JSON, "pass_threshold": 90}
        assert (await routes._put(client[0], german, stricter)).status_code == 200

        await _publish(client, german)

        after = await _read(client, german)
        assert (after["version"], _of(after, "eng")["status"]) == (2, "ready")


class TestTheOrder:
    @pytest.mark.parametrize("state", ["none", "failed", "short_of_units", "stuck"])
    async def test_what_is_not_written_is_ordered(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        state: str,
    ) -> None:
        """One job, for the axes of the version in force, in that language."""
        await _brought_to(client, session_factory, german, state)
        jobs, rows = await routes._costs(session_factory, world.owner)

        ordered = await _order(client, german)

        assert ordered.status_code == 202, ordered.text
        assert ordered.json() == await _read(client, german)
        assert _of(ordered.json(), "eng")["status"] == "in_progress"
        assert await routes._costs(session_factory, world.owner) == (jobs + 1, rows)
        course, *_, fresh = await _references(session_factory, german)
        assert (fresh.language, fresh.state) == ("eng", "pending")
        assert (fresh.source_content_hash, fresh.answers_hash) == (
            course.source_content_hash,
            course.answers_hash,
        )
        job = (await routes._jobs(session_factory, german))[-1]
        assert job.job_type == JobType.KEY_EXPLANATION.value
        assert (job.input_params or {})["reference_id"] == str(fresh.id)

    @pytest.mark.usefixtures("charged")
    @pytest.mark.parametrize(
        ("state", "answer"), [("in_progress", 202), ("ready", 200)]
    )
    async def test_what_is_written_or_being_written_is_not_paid_for_twice(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        priced: Callable[[Decimal | None], None],
        state: str,
        answer: int,
    ) -> None:
        """And nothing is asked of the account: there is nothing to pay for."""
        await _give(session_factory, world, _PRICE)
        await _brought_to(client, session_factory, german, state)
        costs = await routes._costs(session_factory, world.owner)
        layer = await routes._machine_layer(session_factory, german)
        priced(_DEARER)

        again = await _order(client, german, shown=_PRICE)

        assert again.status_code == answer, again.text
        assert _of(again.json(), "eng")["status"] == state
        assert await routes._costs(session_factory, world.owner) == costs
        assert await routes._machine_layer(session_factory, german) == layer

    async def test_the_course_language_is_ordered_again_without_a_publication(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await routes._course_speaks(session_factory, world.course, "deu")
        await _publish(client, world.test)
        await _closed(session_factory, world.test)

        ordered = await _order(client, world.test, "deu")

        assert ordered.status_code == 202, ordered.text
        assert ordered.json()["version"] == 1
        assert await _states(session_factory, world.test, "deu") == [
            "failed",
            "pending",
        ]

    async def test_two_presses_at_once_are_one_work(
        self, client: Client, german: uuid.UUID, session_factory: Factory
    ) -> None:
        jobs = len(await routes._jobs(session_factory, german))

        answers = await asyncio.gather(*(_order(client, german) for _ in range(4)))

        assert [answer.status_code for answer in answers] == [202] * 4
        assert len(await routes._jobs(session_factory, german)) == jobs + 1
        assert await _states(session_factory, german, "eng") == ["pending"]

    async def test_the_loser_of_a_race_is_answered_by_the_winner(
        self,
        client: Client,
        german: uuid.UUID,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another tab orders the same between this press's two reads."""
        real = ArqExplanationQueue.in_flight
        winner: list[Response] = []

        async def _another_tab_first(
            self: ArqExplanationQueue, *, authored_document_id: uuid.UUID
        ) -> bool:
            if not winner:
                monkeypatch.setattr(ArqExplanationQueue, "in_flight", real)
                winner.append(await _order(client, german))
            return await real(self, authored_document_id=authored_document_id)

        monkeypatch.setattr(ArqExplanationQueue, "in_flight", _another_tab_first)

        answer = await _order(client, german)

        assert [winner[0].status_code, answer.status_code] == [202, 202], answer.text
        assert await _states(session_factory, german, "eng") == ["pending"]

    async def test_a_stuck_one_is_not_said_to_be_ordered_when_another_got_in_first(
        self,
        client: Client,
        german: uuid.UUID,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ukrainian is ordered between this order's check and its writing: the
        stuck English is left as it is, and the answer must say so."""
        await _brought_to(client, session_factory, german, "stuck")
        real = ReferenceService.order_explanations
        other: list[Response] = []

        async def _another_first(
            self: ReferenceService, *args: Any, **axes: Any
        ) -> Any:
            if not other:
                monkeypatch.setattr(ReferenceService, "order_explanations", real)
                other.append(await _order(client, german, "ukr"))
            return await real(self, *args, **axes)

        monkeypatch.setattr(ReferenceService, "order_explanations", _another_first)

        answer = await _order(client, german)

        assert other[0].status_code == 202, other[0].text
        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"]["code"] == "GENERATION_IN_PROGRESS"
        assert await _states(session_factory, german, "eng") == ["pending"]


class TestTheRefusals:
    """Each creates nothing: no version of the explanations and no job."""

    @pytest.fixture(autouse=True)
    async def _creates_nothing(
        self, world: World, session_factory: Factory
    ) -> AsyncGenerator[None]:
        self._before: tuple[Any, ...] | None = None
        yield
        assert self._before is not None, "the test took no measure"
        assert await self._measured(world, session_factory) == self._before

    async def _measured(
        self, world: World, session_factory: Factory
    ) -> tuple[Any, ...]:
        return (
            await routes._costs(session_factory, world.owner),
            await routes._machine_layer(session_factory, world.test),
        )

    async def _refused(
        self, client: Client, world: World, session_factory: Factory, **order: Any
    ) -> Response:
        self._before = await self._measured(world, session_factory)
        return await _order(client, world.test, **order)

    @pytest.mark.usefixtures("german")
    @pytest.mark.parametrize("language", ["pol", "en", ""])
    async def test_a_language_that_is_not_offered(
        self, client: Client, world: World, session_factory: Factory, language: str
    ) -> None:
        answer = await self._refused(client, world, session_factory, language=language)

        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["code"] == "EXPLANATION_LANGUAGE_NOT_OFFERED"

    async def test_a_test_not_published(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        answer = await self._refused(client, world, session_factory)

        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["code"] == "TEST_NOT_PUBLISHED"

    async def test_a_test_the_author_explained(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
    ) -> None:
        await _author_explains(client, german)

        answer = await self._refused(client, world, session_factory)

        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["code"] == "EXPLANATIONS_NOT_NEEDED"

    @pytest.mark.parametrize("state", ["none", "stuck"])
    async def test_another_language_being_written(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        state: str,
    ) -> None:
        await _brought_to(client, session_factory, german, state)
        assert (await _order(client, german, "ukr")).status_code == 202

        answer = await self._refused(client, world, session_factory)

        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"]["code"] == "GENERATION_IN_PROGRESS"

    @pytest.mark.usefixtures("german", "charged")
    @pytest.mark.parametrize("units", [0, _PRICE - 1])
    async def test_units_short_of_the_price(
        self, client: Client, world: World, session_factory: Factory, units: int
    ) -> None:
        """Said before the price that grew: the threshold is the first word."""
        await _give(session_factory, world, units)

        answer = await self._refused(client, world, session_factory, shown=1)

        assert answer.status_code == 402, answer.text
        assert answer.json()["detail"] == {
            "code": "insufficient_units",
            "details": {
                "price_units": _PRICE,
                "available_units": units,
                "missing_units": _PRICE - units,
            },
        }

    @pytest.mark.usefixtures("german", "charged")
    @pytest.mark.parametrize("credit", [False, True])
    @pytest.mark.parametrize(
        ("e_usd", "price", "shown"), [(_E, _PRICE, _PRICE - 1), (None, None, _PRICE)]
    )
    async def test_a_price_above_the_one_shown_or_unknown(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        priced: Callable[[Decimal | None], None],
        credit: bool,
        e_usd: Decimal | None,
        price: int | None,
        shown: int,
    ) -> None:
        priced(e_usd)
        await _give(session_factory, world, 500)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world.owner, actor="test-admin", credit_allowed=credit
            )
            await session.commit()

        answer = await self._refused(client, world, session_factory, shown=shown)

        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"] == {
            "code": "price_changed",
            "details": {
                "price_units": price,
                "shown_price_units": shown,
                "available_units": 500,
            },
        }

    @pytest.mark.usefixtures("german")
    async def test_a_negative_price(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        answer = await self._refused(client, world, session_factory, shown=-1)

        assert answer.status_code == 422, answer.text


class TestWhoseItIs:
    @pytest.mark.parametrize("method", ["GET", "POST"])
    @pytest.mark.parametrize("why", ["foreign", "deleted"])
    async def test_a_test_that_is_not_yours_or_not_there_is_the_same_404(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        method: str,
        why: str,
    ) -> None:
        ac, use_key = client
        if why == "foreign":
            use_key(routes._key(world.stranger, "prep"))
        else:
            async with session_factory() as session:
                document = await session.get(AuthoredDocument, german)
                assert document is not None
                document.deleted_at = func.now()
                await session.commit()
        params = {"language": "eng"} if method == "POST" else {}
        jobs = len(await routes._jobs(session_factory, german))

        answer = await ac.request(method, _path(german), params=params)
        missing = await ac.request(method, _path(uuid.uuid4()), params=params)

        assert (answer.status_code, answer.content) == (404, missing.content)
        assert len(await routes._jobs(session_factory, german)) == jobs

    @pytest.mark.parametrize("method", ["GET", "POST"])
    async def test_a_key_without_prep_and_another_material(
        self, client: Client, world: World, method: str
    ) -> None:
        ac, use_key = client
        params = {"language": "eng"} if method == "POST" else {}
        material = await ac.request(method, _path(world.material), params=params)
        use_key(routes._key(world.owner, "check"))
        no_scope = await ac.request(method, _path(world.test), params=params)

        assert no_scope.status_code == 403, no_scope.text
        assert material.status_code == 422, material.text
        assert material.json()["detail"]["code"] == "NOT_A_TEST_OBJECT"


@pytest.mark.usefixtures("charged")
class TestTheMoney:
    async def test_the_price_read_is_the_threshold(
        self, client: Client, german: uuid.UUID, world: World, session_factory: Factory
    ) -> None:
        price = _of(await _read(client, german), "eng")["price_units"]
        await _give(session_factory, world, price)

        ordered = await _order(client, german, shown=price)

        assert price == _PRICE
        assert ordered.status_code == 202, ordered.text

    async def test_it_is_the_most_charged_though_the_work_starts_dearer(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
        priced: Callable[[Decimal | None], None],
    ) -> None:
        """Ordered with exactly the price; the work starts in the peak hours and
        its fact, 90 units, is above the price and the reserve alike."""
        account = await _give(session_factory, world, _PRICE)
        assert (await _order(client, german, shown=_PRICE)).status_code == 202
        priced(_DEARER)

        await _run(session_factory, german, cost_usd=0.10)

        assert _of(await _read(client, german), "eng")["status"] == "ready"
        assert await _moved(session_factory, account) == {
            "reserve": _PRICE,
            "debit": _PRICE,
            "platform_covered": 90 - _PRICE,
        }
        # Once: the finished work and another press move nothing more.
        assert (await _order(client, german, shown=_PRICE)).status_code == 200
        assert (await _read(client, german))["available_units"] == 0

    async def test_the_reserve_is_no_more_than_the_price(
        self,
        client: Client,
        german: uuid.UUID,
        world: World,
        session_factory: Factory,
    ) -> None:
        """An author with units to spare: ``2E`` is 90, the price 54."""
        account = await _give(session_factory, world, 500)
        assert (await _order(client, german, shown=_PRICE)).status_code == 202

        await _run(session_factory, german, cost_usd=0.02)

        assert await _moved(session_factory, account) == {
            "reserve": _PRICE,
            "debit": 18,
            "reserve_release": _PRICE - 18,
        }

    async def test_a_larger_reserve_of_an_earlier_start_is_not_charged_whole(
        self, client: Client, german: uuid.UUID, world: World, session_factory: Factory
    ) -> None:
        """The price itself bounds the charge, not only the reserve it bounds."""
        account = await _give(session_factory, world, 500)
        assert (await _order(client, german, shown=_PRICE)).status_code == 202
        *_, ordered = await _references(session_factory, german)
        async with session_factory() as session:
            await ledger.reserve(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                action_key=preparation_key(german, str(ordered.id), "key_explanation"),
                account_id=account,
                units=90,
            )
            await session.commit()

        await _run(session_factory, german, cost_usd=0.10)

        assert (await _moved(session_factory, account))["debit"] == _PRICE

    async def test_a_failed_work_costs_nothing(
        self, client: Client, german: uuid.UUID, world: World, session_factory: Factory
    ) -> None:
        account = await _give(session_factory, world, 500)
        assert (await _order(client, german, shown=_PRICE)).status_code == 202

        await _run(session_factory, german, cost_usd=0.05, fails=True)

        body = await _read(client, german)
        assert _of(body, "eng") == {
            "language": "eng",
            "course_language": False,
            "status": "failed",
            "failure_code": None,
            "price_units": _PRICE,
        }
        assert body["available_units"] == 500
        assert "debit" not in await _moved(session_factory, account)

    async def test_an_author_with_credit_is_not_stopped(
        self, client: Client, german: uuid.UUID, world: World, session_factory: Factory
    ) -> None:
        await _give(session_factory, world, 0)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world.owner, actor="test-admin", credit_allowed=True
            )
            await session.commit()

        assert (await _order(client, german, shown=_PRICE)).status_code == 202


async def test_an_account_that_is_not_charged_orders_and_moves_nothing(
    client: Client,
    german: uuid.UUID,
    world: World,
    session_factory: Factory,
    priced: Callable[[Decimal | None], None],
) -> None:
    """No threshold and no comparison of prices; the work runs all the same."""
    account = await _give(session_factory, world, 0)

    ordered = await _order(client, german, shown=0)
    await _run(session_factory, german, cost_usd=0.05)

    assert ordered.status_code == 202, ordered.text
    assert _of(await _read(client, german), "eng")["status"] == "ready"
    assert await _moved(session_factory, account) == {}
    async with session_factory() as session:
        assert not await session.scalar(
            select(func.count(BillingReservation.id)).where(
                BillingReservation.account_id == account
            )
        )
        assert await session.scalar(
            select(func.count(Job.id)).where(
                Job.subject_id == german, Job.status == "complete"
            )
        )
