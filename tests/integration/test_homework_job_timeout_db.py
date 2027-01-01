"""A review that outlives its job's term: what the queue leaves behind.

A real ``arq.Worker`` runs the real task, seam, body and journal; the one
double that matters is a model that never answers within ``job_timeout``.

Requires ``docker compose up -d``; run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from arq.connections import ArqRedis
from arq.worker import Worker
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.tasks import arq_process_homework
from course_supporter.billing import ledger
from course_supporter.enqueue import dispatch_homework
from tests._helpers.redis_isolation import redis_test_settings
from tests.integration import test_funds_reentry_db as reentry
from tests.integration import test_path_e2e_stages_db as e2e

pytestmark = [pytest.mark.requires_db, pytest.mark.requires_redis]

seed = e2e.seed
journal = reentry.journal


class _SilentModel(e2e._RouterDouble):
    """A router whose second stage waits far longer than the job's term."""

    async def execute_stage(self, stage: Any, stage_name: str, /, **kw: Any) -> Any:
        if stage_name == "attempt_classifier":
            self.calls.append(stage_name)
            await asyncio.sleep(3600)
        return await super().execute_stage(stage, stage_name, **kw)


async def test_a_review_that_outlives_its_term_fails_and_returns_its_reserve(
    session_factory: async_sessionmaker[AsyncSession],
    journal: dict[str, Any],
    arq_redis: ArqRedis,
    tmp_path: Path,
) -> None:
    await reentry._buy(session_factory, journal["student_account"], 10_000)
    router = _SilentModel(session_factory)
    config = reentry._paid_config()
    async with session_factory() as session:
        await dispatch_homework(
            redis=arq_redis,
            session=session,
            job_id=journal["job_id"],
            submission_id=journal["submission_id"],
        )
    runner = "course_supporter.homework.path_runner."
    with (
        patch(runner + "get_path_config", return_value=config),
        patch(runner + "get_result_builder", return_value=None),
        patch(runner + "build_funds_port", return_value=journal["port"]),
        patch(
            "course_supporter.homework.webhook.deliver_webhook",
            new=AsyncMock(return_value=True),
        ),
    ):
        worker = Worker(
            functions=[arq_process_homework],
            queue_name="homework",
            redis_settings=redis_test_settings(),
            ctx=e2e._ctx(session_factory, router, e2e._answers(tmp_path)),
            burst=True,
            handle_signals=False,
            poll_delay=0.05,
            max_jobs=1,
            max_tries=3,
            job_timeout=3,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()

    assert router.count("attempt_classifier") == 1, "the term ended inside the stage"
    job = await e2e._job(session_factory, journal["job_id"])
    submission = await e2e._submission(session_factory, journal["submission_id"])
    held = await reentry._reservation(session_factory, journal["submission_id"])
    async with session_factory() as session:
        left = await ledger.balance(session, journal["student_account"])
    assert (job.status, submission.status, held.state) == (
        "failed",
        "failed",
        "released",
    )
    assert left.reserved == 0
