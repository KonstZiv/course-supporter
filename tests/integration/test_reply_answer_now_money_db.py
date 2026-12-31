"""The money of an answer given at once, by the journal of the units (M-74).

Every sum is read from the tables: the debits and the reserves of
``reply_answer``, and what the account has left. The price is the one the
button shows; what the answer costs is the router double's. K = 900 and the
margin are the shipped ones (``config/cost_estimate.yaml``).

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing import admin, charging, ledger, reply_answers
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.costs import build_cost_report
from course_supporter.billing.earnings import build_earnings
from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.kinds import (
    ActionKind,
    MovementKind,
    ReservationState,
    RuleScope,
)
from course_supporter.billing.partner_report import partner_report
from course_supporter.billing.periodic import BILLING_STALE_RESERVES
from course_supporter.billing.spending import author_spending
from course_supporter.billing.students_money import students_money
from course_supporter.config import get_settings
from course_supporter.homework.path_config import REPLY_ANSWER_STAGE
from course_supporter.periodic.runner import TaskContext
from course_supporter.storage.orm import (
    BillingMovement,
    BillingReservation,
    HomeworkSubmission,
    Job,
)
from course_supporter.storage.reply_answer_jobs import LOST_ACTIVE_AFTER
from course_supporter.student_deletion.service import _student_job_ids
from tests._helpers.answer_now import (
    AnswerWorld,
    AtOnceRouter,
    Killed,
    comments_of,
    door,
    make_answer_world,
)
from tests.integration.test_attempt_dedup_db import (
    _CHANGED,
    _UTF8_LF,
    _NoModelRouter,
)

pytestmark = pytest.mark.requires_db

_QUESTION = "Чому c3 не виконано? Докстрінг у рядку 1 є."
_CHEAP = 0.0012
_DEAR = 0.05


@pytest.fixture(autouse=True)
def _switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "reply_answers_enabled", True)
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> AsyncGenerator[AnswerWorld]:
    async with make_answer_world(session_factory, tmp_path) as made:
        yield made


@pytest.fixture()
async def client(world: AnswerWorld) -> AsyncGenerator[AsyncClient]:
    async with door(world) as http:
        yield http


class _Purse:
    """One account and what the journal says of its answers."""

    def __init__(self, world: AnswerWorld, account_id: uuid.UUID) -> None:
        self._world = world
        self.account_id = account_id

    @classmethod
    async def of_the_student(cls, world: AnswerWorld, units: int = 0) -> _Purse:
        async with world.sessions() as session:
            account = await get_or_create_student_account(
                session, tenant_id=world.tenant_id, student_id=world.student_id
            )
            await session.commit()
        purse = cls(world, account.id)
        await purse.buy(units)
        return purse

    @classmethod
    async def of_the_author(cls, world: AnswerWorld, units: int = 0) -> _Purse:
        async with world.sessions() as session:
            account = await get_or_create_author_account(
                session, tenant_id=world.tenant_id
            )
            await session.commit()
        purse = cls(world, account.id)
        await purse.buy(units)
        return purse

    async def buy(self, units: int) -> None:
        if not units:
            return
        async with self._world.sessions() as session:
            await ledger.credit_purchase(
                session,
                account_id=self.account_id,
                units=units,
                amount_paid_minor=500,
                currency="EUR",
                provider="fake",
            )
            await session.commit()

    async def available(self) -> int:
        async with self._world.sessions() as session:
            return await charging.available_units(session, self.account_id)

    async def charged(self) -> list[int]:
        """The units of each answer charged, the earliest first."""
        async with self._world.sessions() as session:
            rows = await session.execute(
                select(func.sum(BillingMovement.units))
                .where(
                    BillingMovement.account_id == self.account_id,
                    BillingMovement.kind == MovementKind.DEBIT.value,
                    BillingMovement.action_kind == ActionKind.REPLY_ANSWER.value,
                )
                .group_by(BillingMovement.action_key)
                .order_by(func.min(BillingMovement.created_at))
            )
            return [int(units) for (units,) in rows]

    async def held(self) -> list[int]:
        """The units of every reserve still active."""
        async with self._world.sessions() as session:
            return list(
                await session.scalars(
                    select(BillingReservation.units).where(
                        BillingReservation.account_id == self.account_id,
                        BillingReservation.state == ReservationState.ACTIVE.value,
                    )
                )
            )


async def _asked(
    world: AnswerWorld, client: AsyncClient
) -> tuple[uuid.UUID, uuid.UUID, dict[str, Any]]:
    """A review, a question to it and the button beside it."""
    first = await world.review(_UTF8_LF)
    reply = await world.reply(client, first, "c3", _QUESTION)
    return first, reply, (await world.threads(client, first))["answer_now"]


def _units(usd: float) -> int:
    """The units of a real cost, the safety check's 0.0005 included."""
    return charging.fact_of(Decimal(str(usd)) + Decimal("0.0005"))


