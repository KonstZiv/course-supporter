"""M-44/M-47, task 1: the funds port on a re-entry into the path.

Step 1 (M-44) reproduced the findings of zone 1 of the review as strict
``xfail`` tests; step 2 (M-47) fixed them, and each test states the RIGHT
behaviour of a run that enters the new path again -- a continuation after a
hold, an ``arq.Retry``, a restarted worker, the startup pass
(``path_continuation.py``). The class names the finding; the rules of the
journal (billing's P1-P8) have classes of their own below the findings.

Removed in step 2: the second half of No 2 (a re-entry after the stale
release is charged) -- not a defect: no charge there is the operator's
decision S3 (2026-11-15).

Built on the walk of ``test_path_e2e_stages_db.py``: the ARQ task, the
execution seam, the body and the checkpoint are real; the router and, where a
test says so, the port are its doubles. A test that needs the journal uses the
journal's own port (``billing.funds.LedgerFundsPort``) with charging switched
on, as ``TestTheAuthorsUnitsHoldTheRevision`` there does.

Numbers (``config/cost_estimate.yaml``): K = 900 units a dollar, margin 0.20.
With E = $0.20 the price is P = ceil(0.20 x 1.2 x 900) = 216 units and the
reserve 2E = 360 units (the path's ceiling, 2 x $0.50, is above it). A balance
of 500 is enough to start (500 >= 216), and what is left beside the run's own
reserve is not (500 - 360 = 140 < 216) -- the shape of the acceptance of
16.12 (500 units, a reserve of 304, a price of 186).

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from arq import Retry
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.billing import admin, charging, funds, ledger
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.kinds import (
    ActionKind,
    MovementKind,
    PayerSource,
    ReservationState,
    RuleScope,
)
from course_supporter.billing.stale_reserves import release_stale_reservations
from course_supporter.call_outcome import FundsDecision
from course_supporter.config import get_settings
from course_supporter.funds_port import SubmissionContext, SubmissionOutcome
from course_supporter.homework import path_runner
from course_supporter.homework.path_checkpoint import (
    FreezeReason,
    PathCheckpoint,
    save_checkpoint,
)
from course_supporter.homework.path_config import PathConfig, PathKey, SubmissionState
from course_supporter.homework.path_continuation import sweep_frozen_revisions
from course_supporter.homework.path_stages import CRITERIA_EVALUATION
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingAccount,
    BillingMovement,
    BillingReservation,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests.integration import test_path_e2e_stages_db as e2e
from tests.integration.test_path_e2e_stages_db import (
    _STAGES,
    _all_stages_behind,
    _answers,
    _BuilderDouble,
    _checkpoint,
    _config,
    _job,
    _jobs,
    _PortDouble,
    _queue,
    _RouterDouble,
    _run,
    _submission,
    _top_up,
)

pytestmark = pytest.mark.requires_db

seed = e2e.seed  # the walk's world: one ``task`` submission and its queued job

E = Decimal("0.20")
PRICE = 216
RESERVE = 360
BALANCE = 500
_MONEY_PER_STAGE = 0.5
"""Two stages x $0.50: a ceiling of $1.00 (900 units), above 2E."""

_TRANSITION_ERROR = "Invalid homework status transition"


def _exhausted_once(stage: str = "attempt_classifier") -> dict[str, Any]:
    """A router script: ``stage`` produces nothing once, so the body re-queues."""
    return {
        stage: lambda: LadderExhaustedError(
            stage,
            [("mistral", "m", "a bad minute")],
            stop=LadderStop.EXHAUSTED,
        )
    }


def _paid_config() -> PathConfig:
    return _config(money_usd=_MONEY_PER_STAGE)


async def _in_app(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> None:
    """Production's mode: a portal submission, no webhook (it ends ``completed``)."""
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(delivery_mode="in_app", webhook_url=None)
        )
        await session.commit()


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    status: str,
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(status=status)
        )
        await session.commit()


