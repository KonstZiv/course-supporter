"""Several submissions at once: one student's one after another, others together.

The real ARQ task, body, dedup and journal of units; the router and the source
of the criteria list are doubles. "At once" is two calls of the task in one
event loop, which is what the homework worker makes of two jobs.

Numbers as in ``test_funds_reentry_db``: a price of 216 units, a reserve of 360.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from arq import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from course_supporter.api.tasks import arq_process_homework
from course_supporter.billing import charging, funds, ledger
from course_supporter.billing.accounts import get_or_create_student_account
from course_supporter.billing.kinds import ActionKind
from course_supporter.config import get_settings
from course_supporter.homework import path_runner
from course_supporter.homework.attempt_dedup import DEDUP_RECEIPT_KEY
from course_supporter.homework.student_turn import (
    TURN_APPLICATION_NAME,
    TurnNotTakenError,
    _take,
    student_turn,
    turn_key,
)
from course_supporter.storage.orm import BillingReservation
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests.integration import test_funds_reentry_db as reentry
from tests.integration.test_attempt_dedup_db import _CHANGED, _UTF8_LF, _s3
from tests.integration.test_attempt_ledger_db import _drop_world, _make_world, _row
from tests.integration.test_text_review_e2e_db import (
    _another_student,
    _ListSource,
    _RouterDouble,
    _shipped,
    _submit,
    _webhook,
)

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]


class _SlowModel(_RouterDouble):
    """A model that takes a moment, and knows how many reviews wait for it."""

    def __init__(self, session_factory: Factory, *, pause_s: float = 0.05) -> None:
        super().__init__(session_factory)
        self._pause_s = pause_s
        self._now = 0
        self.most_at_once = 0

    async def execute_stage(self, stage: Any, stage_name: str, /, **kw: Any) -> Any:
        self._now += 1
        self.most_at_once = max(self.most_at_once, self._now)
        try:
            await asyncio.sleep(self._pause_s)
            return await super().execute_stage(stage, stage_name, **kw)
        finally:
            self._now -= 1


@pytest.fixture()
async def world(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[dict[str, Any]]:
    """A ``task`` with its criteria list, a student and their account; charging on."""
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)
    monkeypatch.setattr(path_runner, "review_e_usd", lambda **_: reentry.E)
    made = await _make_world(session_factory, task_type="task")
    made["account"] = await _account(session_factory, made, made["student_id"])
    try:
        yield made
    finally:
        await drop_billing_of_tenant(session_factory, made["tenant_id"])
        await _drop_world(session_factory, made)


async def _account(
    session_factory: Factory, world: dict[str, Any], student_id: uuid.UUID
) -> uuid.UUID:
    async with session_factory() as session:
        account = await get_or_create_student_account(
            session, tenant_id=world["tenant_id"], student_id=student_id
        )
        await session.commit()
        return account.id


@contextmanager
def _wired(session_factory: Factory, world: dict[str, Any]) -> Iterator[None]:
    with (
        patch.object(path_runner, "get_path_config", return_value=_shipped()),
        patch.object(
            path_runner,
            "build_funds_port",
            return_value=funds.LedgerFundsPort(session_factory),
        ),
        patch(
            "course_supporter.homework.criteria_evaluation.build_criteria_list_service",
            return_value=_ListSource(world["in_force"]),
        ),
        patch("course_supporter.homework.webhook.deliver_webhook", new=_webhook()),
    ):
        yield


async def _process(
    session_factory: Factory,
    sent: tuple[uuid.UUID, uuid.UUID],
    raw: bytes,
    router: _RouterDouble,
    tmp_path: Path,
) -> None:
    """The ARQ task of one submission, on its first attempt."""
    submission_id, job_id = sent
    await arq_process_homework(
        {
            "session_factory": session_factory,
            "stage_router": router,
            "s3_client": _s3(raw, tmp_path / f"{submission_id}.py"),
            "job_try": 1,
        },
        str(job_id),
        str(submission_id),
    )


async def _at_once(
    session_factory: Factory,
    world: dict[str, Any],
    works: list[tuple[uuid.UUID, bytes]],
    router: _RouterDouble,
    tmp_path: Path,
) -> list[uuid.UUID]:
    """The works, all sent before any is taken, and all taken at once."""
    sent = [
        (await _submit(session_factory, world, student_id=student), raw)
        for student, raw in works
    ]
    with _wired(session_factory, world):
        await asyncio.gather(
            *(
                _process(session_factory, one, raw, router, tmp_path)
                for one, raw in sent
            )
        )
    return [submission_id for (submission_id, _), _ in sent]


async def _reserves(
    session_factory: Factory, submissions: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    async with session_factory() as session:
        rows = await session.execute(
            select(BillingReservation.action_key, BillingReservation.state).where(
                BillingReservation.action_kind == ActionKind.REVIEW.value,
                BillingReservation.action_key.in_([str(s) for s in submissions]),
            )
        )
        return {uuid.UUID(key): state for key, state in rows.tuples()}


class TestOneStudent:
    async def test_the_same_work_sent_twice_at_once_is_paid_for_once(
        self, session_factory: Factory, world: dict[str, Any], tmp_path: Path
    ) -> None:
        await reentry._buy(session_factory, world["account"], 10_000)
        router = _SlowModel(session_factory)
        student = world["student_id"]

        sent = await _at_once(
            session_factory,
            world,
            [(student, _UTF8_LF), (student, _UTF8_LF)],
            router,
            tmp_path,
        )

        rows = [await _row(session_factory, s) for s in sent]
        assert [r.status for r in rows] == ["delivered", "delivered"]
        paid = await _reserves(session_factory, sent)
        assert list(paid.values()) == ["settled"], "one paid review, not two"
        assert sorted(router.calls) == sorted(set(router.calls)), "each stage once"
        assert sorted(r.attempt_no or 0 for r in rows) == [1, 2]
        copy = next(r for r in rows if r.attempt_no == 2)
        assert copy.id not in paid
        assert copy.attempt_receipt is not None
        assert copy.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        await reentry._consistent(session_factory, world["tenant_id"])

    async def test_two_works_are_reviewed_on_units_enough_only_in_turn(
        self, session_factory: Factory, world: dict[str, Any], tmp_path: Path
    ) -> None:
        """500 units: two reserves of 360 do not fit, one after the other does."""
        await reentry._buy(session_factory, world["account"], reentry.BALANCE)
        router = _SlowModel(session_factory)
        student = world["student_id"]

        sent = await _at_once(
            session_factory,
            world,
            [(student, _UTF8_LF), (student, _CHANGED)],
            router,
            tmp_path,
        )

        statuses = [(await _row(session_factory, s)).status for s in sent]
        assert statuses == ["delivered", "delivered"]
        paid = await _reserves(session_factory, sent)
        assert list(paid.values()) == ["settled", "settled"]
        assert router.most_at_once == 1
        async with session_factory() as session:
            left = await ledger.balance(session, world["account"])
        assert left.reserved == 0
        await reentry._consistent(session_factory, world["tenant_id"])

    async def test_eight_works_at_once_neither_drain_the_pool_nor_hang(
        self, session_factory: Factory, world: dict[str, Any], tmp_path: Path
    ) -> None:
        """The worker's own pool; seven wait for their turn holding none of it."""
        await reentry._buy(session_factory, world["account"], 10_000)
        engine = create_async_engine(
            get_settings().database_url, pool_size=5, max_overflow=10, pool_timeout=2
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        router = _SlowModel(factory)
        most = 0

        async def watch() -> None:
            nonlocal most
            while True:
                most = max(most, _checked_out(engine))
                await asyncio.sleep(0.01)

        watching = asyncio.create_task(watch())
        try:
            works = [
                (world["student_id"], _UTF8_LF + f"# {n}\n".encode()) for n in range(8)
            ]
            async with asyncio.timeout(60):
                sent = await _at_once(factory, world, works, router, tmp_path)
        finally:
            watching.cancel()
            left = _checked_out(engine)
            await engine.dispose()

        statuses = {(await _row(session_factory, s)).status for s in sent}
        assert statuses == {"delivered"}
        numbers = [(await _row(session_factory, s)).attempt_no for s in sent]
        assert sorted(n or 0 for n in numbers) == list(range(1, 9))
        assert router.most_at_once == 1
        assert most <= 8, "a waiter holds no connection of the pool"
        assert left == 0


def _checked_out(engine: AsyncEngine) -> int:
    return int(engine.pool.checkedout())  # type: ignore[attr-defined]


class TestDifferentStudents:
    async def test_are_reviewed_together(
        self, session_factory: Factory, world: dict[str, Any], tmp_path: Path
    ) -> None:
        other = await _another_student(session_factory, world)
        for account in (
            world["account"],
            await _account(session_factory, world, other),
        ):
            await reentry._buy(session_factory, account, 10_000)
        router = _SlowModel(session_factory, pause_s=0.3)

        sent = await _at_once(
            session_factory,
            world,
            [(world["student_id"], _UTF8_LF), (other, _UTF8_LF)],
            router,
            tmp_path,
        )

        assert router.most_at_once == 2
        paid = await _reserves(session_factory, sent)
        assert list(paid.values()) == ["settled", "settled"]
        assert [(await _row(session_factory, s)).attempt_no for s in sent] == [1, 1]


# ── The turn itself ─────────────────────────────────────────────────────────


async def _is_free(key: int) -> bool:
    """Can another connection take the lock? (within a moment of its release)"""
    dsn = get_settings().database_url.replace("+psycopg", "")
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as other:
        for _ in range(40):
            cursor = await other.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            row = await cursor.fetchone()
            if row is not None and row[0]:
                return True
            await asyncio.sleep(0.05)
    return False


async def _does_not_get_it(session_factory: Factory, submission_id: uuid.UUID) -> None:
    """Another holds the turn: refused when the wait ends, and the wait ends.

    The term is the test's own: a wait with no bound fails here, not hangs.
    """
    async with asyncio.timeout(10):
        with pytest.raises(TurnNotTakenError):
            async with student_turn(session_factory, submission_id, wait_s=0.1):
                raise AssertionError("two hold one turn")


def _key(world: dict[str, Any], task_type: str = "task") -> int:
    return turn_key(
        student_id=world["student_id"],
        authored_document_id=world["doc_id"],
        task_type=task_type,
    )


class TestTheTurnIsGivenBack:
    @pytest.mark.parametrize(
        "raised", [None, RuntimeError("boom"), Retry(defer=1), asyncio.CancelledError()]
    )
    async def test_however_the_run_ends(
        self,
        session_factory: Factory,
        world: dict[str, Any],
        raised: BaseException | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Kept here, a connection nobody closed is not closed by the collector.
        kept: list[object] = []

        async def take(*args: Any, **kwargs: Any) -> Any:
            kept.append(await _take(*args, **kwargs))
            return kept[-1]

        monkeypatch.setattr("course_supporter.homework.student_turn._take", take)
        submission_id, _ = await _submit(session_factory, world)
        try:
            async with student_turn(session_factory, submission_id, wait_s=5):
                await _does_not_get_it(session_factory, submission_id)
                if raised is not None:
                    raise raised
        except BaseException as exc:
            if exc is not raised:
                raise
        assert await _is_free(_key(world))

    async def test_when_a_waiter_is_cancelled(
        self, session_factory: Factory, world: dict[str, Any]
    ) -> None:
        submission_id, _ = await _submit(session_factory, world)

        async def wait_for_it() -> None:
            async with student_turn(session_factory, submission_id, wait_s=60):
                raise AssertionError("the turn was held by another")

        async with student_turn(session_factory, submission_id, wait_s=5):
            waiting = asyncio.create_task(wait_for_it())
            await asyncio.sleep(0.5)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert await _is_free(_key(world))

    async def test_when_the_process_is_killed(
        self, session_factory: Factory, world: dict[str, Any]
    ) -> None:
        submission_id, _ = await _submit(session_factory, world)
        script = (
            "import asyncio, uuid\n"
            "from course_supporter.homework.student_turn import _take\n"
            "async def main():\n"
            f"    c = await _take({_key(world)}, uuid.UUID('{submission_id}'),"
            " wait_s=5)\n"
            "    print('held', flush=True)\n"
            "    await asyncio.sleep(600)\n"
            "asyncio.run(main())\n"
        )
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE
        )
        assert holder.stdout is not None
        try:
            async with asyncio.timeout(40):
                while (line := await holder.stdout.readline()).strip() != b"held":
                    assert line, "the holder ended without the turn"
            await _does_not_get_it(session_factory, submission_id)
        finally:
            os.kill(holder.pid, signal.SIGKILL)
            await holder.wait()
        assert await _is_free(_key(world))


async def test_a_test_does_not_wait_for_the_students_own_review(
    session_factory: Factory, world: dict[str, Any]
) -> None:
    quiz = await _make_world(session_factory, task_type="test")
    try:
        review_id, _ = await _submit(session_factory, world)
        # The same student sends a test while their review is under way.
        test_id, _ = await _submit(
            session_factory, quiz, student_id=world["student_id"]
        )
        async with (
            student_turn(session_factory, review_id, wait_s=1),
            student_turn(session_factory, test_id, wait_s=1),
        ):
            await _does_not_get_it(session_factory, test_id)
    finally:
        await _drop_world(session_factory, quiz)


async def test_a_review_waits_for_the_students_review_at_another_task(
    session_factory: Factory, world: dict[str, Any], tmp_path: Path
) -> None:
    """The turn of a review is the student's, whatever the task."""
    await reentry._buy(session_factory, world["account"], 10_000)
    other = await _make_world(session_factory, task_type="task")
    router = _SlowModel(session_factory)
    student = world["student_id"]
    try:
        # One tenant, as a student has: the other task's work is this world's.
        here = {**other, "tenant_id": world["tenant_id"]}
        with _wired(session_factory, world):
            await asyncio.gather(
                *(
                    _process(session_factory, sent, _UTF8_LF, router, tmp_path)
                    for sent in (
                        await _submit(session_factory, world),
                        await _submit(session_factory, here, student_id=student),
                    )
                )
            )
        assert router.calls.count("criteria_evaluation") == 2, "two reviews"
        assert router.most_at_once == 1, "one after the other"
    finally:
        await _drop_world(session_factory, other)


async def test_a_submission_that_is_gone_takes_no_turn(
    session_factory: Factory,
) -> None:
    async with student_turn(session_factory, uuid.uuid4(), wait_s=1):
        pass


async def test_no_lock_connection_is_left_behind(
    session_factory: Factory, world: dict[str, Any]
) -> None:
    submission_id, _ = await _submit(session_factory, world)
    async with student_turn(session_factory, submission_id, wait_s=1):
        assert await _turns_open() == 1
    for _ in range(40):
        if not await _turns_open():
            break
        await asyncio.sleep(0.05)
    assert await _turns_open() == 0


async def _turns_open() -> int:
    dsn = get_settings().database_url.replace("+psycopg", "")
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as other:
        cursor = await other.execute(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE application_name = %s AND datname = current_database()",
            (TURN_APPLICATION_NAME,),
        )
        row = await cursor.fetchone()
    return int(row[0]) if row is not None else 0
