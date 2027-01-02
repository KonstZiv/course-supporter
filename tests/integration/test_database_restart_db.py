"""The database restarts while a process is idle: the next work is not lost.

A restart closes every connection, and the ones a pool keeps are found dead only
when they are used. The homework worker used to take the next submission on such
a connection: the job ended for ARQ, and the submission stayed ``received`` with
nothing in the queue to run it. ``pool_pre_ping`` asks a connection whether it is
alive before giving it out.

The restart is ``pg_terminate_backend`` of the pool's own connections: what the
server does to them when it stops. The engines are the processes' own — the
worker's from its ``on_startup``, the API's from ``storage.database``.

Requires ``docker compose up -d``; run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from arq.connections import ArqRedis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from course_supporter.billing.funds import configure as configure_charging
from course_supporter.config import get_settings
from course_supporter.cost_estimate.shadow import configure as configure_shadow
from course_supporter.storage import database
from course_supporter.worker import homework_startup, shutdown
from tests.integration import test_funds_reentry_db as reentry
from tests.integration import test_text_review_e2e_db as walks
from tests.integration.test_attempt_dedup_db import _UTF8_LF, _s3
from tests.integration.test_attempt_ledger_db import _row
from tests.integration.test_homework_job_timeout_db import _queue_it, _worker
from tests.integration.test_parallel_reviews_db import (
    Factory,
    _wired,
    world,  # noqa: F401 - the fixture
)

pytestmark = [pytest.mark.requires_db, pytest.mark.requires_redis]


async def _restarts_under(engine: AsyncEngine, kept: int = 3) -> None:
    """Fill the pool with ``kept`` idle connections, then end them all."""
    connections = [await engine.connect() for _ in range(kept)]
    pids = [await c.scalar(text("SELECT pg_backend_pid()")) for c in connections]
    for connection in connections:
        await connection.close()
    dsn = get_settings().database_url.replace("+psycopg", "")
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as server:
        for pid in pids:
            cursor = await server.execute("SELECT pg_terminate_backend(%s)", (pid,))
            assert await cursor.fetchone() == (True,)
    await asyncio.sleep(0.2)


@pytest.fixture()
async def worker_ctx() -> AsyncGenerator[dict[str, Any]]:
    """What the homework worker holds once it has started."""
    ctx: dict[str, Any] = {}
    with patch("course_supporter.worker.configure_logging"):
        await homework_startup(ctx)
    started = dict(ctx)
    try:
        yield ctx
    finally:
        await shutdown(started)
        configure_shadow(None)
        configure_charging(None)


async def test_the_worker_reviews_the_next_submission(
    session_factory: Factory,
    world: dict[str, Any],  # noqa: F811
    worker_ctx: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, world["account"], 10_000)
    worker_ctx["stage_router"] = walks._RouterDouble(session_factory)
    worker_ctx["s3_client"] = _s3(_UTF8_LF, tmp_path / "work.py")
    submission_id, job_id = await walks._submit(session_factory, world)

    await _restarts_under(worker_ctx["engine"])
    await _queue_it(
        session_factory,
        arq_redis,
        {"submission_id": submission_id, "job_id": job_id},
    )
    with _wired(session_factory, world):
        async with _worker(worker_ctx, arq_term=60) as worker:
            await worker.async_run()

    assert (await _row(session_factory, submission_id)).status == "delivered"


async def test_the_api_answers_the_next_request() -> None:
    try:
        await _restarts_under(database.engine)
        async for session in database.get_session():
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        await database.engine.dispose()