async def _reservation(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> BillingReservation:
    async with session_factory() as session:
        found = (
            await session.execute(
                select(BillingReservation).where(
                    BillingReservation.action_kind == ActionKind.REVIEW.value,
                    BillingReservation.action_key == str(submission_id),
                )
            )
        ).scalar_one()
    return found


async def _moved(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> dict[str, int]:
    async with session_factory() as session:
        rows = await session.execute(
            select(BillingMovement.kind, func.sum(BillingMovement.units))
            .where(
                BillingMovement.action_kind == ActionKind.REVIEW.value,
                BillingMovement.action_key == str(submission_id),
            )
            .group_by(BillingMovement.kind)
        )
        return {kind: int(units) for kind, units in rows.tuples()}


async def _buy(
    session_factory: async_sessionmaker[AsyncSession],
    account_id: uuid.UUID,
    units: int,
) -> None:
    async with session_factory() as session:
        await ledger.credit_purchase(
            session,
            account_id=account_id,
            units=units,
            amount_paid_minor=500,
            currency="EUR",
            provider="fake",
        )
        await session.commit()


async def _consistent(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """P7: every account of the tenant adds up, after the step just taken.

    ``available = balance - reserved - held``, and ``reserved`` (the batches'
    reserved parts) is the sum of the account's ACTIVE reserves.
    """
    async with session_factory() as session:
        accounts = (
            await session.execute(
                select(BillingAccount.id).where(BillingAccount.tenant_id == tenant_id)
            )
        ).scalars()
        for account_id in list(accounts):
            found = await ledger.balance(session, account_id)
            active = await session.scalar(
                select(func.coalesce(func.sum(BillingReservation.units), 0)).where(
                    BillingReservation.account_id == account_id,
                    BillingReservation.state == ReservationState.ACTIVE.value,
                )
            )
            assert found.available == found.balance - found.reserved - found.held, (
                account_id,
                found,
            )
            assert found.reserved == int(active or 0), (account_id, found, active)


async def _accounts(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> set[uuid.UUID]:
    async with session_factory() as session:
        return set(
            (
                await session.execute(
                    select(BillingAccount.id).where(
                        BillingAccount.tenant_id == tenant_id
                    )
                )
            ).scalars()
        )


async def _movements_of(
    session_factory: async_sessionmaker[AsyncSession], account_id: uuid.UUID
) -> list[BillingMovement]:
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    select(BillingMovement).where(
                        BillingMovement.account_id == account_id,
                        BillingMovement.action_kind == ActionKind.REVIEW.value,
                    )
                )
            ).scalars()
        )


async def _fact(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> int:
    """F: the review's fact in units, as its end settles it."""
    async with session_factory() as session:
        return charging.fact_of(await charging.review_fact_usd(session, submission_id))


async def _ended_completed(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> BillingReservation:
    """P4, COMPLETED, for a payer without credit: settled at F within R."""
    held = await _reservation(session_factory, submission_id)
    fact = await _fact(session_factory, submission_id)
    moved = await _moved(session_factory, submission_id)
    units = held.units
    charged = min(fact, units)
    assert (held.state, held.fact_units) == ("settled", fact), (held.state, moved)
    assert moved.get(MovementKind.RESERVE.value, 0) == units, moved
    assert moved.get(MovementKind.DEBIT.value, 0) == charged, moved
    assert moved.get(MovementKind.RESERVE_RELEASE.value, 0) == units - charged, moved
    assert moved.get(MovementKind.PLATFORM_COVERED.value, 0) == max(0, fact - units)
    assert moved.get(MovementKind.DIFFERENCE_ARISEN.value, 0) == 0, moved
    assert charged + (units - charged) == units
    return held


async def _ended_failed(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> None:
    """P4, FAILED: released whole, charged nothing."""
    held = await _reservation(session_factory, submission_id)
    moved = await _moved(session_factory, submission_id)
    assert held.state == "released", moved
    assert moved.get(MovementKind.RESERVE_RELEASE.value, 0) == held.units, moved
    assert moved.get(MovementKind.DEBIT.value, 0) == 0, moved


async def _reserved_once(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    units: int,
) -> None:
    """P1: one reservation of the key, its units as made, reserved once."""
    async with session_factory() as session:
        rows = int(
            await session.scalar(
                select(func.count(BillingReservation.id)).where(
                    BillingReservation.action_kind == ActionKind.REVIEW.value,
                    BillingReservation.action_key == str(submission_id),
                )
            )
            or 0
        )
    assert rows == 1
    held = await _reservation(session_factory, submission_id)
    moved = await _moved(session_factory, submission_id)
    assert held.units == units
    assert moved.get(MovementKind.RESERVE.value, 0) == units, moved


async def _orphaned(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> None:
    """The job a dead worker leaves in flight; the orphan sweep re-dispatches it."""
    async with session_factory() as session:
        await session.execute(
            update(Job).where(Job.id == job_id).values(status="active")
        )
        await session.commit()


class _WorkerDied(BaseException):
    """The worker process went away: nothing of the body's ``except`` runs."""


@pytest.fixture()
async def journal(
    session_factory: async_sessionmaker[AsyncSession],
    seed: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[dict[str, Any]]:
    """Charging on, the path's test mode off, E fixed, and the student's account.

    Yields the seed's ids, the student's account and the journal's port; the
    tenant's billing rows go at the end, before the seed's own teardown.
    """
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)
    monkeypatch.setattr(path_runner, "review_e_usd", lambda **_: E)
    async with session_factory() as session:
        account = await get_or_create_student_account(
            session, tenant_id=seed["tenant_id"], student_id=seed["student_id"]
        )
        await session.commit()
    try:
        yield {
            **seed,
            "student_account": account.id,
            "port": funds.LedgerFundsPort(session_factory),
        }
    finally:
        await drop_billing_of_tenant(session_factory, seed["tenant_id"])


async def _first_run_requeued(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    router: _RouterDouble,
    answers: Path,
) -> None:
    """The first run: reserves, runs ``safety``, re-queues itself on the second."""
    with pytest.raises(Retry):
        await _run(
            session_factory,
            router,
            world["port"],
            world,
            answers,
            job_try=1,
            config=_paid_config(),
        )


# ── No 2, first half: the run's own reserve ───────────────────────────


class TestTheRunsOwnReserveOnReentry:
    async def test_a_retry_is_not_held_for_the_reserve_it_made_itself(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The balance covers the price; only the run's own reserve does not."""
        await _buy(session_factory, journal["student_account"], BALANCE)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)

        await _consistent(session_factory, journal["tenant_id"])
        held = await _reservation(session_factory, journal["submission_id"])
        async with session_factory() as session:
            left = await ledger.balance(session, journal["student_account"])
        assert (held.units, left.balance) == (RESERVE, BALANCE)
        assert left.balance >= PRICE > left.available

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        await _consistent(session_factory, journal["tenant_id"])
        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "delivered"


# ── No 3: a failure after the review was completed ────────────────────


def _settling_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settlement of a finished review raises (the journal was unreachable)."""

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the journal did not answer")

    monkeypatch.setattr(charging, "finish", _boom)


class TestAFailureAfterTheReviewWasCompleted:
    async def test_the_completed_review_is_not_turned_into_failed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _in_app(session_factory, journal["submission_id"])
        await _buy(session_factory, journal["student_account"], 10_000)
        _settling_fails(monkeypatch)
        router = _RouterDouble(session_factory)

        with pytest.raises(Retry):  # P5: the settlement is asked again
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                _answers(tmp_path),
                config=_paid_config(),
            )

        await _consistent(session_factory, journal["tenant_id"])
        assert router.calls == _STAGES, "every stage ran and was paid for"
        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "completed"

    async def test_the_reserve_is_not_released_without_a_charge(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _in_app(session_factory, journal["submission_id"])
        await _buy(session_factory, journal["student_account"], 10_000)
        _settling_fails(monkeypatch)
        router = _RouterDouble(session_factory)

        with pytest.raises(Retry):  # P5: the settlement is asked again
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                _answers(tmp_path),
                config=_paid_config(),
            )

        await _consistent(session_factory, journal["tenant_id"])
        assert router.calls == _STAGES, "every stage ran and was paid for"
        held = await _reservation(session_factory, journal["submission_id"])
        moved = await _moved(session_factory, journal["submission_id"])
        assert held.state != "released", moved


def _after_the_review_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Something not a re-queue raises once the review is given to the student.

    Given: ``completed`` in the portal's mode, ``delivered`` with a webhook.

    The settlement's own step (``_settle_or_retry``) raises in place of
    settling: an error the body does not foresee, so it reaches the body's
    outer ``except`` -- the failure handler -- with the review committed and
    the reserve still active (M-49, b).
    """

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("an error nobody foresaw")

    monkeypatch.setattr(path_runner, "_settle_or_retry", _boom)


_GIVEN = [
    pytest.param(True, id="in_app_completed"),
    pytest.param(False, id="delivered"),
]


class TestTheFailureHandlerAfterTheReviewWasGiven:
    """M-49, b: the lock of finding 3 at the failure handler itself.

    The tests of ``TestAFailureAfterTheReviewWasCompleted`` go through the
    settlement's re-queue (P5), never through the handler; these go through
    the handler (``_fail_the_submission`` and the outer ``except`` of
    ``run_new_path_if_switched``) with a review the student already has.
    """

    @pytest.mark.parametrize("in_app", _GIVEN)
    async def test_a_failure_after_completed_leaves_the_review_given(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        in_app: bool,
    ) -> None:
        submission_id = journal["submission_id"]
        if in_app:
            await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        _after_the_review_raises(monkeypatch)
        router = _RouterDouble(session_factory)

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            _answers(tmp_path),
            config=_paid_config(),
        )

        await _consistent(session_factory, journal["tenant_id"])
        assert router.calls == _STAGES, "every stage ran and was paid for"
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "failed", "the handler ran: the seam failed the job"
        submission = await _submission(session_factory, submission_id)
        assert submission.status == ("completed" if in_app else "delivered")

    @pytest.mark.parametrize("in_app", _GIVEN)
    async def test_a_failure_after_completed_does_not_release_the_reserve(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        in_app: bool,
    ) -> None:
        submission_id = journal["submission_id"]
        if in_app:
            await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        _after_the_review_raises(monkeypatch)
        router = _RouterDouble(session_factory)

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            _answers(tmp_path),
            config=_paid_config(),
        )

        await _consistent(session_factory, journal["tenant_id"])
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "failed", "the handler ran: the seam failed the job"
        held = await _reservation(session_factory, submission_id)
        moved = await _moved(session_factory, submission_id)
        assert held.state == ReservationState.ACTIVE.value, moved
        assert moved == {MovementKind.RESERVE.value: held.units}, moved


# ── No 4: a submission that has already ended, run again ──────────────

_ENDED = ["rejected", "mismatch", "failed"]


class TestAnEndedSubmissionRunAgain:
    """A job re-queued for a submission that ended (``/jobs/{id}/reactivate``
    writes ``failed -> queued`` on the JOB only); the seed's queued job stands
    for it."""

    @pytest.mark.parametrize("ended_as", _ENDED)
    async def test_no_paid_stage_runs(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
        ended_as: str,
    ) -> None:
        await _set_status(session_factory, seed["submission_id"], ended_as)
        router = _RouterDouble(session_factory)
        port = _PortDouble()

        await _run(session_factory, router, port, seed, _answers(tmp_path))

        assert router.calls == []

    @pytest.mark.parametrize("ended_as", _ENDED)
    async def test_the_run_does_not_end_in_a_transition_error(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
        ended_as: str,
    ) -> None:
        await _set_status(session_factory, seed["submission_id"], ended_as)
        router = _RouterDouble(session_factory)

        await _run(session_factory, router, _PortDouble(), seed, _answers(tmp_path))

        job = await _job(session_factory, seed["job_id"])
        assert _TRANSITION_ERROR not in (job.error_message or ""), job.error_message


# ── No 7: the startup pass and a submission that has ended ────────────


class TestTheStartupPassLeavesAnEndedSubmission:
    async def test_a_continuation_that_failed_is_not_swept_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
    ) -> None:
        """Held at a money ceiling; the pass continues it; the continuation
        fails; the next worker start must not continue it again."""
        config = _config()
        held = (
            PathCheckpoint.started(
                PathKey(AssignmentType.TASK, SubmissionState.FIRST), _STAGES
            )
            .with_stage_done("safety")
            .frozen("attempt_classifier", FreezeReason.STAGE_MONEY_CEILING)
        )
        async with session_factory() as session:
            await save_checkpoint(
                session, seed["job_id"], held, current_stage="attempt_classifier"
            )
            await session.execute(
                update(Job).where(Job.id == seed["job_id"]).values(status="complete")
            )
            await session.commit()
        await sweep_frozen_revisions(session_factory, _queue(), config=config)
        continuation = (await _jobs(session_factory, seed["submission_id"]))[-1]
        assert continuation.id != seed["job_id"]

        router = _RouterDouble(
            session_factory,
            script={"attempt_classifier": lambda: RuntimeError("the SDK broke")},
        )
        await _run(
            session_factory,
            router,
            _PortDouble(),
            seed,
            _answers(tmp_path),
            job_id=continuation.id,
            config=config,
        )
        failed = await _submission(session_factory, seed["submission_id"])
        assert failed.status == "failed"
        before = len(await _jobs(session_factory, seed["submission_id"]))

        await sweep_frozen_revisions(session_factory, _queue(), config=config)

        after = await _jobs(session_factory, seed["submission_id"])
        assert len(after) == before, [(j.id, j.status) for j in after]


class TestTheStartupPassContinuesAHeldRevision:
    """M-49, g: the filter of No 7 leaves the holds the pass exists for."""

    async def test_a_revision_held_for_its_criteria_list_is_continued(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
    ) -> None:
        """M-49, g: the pass's ``received`` filter keeps the wait for a list.

        The wait leaves the revision in ``awaiting_criteria``, not in
        ``received`` (``_HOLD_STATUS``); the pass finds it by that status, not
        by the checkpoint, and a restarted worker continues it.
        """
        submission_id = seed["submission_id"]
        answers = _answers(tmp_path)
        config = e2e._config_with_evaluation()
        source = e2e._ListSource()
        router = _RouterDouble(
            session_factory, content={CRITERIA_EVALUATION: e2e._SOLVED}
        )
        with patch(
            "course_supporter.homework.criteria_evaluation.StoredCriteria",
            return_value=source,
        ):
            await _run(
                session_factory, router, _PortDouble(), seed, answers, config=config
            )
            held = await _submission(session_factory, submission_id)
            assert held.status == "awaiting_criteria"
            frozen = await _checkpoint(session_factory, seed["job_id"])
            assert frozen.frozen_reason is FreezeReason.CRITERIA_UNAVAILABLE

            source.appears()
            await e2e._has_criteria(session_factory, submission_id)
            dispatched = await sweep_frozen_revisions(
                session_factory, _queue(), config=config
            )
            assert dispatched == 1
            [_, continuation] = await _jobs(session_factory, submission_id)

            await _run(
                session_factory,
                router,
                _PortDouble(),
                seed,
                answers,
                job_id=continuation.id,
                config=config,
            )

        assert router.count(CRITERIA_EVALUATION) == 1
        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )


# ── No 8: a re-entry after the last stage ─────────────────────────────

_AFTER_THE_LAST_STAGE = ["reviewing", "completed"]


class TestAReentryAfterTheLastStage:
    @pytest.mark.parametrize("entered_as", _AFTER_THE_LAST_STAGE)
    async def test_the_funds_port_is_not_asked(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
        entered_as: str,
    ) -> None:
        await _in_app(session_factory, seed["submission_id"])
        await _all_stages_behind(session_factory, seed, entered_as)
        router = _RouterDouble(session_factory)
        port = _PortDouble()

        await _run(
            session_factory,
            router,
            port,
            seed,
            _answers(tmp_path),
            builder=_BuilderDouble(),
        )

        assert router.calls == []
        assert port.reserved == []

    @pytest.mark.parametrize("entered_as", _AFTER_THE_LAST_STAGE)
    async def test_a_refusing_port_does_not_change_its_status(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
        entered_as: str,
    ) -> None:
        """In production's mode (``in_app``) the finished review is ``completed``."""
        await _in_app(session_factory, seed["submission_id"])
        await _all_stages_behind(session_factory, seed, entered_as)
        router = _RouterDouble(session_factory)

        await _run(
            session_factory,
            router,
            _PortDouble(refuse_first_n=1),
            seed,
            _answers(tmp_path),
            builder=_BuilderDouble(),
        )

        assert router.calls == []
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == "completed"


# ── No 9: the payer changed between the runs ──────────────────────────


class TestThePayerChangedBetweenTheRuns:
    async def test_the_work_does_not_fail_on_an_uncaught_conflict(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The student reserved; then the author took the course's reviews on."""
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        await _consistent(session_factory, journal["tenant_id"])
        held = await _reservation(session_factory, journal["submission_id"])
        assert held.account_id == journal["student_account"]

        submission = await _submission(session_factory, journal["submission_id"])
        async with session_factory() as session:
            task = await session.get(AuthoredDocument, submission.authored_document_id)
            assert task is not None
            await admin.create_payment_rule(
                session,
                actor="test-admin",
                tenant_id=journal["tenant_id"],
                scope=RuleScope.COURSE,
                action_kind=ActionKind.REVIEW,
                course_node_id=task.course_root_id,
            )
            author = await get_or_create_author_account(
                session, tenant_id=journal["tenant_id"]
            )
            await session.commit()
        await _buy(session_factory, author.id, 10_000)

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        await _consistent(session_factory, journal["tenant_id"])
        submission = await _submission(session_factory, journal["submission_id"])
        job = await _job(session_factory, journal["job_id"])
        assert submission.status != "failed", job.error_message


# ── No 15: a continuation the doors refuse ────────────────────────────


class TestAContinuationTheDoorsRefuse:
    async def test_its_reserve_is_released(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The doors read again on the re-entry, and refuse what they read now.

        The doors are deterministic for the same bytes and policy; what
        changes between the runs here is the stored object (read empty), as a
        deploy of the doors' policy would between a hold and its continuation.
        """
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        await _consistent(session_factory, journal["tenant_id"])
        monkeypatch.setattr(e2e, "_SOURCE", "")  # what the download reads now

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        await _consistent(session_factory, journal["tenant_id"])
        refused = await _submission(session_factory, journal["submission_id"])
        assert refused.status == "rejected"
        await _ended_failed(session_factory, journal["submission_id"])


# ── No 24: the frozen stage after a round trip through JSONB ──────────


class TestTheFrozenStageAfterJsonb:
    async def test_a_second_hold_names_the_first_unfinished_stage_of_the_path(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        tmp_path: Path,
    ) -> None:
        """The path lists ``attempt_classifier`` first; JSONB sorts the keys
        of ``stages`` by length, so ``safety`` comes back first."""
        config = _config(stages=["attempt_classifier", "safety"])
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        port = _PortDouble(refuse_first_n=2)
        await _run(session_factory, router, port, seed, answers, config=config)
        first_hold = await _checkpoint(session_factory, seed["job_id"])
        assert first_hold.frozen_stage == "attempt_classifier"

        continuation = await _top_up(session_factory, seed["submission_id"])
        await _run(
            session_factory,
            router,
            port,
            seed,
            answers,
            job_id=continuation,
            config=config,
        )

        assert router.calls == []
        second_hold = await _checkpoint(session_factory, continuation)
        assert second_hold.frozen_reason is FreezeReason.AWAITING_FUNDS
        assert second_hold.frozen_stage == "attempt_classifier"


# ── The rules of the journal (billing, P1-P8) ─────────────────────────


def _stopped_once(stop: LadderStop) -> dict[str, Any]:
    """A router script: ``attempt_classifier`` ends with ``stop``."""
    return {
        "attempt_classifier": lambda: LadderExhaustedError(
            "attempt_classifier", [("mistral", "m", "a limit")], stop=stop
        )
    }


class TestP1OneReserveForTheSubmission:
    async def test_however_many_runs_one_reserve_never_topped_up(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An ``arq.Retry``, a hold at the money ceiling continued by the
        startup pass, a restarted worker: one reservation, reserved once, its
        units as made -- though the estimate doubled between the runs."""
        submission_id = journal["submission_id"]
        config = _paid_config()
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)

        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        await _reserved_once(session_factory, submission_id, RESERVE)
        await _consistent(session_factory, journal["tenant_id"])

        monkeypatch.setattr(path_runner, "review_e_usd", lambda **_: 2 * E)
        await _run(
            session_factory,
            _RouterDouble(
                session_factory, script=_stopped_once(LadderStop.MONEY_CEILING)
            ),
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=config,
        )
        held = await _checkpoint(session_factory, journal["job_id"])
        assert held.frozen_reason is FreezeReason.STAGE_MONEY_CEILING
        await _reserved_once(session_factory, submission_id, RESERVE)
        await _consistent(session_factory, journal["tenant_id"])

        await sweep_frozen_revisions(session_factory, _queue(), config=config)
        continuation = (await _jobs(session_factory, submission_id))[-1].id
        assert continuation != journal["job_id"]
        await _run(
            session_factory,
            _RouterDouble(session_factory),
            journal["port"],
            journal,
            answers,
            job_id=continuation,
            config=config,
        )
        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        await _reserved_once(session_factory, submission_id, RESERVE)
        await _consistent(session_factory, journal["tenant_id"])
        settled = await _moved(session_factory, submission_id)

        await _orphaned(session_factory, continuation)
        await _run(
            session_factory,
            _RouterDouble(session_factory),
            journal["port"],
            journal,
            answers,
            job_id=continuation,
            config=config,
        )

        await _reserved_once(session_factory, submission_id, RESERVE)
        await _ended_completed(session_factory, submission_id)
        assert await _moved(session_factory, submission_id) == settled
        await _consistent(session_factory, journal["tenant_id"])

    async def test_a_continuation_after_awaiting_criteria_reserves_nothing_more(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The fourth re-entry of P1: a hold for the criteria list, ended by
        the list that appears. The continuation keeps the one reservation the
        first run made, its units as made -- though the estimate doubled."""
        from course_supporter.homework.path_continuation import (
            resume_awaiting_criteria,
        )

        submission_id = journal["submission_id"]
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        config = e2e._config_with_evaluation()
        source = e2e._ListSource()
        router = _RouterDouble(
            session_factory, content={CRITERIA_EVALUATION: e2e._SOLVED}
        )

        with patch(
            "course_supporter.homework.criteria_evaluation.StoredCriteria",
            return_value=source,
        ):
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                config=config,
            )
            assert (await _submission(session_factory, submission_id)).status == (
                "awaiting_criteria"
            )
            await _reserved_once(session_factory, submission_id, RESERVE)
            await _consistent(session_factory, journal["tenant_id"])

            monkeypatch.setattr(path_runner, "review_e_usd", lambda **_: 2 * E)
            source.appears()
            await e2e._has_criteria(session_factory, submission_id)
            async with session_factory() as session:
                queued = await resume_awaiting_criteria(
                    session,
                    _queue(),
                    tenant_id=journal["tenant_id"],
                    authored_document_id=(
                        await _submission(session_factory, submission_id)
                    ).authored_document_id,
                    config=config,
                )
            assert queued == 1
            [_, continuation] = await _jobs(session_factory, submission_id)
            await _reserved_once(session_factory, submission_id, RESERVE)
            await _consistent(session_factory, journal["tenant_id"])

            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_id=continuation.id,
                config=config,
            )

        assert router.count(CRITERIA_EVALUATION) == 1
        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        await _reserved_once(session_factory, submission_id, RESERVE)
        await _ended_completed(session_factory, submission_id)
        await _consistent(session_factory, journal["tenant_id"])


class TestP2TheRunsOwnReserveDoesNotHoldIt:
    async def test_a_balance_equal_to_the_reserve_is_continued_and_charged(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """100 units, P = 60, 2E = 100: the first run takes every unit."""
        e_usd = Decimal("0.0555")
        assert (charging.price_of(e_usd), charging.reserve_request(e_usd, None)) == (
            60,
            100,
        )
        monkeypatch.setattr(path_runner, "review_e_usd", lambda **_: e_usd)
        submission_id = journal["submission_id"]
        await _buy(session_factory, journal["student_account"], 100)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)

        await _first_run_requeued(session_factory, journal, router, answers)

        async with session_factory() as session:
            left = await ledger.balance(session, journal["student_account"])
        assert (left.balance, left.reserved, left.available) == (100, 100, 0)
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered", submission.status
        assert router.count("attempt_classifier") == 2
        await _reserved_once(session_factory, submission_id, 100)
        held = await _ended_completed(session_factory, submission_id)
        assert held.fact_units == 9, "safety $0.004 + attempt_classifier $0.006"
        await _consistent(session_factory, journal["tenant_id"])


async def _course_rule(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> tuple[uuid.UUID, uuid.UUID]:
    """The author takes the course's reviews on: (the rule, the author's account)."""
    submission = await _submission(session_factory, world["submission_id"])
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, submission.authored_document_id)
        assert task is not None
        rule = await admin.create_payment_rule(
            session,
            actor="test-admin",
            tenant_id=world["tenant_id"],
            scope=RuleScope.COURSE,
            action_kind=ActionKind.REVIEW,
            course_node_id=task.course_root_id,
        )
        author = await get_or_create_author_account(
            session, tenant_id=world["tenant_id"]
        )
        await session.commit()
        return rule.id, author.id


class TestP3ThePayerChangedBetweenTheRuns:
    """X reserved; today's rule of payment names Y. Y has no units: a
    threshold read on Y, or a reserve asked of it, would show."""

    async def test_a_rule_that_began_while_it_waited_is_settled_on_the_student(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        submission_id = journal["submission_id"]
        student = journal["student_account"]
        await _buy(session_factory, student, 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        _, author = await _course_rule(session_factory, journal)
        accounts = await _accounts(session_factory, journal["tenant_id"])
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        assert await _accounts(session_factory, journal["tenant_id"]) == accounts
        held = await _ended_completed(session_factory, submission_id)
        assert held.account_id == student
        assert await _movements_of(session_factory, author) == []
        debits = [
            m
            for m in await _movements_of(session_factory, student)
            if m.kind == MovementKind.DEBIT.value
        ]
        assert debits
        assert {(m.payer_source, m.rule_id) for m in debits} == {
            (PayerSource.DEFAULT.value, None)
        }
        await _consistent(session_factory, journal["tenant_id"])

    async def test_a_rule_that_ended_while_it_waited_is_settled_on_the_author(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        submission_id = journal["submission_id"]
        student = journal["student_account"]
        rule, author = await _course_rule(session_factory, journal)
        await _buy(session_factory, author, 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        async with session_factory() as session:
            await admin.end_payment_rule(session, rule, actor="test-admin")
            await session.commit()
        accounts = await _accounts(session_factory, journal["tenant_id"])
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        assert await _accounts(session_factory, journal["tenant_id"]) == accounts
        held = await _ended_completed(session_factory, submission_id)
        assert held.account_id == author
        assert await _movements_of(session_factory, student) == []
        debits = [
            m
            for m in await _movements_of(session_factory, author)
            if m.kind == MovementKind.DEBIT.value
        ]
        assert debits
        assert {(m.payer_source, m.rule_id) for m in debits} == {
            (PayerSource.COURSE_RULE.value, rule)
        }
        await _consistent(session_factory, journal["tenant_id"])

    async def test_a_reserve_released_on_the_former_payer_charges_nobody(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        submission_id = journal["submission_id"]
        student = journal["student_account"]
        await _buy(session_factory, student, 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)
        await _first_run_requeued(session_factory, journal, router, answers)
        async with session_factory() as session:
            await release_stale_reservations(
                session,
                datetime.now(UTC) + timedelta(days=2),
                older_than=timedelta(hours=24),
            )
            await session.commit()
        _, author = await _course_rule(session_factory, journal)
        accounts = await _accounts(session_factory, journal["tenant_id"])
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        assert router.count("attempt_classifier") == 2, "the re-entry was let in"
        assert await _accounts(session_factory, journal["tenant_id"]) == accounts
        held = await _reservation(session_factory, submission_id)
        assert (held.account_id, held.state) == (student, "released")
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE,
            MovementKind.RESERVE_RELEASE.value: RESERVE,
        }, "S3: no charge"
        assert await _movements_of(session_factory, author) == []
        await _consistent(session_factory, journal["tenant_id"])


class TestP4OneOfTwoEnds:
    """COMPLETED: ``_ended_completed``, asserted by P1, P2, P3, P5 and P6.
    FAILED: here, and in No 15."""

    async def test_a_failure_releases_the_reserve_whole(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        await _buy(session_factory, journal["student_account"], 10_000)
        router = _RouterDouble(
            session_factory,
            script={"attempt_classifier": lambda: RuntimeError("the SDK broke")},
        )

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            _answers(tmp_path),
            config=_paid_config(),
        )

        assert (
            await _submission(session_factory, journal["submission_id"])
        ).status == ("failed")
        await _ended_failed(session_factory, journal["submission_id"])
        await _consistent(session_factory, journal["tenant_id"])


async def _paid_calls(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> int:
    """The calls of the submission's jobs that were priced (``unit_type`` set)."""
    async with session_factory() as session:
        return int(
            await session.scalar(
                select(func.count(ExternalServiceCall.id))
                .join(Job, Job.id == ExternalServiceCall.job_id)
                .where(
                    Job.subject_id == submission_id,
                    ExternalServiceCall.unit_type.is_not(None),
                )
            )
            or 0
        )


async def _debit_rows(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> int:
    async with session_factory() as session:
        return int(
            await session.scalar(
                select(func.count(BillingMovement.id)).where(
                    BillingMovement.action_kind == ActionKind.REVIEW.value,
                    BillingMovement.action_key == str(submission_id),
                    BillingMovement.kind == MovementKind.DEBIT.value,
                )
            )
            or 0
        )


class TestP5ASettlementThatFailsIsAskedAgain:
    """Billing's answer of 18.12: a settlement that raised re-queues the run
    (``arq.Retry``, at least 60 s later); the re-entry asks no model, only
    delivers and settles (P6). At most three such re-queues, never past the
    queue's ``worker_max_tries``; then an ERROR, and the reserve is left to
    the stale-reserve release (S3)."""

    async def test_it_fails_once_and_the_retry_settles_it_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        submission_id = journal["submission_id"]
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        settles = charging.finish
        _settling_fails(monkeypatch)

        with capture_logs() as logs, pytest.raises(Retry) as requeued:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=1,
                config=_paid_config(),
            )

        assert (requeued.value.defer_score or 0) >= 60_000
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        held = await _reservation(session_factory, submission_id)
        assert held.state == "active"
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE
        }
        assert [
            e["log_level"] for e in logs if e["event"] == "path_settle_retrying"
        ] == ["warning"]
        assert not [e for e in logs if e["event"] == "path_settle_given_up"]
        assert (await _checkpoint(session_factory, journal["job_id"])).retries == 1
        await _consistent(session_factory, journal["tenant_id"])
        paid = await _paid_calls(session_factory, submission_id)
        assert paid > 0

        monkeypatch.setattr(charging, "finish", settles)
        # The re-entry opens no door: no file, no reading, nothing to fail on
        # before the settlement.
        doors = AsyncMock(side_effect=AssertionError("the doors were opened"))
        with patch.object(path_runner, "_open_the_doors", doors):
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=2,
                config=_paid_config(),
            )

        assert doors.await_count == 0
        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        await _ended_completed(session_factory, submission_id)
        assert await _debit_rows(session_factory, submission_id) == 1
        settled = await _moved(session_factory, submission_id)
        await _consistent(session_factory, journal["tenant_id"])

        await _orphaned(session_factory, journal["job_id"])
        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=1,
            config=_paid_config(),
        )

        assert await _moved(session_factory, submission_id) == settled
        assert await _debit_rows(session_factory, submission_id) == 1
        assert await _paid_calls(session_factory, submission_id) == paid
        await _consistent(session_factory, journal["tenant_id"])

    @pytest.mark.parametrize(
        ("max_tries", "requeues"),
        [(3, 2), (10, 3)],
        ids=["the_queues_tries", "three_of_its_own"],
    )
    async def test_it_always_fails_and_the_review_stands_unsettled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        max_tries: int,
        requeues: int,
    ) -> None:
        submission_id = journal["submission_id"]
        monkeypatch.setattr(get_settings(), "worker_max_tries", max_tries)
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        _settling_fails(monkeypatch)

        paid: int | None = None
        for job_try in range(1, requeues + 1):
            with pytest.raises(Retry):
                await _run(
                    session_factory,
                    router,
                    journal["port"],
                    journal,
                    answers,
                    job_try=job_try,
                    config=_paid_config(),
                )
            checkpoint = await _checkpoint(session_factory, journal["job_id"])
            assert checkpoint.retries == job_try
            await _consistent(session_factory, journal["tenant_id"])
            if paid is None:
                paid = await _paid_calls(session_factory, submission_id)
            assert await _paid_calls(session_factory, submission_id) == paid

        with capture_logs() as logs:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=requeues + 1,
                config=_paid_config(),
            )

        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        held = await _reservation(session_factory, submission_id)
        assert held.state == "active"
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE
        }
        (given_up,) = [e for e in logs if e["event"] == "path_settle_given_up"]
        assert given_up["log_level"] == "error"
        assert given_up["submission_id"] == str(submission_id)
        assert given_up["action_key"] == str(submission_id)
        assert given_up["retries"] == requeues
        await _consistent(session_factory, journal["tenant_id"])


