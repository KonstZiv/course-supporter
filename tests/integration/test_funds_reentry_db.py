"""M-44, task 1, step 1: the funds port on a re-entry into the path.

Reproductions, not fixes. Each test states the RIGHT behaviour of a run that
enters the new path again -- a continuation after a hold, an ``arq.Retry``, a
restarted worker, the startup pass (``path_continuation.py``) -- and is marked
``xfail(strict=True)`` while the code on ``b64732a8`` behaves otherwise; the
mark names the finding (zone 1 of the review). Once a fix lands, the strict
mark fails the run and has to be taken off.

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

import pytest
from arq import Retry
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing import admin, charging, funds, ledger
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.kinds import ActionKind, MovementKind, RuleScope
from course_supporter.billing.stale_reserves import release_stale_reservations
from course_supporter.homework import path_runner
from course_supporter.homework.path_checkpoint import (
    FreezeReason,
    PathCheckpoint,
    save_checkpoint,
)
from course_supporter.homework.path_config import PathConfig, PathKey, SubmissionState
from course_supporter.homework.path_continuation import sweep_frozen_revisions
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    BillingReservation,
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


# ── No 2: the run's own reserve, and a released one ───────────────────


class TestTheRunsOwnReserveOnReentry:
    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 2: власний резерв блокує повторний вхід (awaiting_funds)",
    )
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

        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "delivered"

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 2: після звільнення резерву за часом повторний вхід "
            "отримує звільнену резервацію, рецензія без списання"
        ),
    )
    async def test_a_reentry_after_the_stale_release_is_charged(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The run asks the port again after the nightly release: a new hold.

        Not ``test_billing_charging_db``'s S3 case: there nothing re-enters the
        path after the release and the end is charged nothing by decision.
        Here the re-entry asks the port again, is allowed, and runs paid
        stages.
        """
        await _buy(session_factory, journal["student_account"], 10_000)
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

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            answers,
            job_try=2,
            config=_paid_config(),
        )

        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "delivered"
        assert router.count("attempt_classifier") == 2, "paid stages ran again"
        moved = await _moved(session_factory, journal["submission_id"])
        assert moved.get(MovementKind.DEBIT.value, 0) > 0, moved


# ── No 3: a failure after the review was completed ────────────────────


def _settling_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settlement of a finished review raises (the journal was unreachable)."""

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the journal did not answer")

    monkeypatch.setattr(charging, "finish", _boom)


class TestAFailureAfterTheReviewWasCompleted:
    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 3: збій після завершення переводить completed у failed",
    )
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

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            _answers(tmp_path),
            config=_paid_config(),
        )

        assert router.calls == _STAGES, "every stage ran and was paid for"
        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "completed"

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 3: збій після завершення звільняє резерв без списання "
            "(release_remainder(FAILED))"
        ),
    )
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

        await _run(
            session_factory,
            router,
            journal["port"],
            journal,
            _answers(tmp_path),
            config=_paid_config(),
        )

        assert router.calls == _STAGES, "every stage ran and was paid for"
        held = await _reservation(session_factory, journal["submission_id"])
        moved = await _moved(session_factory, journal["submission_id"])
        assert held.state != "released", moved


# ── No 4: a submission that has already ended, run again ──────────────

_ENDED = ["rejected", "mismatch", "failed"]


class TestAnEndedSubmissionRunAgain:
    """A job re-queued for a submission that ended (``/jobs/{id}/reactivate``
    writes ``failed -> queued`` on the JOB only); the seed's queued job stands
    for it."""

    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 4: подача в кінцевому статусі проходить платні стадії",
    )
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

    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 4: подача в кінцевому статусі закінчується ValueError",
    )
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
    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 7: frozen_reason переноситься в новий джоб, обхід "
            "запускає failed-подачу знову"
        ),
    )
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


# ── No 8: a re-entry after the last stage ─────────────────────────────

_AFTER_THE_LAST_STAGE = ["reviewing", "completed"]


class TestAReentryAfterTheLastStage:
    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 8: повторний вхід у reviewing/completed питає порт коштів",
    )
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

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 8: відмова порту на повторному вході веде "
            "completed -> awaiting_funds -> ValueError -> failed"
        ),
    )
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
    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 9: ключ зарезервовано на іншому рахунку, "
            "BillingConflictError -> failed (очікування уточнить Білінг)"
        ),
    )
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

        submission = await _submission(session_factory, journal["submission_id"])
        job = await _job(session_factory, journal["job_id"])
        assert submission.status != "failed", job.error_message


# ── No 15: a continuation the doors refuse ────────────────────────────


class TestAContinuationTheDoorsRefuse:
    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 15: продовжена робота, відкинута дверима, тримає резерв",
    )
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

        refused = await _submission(session_factory, journal["submission_id"])
        assert refused.status == "rejected"
        held = await _reservation(session_factory, journal["submission_id"])
        assert held.state == "released"


# ── No 24: the frozen stage after a round trip through JSONB ──────────


class TestTheFrozenStageAfterJsonb:
    @pytest.mark.xfail(
        strict=True,
        reason="М-44 з1 № 24: frozen_stage залежить від порядку ключів JSONB",
    )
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
