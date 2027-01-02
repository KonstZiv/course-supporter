"""The term of a submission's run: what ends with it, and what does not.

A real ``arq.Worker`` runs the real task, seam, body and journal. The run has a
term of its own (``settings.homework_review_term_s``), shorter than ARQ's, and
fails as any other failed run does when it ends: ARQ's own term is a
cancellation, which no ``except Exception`` of the body or the seam sees.

Requires ``docker compose up -d``; run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
import signal
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import psycopg
import pytest
from arq import Retry
from arq.connections import ArqRedis
from arq.typing import WorkerCoroutine
from arq.worker import Worker
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from course_supporter.api.tasks import arq_process_homework
from course_supporter.billing import ledger
from course_supporter.billing.stale_reserves import release_stale_reservations
from course_supporter.config import HOMEWORK_FAILURE_MARGIN_S, get_settings
from course_supporter.enqueue import dispatch_homework
from course_supporter.homework.student_turn import turn_key
from course_supporter.storage.orm import HomeworkSubmission, Job
from tests._helpers.redis_isolation import redis_test_settings
from tests.integration import test_funds_reentry_db as reentry
from tests.integration import test_path_e2e_stages_db as e2e

pytestmark = [pytest.mark.requires_db, pytest.mark.requires_redis]

seed = e2e.seed
journal = reentry.journal

_RUNNER = "course_supporter.homework.path_runner."
Factory = async_sessionmaker[AsyncSession]


class _SilentModel(e2e._RouterDouble):
    """A router whose second stage does not answer while ``silent``."""

    def __init__(self, session_factory: Factory) -> None:
        super().__init__(session_factory)
        self.silent = True
        self.asked = asyncio.Event()

    async def execute_stage(self, stage: Any, stage_name: str, /, **kw: Any) -> Any:
        if stage_name == "attempt_classifier" and self.silent:
            self.calls.append(stage_name)
            self.asked.set()
            await asyncio.sleep(3600)
        return await super().execute_stage(stage, stage_name, **kw)


@contextmanager
def _term(seconds: int) -> Iterator[None]:
    """The run's own term, through the setting it is counted from."""
    settings = get_settings()
    with patch.object(
        settings, "homework_worker_job_timeout", HOMEWORK_FAILURE_MARGIN_S + seconds
    ):
        yield


@contextmanager
def _wired(port: Any, webhook: AsyncMock | None = None) -> Iterator[None]:
    with (
        patch(_RUNNER + "get_path_config", return_value=reentry._paid_config()),
        patch(_RUNNER + "get_result_builder", return_value=None),
        patch(_RUNNER + "build_funds_port", return_value=port),
        patch(
            "course_supporter.homework.webhook.deliver_webhook",
            new=webhook or AsyncMock(return_value=True),
        ),
    ):
        yield


@asynccontextmanager
async def _worker(ctx: dict[str, Any], *, arq_term: float) -> AsyncGenerator[Worker]:
    worker = Worker(
        functions=[cast(WorkerCoroutine, arq_process_homework)],
        queue_name="homework",
        redis_settings=redis_test_settings(),
        ctx=ctx,
        burst=True,
        handle_signals=False,
        poll_delay=0.05,
        max_jobs=1,
        max_tries=3,
        job_timeout=arq_term,
    )
    try:
        yield worker
    finally:
        await worker.close()


async def _queue_it(factory: Factory, redis: ArqRedis, ids: dict[str, Any]) -> None:
    async with factory() as session:
        await dispatch_homework(
            redis=redis,
            session=session,
            job_id=ids["job_id"],
            submission_id=ids["submission_id"],
        )


async def _ended(factory: Factory, ids: dict[str, Any]) -> tuple[str, str, str]:
    """The job's status, the submission's and the reserve's."""
    job = await e2e._job(factory, ids["job_id"])
    submission = await e2e._submission(factory, ids["submission_id"])
    held = await reentry._reservation(factory, ids["submission_id"])
    return job.status, submission.status, held.state


async def _the_same_work_again(factory: Factory, ids: dict[str, Any]) -> dict[str, Any]:
    """A new submission of the same student at the same task, its job queued."""
    async with factory() as session:
        first = await session.get(HomeworkSubmission, ids["submission_id"])
        assert first is not None
        again = HomeworkSubmission(
            **{
                name: getattr(first, name)
                for name in (
                    "tenant_id",
                    "student_id",
                    "course_node_id",
                    "node_id",
                    "authored_document_id",
                    "file_url",
                    "file_type",
                    "original_filename",
                    "webhook_url",
                    "response_language",
                )
            },
            status="received",
        )
        session.add(again)
        await session.flush()
        job = Job(
            tenant_id=first.tenant_id,
            course_node_id=first.course_node_id,
            job_type="homework_processing",
            subject_type="homework_submission",
            subject_id=again.id,
            input_params={"submission_id": str(again.id)},
            status="queued",
        )
        session.add(job)
        await session.commit()
        return {**ids, "submission_id": again.id, "job_id": job.id}