async def _the_scheduler(world: AnswerWorld) -> None:
    """The scheduler's task that returns the units of actions that are over."""
    await BILLING_STALE_RESERVES.body(
        TaskContext(
            task_name="billing_stale_reserves",
            session_factory=world.sessions,
            settings=get_settings(),
            now=datetime.now(UTC),
            dry_run=False,
        )
    )


# ── The student pays ────────────────────────────────────────────────────────


class TestTheCharge:
    async def test_the_cost_when_it_is_below_the_price(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        assert button["price_units"] > _units(_CHEAP) > 0
        assert (button["available"], button["charging_enabled"]) == (True, True)
        assert button["available_units"] == 500

        await world.press(client, first, reply)
        assert await purse.held() == [button["price_units"]]
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_CHEAP))

        assert await purse.charged() == [_units(_CHEAP)]
        assert await purse.held() == []
        assert await purse.available() == 500 - _units(_CHEAP)

    async def test_no_more_than_the_price_when_the_cost_is_above(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        assert _units(_DEAR) > button["price_units"]

        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))

        assert await purse.charged() == [button["price_units"]]
        assert await purse.held() == []
        assert await purse.available() == 500 - button["price_units"]

    async def test_the_price_agreed_bounds_the_charge_whatever_was_reserved(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The reserve is never above the price; the bound does not lean on it."""
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        await world.press(client, first, reply)
        agreed = button["price_units"] - 1
        async with world.sessions() as session:
            job = await session.get(Job, world.sent[-1][0])
            assert job is not None and job.input_params is not None
            job.input_params = {**job.input_params, "price_units": agreed}
            await session.commit()

        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))

        assert await purse.charged() == [agreed]
        assert (await purse.held(), await purse.available()) == ([], 500 - agreed)

    async def test_with_exactly_the_price(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world)
        first, reply, button = await _asked(world, client)
        await purse.buy(button["price_units"])

        assert (await world.press(client, first, reply)).status_code == 202
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))

        assert await purse.charged() == [button["price_units"]]
        assert (await purse.available(), await purse.held()) == (0, [])

    async def test_with_a_unit_less(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world)
        first, reply, button = await _asked(world, client)
        price = button["price_units"]
        await purse.buy(price - 1)

        refused = await world.press(client, first, reply)

        assert refused.status_code == 402
        detail = refused.json()["detail"]
        assert detail["code"] == "insufficient_units"
        assert detail["details"]["price_units"] == price
        assert detail["details"]["available_units"] == price - 1
        assert detail["details"]["missing_units"] == 1
        assert world.sent == [] and await world.jobs(reply) == []
        assert await purse.held() == []
        # The reply waits for the next check, as before the button.
        assert await world.state(client, first, reply) == "none"

    @pytest.mark.parametrize("shown", ["less", "nothing"])
    async def test_a_price_that_is_not_the_one_shown(
        self, world: AnswerWorld, client: AsyncClient, shown: str
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        price = button["price_units"]
        url = f"/api/v1/portal/submissions/{first}/comments/{reply}/answer"
        params = {"shown_price_units": price - 1} if shown == "less" else {}

        refused = await client.post(url, params=params)

        assert refused.status_code == 409
        assert refused.json()["detail"] == {
            "code": "price_changed",
            "details": {
                "price_units": price,
                "shown_price_units": price - 1 if shown == "less" else None,
                "available_units": 500,
            },
        }
        assert world.sent == [] and await purse.held() == []
        assert await world.state(client, first, reply) == "none"

    async def test_a_price_that_cannot_be_told(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)

        def _no_catalog() -> Any:
            raise RuntimeError("the price list is broken")

        monkeypatch.setattr(reply_answers, "load_catalog", _no_catalog)
        button = (await world.threads(client, first))["answer_now"]
        assert (button["available"], button["price_units"]) == (False, None)
        refused = await world.press(client, first, reply, shown=100)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "price_changed"
        assert world.sent == [] and await purse.held() == []

    async def test_a_dearer_price_shown_charges_todays(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        await world.press(client, first, reply, shown=button["price_units"] + 50)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))
        assert await purse.charged() == [button["price_units"]]


# ── No answer, no charge ────────────────────────────────────────────────────


class TestNoAnswerNoCharge:
    async def test_no_model_answered(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, fails=True))

        assert await world.state(client, first, reply) == "failed"
        assert (await purse.charged(), await purse.held()) == ([], [])
        assert await purse.available() == 500

        # Asked again: one answer, one charge — of the second run alone.
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=0.0019))
        assert await purse.charged() == [charging.fact_of(Decimal("0.0019"))]
        assert await purse.held() == []

    async def test_the_queue_took_no_job(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)
        world.queue_fails_with = ConnectionError("redis is away")
        assert (await world.press(client, first, reply)).status_code == 503
        assert (await purse.available(), await purse.held()) == (500, [])

    async def test_a_killed_worker_and_the_press_after_it(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        await self._killed(world, client, first, reply)
        assert await purse.held() == [button["price_units"]]

        await world.press(client, first, reply)
        assert await purse.held() == [button["price_units"]], "the old one is released"
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))
        assert await purse.charged() == [button["price_units"]]
        assert await purse.held() == []

    async def test_with_units_for_one_answer_it_may_be_asked_again(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The lost answer's own units pay for the next one."""
        purse = await _Purse.of_the_student(world)
        first, reply, button = await _asked(world, client)
        price = button["price_units"]
        await purse.buy(price)
        await self._killed(world, client, first, reply)
        assert await purse.available() == 0

        # Refused for its price, the press still returns what the lost job held.
        refused = await world.press(client, first, reply, shown=price - 1)
        assert refused.status_code == 409
        assert (await purse.available(), await purse.held()) == (price, [])

        assert (await world.press(client, first, reply)).status_code == 202
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))
        assert await purse.charged() == [price]

    async def test_a_lost_job_nobody_replaced_writes_nothing_when_it_comes_back(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """Its units are back already: an answer would be given for nothing."""
        purse = await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)
        await world.press(client, first, reply)

        async def _lost() -> None:
            async with world.sessions() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == world.sent[-1][0])
                    .values(started_at=Job.started_at - LOST_ACTIVE_AFTER)
                )
                await session.commit()
            await _the_scheduler(world)

        await world.run(world.sent[-1], AtOnceRouter(world.sessions, meanwhile=_lost))

        assert await world.state(client, first, reply) == "failed"
        assert len(comments_of(await world.threads(client, first))) == 1
        assert (await purse.charged(), await purse.available()) == ([], 500)

    async def test_a_killed_worker_and_nobody_pressed_again(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The scheduler returns the units within minutes, not in a day."""
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        await world.press(client, first, reply)
        await _the_scheduler(world)
        assert await purse.held() == [button["price_units"]], "it is being answered"

        await self._killed(world, client, first, reply, pressed=True)
        await _the_scheduler(world)
        assert (await purse.available(), await purse.held()) == (500, [])
        assert await world.state(client, first, reply) == "failed"

    @staticmethod
    async def _killed(
        world: AnswerWorld,
        client: AsyncClient,
        first: uuid.UUID,
        reply: uuid.UUID,
        *,
        pressed: bool = False,
    ) -> None:
        if not pressed:
            await world.press(client, first, reply)
        with pytest.raises(Killed):
            await world.run(
                world.sent[-1],
                AtOnceRouter(world.sessions, killed_at=REPLY_ANSWER_STAGE),
            )
        async with world.sessions() as session:
            await session.execute(
                update(Job)
                .where(Job.id == world.sent[-1][0])
                .values(started_at=Job.started_at - LOST_ACTIVE_AFTER)
            )
            await session.commit()

    @pytest.mark.parametrize("second", ["done", "waiting"])
    async def test_a_lost_job_that_came_back_charges_nothing(
        self, world: AnswerWorld, client: AsyncClient, second: str
    ) -> None:
        """Whether the job that replaced it has answered already or not yet."""
        purse = await _Purse.of_the_student(world, 500)
        first, reply, button = await _asked(world, client)
        await world.press(client, first, reply)
        hung = world.sent[-1]
        dear = AtOnceRouter(world.sessions, cost=_DEAR)

        async def _pressed_again() -> None:
            async with world.sessions() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == hung[0])
                    .values(started_at=Job.started_at - LOST_ACTIVE_AFTER)
                )
                await session.commit()
            assert (await world.press(client, first, reply)).status_code == 202
            if second == "done":
                await world.run(world.sent[-1], dear)

        await world.run(hung, AtOnceRouter(world.sessions, meanwhile=_pressed_again))
        if second == "waiting":
            assert await world.state(client, first, reply) == "answering"
            assert await purse.charged() == []
            await world.run(world.sent[-1], dear)
        assert await world.state(client, first, reply) == "answered"
        assert await purse.charged() == [button["price_units"]]
        assert await purse.held() == []


# ── Somebody else pays, or nobody ───────────────────────────────────────────


class TestTheAuthorPays:
    @pytest.fixture(autouse=True)
    async def _rule(self, world: AnswerWorld) -> None:
        async with world.sessions() as session:
            await admin.create_payment_rule(
                session,
                actor="test-admin",
                tenant_id=world.tenant_id,
                scope=RuleScope.COURSE,
                action_kind=ActionKind.REVIEW,
                course_node_id=world.raw["node_id"],
            )
            await session.commit()

    async def test_who_pays_for_the_reviews_pays_for_the_answer(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        author = await _Purse.of_the_author(world, 500)
        student = await _Purse.of_the_student(world)
        first, reply, button = await _asked(world, client)
        # Neither the price nor the author's units are the student's to see.
        assert (button["available"], button["price_units"]) == (True, None)
        assert button["available_units"] is None

        assert (await world.press(client, first, reply)).status_code == 202
        [held] = await author.held()
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))

        assert await author.charged() == [held]
        assert await author.held() == [] and await student.charged() == []

    async def test_an_author_without_units(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        await _Purse.of_the_author(world, 1)
        first, reply, _ = await _asked(world, client)
        refused = await world.press(client, first, reply)
        assert refused.status_code == 402
        details = refused.json()["detail"]["details"]
        assert details["price_units"] is None and details["available_units"] is None

    async def test_the_answer_has_no_rule_of_its_own(self, world: AnswerWorld) -> None:
        async with world.sessions() as session:
            with pytest.raises(BillingInvalidError, match="review rule"):
                await admin.create_payment_rule(
                    session,
                    actor="test-admin",
                    tenant_id=world.tenant_id,
                    scope=RuleScope.STUDENT,
                    action_kind=ActionKind.REPLY_ANSWER,
                    student_id=world.student_id,
                )


class TestNobodyIsCharged:
    async def test_with_charging_off(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)
        purse = await _Purse.of_the_student(world, 3)
        first, reply, button = await _asked(world, client)
        assert (button["available"], button["charging_enabled"]) == (True, False)

        assert (await world.press(client, first, reply)).status_code == 202
        assert await purse.held() == []
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))

        assert await world.state(client, first, reply) == "answered"
        assert (await purse.charged(), await purse.available()) == ([], 3)

    async def test_the_free_answers_of_a_review_and_the_one_after(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(get_settings(), "reply_answers_free_per_review", 1)
        purse = await _Purse.of_the_student(world)
        first, reply, button = await _asked(world, client)
        assert (button["available"], button["free_left"]) == (True, 1)

        # Free: no price need be shown and no units are needed.
        url = f"/api/v1/portal/submissions/{first}/comments/{reply}/answer"
        assert (await client.post(url)).status_code == 202
        # While it is made, it is taken.
        assert (await world.threads(client, first))["answer_now"]["free_left"] == 0
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_DEAR))
        assert (await purse.charged(), await purse.held()) == ([], [])

        more = await world.reply(client, first, "c2", _QUESTION)
        assert (await world.press(client, first, more)).status_code == 402
        await purse.buy(500)
        await world.press(client, first, more)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_CHEAP))
        assert await purse.charged() == [_units(_CHEAP)]

    async def test_the_same_work_sent_again_brings_no_new_free_answers(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A free copy shows the same review: its answers are counted with it."""
        monkeypatch.setattr(get_settings(), "reply_answers_free_per_review", 1)
        monkeypatch.setattr(get_settings(), "reply_answers_max_per_review", 2)
        await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))

        copy = await world.review(_UTF8_LF, router=_NoModelRouter())
        assert (await world.threads(client, copy))["answer_now"]["free_left"] == 0
        more = await world.reply(client, copy, "c3", _QUESTION)
        assert (await world.press(client, copy, more)).status_code == 202
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))

        again = await world.review(_UTF8_LF, router=_NoModelRouter())
        assert (await world.threads(client, again))["answer_now"]["available"] is False

        # Another work is another review.
        changed = await world.review(_CHANGED)
        assert (await world.threads(client, changed))["answer_now"]["free_left"] == 1

    async def test_a_free_answer_that_failed_is_free_again(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(get_settings(), "reply_answers_free_per_review", 1)
        purse = await _Purse.of_the_student(world)
        first, reply, _ = await _asked(world, client)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, fails=True))
        assert (await world.threads(client, first))["answer_now"]["free_left"] == 1
        assert (await world.press(client, first, reply)).status_code == 202
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        assert await purse.charged() == []


