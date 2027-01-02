"""An author without credit is charged no more than the price shown (Б-3, 01.01).

The owner, 2027-01-01: the price shown is the most an author is charged, as it
is for a student; the excess is the platform's. The price is P of the estimate
row, written once by the action's first start; for the explanations of a test's
key, whose shown price is capped, it is ``charging.key_explanation_price``.

Numbers: K = 900 units a dollar, margin 0.20. The rows of :data:`STARTED_BEFORE`
are works that started while an estimate was priced by the hour — off-peak, at
half the price — and ended after the platform's tariff came.

The same rule through the real work: the Methodist's job
(``test_billing_node_summary_db``) and a composition whose job has no price
(``test_criteria_compose_worker_db``).

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.billing import charging, funds, spending
from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.cost_estimate import core
from course_supporter.cost_estimate.shadow import preparation_key, record_estimate
from course_supporter.funds_port import SubmissionOutcome
from course_supporter.storage.orm import AuthoredDocument
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.work_cleanup import drop_work_of_tenant
from tests.integration import test_billing_charging_db as bil

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]
BOUGHT = 10_000

DEBIT = MovementKind.DEBIT.value
PLATFORM = MovementKind.PLATFORM_COVERED.value
RESERVE = MovementKind.RESERVE.value
RELEASE = MovementKind.RESERVE_RELEASE.value

TEXT, CODE, VIDEO = Decimal("0.0092"), Decimal("0.085"), Decimal("1.2916")
"""E of three materials off-peak: P is 10, 92 and 1395 units."""

STARTED_BEFORE = [
    pytest.param(TEXT, 17, 11, 10, 1, id="text"),
    pytest.param(CODE, 153, 101, 92, 9, id="code"),
    pytest.param(VIDEO, 2325, 1850, 1395, 455, id="video_of_60_minutes"),
]


@pytest.fixture(autouse=True)
def _charging_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)


@pytest.fixture(autouse=True)
async def _drop_worlds(session_factory: Factory) -> AsyncGenerator[None]:
    yield
    while bil._WORLDS:
        tenant_id = bil._WORLDS.pop()
        await drop_work_of_tenant(session_factory, tenant_id)
        await drop_billing_of_tenant(session_factory, tenant_id)


@pytest.fixture()
async def w(session_factory: Factory) -> bil.World:
    """An author without credit who has :data:`BOUGHT` units."""
    world = await bil.make_world(session_factory)
    await bil.buy(session_factory, world.author, BOUGHT)
    return world


async def _row(
    session_factory: Factory,
    w: bil.World,
    kind: ActionKind,
    key: str,
    e_usd: Decimal,
) -> None:
    """The estimate a start records — by the one writer of the rows."""
    await record_estimate(
        lambda settings, at: core.ActionEstimate(
            kind=core.ActionKind(kind.value),
            e_usd=e_usd,
            steps=(),
            catalog_version=None,
        ),
        action_key=key,
        tenant_id=w.tenant_id,
        session_factory=session_factory,
    )


async def _moved(
    session_factory: Factory, w: bil.World, kind: ActionKind, key: str
) -> dict[str, int]:
    """What the action moved; the journal's sum is the change of the balance."""
    moved = await bil.sums(session_factory, kind, key)
    after = await bil.balance(session_factory, w.author)
    assert after.balance == BOUGHT - moved.get(DEBIT, 0)
    assert after.available == after.balance, "nothing stays reserved"
    return moved


class _Processing:
    """A material's processing by its real gates; the row may be left unwritten."""

    def __init__(
        self, factory: Factory, w: bil.World, patch: pytest.MonkeyPatch
    ) -> None:
        self.factory, self.w, self.patch = factory, w, patch
        self.key = str(w.processing_job_id)

    async def start(self, e_usd: Decimal, *, row: bool = True) -> None:
        self.patch.setattr(funds, "processing_e_usd", lambda **_: e_usd)
        if row:
            await _row(self.factory, self.w, ActionKind.PROCESSING, self.key, e_usd)
        await bil.start_processing(self.factory, self.w)

    async def spend(self, fact_units: int) -> None:
        usd = bil.usd_of(fact_units)
        await bil.call(self.factory, self.w.processing_job_id, usd)

    async def end(self, *, completed: bool = True) -> None:
        await funds.job_ended(
            self.factory,
            job_id=self.w.processing_job_id,
            authored_document_id=self.w.task_id,
            completed=completed,
        )

    async def moved(self) -> dict[str, int]:
        return await _moved(self.factory, self.w, ActionKind.PROCESSING, self.key)


