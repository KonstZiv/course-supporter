"""The payer's fact at the platform's tariff, on a live database.

The owner, 2026-12-31: for the payer the cost of an action is its work at the
model's highest price, whatever the hour it ran; the provider's own bill stays
in the platform's accounts. The one definition is
``cost_estimate/platform_tariff.py``; the entries of a charge that are not here
are tested beside their work: the regeneration of node summaries
(``test_billing_node_summary_db``), the criteria decomposition
(``test_criteria_compose_worker_db``) and the key's explanations
(``test_key_explain_worker_db``).

Numbers: K = 900 units a dollar, E = $0.05 → P = 54, 2E = 90; a call of $0.02 is
18 units at the provider's price and 36 at twice it.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.billing import charging, costs, earnings, estimates, funds, held
from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.billing.partner_report import partner_report
from course_supporter.cost_estimate.shadow import load_catalog
from course_supporter.cost_kinds import TariffWindow
from course_supporter.funds_port import SubmissionOutcome
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.tariff_rows import DEEPSEEK, MOMENTS, move_to_window, sent_at
from tests.integration import test_billing_charging_db as bil
from tests.integration import test_billing_outlook_db as outlook
from tests.integration.test_billing_public_numbers_db import FIRST, numbers

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]
OFF_PEAK, PEAK, FLAT = TariffWindow.OFF_PEAK, TariffWindow.PEAK, TariffWindow.FLAT
DEEPSEEK_TOO = "deepseek-flash"
NO_TARIFF = "gemini-2.5-flash"

WINDOWS = pytest.mark.parametrize(
    ("window", "model_id", "charged"),
    [
        pytest.param(OFF_PEAK, DEEPSEEK, 36, id="off_peak-twice"),
        pytest.param(PEAK, DEEPSEEK, 18, id="peak-as_is"),
        pytest.param(FLAT, NO_TARIFF, 18, id="no_tariff-as_is"),
        pytest.param(None, DEEPSEEK, 18, id="no_window_on_the_row-as_is"),
    ],
)
"""What a call of $0.02 is charged by the window its row was priced in."""


@pytest.fixture(autouse=True)
def _charging_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)


@pytest.fixture(autouse=True)
async def _drop_billing(session_factory: Factory) -> AsyncGenerator[None]:
    yield
    while bil._WORLDS:
        await drop_billing_of_tenant(session_factory, bil._WORLDS.pop())


async def _add(
    session_factory: Factory, job_id: uuid.UUID, rows: Sequence[tuple[str, Any, Any]]
) -> None:
    """Paid calls of a review, each ``(usd, window, model)``."""
    async with session_factory() as session:
        for usd, window, model_id in rows:
            session.add(
                ExternalServiceCall(
                    job_id=job_id,
                    action="criteria_evaluation",
                    provider="any",
                    model_id=model_id,
                    success=True,
                    unit_type="tokens",
                    cost_usd=Decimal(usd),
                    cost_kind="estimated",
                    tariff_window=None if window is None else window.value,
                    call_started_at=datetime.now(UTC),
                )
            )
        await session.commit()


async def _reviewed(
    session_factory: Factory,
    rows: Sequence[tuple[str, Any, Any]],
    *,
    ends: int = 1,
) -> tuple[bil.World, dict[str, int]]:
    """A student's review (P = 54, R = 90) with these calls: what moved."""
    w = await bil.make_world(session_factory)
    await bil.buy(session_factory, w.student, 500)
    port = funds.LedgerFundsPort(session_factory)
    await port.check_and_reserve(bil.review(w), 1.0)
    await _shown_price(session_factory, w)
    await _add(session_factory, w.homework_job_id, rows)
    for _ in range(ends):
        await port.release_remainder(bil.review(w), SubmissionOutcome.COMPLETED)
    return w, await bil.sums(session_factory, ActionKind.REVIEW, bil.key_of(w))


async def _shown_price(session_factory: Factory, w: bil.World) -> None:
    """The estimate row the start writes: P = 54, the cap of the charge."""
    async with session_factory() as session:
        session.add(
            ActionCostEstimate(
                action_kind=ActionKind.REVIEW.value,
                action_key=bil.key_of(w),
                tenant_id=w.tenant_id,
                submission_id=w.submission_id,
                p_units=bil.P,
                **bil.ESTIMATE_ROW,
            )
        )
        await session.commit()


# ── What is charged ────────────────────────────────────────────────────