@asynccontextmanager
async def _the_turn_is_taken(
    factory: Factory, ids: dict[str, Any], *, for_s: float | None = None
) -> AsyncGenerator[None]:
    """Somebody else holds the student's turn: to the end, or for ``for_s``."""
    async with factory() as session:
        task_id = await session.scalar(
            select(HomeworkSubmission.authored_document_id).where(
                HomeworkSubmission.id == ids["submission_id"]
            )
        )
    assert task_id is not None
    key = turn_key(
        student_id=ids["student_id"], authored_document_id=task_id, task_type="task"
    )
    dsn = get_settings().database_url.replace("+psycopg", "")
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as held:
        await held.execute("SELECT pg_advisory_lock(%s)", (key,))

        async def give_back() -> None:
            if for_s is not None:
                await asyncio.sleep(for_s)
                await held.execute("SELECT pg_advisory_unlock(%s)", (key,))

        giving = asyncio.create_task(give_back())
        try:
            # The test's own term: a wait with no bound fails here, not hangs.
            async with asyncio.timeout(20):
                yield
        finally:
            await giving


async def test_a_run_that_outlives_its_term_fails_and_returns_its_reserve(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))

    with _term(2), _wired(journal["port"]):
        async with _worker(ctx, arq_term=4) as worker:
            await worker.async_run()

    assert router.count("attempt_classifier") == 1, "the term ended inside the stage"
    assert await _ended(session_factory, journal) == ("failed", "failed", "released")
    await reentry._ended_failed(session_factory, journal["submission_id"])
    await reentry._consistent(session_factory, journal["tenant_id"])
    job = await e2e._job(session_factory, journal["job_id"])
    assert job.error_message is not None and "term" in job.error_message
    async with session_factory() as session:
        left = await ledger.balance(session, journal["student_account"])
    assert (left.balance, left.reserved) == (10_000, 0)


async def test_the_wait_for_the_turn_is_a_part_of_the_term(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    """Counted from the turn, the run would meet ARQ's term first."""
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))

    with _term(6), _wired(journal["port"]):
        async with (
            _the_turn_is_taken(session_factory, journal, for_s=2.5),
            _worker(ctx, arq_term=7.3) as worker,
        ):
            await worker.async_run()

    assert router.count("attempt_classifier") == 1
    assert await _ended(session_factory, journal) == ("failed", "failed", "released")


async def test_a_stopped_worker_leaves_the_run_to_the_next_one(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))

    with _term(60), _wired(journal["port"]):
        async with _worker(ctx, arq_term=70) as worker:
            running = asyncio.create_task(worker.async_run())
            await asyncio.wait_for(router.asked.wait(), 20)
            worker.handle_sig(signal.SIGTERM)
            with pytest.raises(asyncio.CancelledError):
                await running
            # The container's stop cancels a job once and lets it end. Closing
            # this worker cancels a second time, which would cut off whatever
            # the run wrote on the first — a wrong ``failed`` included.
            async with asyncio.timeout(20):
                await asyncio.wait(list(worker.tasks.values()))
        assert await _ended(session_factory, journal) == (
            "active",
            "received",
            "active",
        )

        router.silent = False
        async with _worker(ctx, arq_term=70) as worker:
            await worker.async_run()

    assert await _ended(session_factory, journal) == (
        "complete",
        "delivered",
        "settled",
    )
    assert router.count("safety") == 1, "the stage done is not paid for again"
    await reentry._reserved_once(
        session_factory, journal["submission_id"], reentry.RESERVE
    )


async def test_a_term_that_ends_after_the_review_takes_nothing_back(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    """The review is ``completed``; its delivery is what the term cuts off."""
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    router.silent = False
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))

    async def never(**_: Any) -> bool:
        await asyncio.sleep(3600)
        return True

    webhook = AsyncMock(side_effect=never)
    with _term(3), _wired(journal["port"], webhook):
        async with _worker(ctx, arq_term=5) as worker:
            await worker.async_run()

    assert webhook.await_count == 1, "no `failed` event for a review that was given"
    assert await _ended(session_factory, journal) == ("failed", "completed", "active")
    moved = await reentry._moved(session_factory, journal["submission_id"])
    assert moved.get("debit", 0) == 0, moved

    # What nobody settled is ended by the stale-reserve release, charged nothing.
    async with session_factory() as session:
        await release_stale_reservations(
            session, datetime.now(UTC) + timedelta(days=2), older_than=timedelta(days=1)
        )
        await session.commit()
    await reentry._ended_failed(session_factory, journal["submission_id"])
    await reentry._consistent(session_factory, journal["tenant_id"])


