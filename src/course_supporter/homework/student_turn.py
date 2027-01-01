"""One student's submissions are processed one after another; others, together.

Purpose:
    The homework worker runs several jobs at once
    (``settings.homework_worker_max_jobs``). Two jobs of one student must still
    not run together: the second one's doors read what the first one's review
    leaves behind — the attempt number, and the review an unchanged work is
    answered with for free (:mod:`~course_supporter.homework.attempt_dedup`) —
    and its reserve is taken from what the first one's charge left. So a run
    takes the student's turn before it reads anything and gives it back when it
    ends.

Whose turn:
    A review (``short_task``, ``task``, ``project``) waits for the student's
    other reviews. A test waits only for the student's other attempts at that
    same test: no model scores it, so it must not wait behind a review.

The lock:
    A Postgres session-level advisory lock on a connection of its own, opened
    for the run and closed at its end. Of its own, and not one of the worker's
    pool: a holder keeps it for the whole review and a waiter for the whole
    wait, and eight of each would leave the pool nothing for the reviews
    themselves. Postgres drops the lock when the connection ends, whatever
    ended it — a return, an exception, ``arq.Retry``, a cancellation, a killed
    process — so nothing has to be cleaned up. Waiters are served in the order
    they came.

Known limitation — the lock's connection breaks alone:
    Postgres then gives the turn to the next waiter while this run goes on: it
    does not look at the connection until it gives the turn back. Two runs of
    one student may overlap from there to this one's end, as they did before the
    lock: each may take a reserve, and the same work sent twice may be reviewed
    for pay twice. A break of the database itself takes the run's own
    connections with it, and the run fails.

Not taken:
    :class:`TurnNotTakenError` when the turn did not come within the wait, or
    Postgres could not be asked for it. The run has touched nothing by then;
    what follows is the caller's (``api.tasks.arq_process_homework``).
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

import psycopg
import structlog
from psycopg.errors import LockNotAvailable

from course_supporter.config import get_settings
from course_supporter.models.source import AssignmentType
from course_supporter.storage.homework_repository import HomeworkRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["TurnNotTakenError", "student_turn", "turn_key"]

logger = structlog.get_logger(__name__)

TURN_APPLICATION_NAME: Final = "homework-turn"
"""How the lock's connections are named in ``pg_stat_activity``."""

_CONNECT_TIMEOUT_S: Final = 10


class TurnNotTakenError(Exception):
    """The student's turn did not come in time, or could not be asked for."""


def turn_key(
    *, student_id: uuid.UUID, authored_document_id: uuid.UUID, task_type: str | None
) -> int:
    """The advisory lock of the turn: a stable signed 64-bit number."""
    name = f"homework:review:{student_id}"
    if task_type == AssignmentType.TEST.value:
        name = f"homework:test:{student_id}:{authored_document_id}"
    digest = hashlib.sha256(name.encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@asynccontextmanager
async def student_turn(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    *,
    wait_s: float,
) -> AsyncGenerator[None]:
    """Hold the turn of the submission's student for the body of the ``with``.

    Waits at most ``wait_s``. A submission that is no longer there has no turn
    to take: the body runs at once and reports it.

    Raises:
        TurnNotTakenError: the turn was not taken; the body has not run.
    """
    async with session_factory() as session:
        found = await HomeworkRepository(session).turn_of(submission_id)
    if found is None:
        yield
        return
    student_id, authored_document_id, task_type = found
    key = turn_key(
        student_id=student_id,
        authored_document_id=authored_document_id,
        task_type=task_type,
    )
    connection = await _take(key, submission_id, wait_s=wait_s)
    try:
        yield
    finally:
        await connection.close()


async def _take(
    key: int, submission_id: uuid.UUID, *, wait_s: float
) -> psycopg.AsyncConnection[tuple[object, ...]]:
    """An open connection that holds the lock; the caller closes it."""
    settings = get_settings()
    log = logger.bind(submission_id=str(submission_id))
    started = time.monotonic()
    connection: psycopg.AsyncConnection[tuple[object, ...]] | None = None
    taken = False
    try:
        # Autocommit: a connection that waits or holds must not keep a
        # transaction open, or Postgres could not vacuum behind it.
        connection = await psycopg.AsyncConnection.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            dbname=settings.postgres_db,
            connect_timeout=_CONNECT_TIMEOUT_S,
            application_name=TURN_APPLICATION_NAME,
            autocommit=True,
        )
        # ``lock_timeout`` bounds the wait for an advisory lock as well.
        await connection.execute(
            "SELECT set_config('lock_timeout', %s, false)",
            (f"{max(1, int(wait_s * 1000))}ms",),
        )
        await connection.execute("SELECT pg_advisory_lock(%s)", (key,))
        taken = True
    except LockNotAvailable as exc:
        log.warning("student_turn_not_come", waited_s=round(wait_s, 1))
        msg = f"the student's turn did not come within {wait_s:.0f} s"
        raise TurnNotTakenError(msg) from exc
    except psycopg.OperationalError as exc:
        log.warning("student_turn_not_asked", error=type(exc).__name__)
        msg = "the database could not be asked for the student's turn"
        raise TurnNotTakenError(msg) from exc
    finally:
        if connection is not None and not taken:
            await connection.close()
    waited = time.monotonic() - started
    if waited >= 1:
        log.info("student_turn_waited", waited_s=round(waited, 1))
    return connection