@pytest.fixture()
def processing(
    session_factory: Factory, w: bil.World, monkeypatch: pytest.MonkeyPatch
) -> _Processing:
    return _Processing(session_factory, w, monkeypatch)


# ── A material's processing ────────────────────────────────────────────


class TestAProcessing:
    @pytest.mark.parametrize(
        ("e_usd", "reserve", "fact", "charged", "covered"), STARTED_BEFORE
    )
    async def test_started_before_the_tariff_it_costs_the_price_shown(
        self,
        processing: _Processing,
        e_usd: Decimal,
        reserve: int,
        fact: int,
        charged: int,
        covered: int,
    ) -> None:
        await processing.start(e_usd)
        await processing.spend(fact)
        await processing.end()

        assert await processing.moved() == {
            RESERVE: reserve,
            DEBIT: charged,
            PLATFORM: covered,
            RELEASE: reserve - charged,
        }

    async def test_started_again_after_the_tariff_it_costs_the_first_price(
        self, processing: _Processing
    ) -> None:
        """The job restarts and its estimate is twice as high: the row of the
        first start stays, and its price is the one that was shown."""
        await processing.start(VIDEO)
        await processing.start(2 * VIDEO)
        await processing.spend(2380)
        await processing.end()

        assert await processing.moved() == {
            RESERVE: 2325,
            DEBIT: 1395,
            PLATFORM: 985,
            RELEASE: 2325 - 1395,
        }

    @pytest.mark.parametrize(
        ("fact", "charged"),
        [
            pytest.param(1512, 1395, id="over_the_estimate_by_30_percent"),
            pytest.param(1395, 1395, id="the_price"),
            pytest.param(1000, 1000, id="under_the_price"),
        ],
    )
    async def test_the_charge_is_the_fact_and_at_most_the_price(
        self, processing: _Processing, fact: int, charged: int
    ) -> None:
        await processing.start(VIDEO)
        await processing.spend(fact)
        await processing.end()

        moved = await processing.moved()
        assert moved[DEBIT] == charged
        assert moved.get(PLATFORM, 0) == fact - charged

    async def test_without_a_row_the_price_comes_from_the_reserve(
        self, processing: _Processing
    ) -> None:
        """floor(2325 x 1.2 / 2) = 1395, and a WARNING that names the action."""
        await processing.start(VIDEO, row=False)
        await processing.spend(1850)
        with capture_logs() as logs:
            await processing.end()

        moved = await processing.moved()
        assert (moved[DEBIT], moved[PLATFORM]) == (1395, 455)
        (warning,) = [e for e in logs if e["event"] == "billing_cap_from_reserve"]
        assert warning == {
            "event": "billing_cap_from_reserve",
            "log_level": "warning",
            "action_kind": "processing",
            "action_key": processing.key,
            "reserved_units": 2325,
        }

    async def test_an_author_with_credit_is_charged_the_whole_fact(
        self, session_factory: Factory, processing: _Processing
    ) -> None:
        await bil.set_credit(session_factory, processing.w, credit_allowed=True)
        await processing.start(VIDEO)
        await processing.spend(2380)
        await processing.end()

        moved = await processing.moved()
        assert moved[DEBIT] == 2380
        assert PLATFORM not in moved

    async def test_a_failure_costs_nothing(self, processing: _Processing) -> None:
        await processing.start(VIDEO)
        await processing.spend(1850)
        await processing.end(completed=False)

        assert await processing.moved() == {RESERVE: 2325, RELEASE: 2325}

    async def test_a_second_end_moves_nothing(self, processing: _Processing) -> None:
        """Without a row too: the WARNING of its cap is not repeated."""
        await processing.start(VIDEO, row=False)
        await processing.spend(1850)
        await processing.end()
        once = await processing.moved()
        with capture_logs() as logs:
            await processing.end()

        assert await processing.moved() == once
        assert not [e for e in logs if e["log_level"] in ("warning", "error")]


