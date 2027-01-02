"""The money of a composition nobody finished, and the one that takes its place.

M-71, addendum 1. The author's buttons over HTTP on a live database, the queued
work run by the real task body with the model's place taken, charging on and the
prices real. No model is called.

Locks:

* the units a lost composition holds do not stop the author who asks again: an
  author with exactly the price presses the button, and is charged it once;
* the threshold, the body of the refusal and the section's reading count the
  same units;
* whoever is first — the lost work that came back or the new request — goes on
  alone: one list is stored, the charge is no more than the price of the last
  press, and no reserve is left.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.billing import admin, charging, funds, ledger
from course_supporter.billing.journal import BatchPosition
from course_supporter.billing.kinds import MovementKind
from course_supporter.cost_estimate.core import ActionKind
from course_supporter.cost_estimate.shadow import preparation_key
from course_supporter.homework import criteria_list_service
from course_supporter.homework.criteria_edit_service import (
    ComposeAction,
    CriteriaEditService,
    Left,
)
from course_supporter.homework.criteria_form import CriteriaComposition
from course_supporter.homework.criteria_list_service import (
    CLAIM_SILENCE_LIMIT,
    COMPOSITION_LOST_AFTER,
    DISPATCH_LIMIT,
    CriteriaListService,
    CriteriaUnavailable,
    UnavailableReason,
)
from course_supporter.llm.error_categories import LadderExhaustedError
from course_supporter.service_logging import job_scope
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES, JobRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    BillingReservation,
    ExternalServiceCall,
    Job,
    TaskCriteriaList,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests.integration import test_criteria_compose_again_db as one
from tests.integration import test_criteria_compose_worker_db as work
from tests.integration import test_criteria_lost_composition_db as lost
from tests.integration import test_criteria_routes_db as routes
from tests.integration import test_criteria_section_db as section

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client
queue = routes.queue

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]

_PRICE = 34  # P of the world's task while the models are cheap; twice that once dear
_DEAR_PRICE = 68
_FACT = work.FACT_UNITS  # what every composition here really costs: 36

_FIRST_AND_AGAIN = pytest.mark.parametrize("again", [False, True], ids=["first", "new"])


@pytest.fixture()
async def account(
    client: Client,
    world: World,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[uuid.UUID]:
    """The author's account, empty and charged; the models are cheap."""
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)
    work._the_models_are(monkeypatch, work._CHEAP)

    yield await routes._author_account(session_factory, world)

    async with session_factory() as session:
        jobs = select(Job.id).where(Job.tenant_id == world["owner_id"])
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id.in_(jobs))
        )
        await session.commit()


class _Model(work._PaidComposer):
    """Answers, or gives up, after what happens ``meanwhile``."""

    def __init__(
        self,
        session_factory: Factory,
        meanwhile: Callable[[], Awaitable[None]] | None = None,
        *,
        error: BaseException | None = None,
    ) -> None:
        super().__init__(session_factory, error=error)
        self._meanwhile = meanwhile

    async def compose(self, **kwargs: Any) -> CriteriaComposition:
        if self._meanwhile is not None:
            await self._meanwhile()
        return await super().compose(**kwargs)


async def _ready_to_ask(
    session_factory: Factory, task_id: uuid.UUID, *, again: bool
) -> None:
    """The task processed; to be composed ``again``, with a list in force."""
    if again:
        await lost._composed_yesterday(session_factory, task_id)
    else:
        await routes._processed(session_factory, task_id)


async def _ask(
    client: Client, task_id: uuid.UUID, *, again: bool, shown: int = _PRICE
) -> Response:
    return await client[0].post(
        routes._compose_path(task_id),
        params={"again": again, "shown_price_units": shown},
    )


async def _time_passes(
    session_factory: Factory, task_id: uuid.UUID, *, of_claim: bool = True
) -> None:
    """As much as a composition is known to be lost by: of its job, of its claim."""
    ago = func.now() - COMPOSITION_LOST_AFTER
    async with session_factory() as session:
        await session.execute(
            update(Job)
            .where(Job.subject_id == task_id, Job.status == "active")
            .values(started_at=ago, queued_at=ago)
        )
        if of_claim:
            await session.execute(
                update(TaskCriteriaList)
                .where(
                    TaskCriteriaList.authored_document_id == task_id,
                    TaskCriteriaList.state == "pending",
                )
                .values(claimed_at=ago)
            )
        await session.commit()