class TestAReview:
    @WINDOWS
    async def test_a_row_is_charged_at_its_models_highest_price(
        self,
        session_factory: Factory,
        window: TariffWindow | None,
        model_id: str,
        charged: int,
    ) -> None:
        _, moved = await _reviewed(session_factory, [("0.02", window, model_id)])

        assert moved[MovementKind.DEBIT.value] == charged

    async def test_calls_on_both_sides_of_the_peak(
        self, session_factory: Factory
    ) -> None:
        """0.01 off-peak → 0.02; 0.01 in the peak and 0.01 flat as they are."""
        w, moved = await _reviewed(
            session_factory,
            [
                ("0.01", OFF_PEAK, DEEPSEEK),
                ("0.01", PEAK, DEEPSEEK),
                ("0.01", FLAT, NO_TARIFF),
            ],
        )

        async with session_factory() as session:
            fact = await charging.review_fact_usd(session, w.submission_id)
        assert fact == Decimal("0.04")
        assert moved[MovementKind.DEBIT.value] == 36

    async def test_never_more_than_the_price_shown(
        self, session_factory: Factory
    ) -> None:
        """A fallback rung on DeepSeek: 0.035 off-peak is 63 units, P = 54."""
        w, moved = await _reviewed(session_factory, [("0.035", OFF_PEAK, DEEPSEEK)])

        assert moved[MovementKind.DEBIT.value] == bil.P
        assert moved[MovementKind.PLATFORM_COVERED.value] == 63 - bil.P
        (held,) = await bil.reservations(
            session_factory, ActionKind.REVIEW, bil.key_of(w)
        )
        assert held.fact_units == 63

    async def test_a_second_end_charges_nothing_more(
        self, session_factory: Factory
    ) -> None:
        w, moved = await _reviewed(
            session_factory, [("0.02", OFF_PEAK, DEEPSEEK)], ends=2
        )

        assert moved[MovementKind.DEBIT.value] == 36
        after = await bil.balance(session_factory, w.student)
        assert (after.balance, after.available) == (500 - 36, 500 - 36)

    async def test_a_model_gone_from_the_catalog_costs_what_its_row_says(
        self, session_factory: Factory
    ) -> None:
        with capture_logs() as logs:
            _, moved = await _reviewed(
                session_factory, [("0.02", OFF_PEAK, "deepseek-gone")]
            )

        assert moved[MovementKind.DEBIT.value] == 18
        (warned,) = [
            e for e in logs if e["event"] == "platform_tariff_model_not_in_catalog"
        ]
        assert (warned["log_level"], warned["model_id"]) == ("warning", "deepseek-gone")


@pytest.mark.parametrize(
    ("window", "needed"),
    [
        pytest.param(OFF_PEAK, 108, id="priced_by_the_hour"),
        pytest.param(PEAK, bil.P, id="at_the_highest_price"),
    ],
)
async def test_a_review_held_before_the_tariff_needs_what_its_start_will_ask(
    session_factory: Factory, window: TariffWindow, needed: int
) -> None:
    """At the row's P it would start only to be refused again on every sweep."""
    w = await bil.make_world(session_factory)
    await _shown_price(session_factory, w)
    step = {"model": DEEPSEEK, "window": window.value, "cost_usd": "0.05"}
    async with session_factory() as session:
        row = (
            await session.scalars(
                select(ActionCostEstimate).where(
                    ActionCostEstimate.action_key == bil.key_of(w)
                )
            )
        ).one()
        row.breakdown = [{"step": "criteria_evaluation", **step}]
        await session.flush()
        submission = await session.get(HomeworkSubmission, w.submission_id)
        assert submission is not None
        task = await session.get(AuthoredDocument, submission.authored_document_id)
        assert task is not None

        assert await held.price_of_held(session, submission, task) == needed