# ── The reports ─────────────────────────────────────────────────────────────


class TestTheReportsCountIt:
    """Its units, money and dollars, with its course and task; not as a review.

    The reviews of this world are paid by nobody (their funds port is a double),
    so every unit in the reports is the answer's.
    """

    async def test_where_the_student_pays(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        await _Purse.of_the_student(world, 500)
        first, reply, _ = await _asked(world, client)
        today = datetime.now(UTC).date()
        month = today.replace(day=1)

        async def _dollars() -> tuple[Decimal, Decimal, Decimal]:
            """The student's, the author's reviews' and the task's in the report."""
            async with world.sessions() as session:
                both = await build_cost_report(
                    session, from_date=today, to_date=today, tenant_id=world.tenant_id
                )
                tasks = await build_cost_report(
                    session,
                    from_date=today,
                    to_date=today,
                    tenant_id=world.tenant_id,
                    by="task",
                )
            return (
                both.students_total.spend.exact_usd,
                both.authors_total.review.known_usd,
                tasks.tasks_total.spend.exact_usd,
            )

        before = await _dollars()
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_CHEAP))
        after = await _dollars()
        units, usd = _units(_CHEAP), Decimal(str(_CHEAP)) + Decimal("0.0005")

        assert [a - b for a, b in zip(after, before, strict=True)] == [usd] * 3
        async with world.sessions() as session:
            both = await build_cost_report(
                session, from_date=today, to_date=today, tenant_id=world.tenant_id
            )
            by_task = await build_cost_report(
                session,
                from_date=today,
                to_date=today,
                tenant_id=world.tenant_id,
                by="task",
            )
            money = await students_money(
                session, tenant_id=world.tenant_id, from_date=today, to_date=today
            )
            partner = await partner_report(
                session, tenant_id=world.tenant_id, month=month
            )
            earned = await build_earnings(
                session, months=[month], tenant_id=world.tenant_id
            )

        [student] = both.students
        assert student.units.students_units == units
        assert both.authors_total.units.students_units == units
        assert both.authors_total.other.known_usd == 0
        assert both.authors_total.reviews.count == 0
        [task] = by_task.tasks
        assert task.authored_document_id == world.raw["doc_id"]
        assert (task.units.students_units, task.reviews.count) == (units, 0)

        [course] = money.courses
        assert course.course_node_id == world.raw["node_id"]
        assert (course.figures.units, course.figures.reviews) == (units, 0)
        assert money.unlinked.units == 0

        [partners_course] = partner.courses
        [partners_task] = partners_course.tasks
        assert partners_task.authored_document_id == world.raw["doc_id"]
        assert partners_task.figures.reviews == 0
        assert partners_task.figures.model_cost_usd == usd
        assert partners_task.figures.unknown_cost_calls == 0
        [line] = partner.totals.money
        assert line.currency == "EUR"
        # 500 units were bought for 500 minor units.
        assert line.gross_minor == units

        [school] = earned.months[0].schools
        assert [c.course_node_id for c in school.courses] == [world.raw["node_id"]]
        assert school.courses[0].figures.paid_units == units
        [row] = school.students
        assert (row.student_id, row.figures.paid_units) == (world.student_id, units)

    async def test_where_the_author_pays(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        author = await _Purse.of_the_author(world, 500)
        async with world.sessions() as session:
            await admin.create_payment_rule(
                session,
                actor="test-admin",
                tenant_id=world.tenant_id,
                scope=RuleScope.COURSE,
                action_kind=ActionKind.REVIEW,
                course_node_id=world.raw["node_id"],
            )
            await session.commit()
        first, reply, _ = await _asked(world, client)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, cost=_CHEAP))

        today = datetime.now(UTC).date()
        async with world.sessions() as session:
            spent = await author_spending(
                session, account_id=author.account_id, from_date=today, to_date=today
            )
        [course] = spent.courses
        assert course.by_kind[ActionKind.REPLY_ANSWER] == _units(_CHEAP)
        [task] = course.tasks
        assert (task.reviews, task.units.billed_units) == (0, _units(_CHEAP))

    async def test_its_job_is_one_of_the_students_when_they_are_deleted(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first, reply, _ = await _asked(world, client)
        await _Purse.of_the_student(world, 500)
        await world.press(client, first, reply)
        async with world.sessions() as session:
            submission = await session.get(HomeworkSubmission, first)
            assert submission is not None
            jobs = await _student_job_ids(session, [submission])
        assert world.sent[-1][0] in jobs