async def _lose(session_factory: Factory, queue: MagicMock, task_id: uuid.UUID) -> Job:
    """The worker is killed while the model answers, and the time passes."""
    killed = _Model(session_factory, error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await routes._run_the_work(session_factory, queue, task_id, killed)
    await _time_passes(session_factory, task_id)
    return await _in_flight(session_factory, task_id)


async def _in_flight(session_factory: Factory, task_id: uuid.UUID) -> Job:
    [job] = [
        job
        for job in await routes._composition_jobs(session_factory, task_id)
        if job.status in IN_FLIGHT_STATUSES
    ]
    return job


async def _money(session_factory: Factory, account: uuid.UUID) -> tuple[int, int, int]:
    """What the author has, what was charged, how many reserves are still held."""
    async with session_factory() as session:
        available = (await ledger.balance(session, account)).available
        charged = await session.scalar(
            select(func.coalesce(func.sum(BillingMovement.units), 0)).where(
                BillingMovement.account_id == account,
                BillingMovement.kind == MovementKind.DEBIT.value,
            )
        )
    return available, int(charged or 0), (await _reserves(session_factory, account))[0]


async def _reserves(session_factory: Factory, account: uuid.UUID) -> tuple[int, int]:
    """How many reserves of the account are held, and how many were released."""
    async with session_factory() as session:
        states = Counter(
            await session.scalars(
                select(BillingReservation.state).where(
                    BillingReservation.account_id == account
                )
            )
        )
    return states["active"], states["released"]


class TestTheAuthorAsksOnceMore:
    """The units in the reserve of a lost composition are the author's to spend."""

    @_FIRST_AND_AGAIN
    @pytest.mark.parametrize("units", [_PRICE, 2 * _PRICE - 1, 2 * _PRICE])
    async def test_the_button_works_and_is_charged_once(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        units: int,
        again: bool,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, units)
        await _ready_to_ask(session_factory, task_id, again=again)
        assert (await _ask(client, task_id, again=again)).status_code == 202
        await _lose(session_factory, queue, task_id)
        assert await _money(session_factory, account) == (units - _PRICE, 0, 1)

        asked = await _ask(client, task_id, again=again)

        assert asked.status_code == 202, asked.text
        # A first list takes the reserve over; a new list has a key of its own,
        # and the reserve of the lost one is free the moment it is closed.
        assert await _reserves(session_factory, account) == (
            (0, 1) if again else (1, 0)
        )
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (units - _PRICE, _PRICE, 0)

    @_FIRST_AND_AGAIN
    async def test_a_composition_the_workers_start_closed_is_a_lost_one_too(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        again: bool,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=again)
        await _ask(client, task_id, again=again)
        job = await _lose(session_factory, queue, task_id)
        async with session_factory() as session:
            await JobRepository(session).update_status(job.id, "failed")
            await session.commit()

        asked = await _ask(client, task_id, again=again)

        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)

    async def test_a_dearer_model_refuses_with_the_same_number_it_shows(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=False)
        await _ask(client, task_id, again=False)
        job = await _lose(session_factory, queue, task_id)
        work._the_models_are(monkeypatch, work._DEAR)

        read = await section._get(client, world["node"])
        asked = await _ask(client, task_id, again=False, shown=_DEAR_PRICE)

        assert asked.status_code == 402, asked.text
        assert asked.json()["detail"]["details"] == {
            "price_units": _DEAR_PRICE,
            "available_units": _PRICE,
            "missing_units": _DEAR_PRICE - _PRICE,
        }
        assert read["available_units"] == _PRICE
        # Refused, the request has touched neither the job nor its reserve.
        assert (await _in_flight(session_factory, task_id)).id == job.id
        assert await _reserves(session_factory, account) == (1, 0)

    async def test_an_author_with_credit_is_charged_the_fact(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, 100)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["owner_id"], actor="test-admin", credit_allowed=True
            )
            await session.commit()
        await _ready_to_ask(session_factory, task_id, again=True)
        await _ask(client, task_id, again=True)
        await _lose(session_factory, queue, task_id)

        assert (await _ask(client, task_id, again=True)).status_code == 202

        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (100 - _FACT, _FACT, 0)

    async def test_beside_kept_criteria_the_reserve_of_a_first_list_is_released(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
    ) -> None:
        """The new list there is an action of its own: the key of the lost first
        one would never be taken over."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=True)
        await one._new_text(session_factory, task_id, "9")
        await _ask(client, task_id, again=False)
        await _lose(session_factory, queue, task_id)
        assert (await client[0].post(one._keep_path(task_id))).status_code == 200

        asked = await _ask(client, task_id, again=True)

        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)


class TestASectionWithALostOne:
    """One of three was lost; the button of the section composes all three."""

    @pytest.mark.parametrize("scope", ["missing", "changed"])
    @pytest.mark.parametrize("short_of", [0, 1])
    async def test_its_units_are_in_the_sum(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        scope: str,
        short_of: int,
    ) -> None:
        node_id, tasks = await section._section(session_factory, world, tasks=3)
        if scope == "changed":
            for task_id in tasks:
                await section._listed(session_factory, task_id)
            await _older_lists(session_factory, tasks)
            await section._guide(session_factory, world, node_id)
        read = await section._get(client, node_id)
        price = read["tasks"][1]["compose_price_units"]
        assert read[scope] == {"count": 3, "price_units": 3 * price}
        units = 3 * price - short_of
        await routes._units(session_factory, account, units)
        again = scope == "changed"
        await _ask(client, tasks[1], again=again, shown=price)
        await _lose(session_factory, queue, tasks[1])
        assert (await _money(session_factory, account))[0] == units - price

        read = await section._get(client, node_id)
        asked = await section._post(client, node_id, scope, shown_price_units=3 * price)

        assert read[scope] == {"count": 3, "price_units": 3 * price}
        assert read["available_units"] == units
        if short_of:
            assert asked.status_code == 402, asked.text
            assert asked.json()["detail"]["details"] == {
                "price_units": 3 * price,
                "available_units": units,
                "missing_units": short_of,
            }
            return
        assert asked.status_code == 202, asked.text
        assert asked.json()["queued"] == section._ids(tasks)
        for task_id in tasks:
            await routes._run_the_work(
                session_factory, queue, task_id, _Model(session_factory)
            )
        charged = 3 * min(price, _FACT)
        assert await _money(session_factory, account) == (units - charged, charged, 0)


async def _older_lists(session_factory: Factory, tasks: list[uuid.UUID]) -> None:
    """Lists in force that are older than any request the test ages."""
    async with session_factory() as session:
        await session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.authored_document_id.in_(tasks))
            .values(created_at=func.now() - timedelta(days=1))
        )
        await session.commit()


async def _lists(
    session_factory: Factory, task_id: uuid.UUID
) -> list[tuple[str, bool]]:
    """The state of every list of the task, and whether it is the live one."""
    return [
        (row.state, row.deleted_at is None)
        for row in await one._lists(session_factory, task_id)
    ]


async def _processed_anew(
    client: Client, session_factory: Factory, task_id: uuid.UUID, *, new_text: bool
) -> None:
    """The author has the task processed again; its text comes out new, or the same."""
    retried = await client[0].post(
        f"/api/v1/documents/{task_id}/retry", params={"force": "true"}
    )
    assert retried.status_code == 200, retried.text
    async with session_factory() as session:
        before = (await session.get_one(AuthoredDocument, task_id)).content_hash
        await session.execute(
            update(Job)
            .where(Job.subject_id == task_id, Job.status.in_(IN_FLIGHT_STATUSES))
            .values(status="complete")
        )
        if new_text:
            await DocumentSummaryRepository(session).create(
                authored_document_id=task_id,
                title="The task, read anew",
                description=f"Another description than {before}.",
                main_concepts=[],
                secondary_concepts=[],
                content_char_count=54,
            )
        await session.commit()
    async with session_factory() as session:
        after = (await session.get_one(AuthoredDocument, task_id)).content_hash
    assert (before != after) is new_text


async def _held_keys(session_factory: Factory, account: uuid.UUID) -> set[str]:
    async with session_factory() as session:
        return set(
            await session.scalars(
                select(BillingReservation.action_key).where(
                    BillingReservation.account_id == account,
                    BillingReservation.state == "active",
                )
            )
        )


class TestEveryReserveNobodyStandsBehind:
    """M-75: of any version of the text, of a first list or of a new one."""

    @_FIRST_AND_AGAIN
    @pytest.mark.parametrize("new_text", [True, False], ids=["new_text", "same_text"])
    @pytest.mark.parametrize("units", [_PRICE, 2 * _PRICE - 1, 2 * _PRICE])
    async def test_the_task_was_processed_anew(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        units: int,
        new_text: bool,
        again: bool,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, units)
        await _ready_to_ask(session_factory, task_id, again=again)
        await _ask(client, task_id, again=again)
        await _lose(session_factory, queue, task_id)
        [left] = await _held_keys(session_factory, account)
        await _processed_anew(client, session_factory, task_id, new_text=new_text)
        assert await _money(session_factory, account) == (units - _PRICE, 0, 1)

        asked = await _ask(client, task_id, again=again)

        assert asked.status_code == 202, asked.text
        # Only a first list of the same text is charged by the same key.
        taken_over = not again and not new_text
        assert await _held_keys(session_factory, account) == (
            {left} if taken_over else set()
        )
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (units - _PRICE, _PRICE, 0)

    async def test_lost_twice_on_two_versions(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=False)
        for released in (0, 1):
            asked = await _ask(client, task_id, again=False)
            assert asked.status_code == 202, asked.text
            await _lose(session_factory, queue, task_id)
            assert await _reserves(session_factory, account) == (1, released)
            await _processed_anew(client, session_factory, task_id, new_text=True)

        asked = await _ask(client, task_id, again=False)

        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)
        assert await _reserves(session_factory, account) == (0, 2)

    async def test_closed_the_moment_before_it_reserves(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A closed job for a new list reserves by a key nobody will come back to:
        the next request frees it, though another was composed in between."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 2 * _PRICE)
        await _ready_to_ask(session_factory, task_id, again=True)
        await _ask(client, task_id, again=True)
        start = funds.preparation_started

        async def asked_once_more(*args: Any, **kwargs: Any) -> Any:
            monkeypatch.setattr(criteria_list_service, "preparation_started", start)
            await _time_passes(session_factory, task_id)
            assert (await _ask(client, task_id, again=True)).status_code == 202
            return await start(*args, **kwargs)

        monkeypatch.setattr(
            criteria_list_service, "preparation_started", asked_once_more
        )
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 1)

        asked = await _ask(client, task_id, again=True)

        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, 2 * _PRICE, 0)

    @_FIRST_AND_AGAIN
    async def test_a_live_work_keeps_its_own(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        again: bool,
    ) -> None:
        """While its model answers, its units are nobody else's to count on."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 2 * _PRICE - 1)
        await _ready_to_ask(session_factory, task_id, again=again)
        await _ask(client, task_id, again=again)
        seen: list[Any] = []

        async def look() -> None:
            seen.append(await _money(session_factory, account))
            async with session_factory() as session:
                seen.append(
                    await CriteriaEditService(session).compose_asked(
                        task_id, again=again
                    )
                )
            seen.append(await section._get(client, world["node"]))

        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory, look)
        )

        money, ask, read = seen
        assert money == (_PRICE - 1, 0, 1)
        assert (ask.action, ask.left) == (ComposeAction.UNDER_WAY, Left())
        assert read["available_units"] == _PRICE - 1
        assert await _money(session_factory, account) == (_PRICE - 1, _PRICE, 0)

    @pytest.mark.parametrize("new_text", [True, False], ids=["new_text", "same_text"])
    async def test_units_that_would_expire_with_the_release_are_not_counted(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
        new_text: bool,
    ) -> None:
        """Their batch has expired since: only who takes the reserve over, as a
        first list of the same text does, can still spend them."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=False)
        await _ask(client, task_id, again=False)
        await _lose(session_factory, queue, task_id)
        await _processed_anew(client, session_factory, task_id, new_text=new_text)
        monkeypatch.setattr(BatchPosition, "valid", lambda position, now: False)

        asked = await _ask(client, task_id, again=False)

        if new_text:
            assert asked.status_code == 402, asked.text
            assert asked.json()["detail"]["details"]["available_units"] == 0
            return
        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)

    async def test_another_preparation_of_the_task_keeps_its_own(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        account: uuid.UUID,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, 2 * _PRICE - 1)
        await _ready_to_ask(session_factory, task_id, again=False)
        key = preparation_key(task_id, "a-version", "key_explanation")
        async with session_factory() as session:
            await ledger.reserve(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                action_key=key,
                account_id=account,
                units=_PRICE,
            )
            await session.commit()

        asked = await _ask(client, task_id, again=False)

        assert asked.status_code == 402, asked.text
        assert asked.json()["detail"]["details"]["available_units"] == _PRICE - 1
        assert await _held_keys(session_factory, account) == {key}


class TestTheReadingPromisesNoMoreThanAButton:
    """M-75: the units a lost composition left are for the button that replaces it."""

    @pytest.mark.parametrize("lost_scope", ["missing", "changed"])
    async def test_the_smaller_of_the_two_numbers(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        lost_scope: str,
    ) -> None:
        """One task without criteria, one outdated; the author has for one list."""
        node_id, [missing, changed] = await section._section(
            session_factory, world, tasks=2
        )
        await section._listed(session_factory, changed)
        await _older_lists(session_factory, [changed])
        await section._guide(session_factory, world, node_id)
        read = await section._get(client, node_id)
        price = read["changed"]["price_units"]
        assert read["missing"] == read["changed"] == {"count": 1, "price_units": price}
        await routes._units(session_factory, account, price)
        lost_task = missing if lost_scope == "missing" else changed
        other = "changed" if lost_scope == "missing" else "missing"
        await _ask(client, lost_task, again=lost_scope == "changed", shown=price)
        await _lose(session_factory, queue, lost_task)

        read = await section._get(client, node_id)
        refused = await section._post(client, node_id, other, shown_price_units=price)
        asked = await section._post(
            client, node_id, lost_scope, shown_price_units=price
        )

        assert read["available_units"] == 0
        assert refused.status_code == 402, refused.text
        assert refused.json()["detail"]["details"] == {
            "price_units": price,
            "available_units": 0,
            "missing_units": price,
        }
        assert asked.status_code == 202, asked.text
        assert asked.json()["queued"] == [str(lost_task)]

    async def test_without_a_button_it_is_what_the_author_has(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
    ) -> None:
        """The list is not outdated: only the task's own button composes anew."""
        node_id, [task_id] = await section._section(session_factory, world, tasks=1)
        await section._listed(session_factory, task_id)
        await _older_lists(session_factory, [task_id])
        await routes._units(session_factory, account, 500)
        await _ask(client, task_id, again=True, shown=500)
        await _lose(session_factory, queue, task_id)
        available = (await _money(session_factory, account))[0]
        assert available < 500

        read = await section._get(client, node_id)

        assert read["missing"]["count"] == read["changed"]["count"] == 0
        assert read["available_units"] == available