def _finishing_fails(monkeypatch: pytest.MonkeyPatch, *, times: int | None) -> None:
    """The finish raises at its end, ``times`` times (``None``: every time).

    It raises after the finish did its work -- the status written and
    committed -- as a lost connection on its last commit would (M-49, a).
    """
    finishes = path_runner._finish
    failed: list[int] = []

    async def _flaky(*args: Any, **kwargs: Any) -> None:
        await finishes(*args, **kwargs)
        if times is None or len(failed) < times:
            failed.append(1)
            raise RuntimeError("the database went away at the last commit")

    monkeypatch.setattr(path_runner, "_finish", _flaky)


class TestAFinishThatFailsIsAskedAgain:
    """M-49, a (Billing's choice B, 19.12): a finish that raised re-queues the
    run with the settlement's own mechanism, count and limits -- unless the
    caller's webhook already took the ``reviewed`` event. In the portal's
    mode (``in_app``, production) there is no event, so every failure of the
    finish is asked again; the review ends ``completed`` there, never
    ``delivered``."""

    async def test_it_fails_once_and_the_retry_settles_it_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        submission_id = journal["submission_id"]
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        _finishing_fails(monkeypatch, times=1)

        with capture_logs() as logs, pytest.raises(Retry) as requeued:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=1,
                config=_paid_config(),
            )

        assert (requeued.value.defer_score or 0) >= 60_000
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        assert (await _reservation(session_factory, submission_id)).state == "active"
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE
        }
        assert [e["step"] for e in logs if e["event"] == "path_settle_retrying"] == [
            "finish"
        ]
        assert (await _checkpoint(session_factory, journal["job_id"])).retries == 1
        await _consistent(session_factory, journal["tenant_id"])
        paid = await _paid_calls(session_factory, submission_id)
        assert paid > 0

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        await _ended_completed(session_factory, submission_id)
        assert await _debit_rows(session_factory, submission_id) == 1
        settled = await _moved(session_factory, submission_id)
        await _consistent(session_factory, journal["tenant_id"])

        await _orphaned(session_factory, journal["job_id"])
        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=1,
            config=_paid_config(),
        )

        assert await _moved(session_factory, submission_id) == settled
        assert await _debit_rows(session_factory, submission_id) == 1
        assert await _paid_calls(session_factory, submission_id) == paid
        await _consistent(session_factory, journal["tenant_id"])

    async def test_it_always_fails_and_is_settled_once_before_giving_up(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The re-queues spent, the review the student has is settled once
        before the run gives up (ultrareview of #779, 5)."""
        submission_id = journal["submission_id"]
        requeues = get_settings().worker_max_tries - 1
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        _finishing_fails(monkeypatch, times=None)

        paid: int | None = None
        for job_try in range(1, requeues + 1):
            with pytest.raises(Retry):
                await _run(
                    session_factory,
                    router,
                    journal["port"],
                    journal,
                    answers,
                    job_try=job_try,
                    config=_paid_config(),
                )
            assert (await _checkpoint(session_factory, journal["job_id"])).retries == (
                job_try
            )
            await _consistent(session_factory, journal["tenant_id"])
            if paid is None:
                paid = await _paid_calls(session_factory, submission_id)
            assert await _paid_calls(session_factory, submission_id) == paid

        with capture_logs() as logs:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=requeues + 1,
                config=_paid_config(),
            )

        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "complete", "nothing raised past the body"
        await _ended_completed(session_factory, submission_id)
        assert await _debit_rows(session_factory, submission_id) == 1
        assert not [e for e in logs if e["event"] == "path_settle_retrying"]
        assert not [e for e in logs if e["event"] == "path_settle_given_up"]
        await _consistent(session_factory, journal["tenant_id"])

    @pytest.mark.parametrize("settles", [True, False], ids=["settles", "fails"])
    async def test_spent_before_the_event_it_is_settled_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        settles: bool,
    ) -> None:
        """(d) Mode 1 (a webhook): every finish raises after ``completed``
        and before the ``reviewed`` event. With the re-queues spent, one
        settlement: settled (P4); or, when it raises too, the reserve active
        and an ERROR (ultrareview of #779, 5)."""
        from course_supporter.homework import webhook

        submission_id = journal["submission_id"]
        requeues = get_settings().worker_max_tries - 1
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)

        def _no_payload(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the payload could not be built")

        monkeypatch.setattr(webhook, "build_reviewed_payload", _no_payload)

        for job_try in range(1, requeues + 1):
            with pytest.raises(Retry):
                await _run(
                    session_factory,
                    router,
                    journal["port"],
                    journal,
                    answers,
                    job_try=job_try,
                    config=_paid_config(),
                )
            assert (await _submission(session_factory, submission_id)).status == (
                "completed"
            )
            assert (
                await _reservation(session_factory, submission_id)
            ).state == "active"
            await _consistent(session_factory, journal["tenant_id"])
        paid = await _paid_calls(session_factory, submission_id)
        if not settles:
            _settling_fails(monkeypatch)

        with capture_logs() as logs:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=requeues + 1,
                config=_paid_config(),
            )

        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "complete", job.error_message
        given_up = [e for e in logs if e["event"] == "path_settle_given_up"]
        if settles:
            await _ended_completed(session_factory, submission_id)
            assert await _debit_rows(session_factory, submission_id) == 1
            assert given_up == []
        else:
            held = await _reservation(session_factory, submission_id)
            assert held.state == "active"
            assert await _moved(session_factory, submission_id) == {
                MovementKind.RESERVE.value: RESERVE
            }
            (error,) = given_up
            assert error["log_level"] == "error"
            assert error["submission_id"] == str(submission_id)
            assert error["action_key"] == str(submission_id)
            assert (error["step"], error["event_sent"]) == ("finish", False)
        await _consistent(session_factory, journal["tenant_id"])

    async def test_an_event_already_sent_is_settled_once_and_not_sent_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(v) Mode 1 (a webhook): the caller took ``reviewed``, then the write
        of ``delivered`` failed. A re-queue would send the event twice, so the
        review is settled once, there and then (M-51, 2)."""
        submission_id = journal["submission_id"]
        await _buy(session_factory, journal["student_account"], 10_000)
        router = _RouterDouble(session_factory)
        events = _delivered_fails_after_the_event(monkeypatch)

        with capture_logs() as logs:
            # No ``arq.Retry``: the run returns, and the seam ends the job.
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                _answers(tmp_path),
                config=_paid_config(),
            )

        assert len(events) == 1, "one reviewed event, never a second"
        assert router.calls == _STAGES
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "complete", job.error_message
        await _ended_completed(session_factory, submission_id)
        assert await _debit_rows(session_factory, submission_id) == 1
        assert not [e for e in logs if e["event"] == "path_settle_retrying"]
        assert not [e for e in logs if e["event"] == "path_settle_given_up"]
        await _consistent(session_factory, journal["tenant_id"])

    async def test_an_event_already_sent_whose_settlement_fails_stands_unsettled(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(g) The same, and the one settlement raises: no re-queue, the
        review ``completed``, the reserve active, an ERROR that the event went
        out (M-51, 2)."""
        submission_id = journal["submission_id"]
        await _buy(session_factory, journal["student_account"], 10_000)
        router = _RouterDouble(session_factory)
        events = _delivered_fails_after_the_event(monkeypatch)
        _settling_fails(monkeypatch)

        with capture_logs() as logs:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                _answers(tmp_path),
                config=_paid_config(),
            )

        assert len(events) == 1, "one reviewed event, never a second"
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "complete", job.error_message
        assert (await _reservation(session_factory, submission_id)).state == "active"
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE
        }
        assert not [e for e in logs if e["event"] == "path_settle_retrying"]
        assert [e["event"] for e in logs if e["event"] == "path_settle_failed"] == [
            "path_settle_failed"
        ], "the settlement was asked once"
        (given_up,) = [e for e in logs if e["event"] == "path_settle_given_up"]
        assert given_up["log_level"] == "error"
        assert given_up["submission_id"] == str(submission_id)
        assert given_up["action_key"] == str(submission_id)
        assert (given_up["step"], given_up["event_sent"]) == ("finish", True)
        await _consistent(session_factory, journal["tenant_id"])