# ── A task's preparation ───────────────────────────────────────────────


class TestCriteriaASubmissionStarts:
    """Nobody was shown a price at a press: the estimate row is the price."""

    async def _composed(
        self,
        session_factory: Factory,
        w: bil.World,
        monkeypatch: pytest.MonkeyPatch,
        *,
        fact: int | None,
        row: bool = True,
        agreed: int | None = None,
    ) -> dict[str, int]:
        """E = $0.05: P = 54, 2E = 90."""
        kind, version = "criteria_decomposition", "content-hash"
        key = preparation_key(w.task_id, version, kind)
        monkeypatch.setattr(funds, "preparation_e_usd", lambda **_: bil.E)
        async with session_factory() as session:
            task = await session.get(AuthoredDocument, w.task_id)
        assert task is not None
        if row:
            await _row(session_factory, w, ActionKind.TASK_PREPARATION, key, bil.E)
        charge = await funds.preparation_started(
            session_factory,
            document=task,
            kind=kind,
            version=version,
            task_chars=1000,
            price_cap_units=agreed,
        )
        usd = None if fact is None else Decimal(bil.usd_of(fact))
        await funds.preparation_ended(session_factory, charge, fact_usd=usd)
        return await _moved(session_factory, w, ActionKind.TASK_PREPARATION, key)

    @pytest.mark.parametrize("row", [True, False], ids=["row", "no_row"])
    @pytest.mark.parametrize(
        ("fact", "charged"),
        [
            pytest.param(59, 54, id="over_the_estimate_by_30_percent"),
            pytest.param(36, 36, id="under_the_price"),
        ],
    )
    async def test_it_costs_the_fact_and_at_most_the_price(
        self,
        session_factory: Factory,
        w: bil.World,
        monkeypatch: pytest.MonkeyPatch,
        row: bool,
        fact: int,
        charged: int,
    ) -> None:
        moved = await self._composed(
            session_factory, w, monkeypatch, fact=fact, row=row
        )

        assert moved[DEBIT] == charged
        assert moved.get(PLATFORM, 0) == fact - charged

    async def test_a_price_agreed_to_is_the_cap_and_not_the_rows(
        self,
        session_factory: Factory,
        w: bil.World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        moved = await self._composed(
            session_factory, w, monkeypatch, fact=80, agreed=60
        )

        assert (moved[DEBIT], moved[PLATFORM]) == (60, 20)

    async def test_an_author_with_credit_is_charged_the_whole_fact(
        self,
        session_factory: Factory,
        w: bil.World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await bil.set_credit(session_factory, w, credit_allowed=True)

        moved = await self._composed(session_factory, w, monkeypatch, fact=80)

        assert moved[DEBIT] == 80
        assert PLATFORM not in moved

    async def test_a_failure_costs_nothing(
        self,
        session_factory: Factory,
        w: bil.World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        moved = await self._composed(session_factory, w, monkeypatch, fact=None)

        assert moved == {RESERVE: 90, RELEASE: 90}


class TestTheExplanationsOfAKey:
    """Shown at no more than their ceiling, $0.08 (72 units), and reserved so."""

    async def _explained(
        self,
        session_factory: Factory,
        w: bil.World,
        e_usd: Decimal | None,
        fact: int,
        *,
        row: bool = True,
        outcome: SubmissionOutcome = SubmissionOutcome.COMPLETED,
    ) -> dict[str, int]:
        work = replace(bil.version_work(w, by_submission=False), expected_usd=e_usd)
        key = preparation_key(w.task_id, str(work.reference_id), "key_explanation")
        port = funds.LedgerFundsPort(session_factory)
        await port.check_and_reserve_for_version(work, 0.08)
        if row:
            await _row(
                session_factory,
                w,
                ActionKind.TASK_PREPARATION,
                key,
                e_usd or Decimal("0.08"),
            )
        usd = float(bil.usd_of(fact))
        for _ in range(2):  # a repeated end moves nothing
            await port.account_version_work_cost(work, usd, outcome)
        return await _moved(session_factory, w, ActionKind.TASK_PREPARATION, key)

    @pytest.mark.parametrize("row", [True, False], ids=["row", "no_row"])
    @pytest.mark.parametrize(
        "e_usd", [Decimal("0.1324"), None], ids=["price_143", "no_estimate"]
    )
    async def test_they_cost_their_ceiling(
        self, session_factory: Factory, w: bil.World, e_usd: Decimal | None, row: bool
    ) -> None:
        with capture_logs() as logs:
            moved = await self._explained(session_factory, w, e_usd, 108, row=row)

        assert moved == {RESERVE: 72, DEBIT: 72, PLATFORM: 36}
        assert not [e for e in logs if e["event"] == "billing_cap_from_reserve"]

    @pytest.mark.parametrize("row", [True, False], ids=["row", "no_row"])
    async def test_a_price_below_the_ceiling_is_the_cap(
        self, session_factory: Factory, w: bil.World, row: bool
    ) -> None:
        """E = $0.05: shown at 54, reserved at 72."""
        moved = await self._explained(session_factory, w, bil.E, 70, row=row)

        assert moved == {RESERVE: 72, DEBIT: 54, PLATFORM: 16, RELEASE: 18}

    async def test_under_the_price_they_cost_the_fact(
        self, session_factory: Factory, w: bil.World
    ) -> None:
        moved = await self._explained(session_factory, w, Decimal("0.1324"), 42)

        assert moved == {RESERVE: 72, DEBIT: 42, RELEASE: 30}

    async def test_an_author_with_credit_is_charged_the_whole_fact(
        self, session_factory: Factory, w: bil.World
    ) -> None:
        await bil.set_credit(session_factory, w, credit_allowed=True)

        moved = await self._explained(session_factory, w, Decimal("0.1324"), 108)

        assert moved == {RESERVE: 72, DEBIT: 108}

    async def test_a_failure_costs_nothing(
        self, session_factory: Factory, w: bil.World
    ) -> None:
        moved = await self._explained(
            session_factory, w, Decimal("0.1324"), 108, outcome=SubmissionOutcome.FAILED
        )

        assert moved == {RESERVE: 72, RELEASE: 72}


# ── What the author reads ──────────────────────────────────────────────


async def test_the_spending_page_shows_the_excess_as_covered(
    session_factory: Factory,
    w: bil.World,
    processing: _Processing,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The column of a review's excess: of a processing in its course, of a
    preparation in its task too."""
    await processing.start(VIDEO)
    await processing.spend(1850)
    await processing.end()
    today = datetime.now(UTC).date()
    async with session_factory() as session:
        (course,) = (
            await spending.author_spending(
                session, account_id=w.author, from_date=today, to_date=today
            )
        ).courses
    assert (course.units.billed_units, course.units.covered_units) == (1395, 455)
    assert course.by_kind[ActionKind.PROCESSING] == 1395

    monkeypatch.setattr(funds, "preparation_e_usd", lambda **_: bil.E)
    key = preparation_key(w.task_id, "content-hash", "criteria_decomposition")
    await _row(session_factory, w, ActionKind.TASK_PREPARATION, key, bil.E)
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, w.task_id)
    assert task is not None
    charge = await funds.preparation_started(
        session_factory,
        document=task,
        kind="criteria_decomposition",
        version="content-hash",
        task_chars=1000,
    )
    await funds.preparation_ended(
        session_factory, charge, fact_usd=Decimal(bil.usd_of(80))
    )
    async with session_factory() as session:
        found = await spending.author_spending(
            session, account_id=w.author, from_date=today, to_date=today
        )
    (course,) = found.courses
    (of_task,) = course.tasks
    assert (of_task.units.billed_units, of_task.units.covered_units) == (54, 26)
    assert (found.totals.billed_units, found.totals.covered_units) == (1449, 481)
