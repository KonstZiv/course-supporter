"""The work that composes the criteria list at the author's request (DD-SP-DR).

Everything is real but the model: the ARQ task runs through the L2 seam, the
``Job`` row is the one the enqueue helper wrote, the list service is the one
the evaluation stage calls, the register is the real table. The composer is the
double, and it writes the register row a paid call would have written, under
the job the seam put in context — so what is charged is a real sum over a real
row.

* The charge is ``task_preparation`` on the tenant's account, by the key of the
  task's version and kind.
* Funds that cannot pay (a ceiling) are not an error of the work: the list row
  says so and the job ends ``complete``.
* A defect in composing fails the job and records the list's failure.
* The work asked to run over a list already in force calls no model and charges
  nothing — unless the author asked for a new one in its place (M-67): then it
  is a paid action of its own, and the old list goes only as the new one is
  stored.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.billing import admin, charging, estimates, funds, ledger
from course_supporter.billing.accounts import get_or_create_author_account
from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.cost_estimate import shadow
from course_supporter.cost_estimate.shadow import preparation_key
from course_supporter.cost_kinds import CostKind, TariffWindow
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.enqueue import enqueue_criteria_composition
from course_supporter.homework.criteria_edit_service import (
    CriteriaEditService,
    CriteriaReasonCode,
    CriteriaStatus,
)
from course_supporter.homework.criteria_form import (
    CriteriaComposition,
    CriterionDraft,
    compose_criteria,
)
from course_supporter.homework.criteria_list_service import (
    CriteriaInForce,
    CriteriaListService,
)
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.service_logging import get_current_job_id, job_scope
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    BillingMovement,
    CourseNode,
    DocumentSegment,
    ExternalServiceCall,
    Job,
    TaskCriteriaList,
    Tenant,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.workers.criteria_compose import arq_compose_criteria
from tests._helpers.author_guide import add_material
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

_TASK_TEXT = "Write a recursive factorial function and handle n = 0."
_HASH = "1" * 64
E = Decimal("0.05")
TWO_E = 90
FACT = "0.04"  # 36 units at 900 a dollar and a margin of 0.20
FACT_UNITS = 36
# Tuesday afternoon and Wednesday night, UTC: the models' night is the peak.
_OFF_PEAK = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)
_PEAK = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
# The peak price of the models in the catalog, in times of their base price: as
# it is today, and a cheaper one the composition costs half by.
_DEAR, _CHEAP = 2, 1


@pytest.fixture(autouse=True)
def _charging_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)
    monkeypatch.setattr(funds, "preparation_e_usd", lambda **_: E)


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A tenant with an author account, a course, and a processed task."""
    async with session_factory() as session:
        tenant = Tenant(name=f"criteria-work-{uuid.uuid4().hex[:8]}")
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
        task = AuthoredDocument(
            course_node_id=node.id,
            course_root_id=root.id,
            source_type="web",
            source_url="https://example.com/task",
            task_type="task",
            language="ukr",
            content_hash=_HASH,
        )
        session.add(task)
        await session.flush()
        summary = await DocumentSummaryRepository(session).create(
            authored_document_id=task.id,
            title="The Task",
            description="Task description.",
            main_concepts=[],
            secondary_concepts=[],
            content_char_count=len(_TASK_TEXT),
        )
        session.add(
            DocumentSegment(
                document_summary_id=summary.id,
                course_root_id=summary.course_root_id,
                order=0,
                start_pos=0,
                end_pos=len(_TASK_TEXT),
                content=_TASK_TEXT,
            )
        )
        account = await get_or_create_author_account(session, tenant_id=tenant.id)
        await session.commit()
        ids: dict[str, Any] = {
            "tenant": tenant.id,
            "root": root.id,
            "node": node.id,
            "task": task.id,
            "author": account.id,
        }

    yield ids

    await drop_billing_of_tenant(session_factory, ids["tenant"])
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