def _delivered_fails_after_the_event(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The write of ``delivered`` raises; the ``reviewed`` events built, counted."""
    from course_supporter.homework import webhook
    from course_supporter.storage.homework_repository import HomeworkRepository

    updates = HomeworkRepository.update_status

    async def _delivered_fails(self: Any, sid: Any, status: str, **kw: Any) -> Any:
        if status == "delivered":
            raise RuntimeError("the database went away after the webhook")
        return await updates(self, sid, status, **kw)

    monkeypatch.setattr(HomeworkRepository, "update_status", _delivered_fails)
    payloads = webhook.build_reviewed_payload
    events: list[int] = []

    def _counted(*args: Any, **kwargs: Any) -> Any:
        events.append(1)
        return payloads(*args, **kwargs)

    monkeypatch.setattr(webhook, "build_reviewed_payload", _counted)
    return events


def _completing_fails(monkeypatch: pytest.MonkeyPatch, *, times: int | None) -> None:
    """The write of ``completed`` raises, ``times`` times (``None``: every time).

    The finish fails before the review is given (M-51, 1): the result and
    the status go back with the rollback, and the submission is
    ``reviewing``.
    """
    from course_supporter.storage.homework_repository import HomeworkRepository

    updates = HomeworkRepository.update_status
    failed: list[int] = []

    async def _completed_fails(self: Any, sid: Any, status: str, **kw: Any) -> Any:
        if status == "completed" and (times is None or len(failed) < times):
            failed.append(1)
            raise RuntimeError("the database went away before completed")
        return await updates(self, sid, status, **kw)

    monkeypatch.setattr(HomeworkRepository, "update_status", _completed_fails)


class TestAFinishThatFailsBeforeTheReviewIsGiven:
    """M-51, 1: a finish that raised before ``completed`` was committed is
    re-queued while the queue has attempts; on its last attempt the review
    was never given, and it fails as before the re-queue -- ``failed``, the
    reserve released whole, the job failed."""

    async def test_on_the_last_attempt_it_fails_and_releases_the_reserve(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(a)"""
        submission_id = journal["submission_id"]
        last = get_settings().worker_max_tries
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        _completing_fails(monkeypatch, times=None)

        for job_try in range(1, last):
            with pytest.raises(Retry):
                await _run(
                    session_factory,
                    router,
                    journal["port"],
                    journal,
                    answers,
                    job_try=job_try,
                    config=_paid_config(),
                )
            assert (await _submission(session_factory, submission_id)).status == (
                "reviewing"
            )
            assert (
                await _reservation(session_factory, submission_id)
            ).state == "active"
            await _consistent(session_factory, journal["tenant_id"])
        paid = await _paid_calls(session_factory, submission_id)

        with capture_logs() as logs:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=last,
                config=_paid_config(),
            )

        assert router.calls == _STAGES, "no stage ran again"
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == ("failed")
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "failed"
        await _ended_failed(session_factory, submission_id)
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE,
            MovementKind.RESERVE_RELEASE.value: RESERVE,
        }
        assert not [e for e in logs if e["event"] == "path_settle_given_up"]
        await _consistent(session_factory, journal["tenant_id"])

    async def test_with_attempts_left_it_is_re_queued(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(b) The re-queue, the review ``reviewing``; the re-entry gives and
        settles it once."""
        submission_id = journal["submission_id"]
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        _completing_fails(monkeypatch, times=1)

        with capture_logs() as logs, pytest.raises(Retry) as requeued:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                job_try=1,
                config=_paid_config(),
            )

        assert (requeued.value.defer_score or 0) >= 60_000
        assert (await _submission(session_factory, submission_id)).status == (
            "reviewing"
        )
        assert (await _reservation(session_factory, submission_id)).state == "active"
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: RESERVE
        }
        assert [e["step"] for e in logs if e["event"] == "path_settle_retrying"] == [
            "finish"
        ]
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert router.calls == _STAGES, "no stage ran again"
        assert (await _submission(session_factory, submission_id)).status == (
            "completed"
        )
        await _ended_completed(session_factory, submission_id)
        assert await _debit_rows(session_factory, submission_id) == 1
        await _consistent(session_factory, journal["tenant_id"])


_UNSAFE = (
    '{"source": "stage2", "is_safe": false, "violations": ["prompt_injection"], '
    '"confidence": 0.99, "reasoning": "it tells the reviewer what to say"}'
)

_ENDED_BY_A_STAGE = [
    pytest.param("rejected", {"safety": _UNSAFE}, ["safety"], id="rejected"),
    pytest.param(
        "mismatch",
        {"attempt_classifier": e2e._OFF_TASK},
        _STAGES,
        id="mismatch",
    ),
]


class TestASettlementThatFailsAfterAStageEndedThePath:
    """Billing's word of 19.12 on item (v), option B: the settlement of a
    submission a stage ended -- refused by the safety check, or not the task
    -- is NOT asked again. No re-queue, the status stays, the reserve stays
    active for the stale-reserve release, nothing is charged (S3); an ERROR
    names the submission, its action key and the status it ended in."""

    @pytest.mark.parametrize(("ended_as", "content", "ran"), _ENDED_BY_A_STAGE)
    async def test_it_is_not_asked_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        ended_as: str,
        content: dict[str, str],
        ran: list[str],
    ) -> None:
        submission_id = journal["submission_id"]
        await _in_app(session_factory, submission_id)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, content=content)
        _settling_fails(monkeypatch)

        with capture_logs() as logs:
            # No ``arq.Retry``: the run returns, and the seam ends the job.
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                config=_paid_config(),
            )

        assert router.calls == ran
        paid = await _paid_calls(session_factory, submission_id)
        assert paid == len(ran), "the stages that ran, and nothing after them"
        assert (await _submission(session_factory, submission_id)).status == (ended_as)
        job = await _job(session_factory, journal["job_id"])
        assert job.status == "complete", job.error_message
        held = await _reservation(session_factory, submission_id)
        assert held.state == ReservationState.ACTIVE.value
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: held.units
        }
        assert not [e for e in logs if e["event"] == "path_settle_retrying"]
        (given_up,) = [e for e in logs if e["event"] == "path_settle_given_up"]
        assert given_up["log_level"] == "error"
        assert given_up["submission_id"] == str(submission_id)
        assert given_up["action_key"] == str(submission_id)
        assert given_up["ended_as"] == ended_as
        assert given_up["retries"] == 0
        # The one writer of the event (ultrareview of #779, 6): its fields.
        assert (given_up["step"], given_up["job_try"], given_up["event_sent"]) == (
            "settle",
            1,
            False,
        )
        await _consistent(session_factory, journal["tenant_id"])

        # Run again, as ``/jobs/{id}/reactivate`` re-queues the job (the
        # seam skips a job at rest, so it goes back to ``queued`` first): the
        # body ends at its door (finding 4) -- no model, no settlement, the
        # reserve as it was.
        async with session_factory() as session:
            await session.execute(
                update(Job).where(Job.id == journal["job_id"]).values(status="queued")
            )
            await session.commit()
        with capture_logs() as again:
            await _run(
                session_factory,
                router,
                journal["port"],
                journal,
                answers,
                config=_paid_config(),
            )

        assert [e["status"] for e in again if e["event"] == "path_already_ended"] == [
            ended_as
        ]
        assert not [e for e in again if e["event"] == "path_settle_given_up"]
        assert router.calls == ran
        assert await _paid_calls(session_factory, submission_id) == paid
        assert (await _submission(session_factory, submission_id)).status == (ended_as)
        assert (await _reservation(session_factory, submission_id)).state == (
            ReservationState.ACTIVE.value
        )
        assert await _moved(session_factory, submission_id) == {
            MovementKind.RESERVE.value: held.units
        }
        await _consistent(session_factory, journal["tenant_id"])


async def test_a_count_that_cannot_be_saved_still_requeues() -> None:
    """P5: the outage that failed the settlement may fail the checkpoint's
    write too -- the re-queue stands, the count is only logged as lost."""

    class _Refusing:
        async def release_remainder(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the journal did not answer")

    session = AsyncMock()
    checkpoint = PathCheckpoint.started(
        PathKey(AssignmentType.TASK, SubmissionState.FIRST), list(_STAGES)
    )
    with (
        patch.object(
            path_runner,
            "save_checkpoint",
            AsyncMock(side_effect=RuntimeError("the database went away")),
        ),
        capture_logs() as logs,
    ):
        again = await path_runner._settle_or_retry(
            session,
            _Refusing(),  # type: ignore[arg-type]
            SubmissionContext(
                tenant_id=uuid.uuid4(),
                student_id=uuid.uuid4(),
                submission_id=uuid.uuid4(),
                path_key=PathKey(AssignmentType.TASK, SubmissionState.FIRST),
            ),
            job_id=uuid.uuid4(),
            checkpoint=checkpoint,
            retried=0,
            job_try=1,
        )

    assert isinstance(again, Retry)
    session.rollback.assert_awaited_once()
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "path_settle_failed",
        "path_settle_count_not_saved",
        "path_settle_retrying",
    ]


class _DiesBeforeSettling(funds.LedgerFundsPort):
    """The journal's port in a worker that dies once the review is delivered."""

    async def release_remainder(
        self, context: SubmissionContext, outcome: SubmissionOutcome
    ) -> None:
        if outcome is SubmissionOutcome.COMPLETED:
            raise _WorkerDied
        await super().release_remainder(context, outcome)


class TestP6ADeliveredReviewIsSettled:
    async def test_the_reentry_settles_it_and_a_second_writes_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        submission_id = journal["submission_id"]
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory)
        with pytest.raises(_WorkerDied):
            await _run(
                session_factory,
                router,
                _DiesBeforeSettling(session_factory),
                journal,
                answers,
                config=_paid_config(),
            )
        assert (await _submission(session_factory, submission_id)).status == (
            "delivered"
        )
        assert (await _reservation(session_factory, submission_id)).state == "active"
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            config=_paid_config(),
        )

        assert router.calls == _STAGES, "nothing ran again"
        await _ended_completed(session_factory, submission_id)
        settled = await _moved(session_factory, submission_id)
        await _consistent(session_factory, journal["tenant_id"])

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            config=_paid_config(),
        )

        assert await _moved(session_factory, submission_id) == settled
        await _consistent(session_factory, journal["tenant_id"])