async def test_a_term_that_ends_inside_a_query_gives_the_connection_back(
    async_engine: AsyncEngine,
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    router.silent = False
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))
    asked: list[str] = []

    async def slow(session: AsyncSession, *_: Any) -> float:
        asked.append("query")
        await session.execute(text("SELECT pg_sleep(600) /* the term's test */"))
        return 0.0

    with _term(2), _wired(journal["port"]), patch(_RUNNER + "_stage_cost", new=slow):
        async with _worker(ctx, arq_term=6) as worker:
            await worker.async_run()

    assert asked == ["query"]
    assert await _ended(session_factory, journal) == ("failed", "failed", "released")
    checked_out = cast(Callable[[], int], getattr(async_engine.pool, "checkedout"))  # noqa: B009
    assert checked_out() == 0
    async with session_factory() as session:
        still = await session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' "
                "AND datname = current_database() "
                "AND query LIKE 'SELECT pg_sleep(600)%'"
            )
        )
    assert still == 0


async def test_a_slow_webhook_does_not_hold_the_reserve(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    """The reserve goes back before the caller is told: it may answer slowly."""
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))
    told: list[str] = []

    async def never_answers(*_: Any, reason: str) -> None:
        told.append(reason)
        await asyncio.sleep(600)

    with (
        _term(2),
        _wired(journal["port"]),
        patch(_RUNNER + "_notify_failed", new=never_answers),
    ):
        async with _worker(ctx, arq_term=4) as worker:
            await worker.async_run()

    assert told, "the webhook was being sent when ARQ's term ended"
    _, submission, reserve = await _ended(session_factory, journal)
    assert (submission, reserve) == ("failed", "released")


async def test_after_a_failed_run_the_same_work_is_reviewed_as_usual(
    session_factory: Factory,
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    await _queue_it(session_factory, arq_redis, journal)
    ctx = e2e._ctx(session_factory, router, e2e._answers(tmp_path))
    with _term(2), _wired(journal["port"]):
        async with _worker(ctx, arq_term=4) as worker:
            await worker.async_run()
    assert await _ended(session_factory, journal) == ("failed", "failed", "released")

    again = await _the_same_work_again(session_factory, journal)
    try:
        router.silent = False
        router.calls.clear()
        await _queue_it(session_factory, arq_redis, again)
        with _term(60), _wired(journal["port"]):
            async with _worker(ctx, arq_term=70) as worker:
                await worker.async_run()

        assert router.calls == e2e._STAGES
        assert await _ended(session_factory, again) == (
            "complete",
            "delivered",
            "settled",
        )
        await reentry._reserved_once(
            session_factory, again["submission_id"], reentry.RESERVE
        )
        second = await e2e._submission(session_factory, again["submission_id"])
        assert second.attempt_no == 1, "a failed run is no attempt"
        await reentry._consistent(session_factory, journal["tenant_id"])
    finally:
        await e2e._drop(session_factory, again["submission_id"])


class TestATurnThatDidNotCome:
    """Back to the queue; on the queue's last attempt, a failed submission."""

    async def test_goes_back_to_the_queue_untouched(
        self, session_factory: Factory, seed: dict[str, uuid.UUID], tmp_path: Path
    ) -> None:
        router, port = e2e._RouterDouble(session_factory), e2e._PortDouble()
        with _term(2):
            async with _the_turn_is_taken(session_factory, seed):
                started = asyncio.get_running_loop().time()
                with pytest.raises(Retry) as again:
                    await e2e._run(
                        session_factory, router, port, seed, e2e._answers(tmp_path)
                    )
                waited = asyncio.get_running_loop().time() - started

        assert 0.9 <= waited < 1.9, "half of the term, and no more"
        assert again.value.defer_score == (
            get_settings().submission_path_retry_defer_s * 1000
        )
        job = await e2e._job(session_factory, seed["job_id"])
        submission = await e2e._submission(session_factory, seed["submission_id"])
        assert (job.status, submission.status) == ("active", "received")
        assert submission.attempt_no is None
        assert (router.calls, port.reserved) == ([], [])

    async def test_on_the_last_attempt_fails_and_returns_an_earlier_reserve(
        self,
        session_factory: Factory,
        journal: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The first run reserved and re-queued itself; the last never began."""
        await reentry._buy(session_factory, journal["student_account"], 10_000)
        answers = e2e._answers(tmp_path)
        router = e2e._RouterDouble(
            session_factory, script=reentry._exhausted_once(), once=True
        )
        await reentry._first_run_requeued(session_factory, journal, router, answers)
        asked = list(router.calls)

        with _term(2):
            async with _the_turn_is_taken(session_factory, journal):
                await e2e._run(
                    session_factory,
                    router,
                    journal["port"],
                    journal,
                    answers,
                    job_try=get_settings().worker_max_tries,
                    config=reentry._paid_config(),
                )

        assert router.calls == asked
        assert await _ended(session_factory, journal) == (
            "failed",
            "failed",
            "released",
        )
        await reentry._ended_failed(session_factory, journal["submission_id"])