class _PaidComposer:
    """Answers one criterion — and leaves the register row a paid call leaves."""

    window = TariffWindow.FLAT

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        error: BaseException | None = None,
        cost: str | None = None,
    ) -> None:
        self.calls = 0
        self._session_factory = session_factory
        self._error = error
        self._cost = cost or FACT

    async def compose(self, **kwargs: Any) -> CriteriaComposition:
        self.calls += 1
        if self._error is not None:
            raise self._error
        job_id = get_current_job_id()
        assert job_id is not None, "the seam must put the job in context"
        async with self._session_factory() as session:
            session.add(
                ExternalServiceCall(
                    job_id=job_id,
                    action="criteria_decomposition",
                    provider="deepseek_thinking",
                    model_id="deepseek-v4-pro",
                    success=True,
                    unit_type="tokens",
                    unit_in=10,
                    unit_out=10,
                    cost_usd=Decimal(self._cost),
                    cost_kind=CostKind.ESTIMATED.value,
                    tariff_window=self.window.value,
                    call_started_at=datetime.now(UTC),
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()
        return compose_criteria(
            [
                CriterionDraft(
                    text="Has a base case",
                    evidence="an explicit if-return for n = 0",
                    weight="must",
                    check_method="model_verdict",
                    scope="place",
                    concepts=(),
                )
            ],
            [],
            input_concepts=[],
        )

    def prompt_hash(self) -> str:
        return "p" * 64


async def _ask(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    *,
    again: bool = False,
    price_units: int | None = None,
) -> Job:
    """What the route does: the Job row, then the queue."""
    arq = MagicMock()
    arq.enqueue_job = AsyncMock(return_value=MagicMock(job_id="arq-1"))
    async with session_factory() as session:
        return await enqueue_criteria_composition(
            redis=arq,
            session=session,
            tenant_id=world["tenant"],
            authored_document_id=world["task"],
            again=again,
            price_units=price_units,
        )


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    job: Job,
    world: dict[str, Any],
    composer: _PaidComposer,
) -> Job:
    ctx = {
        "session_factory": session_factory,
        "stage_router": MagicMock(),
        "redis": None,
    }

    def build(
        factory: Any, router: Any, *, shadow_estimate: bool = False
    ) -> CriteriaListService:
        """The production wiring with the composer swapped: the flag is the work's."""
        return CriteriaListService(factory, composer, shadow_estimate=shadow_estimate)

    with patch(
        "course_supporter.workers.criteria_compose.build_criteria_list_service",
        build,
    ):
        await arq_compose_criteria(ctx, str(job.id), str(world["task"]))
    async with session_factory() as session:
        done = await session.get(Job, job.id)
    assert done is not None
    return done


async def _buy(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> None:
    async with session_factory() as session:
        await ledger.credit_purchase(
            session,
            account_id=world["author"],
            units=500,
            amount_paid_minor=500,
            currency="EUR",
            provider="fake",
        )
        await session.commit()


async def _moved(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    *,
    again: Job | None = None,
) -> dict[str, int]:
    """What the composition moved: the first of the version, or that of ``again``."""
    async with session_factory() as session:
        # The version the composition is keyed by is the task's own hash, which
        # processing sets — not the one the seed wrote.
        version = await session.scalar(
            select(AuthoredDocument.content_hash).where(
                AuthoredDocument.id == world["task"]
            )
        )
        assert version is not None
        if again is not None:
            version = f"{version}:{again.id}"
        key = preparation_key(world["task"], version, "criteria_decomposition")
        rows = await session.execute(
            select(BillingMovement.kind, func.sum(BillingMovement.units))
            .where(
                BillingMovement.action_kind == ActionKind.TASK_PREPARATION.value,
                BillingMovement.action_key == key,
            )
            .group_by(BillingMovement.kind)
        )
        return {kind: int(units) for kind, units in rows.tuples()}


async def _reading(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> Any:
    async with session_factory() as session:
        return await CriteriaEditService(session).read(world["task"])


class TestTheWork:
    async def test_it_composes_the_list_and_takes_task_preparation_from_the_account(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        await _buy(session_factory, world)
        job = await _ask(session_factory, world)
        composer = _PaidComposer(session_factory)

        done = await _run(session_factory, job, world, composer)

        assert composer.calls == 1
        assert done.status == "complete"
        assert (done.result_data or {})["state"] == "ready"
        moved = await _moved(session_factory, world)
        assert moved[MovementKind.DEBIT.value] == FACT_UNITS
        # What was held is gone: debited or released, nothing left reserved.
        held = moved.get("reserve", 0) - moved.get("reserve_release", 0)
        assert held == FACT_UNITS
        async with session_factory() as session:
            assert (await ledger.balance(session, world["author"])).available == (
                500 - FACT_UNITS
            )
        reading = await _reading(session_factory, world)
        assert reading.status is CriteriaStatus.READY
        assert reading.in_force is not None
        assert [c.text for c in reading.in_force.criteria] == ["Has a base case"]

    @pytest.mark.parametrize(
        ("window", "units"),
        [(TariffWindow.OFF_PEAK, 2 * FACT_UNITS), (TariffWindow.PEAK, FACT_UNITS)],
    )
    async def test_the_charge_is_at_the_models_highest_price(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        window: TariffWindow,
        units: int,
    ) -> None:
        """A list composed at night costs what one composed in the peak does; the
        price agreed to, 90, is above both."""
        await _buy(session_factory, world)
        job = await _ask(session_factory, world, price_units=TWO_E)

        composer = _PaidComposer(session_factory)
        composer.window = window

        await _run(session_factory, job, world, composer)

        moved = await _moved(session_factory, world)
        assert moved[MovementKind.DEBIT.value] == units

    async def test_the_call_is_in_the_register_under_this_job(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        job = await _ask(session_factory, world)

        await _run(session_factory, job, world, _PaidComposer(session_factory))

        async with session_factory() as session:
            rows = (
                await session.scalars(
                    select(ExternalServiceCall).where(
                        ExternalServiceCall.job_id == job.id
                    )
                )
            ).all()
        assert [row.action for row in rows] == ["criteria_decomposition"]

    @pytest.mark.parametrize(
        ("stop", "reason"),
        [
            (LadderStop.MONEY_CEILING, CriteriaReasonCode.LIMIT_REACHED),
            (LadderStop.EXHAUSTED, CriteriaReasonCode.MODELS_UNAVAILABLE),
        ],
    )
    async def test_a_composition_that_gave_up_charges_nothing_and_is_read_why(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        stop: LadderStop,
        reason: CriteriaReasonCode,
    ) -> None:
        await _buy(session_factory, world)
        job = await _ask(session_factory, world)
        composer = _PaidComposer(
            session_factory,
            error=LadderExhaustedError("criteria_decomposition", [], stop=stop),
        )

        done = await _run(session_factory, job, world, composer)

        assert done.status == "complete"
        assert (done.result_data or {})["state"] == "unavailable"
        assert MovementKind.DEBIT.value not in await _moved(session_factory, world)
        async with session_factory() as session:
            assert (await ledger.balance(session, world["author"])).available == 500
        reading = await _reading(session_factory, world)
        assert reading.status is CriteriaStatus.NOT_COMPOSED
        assert reading.reason_code is reason

    async def test_a_call_cut_off_at_the_time_limit_charges_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The model never answered: its reserve goes back at once (M-71)."""

        class _Hangs(_PaidComposer):
            async def compose(self, **kwargs: Any) -> CriteriaComposition:
                await asyncio.Event().wait()
                raise AssertionError

        monkeypatch.setattr(
            "course_supporter.workers.criteria_compose.COMPOSITION_TIME_LIMIT",
            timedelta(seconds=1),
        )
        await _buy(session_factory, world)
        job = await _ask(session_factory, world, price_units=TWO_E)

        done = await _run(session_factory, job, world, _Hangs(session_factory))

        assert done.status == "complete"
        moved = await _moved(session_factory, world)
        assert moved["reserve"] == moved[MovementKind.RESERVE_RELEASE.value] > 0
        assert MovementKind.DEBIT.value not in moved
        assert await _available(session_factory, world) == 500

    async def test_a_defect_fails_the_job_and_records_the_failure_of_the_list(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        job = await _ask(session_factory, world)
        composer = _PaidComposer(session_factory, error=RuntimeError("a defect"))

        done = await _run(session_factory, job, world, composer)

        assert done.status == "failed"
        async with session_factory() as session:
            row = await session.scalar(
                select(TaskCriteriaList).where(
                    TaskCriteriaList.authored_document_id == world["task"]
                )
            )
        assert row is not None
        assert row.state == CriteriaListState.FAILED.value
        assert row.failure_reason == "error: RuntimeError"
        reading = await _reading(session_factory, world)
        assert reading.reason_code is CriteriaReasonCode.COMPOSITION_ERROR

    async def test_a_list_already_in_force_calls_no_model_and_charges_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        await _buy(session_factory, world)
        first = await _ask(session_factory, world)
        await _run(session_factory, first, world, _PaidComposer(session_factory))
        moved = await _moved(session_factory, world)
        second = await _ask(session_factory, world)
        composer = _PaidComposer(session_factory)

        done = await _run(session_factory, second, world, composer)

        assert composer.calls == 0
        assert done.status == "complete"
        assert (done.result_data or {})["state"] == "ready"
        assert await _moved(session_factory, world) == moved


class TestNoThresholdOnTheWork:
    """The threshold is the route's, the author's own action; the work has none."""

    async def test_a_composition_without_a_price_goes_on_at_zero(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        """As before DD-SP-DR: the platform covers what the author's units cannot."""
        composer = _PaidComposer(session_factory)
        service = CriteriaListService(session_factory, composer, shadow_estimate=True)
        # The seam sets the job in context for the work; here, the test does.
        job = await _ask(session_factory, world)
        with job_scope(job.id):
            outcome = await service.get_or_compose(world["task"])

        assert isinstance(outcome, CriteriaInForce)
        assert composer.calls == 1
        moved = await _moved(session_factory, world)
        assert MovementKind.DEBIT.value not in moved
        assert moved[MovementKind.PLATFORM_COVERED.value] == FACT_UNITS

    async def test_the_work_itself_goes_on_at_zero(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        job = await _ask(session_factory, world)

        done = await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert done.status == "complete"
        moved = await _moved(session_factory, world)
        assert moved[MovementKind.PLATFORM_COVERED.value] == FACT_UNITS


class TestThePriceShownIsTheMostCharged:
    """The price of the press is in the job, and the work costs no more (M-67)."""

    @pytest.mark.parametrize("again", [False, True], ids=["first", "again"])
    @pytest.mark.parametrize(
        ("price", "debited"),
        [(20, 20), (FACT_UNITS, FACT_UNITS), (50, FACT_UNITS)],
        ids=["dearer_than_shown", "exactly", "cheaper"],
    )
    async def test_the_charge_stops_at_the_price(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        again: bool,
        price: int,
        debited: int,
    ) -> None:
        await _buy(session_factory, world)
        if again:
            first = await _ask(session_factory, world, price_units=FACT_UNITS)
            await _run(session_factory, first, world, _PaidComposer(session_factory))
        before = await _available(session_factory, world)

        job = await _ask(session_factory, world, again=again, price_units=price)
        done = await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert (done.result_data or {})["state"] == "ready"
        moved = await _moved(session_factory, world, again=job if again else None)
        assert moved["reserve"] == price
        assert moved[MovementKind.DEBIT.value] == debited
        covered = moved.get(MovementKind.PLATFORM_COVERED.value, 0)
        assert covered == FACT_UNITS - debited
        assert await _available(session_factory, world) == before - debited

    async def test_the_price_is_the_same_at_any_hour(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The platform's tariff: shown off-peak, it is P of a start in the peak."""
        shown = []
        for moment in (_OFF_PEAK, _PEAK):
            _at(monkeypatch, moment)
            reading = await _reading(session_factory, world)
            shown.append(reading.compose_price_units)

        assert shown[0] == shown[1] > 0

    async def test_a_price_taken_before_the_models_rose_holds_for_a_later_start(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(funds, "preparation_e_usd", estimates.preparation_e_usd)
        await _buy(session_factory, world)
        _the_models_are(monkeypatch, _CHEAP)
        shown = (await _reading(session_factory, world)).compose_price_units
        job = await _ask(session_factory, world, price_units=shown)

        _the_models_are(monkeypatch, _DEAR)
        dearer = (await _reading(session_factory, world)).compose_price_units
        await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert shown is not None and dearer is not None
        assert 0 < shown < dearer
        moved = await _moved(session_factory, world)
        assert moved["reserve"] == shown
        assert moved[MovementKind.DEBIT.value] == min(FACT_UNITS, shown)

    async def test_an_author_with_credit_is_charged_the_fact_as_before(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        """The rules of credit are not this price's: the reserve alone is."""
        await _buy(session_factory, world)
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["tenant"], actor="test-admin", credit_allowed=True
            )
            await session.commit()

        job = await _ask(session_factory, world, price_units=20)
        await _run(session_factory, job, world, _PaidComposer(session_factory))

        moved = await _moved(session_factory, world)
        assert moved["reserve"] == 20
        assert MovementKind.PLATFORM_COVERED.value not in moved
        assert await _available(session_factory, world) == 500 - FACT_UNITS

    async def test_a_work_without_a_price_reserves_as_before(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        """Queued before the price was kept with it, or one not priced then."""
        await _buy(session_factory, world)
        job = await _ask(session_factory, world)

        done = await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert (done.result_data or {})["state"] == "ready"
        moved = await _moved(session_factory, world)
        assert moved["reserve"] == TWO_E
        assert moved[MovementKind.DEBIT.value] == FACT_UNITS

    async def test_a_work_without_a_price_costs_no_more_than_its_estimate(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No price came with it: the cap is the one the start recorded."""
        monkeypatch.setattr(funds, "preparation_e_usd", estimates.preparation_e_usd)
        await _buy(session_factory, world)
        composer = _PaidComposer(session_factory, cost="0.20")  # 180 units
        job = await _ask(session_factory, world)

        await _run(session_factory, job, world, composer)

        async with session_factory() as session:
            price = await session.scalar(
                select(ActionCostEstimate.p_units).where(
                    ActionCostEstimate.authored_document_id == world["task"]
                )
            )
        assert price is not None and 0 < price < 180
        moved = await _moved(session_factory, world)
        assert moved["reserve"] > price
        assert moved[MovementKind.DEBIT.value] == price
        assert moved[MovementKind.PLATFORM_COVERED.value] == 180 - price
        assert await _available(session_factory, world) == 500 - price


class TestTheReserveOfALostWork:
    """The first list of a version has one charging key: a second press finds the
    reserve of a work that was lost, and is still charged its own price (M-67)."""

    COST = "0.06"
    COST_UNITS = 54

    @pytest.fixture(autouse=True)
    async def _real_prices(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(funds, "preparation_e_usd", estimates.preparation_e_usd)
        await _buy(session_factory, world)

    async def _press(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        *,
        lost: bool = False,
    ) -> int:
        """The author asks at the present price; the worker does the work, or is
        gone in the middle of it and the queue has no job left."""
        view = await _reading(session_factory, world)
        price: int | None = view.compose_price_units
        assert price is not None
        job = await _ask(session_factory, world, price_units=price)
        if not lost:
            done = await _run(
                session_factory,
                job,
                world,
                _PaidComposer(session_factory, cost=self.COST),
            )
            assert (done.result_data or {})["state"] == "ready"
            return price
        with pytest.raises(asyncio.CancelledError):
            await _run(
                session_factory,
                job,
                world,
                _PaidComposer(session_factory, error=asyncio.CancelledError()),
            )
        async with session_factory() as session:
            await session.execute(
                update(Job).where(Job.id == job.id).values(status="failed")
            )
            await session.commit()
        await _age_the_claim(session_factory, world)
        return price

    @pytest.mark.parametrize(
        ("lost_at", "pressed_at", "most"),
        [
            pytest.param(_DEAR, _CHEAP, 34, id="lost_at_a_higher_price"),
            pytest.param(_CHEAP, _DEAR, 34, id="lost_at_a_lower_price"),
            pytest.param(_DEAR, _DEAR, 54, id="one_price"),
        ],
    )
    async def test_the_charge_is_no_more_than_the_price_of_the_second_press(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        lost_at: int,
        pressed_at: int,
        most: int,
    ) -> None:
        _the_models_are(monkeypatch, lost_at)
        reserved = await self._press(session_factory, world, lost=True)
        _the_models_are(monkeypatch, pressed_at)
        price = await self._press(session_factory, world)

        moved = await _moved(session_factory, world)
        assert moved["reserve"] == reserved
        debited = moved[MovementKind.DEBIT.value]
        assert debited == most <= price
        covered = moved.get(MovementKind.PLATFORM_COVERED.value, 0)
        assert covered == self.COST_UNITS - most
        released = moved.get(MovementKind.RESERVE_RELEASE.value, 0)
        assert released == reserved - most, "nothing of the reserve is left"
        assert await _available(session_factory, world) == 500 - most

    async def test_an_author_with_credit_is_charged_the_fact(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with session_factory() as session:
            await admin.update_author_settings(
                session, world["tenant"], actor="test-admin", credit_allowed=True
            )
            await session.commit()
        _the_models_are(monkeypatch, _DEAR)
        await self._press(session_factory, world, lost=True)
        _the_models_are(monkeypatch, _CHEAP)
        price = await self._press(session_factory, world)

        assert price < self.COST_UNITS
        moved = await _moved(session_factory, world)
        assert MovementKind.PLATFORM_COVERED.value not in moved
        assert await _available(session_factory, world) == 500 - self.COST_UNITS

    async def test_the_reserve_of_a_lost_work_without_a_price_is_no_more(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No price came with the lost work and it reserved 2E; the press after
        it was shown one."""
        _the_models_are(monkeypatch, _CHEAP)
        job = await _ask(session_factory, world)
        with pytest.raises(asyncio.CancelledError):
            await _run(
                session_factory,
                job,
                world,
                _PaidComposer(session_factory, error=asyncio.CancelledError()),
            )
        async with session_factory() as session:
            await session.execute(
                update(Job).where(Job.id == job.id).values(status="failed")
            )
            await session.commit()
        await _age_the_claim(session_factory, world)

        price = await self._press(session_factory, world)

        moved = await _moved(session_factory, world)
        assert moved["reserve"] > price
        assert moved[MovementKind.DEBIT.value] == price < self.COST_UNITS


async def _age_the_claim(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> None:
    """The claim's holder has been silent long enough to be taken for gone."""
    async with session_factory() as session:
        await session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.authored_document_id == world["task"])
            .values(claimed_at=TaskCriteriaList.claimed_at - timedelta(minutes=10))
        )
        await session.commit()


def _at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """The clock of every estimate made from now on."""
    monkeypatch.setattr(estimates, "_now", lambda at: at or moment)


def _the_models_are(monkeypatch: pytest.MonkeyPatch, peak_times: int) -> None:
    """The catalog of every estimate made from now on: a model that has a peak
    price has it at ``peak_times`` the base one."""
    catalog = shadow.load_catalog()
    models = {
        name: model
        if model.tariff is None
        else model.model_copy(
            update={
                "tariff": model.tariff.model_copy(
                    update={"peak_multiplier": Decimal(peak_times)}
                )
            }
        )
        for name, model in catalog.models.items()
    }
    priced = replace(catalog, models=models)
    monkeypatch.setattr(estimates, "load_catalog", lambda: priced)


async def _available(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> int:
    async with session_factory() as session:
        return (await ledger.balance(session, world["author"])).available


async def _live(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> TaskCriteriaList:
    async with session_factory() as session:
        row = await TaskCriteriaListRepository(session).get_live(world["task"])
    assert row is not None
    return row


class _Meanwhile(_PaidComposer):
    """The model answers after something else has happened."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement: Callable[[uuid.UUID], Any],
        subject: uuid.UUID,
    ) -> None:
        super().__init__(session_factory)
        self._statement = statement(subject)

    async def compose(self, **kwargs: Any) -> CriteriaComposition:
        async with self._session_factory() as session:
            await session.execute(self._statement)
            await session.commit()
        return await super().compose(**kwargs)


class TestComposedAgain:
    """``again``: the new list in the place of the old, and what it costs (M-67)."""

    @pytest.fixture()
    async def composed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> TaskCriteriaList:
        """The first list of the version, composed and paid for."""
        await _buy(session_factory, world)
        job = await _ask(session_factory, world)
        await _run(session_factory, job, world, _PaidComposer(session_factory))
        return await _live(session_factory, world)

    async def test_each_request_is_charged_as_an_action_of_its_own(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
    ) -> None:
        jobs = []
        for _ in range(2):
            jobs.append(await _ask(session_factory, world, again=True))
            done = await _run(
                session_factory, jobs[-1], world, _PaidComposer(session_factory)
            )
            assert (done.result_data or {})["state"] == "ready"

        for job in jobs:
            moved = await _moved(session_factory, world, again=job)
            assert moved[MovementKind.DEBIT.value] == FACT_UNITS
        async with session_factory() as session:
            assert (await ledger.balance(session, world["author"])).available == (
                500 - 3 * FACT_UNITS
            )
        assert (await _live(session_factory, world)).id != composed.id

    async def test_the_reserve_is_made_on_the_estimate_the_author_is_shown(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The real estimate on both sides, a guide among its input: one E, and
        P of it is shown, checked and held."""
        reserved_on: list[Decimal] = []

        def recorded(**given: Any) -> Decimal:
            e_usd = estimates.preparation_e_usd(**given)
            assert e_usd is not None
            reserved_on.append(e_usd)
            return e_usd

        monkeypatch.setattr(funds, "preparation_e_usd", recorded)
        async with session_factory() as session:
            await add_material(
                session,
                node_id=world["node"],
                root_id=world["root"],
                text="а" * 20_000,
            )
            await session.commit()
        shown = (await _reading(session_factory, world)).compose_price_units

        job = await _ask(session_factory, world, again=True, price_units=shown)
        await _run(session_factory, job, world, _PaidComposer(session_factory))

        moved = await _moved(session_factory, world, again=job)
        [e_usd] = reserved_on
        assert shown == charging.price_of(e_usd) > 0
        assert moved["reserve"] == shown < charging.reserve_request(e_usd, None)

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (
                LadderExhaustedError(
                    "criteria_decomposition", [], stop=LadderStop.EXHAUSTED
                ),
                "complete",
            ),
            (RuntimeError("a defect"), "failed"),
        ],
        ids=["gave_up", "defect"],
    )
    async def test_a_failed_model_costs_nothing_and_leaves_the_old_list(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
        error: Exception,
        status: str,
    ) -> None:
        job = await _ask(session_factory, world, again=True)

        done = await _run(
            session_factory, job, world, _PaidComposer(session_factory, error=error)
        )

        assert done.status == status
        assert (await _live(session_factory, world)).id == composed.id
        moved = await _moved(session_factory, world, again=job)
        assert MovementKind.DEBIT.value not in moved
        assert moved["reserve"] == moved["reserve_release"]
        reading = await _reading(session_factory, world)
        assert (reading.status, reading.composing_again) == (
            CriteriaStatus.READY,
            False,
        )

    async def test_a_database_that_fails_in_the_swap_leaves_the_old_list(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Both writes done and the transaction lost; the calls are still paid."""
        swap = TaskCriteriaListRepository.replace_ready

        async def lost(self: TaskCriteriaListRepository, *args: Any, **kw: Any) -> None:
            assert await swap(self, *args, **kw) is not None
            raise OperationalError("COMMIT", {}, Exception("connection lost"))

        monkeypatch.setattr(TaskCriteriaListRepository, "replace_ready", lost)
        job = await _ask(session_factory, world, again=True)

        done = await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert done.status == "failed"
        live = await _live(session_factory, world)
        assert (live.id, live.criteria) == (composed.id, composed.criteria)
        moved = await _moved(session_factory, world, again=job)
        assert moved[MovementKind.DEBIT.value] == FACT_UNITS

    @pytest.mark.parametrize(
        "change",
        [
            lambda task: (
                update(AuthoredDocument)
                .where(AuthoredDocument.id == task)
                .values(content_hash="2" * 64)
            ),
            lambda task: (
                update(AuthoredDocument)
                .where(AuthoredDocument.id == task)
                .values(task_type="project")
            ),
            lambda task: (
                update(AuthoredDocument)
                .where(AuthoredDocument.id == task)
                .values(deleted_at=func.now())
            ),
            lambda task: (
                update(TaskCriteriaList)
                .where(TaskCriteriaList.authored_document_id == task)
                .values(deleted_at=func.now())
            ),
            lambda task: (
                update(Job)
                .where(Job.subject_id == task, Job.status == "active")
                .values(status="cancelled")
            ),
        ],
        ids=["text", "type", "deleted", "list_gone", "cancelled"],
    )
    async def test_a_list_nobody_waits_for_any_more_is_not_stored(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
        change: Callable[[uuid.UUID], Any],
    ) -> None:
        """The task, its list or the request changed while the model answered."""
        # The money is found by the version the composition was started for.
        before = await _live(session_factory, world)
        job = await _ask(session_factory, world, again=True)
        composer = _Meanwhile(session_factory, change, world["task"])

        with capture_logs() as logs:
            await _run(session_factory, job, world, composer)

        async with session_factory() as session:
            rows = (
                await session.scalars(
                    select(TaskCriteriaList).where(
                        TaskCriteriaList.authored_document_id == world["task"]
                    )
                )
            ).all()
            debited = await session.scalar(
                select(func.sum(BillingMovement.units)).where(
                    BillingMovement.action_key
                    == preparation_key(
                        world["task"],
                        f"{before.source_content_hash}:{job.id}",
                        "criteria_decomposition",
                    ),
                    BillingMovement.kind == MovementKind.DEBIT.value,
                )
            )
        assert composer.calls == 1
        assert [row.id for row in rows] == [composed.id]
        [refused] = [e for e in logs if e["event"] == "criteria_list_write_refused"]
        assert refused["log_level"] == "warning"
        assert refused["authored_document_id"] == str(world["task"])
        assert refused["list_id"] == str(composed.id)
        assert debited == FACT_UNITS

    async def test_a_worker_that_is_gone_leaves_the_old_list_and_its_reserve(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
    ) -> None:
        """Stopped mid-call, the job runs again as itself and settles once."""
        job = await _ask(session_factory, world, again=True)
        stopped = _PaidComposer(session_factory, error=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await _run(session_factory, job, world, stopped)
        between = await _live(session_factory, world)
        held = await _moved(session_factory, world, again=job)

        done = await _run(session_factory, job, world, _PaidComposer(session_factory))

        assert between.id == composed.id
        assert "reserve_release" not in held
        assert done.status == "complete"
        assert (await _live(session_factory, world)).id != composed.id
        moved = await _moved(session_factory, world, again=job)
        assert moved[MovementKind.DEBIT.value] == FACT_UNITS
        assert moved["reserve"] == held["reserve"]

    async def test_a_job_run_again_after_the_swap_composes_nothing_more(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        composed: TaskCriteriaList,
    ) -> None:
        """The worker was stopped between storing the list and ending the job."""
        job = await _ask(session_factory, world, again=True)
        await _run(session_factory, job, world, _PaidComposer(session_factory))
        stored = await _live(session_factory, world)
        async with session_factory() as session:
            await session.execute(
                update(Job).where(Job.id == job.id).values(status="active")
            )
            await session.commit()
        composer = _PaidComposer(session_factory)

        done = await _run(session_factory, job, world, composer)

        assert composer.calls == 0
        assert done.status == "complete"
        assert (done.result_data or {})["state"] == "ready"
        assert (await _live(session_factory, world)).id == stored.id != composed.id
        moved = await _moved(session_factory, world, again=job)
        assert moved[MovementKind.DEBIT.value] == FACT_UNITS