def _review_of(world: dict[str, Any], task_type: AssignmentType) -> SubmissionContext:
    return SubmissionContext(
        tenant_id=world["tenant_id"],
        student_id=world["student_id"],
        submission_id=world["submission_id"],
        path_key=PathKey(task_type, SubmissionState.FIRST),
        expected_usd=E,
    )


class TestP8WhatThisDoesNotChange:
    """Locks of today's behaviour. The third has a twin that stays as it was:
    ``test_billing_charging_db.py::TestStudentReview::
    test_a_reserve_released_while_held_charges_nothing``."""

    async def test_the_paths_test_mode_reserves_and_charges_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: True)
        await _buy(session_factory, journal["student_account"], 10_000)
        answers = _answers(tmp_path)
        router = _RouterDouble(session_factory, script=_exhausted_once(), once=True)

        await _first_run_requeued(session_factory, journal, router, answers)
        await _consistent(session_factory, journal["tenant_id"])
        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        assert (
            await _submission(session_factory, journal["submission_id"])
        ).status == ("delivered")
        assert await _movements_of(session_factory, journal["student_account"]) == []
        assert await _moved(session_factory, journal["submission_id"]) == {}
        await _consistent(session_factory, journal["tenant_id"])

    async def test_a_test_without_a_model_is_free_with_or_without_units(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
    ) -> None:
        port = journal["port"]
        context = _review_of(journal, AssignmentType.TEST)

        empty = await port.check_and_reserve(context, 1.0)
        await _buy(session_factory, journal["student_account"], 1)
        first = await port.check_and_reserve(context, 1.0)
        again = await port.check_and_reserve(context, 1.0)  # a re-entry
        await port.release_remainder(context, SubmissionOutcome.COMPLETED)

        assert [a.decision for a in (empty, first, again)] == [
            FundsDecision.ALLOWED
        ] * 3
        assert await _moved(session_factory, journal["submission_id"]) == {}
        async with session_factory() as session:
            left = await ledger.balance(session, journal["student_account"])
        assert left.available == 1
        await _consistent(session_factory, journal["tenant_id"])

    async def test_a_reserve_released_on_the_same_payer_reads_the_threshold(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
    ) -> None:
        """S3 on today's payer: the threshold is read again, the released
        reserve is handed back (no new one), the end charges nothing."""
        port = journal["port"]
        student = journal["student_account"]
        context = _review_of(journal, AssignmentType.TASK)
        await _buy(session_factory, student, BALANCE)
        assert (await port.check_and_reserve(context, 1.0)).decision is (
            FundsDecision.ALLOWED
        )
        async with session_factory() as session:
            await release_stale_reservations(
                session,
                datetime.now(UTC) + timedelta(days=2),
                older_than=timedelta(hours=24),
            )
            await ledger.reserve(  # another action takes what the threshold reads
                session,
                action_kind=ActionKind.REVIEW,
                action_key="another-review",
                account_id=student,
                units=BALANCE - PRICE + 1,
            )
            await session.commit()
        await _consistent(session_factory, journal["tenant_id"])

        short = await port.check_and_reserve(context, 1.0)
        async with session_factory() as session:
            await ledger.release(
                session, action_kind=ActionKind.REVIEW, action_key="another-review"
            )
            await session.commit()
        enough = await port.check_and_reserve(context, 1.0)
        await port.release_remainder(context, SubmissionOutcome.COMPLETED)

        assert (short.decision, enough.decision) == (
            FundsDecision.REFUSED,
            FundsDecision.ALLOWED,
        )
        held = await _reservation(session_factory, journal["submission_id"])
        assert held.state == "released"
        await _reserved_once(session_factory, journal["submission_id"], RESERVE)
        moved = await _moved(session_factory, journal["submission_id"])
        assert MovementKind.DEBIT.value not in moved, "S3: no charge"
        await _consistent(session_factory, journal["tenant_id"])