class TestPaidForAndNotStored:
    """M-75: the worker was killed between the charge and the list."""

    @staticmethod
    async def _killed_after_the_charge(
        session_factory: Factory,
        queue: MagicMock,
        task_id: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def killed(*args: Any, **kwargs: Any) -> None:
            raise asyncio.CancelledError

        with monkeypatch.context() as patch:
            patch.setattr(TaskCriteriaListRepository, "mark_ready", killed)
            with pytest.raises(asyncio.CancelledError):
                await routes._run_the_work(
                    session_factory, queue, task_id, _Model(session_factory)
                )
        await _time_passes(session_factory, task_id)

    async def test_the_button_works_with_no_units_left(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_id = world["text_task"]
        await routes._units(session_factory, account, _PRICE)
        await _ready_to_ask(session_factory, task_id, again=False)
        await _ask(client, task_id, again=False)
        await self._killed_after_the_charge(
            session_factory, queue, task_id, monkeypatch
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)
        read = await client[0].get(f"/api/v1/documents/{task_id}/criteria")
        assert read.json()["status"] == "not_composed"
        assert read.json()["compose_price_units"] == _PRICE

        dearer = await _ask(client, task_id, again=False, shown=_PRICE - 1)
        asked = await _ask(client, task_id, again=False)

        # The price on the button is a price as before, and is agreed to as before.
        assert dearer.status_code == 409, dearer.text
        assert asked.status_code == 202, asked.text
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (0, _PRICE, 0)
        assert await _lists(session_factory, task_id) == [("ready", True)]

        # A new list is an action of its own: what was paid is not paid for it.
        anew = await _ask(client, task_id, again=True)
        assert anew.status_code == 402, anew.text

    async def test_in_a_section_only_the_others_are_asked_for(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node_id, [paid, other] = await section._section(session_factory, world, tasks=2)
        price = (await section._get(client, node_id))["tasks"][0]["compose_price_units"]
        await routes._units(session_factory, account, price)
        await _ask(client, paid, again=False, shown=price)
        await self._killed_after_the_charge(session_factory, queue, paid, monkeypatch)
        left, charged, _ = await _money(session_factory, account)

        refused = await section._post(
            client, node_id, "missing", shown_price_units=2 * price
        )
        await routes._units(session_factory, account, price - left)
        asked = await section._post(
            client, node_id, "missing", shown_price_units=2 * price
        )

        assert refused.status_code == 402, refused.text
        assert refused.json()["detail"]["details"] == {
            "price_units": price,
            "available_units": left,
            "missing_units": price - left,
        }
        assert asked.status_code == 202, asked.text
        assert asked.json()["price_units"] == 2 * price
        assert asked.json()["queued"] == section._ids([paid, other])
        for task_id in (paid, other):
            await routes._run_the_work(
                session_factory, queue, task_id, _Model(session_factory)
            )
        assert await _money(session_factory, account) == (
            price - charged,
            2 * charged,
            0,
        )


class TestALostOneThatCameBack:
    """The queue handed it over again, or its worker was only stuck."""

    @pytest.mark.parametrize("button", ["task", "section"])
    @pytest.mark.parametrize("way", ["claim", "start"])
    async def test_back_before_the_press_it_goes_on_alone(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
        way: str,
        button: str,
    ) -> None:
        """Lost when the request read it, at work when the request locks its row."""
        node_id, [task_id] = await section._section(session_factory, world, tasks=1)
        await routes._units(session_factory, account, 500)
        await _ask(client, task_id, again=False)
        if way == "claim":
            job = await _lose(session_factory, queue, task_id)
            claim = update(TaskCriteriaList).where(
                TaskCriteriaList.authored_document_id == task_id
            )
            back = claim.values(claimed_at=func.now())
            async with session_factory() as session:
                # Within its time: only its silent claim says it is lost.
                await session.execute(
                    update(Job)
                    .where(Job.id == job.id)
                    .values(started_at=func.now() - 3 * CLAIM_SILENCE_LIMIT)
                )
                await session.execute(
                    claim.values(claimed_at=func.now() - CLAIM_SILENCE_LIMIT)
                )
                await session.commit()
        else:
            job = await _in_flight(session_factory, task_id)
            async with session_factory() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == job.id)
                    .values(arq_job_id=None, queued_at=func.now() - DISPATCH_LIMIT)
                )
                await session.commit()
            back = (
                update(Job)
                .where(Job.id == job.id)
                .values(status="active", started_at=func.now())
            )
        read = await section._get(client, node_id)
        assert read["tasks"][0]["reason_code"] == "models_unavailable"
        close_lost = CriteriaEditService.close_lost

        async def after_it_came_back(
            service: CriteriaEditService, document_id: uuid.UUID, left: Left
        ) -> bool:
            async with session_factory() as session:
                await session.execute(back)
                await session.commit()
            return await close_lost(service, document_id, left)

        monkeypatch.setattr(CriteriaEditService, "close_lost", after_it_came_back)
        queue.enqueue_job.reset_mock()
        held = await _money(session_factory, account)

        if button == "task":
            asked = await _ask(client, task_id, again=False)
            assert asked.json()["status"] == "composing"
        else:
            asked = await section._post(client, node_id, "missing")
            assert asked.json()["queued"] == []
            assert asked.json()["skipped"] == [
                {"document_id": str(task_id), "reason": "composing"}
            ]

        assert asked.status_code == 202, asked.text
        queue.enqueue_job.assert_not_awaited()
        assert (await _in_flight(session_factory, task_id)).id == job.id
        assert await _money(session_factory, account) == held

    @_FIRST_AND_AGAIN
    @pytest.mark.parametrize("answers", [True, False], ids=["answers", "gives_up"])
    async def test_closed_while_its_model_answers_it_leaves_all_to_the_new_one(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
        again: bool,
        answers: bool,
    ) -> None:
        """Asked for at 68, asked for once more at 34: the author is charged 34."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=again)
        work._the_models_are(monkeypatch, work._DEAR)
        await _ask(client, task_id, again=again, shown=_DEAR_PRICE)
        claim = TaskCriteriaListRepository.claim

        async def claimed_long_ago(
            repo: TaskCriteriaListRepository, **version: Any
        ) -> TaskCriteriaList | None:
            """Silent, and still the claimer's: it could write by it."""
            row = await claim(repo, **version)
            if row is not None:
                row.claimed_at -= COMPOSITION_LOST_AFTER
            return row

        monkeypatch.setattr(TaskCriteriaListRepository, "claim", claimed_long_ago)

        async def asked_once_more() -> None:
            monkeypatch.setattr(TaskCriteriaListRepository, "claim", claim)
            await _time_passes(session_factory, task_id, of_claim=False)
            work._the_models_are(monkeypatch, work._CHEAP)
            assert (await _ask(client, task_id, again=again)).status_code == 202

        stuck = _Model(
            session_factory,
            asked_once_more,
            error=None if answers else LadderExhaustedError("criteria", []),
        )
        closed = await routes._run_the_work(session_factory, queue, task_id, stuck)

        assert (closed.status, closed.error_category) == ("failed", None)
        # A silent claim is left to the new one, whatever its model said.
        before = [("ready" if again else "pending", True)]
        assert await _lists(session_factory, task_id) == before
        assert (await _money(session_factory, account))[1] == 0

        done = await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )

        assert done.status == "complete"
        assert sum(live for _, live in await _lists(session_factory, task_id)) == 1
        assert await _money(session_factory, account) == (500 - _PRICE, _PRICE, 0)

    @_FIRST_AND_AGAIN
    async def test_the_charge_and_the_list_are_one_step_to_the_request(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
        again: bool,
    ) -> None:
        """Paid for and not stored yet, a job cannot be closed: the request that
        took it for lost waits, and finds it done."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=again)
        await _ask(client, task_id, again=again)
        job = await _in_flight(session_factory, task_id)
        ended = funds.preparation_ended
        requests: list[asyncio.Task[bool]] = []

        async def close() -> bool:
            async with session_factory() as session:
                return await CriteriaEditService(session).close_lost(
                    task_id, Left(job_id=job.id)
                )

        async def then_asked(*args: Any, **kwargs: Any) -> None:
            await ended(*args, **kwargs)
            requests.append(asyncio.create_task(close()))
            await asyncio.sleep(0.3)
            assert not requests[0].done()

        async def late() -> None:
            await _time_passes(session_factory, task_id, of_claim=False)

        monkeypatch.setattr(criteria_list_service, "preparation_ended", then_asked)
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory, late)
        )

        assert await requests[0] is False
        assert (await _lists(session_factory, task_id))[-1] == ("ready", True)
        assert await _money(session_factory, account) == (500 - _PRICE, _PRICE, 0)

    @_FIRST_AND_AGAIN
    async def test_closed_before_it_calls_the_model_it_calls_none(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
        again: bool,
    ) -> None:
        """Started, it has read the task; the request comes before its first step."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=again)
        work._the_models_are(monkeypatch, work._DEAR)
        await _ask(client, task_id, again=again, shown=_DEAR_PRICE)
        read = CriteriaListService._read

        async def then_asked_once_more(
            service: CriteriaListService, session: AsyncSession, document_id: uuid.UUID
        ) -> Any:
            snapshot = await read(service, session, document_id)
            monkeypatch.setattr(CriteriaListService, "_read", read)
            # By its own deadline, counted already, it would still call the model.
            await _time_passes(session_factory, task_id)
            work._the_models_are(monkeypatch, work._CHEAP)
            assert (await _ask(client, task_id, again=again)).status_code == 202
            return snapshot

        monkeypatch.setattr(CriteriaListService, "_read", then_asked_once_more)
        back = _Model(session_factory)
        closed = await routes._run_the_work(session_factory, queue, task_id, back)

        assert (closed.status, back.calls) == ("failed", 0)
        # The queue hands it over once more: a job at rest is not run at all.
        await routes._run_the_job(session_factory, queue, closed.id, task_id, back)
        assert back.calls == 0
        model = _Model(session_factory)
        await routes._run_the_work(session_factory, queue, task_id, model)
        assert model.calls == 1
        assert await _money(session_factory, account) == (500 - _PRICE, _PRICE, 0)

    async def test_waiting_for_its_own_silent_claim_it_does_not_take_it_over(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The test of the acceptance M-73: the queue handed the job over while
        its claim was still fresh, and the claim fell silent under its eyes."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=False)
        work._the_models_are(monkeypatch, work._DEAR)
        await _ask(client, task_id, again=False, shown=_DEAR_PRICE)
        killed = _Model(session_factory, error=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await routes._run_the_work(session_factory, queue, task_id, killed)
        polls = asyncio.Event()
        wake = asyncio.Event()
        real = asyncio.sleep

        async def sleep(seconds: float, *args: Any) -> None:
            if seconds < 5:  # not the poll of the claim
                return await real(seconds, *args)
            polls.set()
            await wake.wait()

        monkeypatch.setattr(asyncio, "sleep", sleep)
        back = _Model(session_factory)
        old = asyncio.create_task(
            routes._run_the_work(session_factory, queue, task_id, back)
        )
        await asyncio.wait_for(polls.wait(), 20)
        await _time_passes(session_factory, task_id)
        work._the_models_are(monkeypatch, work._CHEAP)
        assert (await _ask(client, task_id, again=False)).status_code == 202

        wake.set()
        await old

        assert back.calls == 0
        assert (await _money(session_factory, account))[1] == 0
        await routes._run_the_work(
            session_factory, queue, task_id, _Model(session_factory)
        )
        assert await _money(session_factory, account) == (500 - _PRICE, _PRICE, 0)

    async def test_it_waits_for_the_lock_of_the_request_and_then_stops(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        queue: MagicMock,
        account: uuid.UUID,
    ) -> None:
        """Both at once: the request holds the row, and has not decided yet."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=False)
        await _ask(client, task_id, again=False)
        job = await _lose(session_factory, queue, task_id)
        service = CriteriaListService(session_factory, _Model(session_factory))

        async with session_factory() as session:
            assert await CriteriaEditService(session).close_lost(
                task_id, Left(job_id=job.id)
            )
            back = asyncio.create_task(service.get_or_compose(task_id, job_id=job.id))
            await asyncio.sleep(0.5)
            assert not back.done()
            await session.commit()

        outcome = await asyncio.wait_for(back, 20)
        assert outcome == CriteriaUnavailable(UnavailableReason.SUPERSEDED)

    async def test_the_claim_of_a_closed_job_is_not_kept_alive(
        self,
        client: Client,
        world: World,
        session_factory: Factory,
        account: uuid.UUID,
    ) -> None:
        """Or the new one would wait for it instead of taking it over."""
        task_id = world["text_task"]
        await routes._units(session_factory, account, 500)
        await _ready_to_ask(session_factory, task_id, again=False)
        await _ask(client, task_id, again=False)
        job = await _in_flight(session_factory, task_id)
        beats: list[Any] = []

        async def heard() -> Any:
            await asyncio.sleep(0.3)
            async with session_factory() as session:
                row = await TaskCriteriaListRepository(session).get_live(task_id)
            assert row is not None
            return row.claimed_at

        async def closed() -> None:
            beats.extend([await heard(), await heard()])
            async with session_factory() as session:
                await JobRepository(session).update_status(job.id, "failed")
                await session.commit()
            await asyncio.sleep(0.1)  # a beat already begun
            beats.extend([await heard(), await heard()])

        service = CriteriaListService(
            session_factory,
            _Model(session_factory, closed),
            heartbeat_interval=timedelta(milliseconds=50),
        )
        with job_scope(job.id):
            outcome = await service.get_or_compose(task_id, job_id=job.id)

        assert outcome == CriteriaUnavailable(UnavailableReason.SUPERSEDED)
        assert beats[0] < beats[1] <= beats[2] == beats[3]