class TestAProcessing:
    @WINDOWS
    async def test_a_row_is_charged_at_its_models_highest_price(
        self,
        session_factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
        window: TariffWindow | None,
        model_id: str,
        charged: int,
    ) -> None:
        monkeypatch.setattr(funds, "processing_e_usd", lambda **_: bil.E)
        w = await bil.make_world(session_factory)
        await bil.buy(session_factory, w.author, 500)
        await bil.start_processing(session_factory, w)
        await _add(session_factory, w.processing_job_id, [("0.02", window, model_id)])

        await funds.job_ended(
            session_factory,
            job_id=w.processing_job_id,
            authored_document_id=w.task_id,
            completed=True,
        )

        moved = await bil.sums(
            session_factory, ActionKind.PROCESSING, str(w.processing_job_id)
        )
        assert moved[MovementKind.DEBIT.value] == charged

    async def test_each_model_is_brought_up_by_its_own_multiplier(
        self, session_factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """0.01 x 2 and 0.01 x 3 off-peak, 0.01 in the peak: 0.06, 54 units."""
        catalog = load_catalog()
        thrice = catalog.models[DEEPSEEK_TOO]
        assert thrice.tariff is not None
        tariff = thrice.tariff.model_copy(update={"peak_multiplier": Decimal(3)})
        models = {
            **catalog.models,
            DEEPSEEK_TOO: thrice.model_copy(update={"tariff": tariff}),
        }
        monkeypatch.setattr(
            charging, "load_catalog", lambda: replace(catalog, models=models)
        )
        monkeypatch.setattr(funds, "processing_e_usd", lambda **_: bil.E)
        w = await bil.make_world(session_factory)
        await bil.buy(session_factory, w.author, 500)
        await bil.start_processing(session_factory, w)
        rows = [
            ("0.01", OFF_PEAK, DEEPSEEK),
            ("0.01", OFF_PEAK, DEEPSEEK_TOO),
            ("0.01", PEAK, DEEPSEEK_TOO),
        ]
        await _add(session_factory, w.processing_job_id, rows)

        await funds.job_ended(
            session_factory,
            job_id=w.processing_job_id,
            authored_document_id=w.task_id,
            completed=True,
        )

        key = str(w.processing_job_id)
        (settled,) = await bil.reservations(session_factory, ActionKind.PROCESSING, key)
        assert settled.fact_units == 54


async def test_the_same_processing_costs_the_same_at_any_hour(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Midnight, the morning peak, Saturday, a Chinese holiday: one reserve and
    one charge. What the provider billed differs — and stays in the register."""
    reserved: dict[str, int] = {}
    charged: dict[str, int] = {}
    billed: dict[str, Decimal] = {}
    for name, at in MOMENTS.items():
        monkeypatch.setattr(estimates, "_now", lambda _, at=at: at)
        w = await bil.make_world(session_factory)
        await bil.buy(session_factory, w.author, 500)
        await bil.start_processing(session_factory, w)
        billed[name] = await sent_at(
            session_factory,
            w.processing_job_id,
            at,
            action="pass_2a_mapping",
            tokens_in=3_000,
            tokens_out=500,
        )
        await funds.job_ended(
            session_factory,
            job_id=w.processing_job_id,
            authored_document_id=w.task_id,
            completed=True,
        )
        key = str(w.processing_job_id)
        (held,) = await bil.reservations(session_factory, ActionKind.PROCESSING, key)
        reserved[name] = held.units
        moved = await bil.sums(session_factory, ActionKind.PROCESSING, key)
        charged[name] = moved[MovementKind.DEBIT.value]

    assert len(set(reserved.values())) == 1, reserved
    assert len(set(charged.values())) == 1, charged
    assert billed["peak_morning"] == 2 * billed["midnight"]
    assert charged["midnight"] == charging.fact_of(billed["peak_morning"])


# ── What the platform reads about itself: the real cost ────────────────


async def _platform_view(session_factory: Factory, w: bil.World) -> dict[str, Any]:
    """The dollars of the platform's reports and of the register, of one school."""
    today = datetime.now(UTC).date()
    month = today.replace(day=1)
    async with session_factory() as session:
        cost = await costs.build_cost_report(
            session, from_date=today, to_date=today, tenant_id=w.tenant_id
        )
        earned = await earnings.build_earnings(
            session, months=[month], tenant_id=w.tenant_id
        )
        partner = await partner_report(session, tenant_id=w.tenant_id, month=month)
        register = await session.scalars(
            select(ExternalServiceCall.cost_usd)
            .where(ExternalServiceCall.job_id == w.homework_job_id)
            .order_by(ExternalServiceCall.cost_usd)
        )
        return {
            "register": list(register),
            "costs": cost.students_total.spend.known_usd,
            "earnings": [m.totals.cost_usd for m in earned.months],
            "partner": partner.totals.model_cost_usd,
        }


async def test_the_platforms_reports_keep_the_providers_price(
    session_factory: Factory,
) -> None:
    """0.02 off-peak: the student is charged 36 units, and the register, the
    cost report, the earnings and the partner's report say $0.02."""
    w, moved = await _reviewed(session_factory, [("0.02", OFF_PEAK, DEEPSEEK)])

    assert moved[MovementKind.DEBIT.value] == 36
    spent = Decimal("0.02")
    assert await _platform_view(session_factory, w) == {
        "register": [spent],
        "costs": spent,
        "earnings": [spent],
        "partner": spent,
    }


# ── The public numbers ─────────────────────────────────────────────────


async def _finished_review(
    session_factory: Factory, w: bil.World, window: TariffWindow, step_usd: str
) -> None:
    """A finished review of $0.10 on DeepSeek; its stored E is one step's."""
    sid = await outlook.review(session_factory, w, [("0.10", FIRST)], e_usd=step_usd)
    async with session_factory() as session:
        job_id = await session.scalar(
            select(ExternalServiceCall.job_id)
            .join(Job, Job.id == ExternalServiceCall.job_id)
            .where(Job.subject_id == sid)
        )
        row = await session.scalar(
            select(ActionCostEstimate).where(ActionCostEstimate.submission_id == sid)
        )
        assert job_id is not None and row is not None
        row.breakdown = [
            {
                "step": "criteria_evaluation",
                "model": DEEPSEEK,
                "window": window.value,
                "cost_usd": step_usd,
            }
        ]
        await session.commit()
    await move_to_window(session_factory, job_id, window)


@pytest.mark.parametrize(
    ("window", "fact", "threshold"),
    [(OFF_PEAK, 180, 540), (PEAK, 90, 270)],
)
async def test_the_public_numbers_are_the_payers(
    session_factory: Factory, window: TariffWindow, fact: int, threshold: int
) -> None:
    """$0.10 off-peak is F = 180 and an E of $0.25 written off-peak is P = 540:
    what the same review is charged and asks for today."""
    w = await bil.make_world(session_factory)
    await _finished_review(session_factory, w, window, "0.25")

    found = (await numbers(session_factory, w)).review_cost.homework

    assert found.actual.typical == fact
    assert found.start_threshold.typical == threshold
