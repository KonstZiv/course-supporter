"""A test goes ahead of the reviews in the homework queue: real Redis, real worker.

The jobs are dispatched as the API dispatches them (``dispatch_homework``); the
task's body is a double that notes who ran.

Run with ``--run-redis``.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from arq import Retry, func
from arq.connections import ArqRedis
from arq.constants import job_key_prefix
from arq.worker import Worker

from course_supporter.config import get_settings
from course_supporter.enqueue import dispatch_homework
from course_supporter.storage.homework_repository import HomeworkRepository
from tests._helpers.redis_isolation import redis_test_settings

pytestmark = pytest.mark.requires_redis

QUEUE = "homework"


async def _send(redis: ArqRedis, name: uuid.UUID, task_type: str) -> None:
    """Dispatch the submission ``name`` of a task of ``task_type``."""
    with (
        patch.object(
            HomeworkRepository,
            "turn_of",
            new=AsyncMock(return_value=(uuid.uuid4(), uuid.uuid4(), task_type)),
        ),
        patch("course_supporter.enqueue.JobRepository", return_value=AsyncMock()),
    ):
        await dispatch_homework(
            redis=redis, session=AsyncMock(), job_id=uuid.uuid4(), submission_id=name
        )


async def _run(body: Any, *, max_jobs: int = 1) -> Worker:
    worker = Worker(
        functions=[func(body, name="arq_process_homework")],
        queue_name=QUEUE,
        redis_settings=redis_test_settings(),
        burst=True,
        handle_signals=False,
        poll_delay=0.02,
        max_jobs=max_jobs,
        max_tries=3,
        job_timeout=30,
    )
    try:
        await worker.async_run()
    finally:
        await worker.close()
    return worker


async def test_a_test_takes_the_first_place_that_frees(arq_redis: ArqRedis) -> None:
    """Forty reviews wait; a test sent while one runs is the very next job."""
    reviews = [uuid.uuid4() for _ in range(40)]
    quizzes = [uuid.uuid4(), uuid.uuid4()]
    for name in reviews:
        await _send(arq_redis, name, "task")
    ran: list[uuid.UUID] = []

    async def body(ctx: dict[str, Any], job_id: str, submission_id: str) -> None:
        ran.append(uuid.UUID(submission_id))
        if len(ran) == 1:
            for name in quizzes:
                await _send(arq_redis, name, "test")

    await _run(body)

    assert ran[1:3] == quizzes, "both tests, in the order they were sent"
    assert ran[:1] + ran[3:] == reviews


@pytest.mark.parametrize("extra_ms", [None, 1])
async def test_a_test_lives_as_long_in_the_queue_as_a_review(
    arq_redis: ArqRedis, extra_ms: int | None
) -> None:
    """Whatever the pool's own default is: the term is named, not derived."""
    if extra_ms is not None:
        arq_redis.expires_extra_ms = extra_ms

    await _send(arq_redis, uuid.uuid4(), "test")

    [(arq_id, score)] = await arq_redis.zrange(QUEUE, 0, -1, withscores=True)
    assert score < time.time() * 1000
    left = await arq_redis.pttl(job_key_prefix.encode() + arq_id)
    whole = get_settings().intake_job_expires_ms
    assert whole - 60_000 < left <= whole


@pytest.mark.parametrize("task_type", ["short_task", "task", "project"])
async def test_a_review_is_due_now(arq_redis: ArqRedis, task_type: str) -> None:
    before = time.time() * 1000

    await _send(arq_redis, uuid.uuid4(), task_type)

    [(_, score)] = await arq_redis.zrange(QUEUE, 0, -1, withscores=True)
    assert before - 1000 <= score <= time.time() * 1000


async def test_a_test_run_again_waits_its_pause_and_harms_nobody(
    arq_redis: ArqRedis,
) -> None:
    """``Retry(defer=...)`` counts from now: the pause holds, the place does not."""
    quiz, review = uuid.uuid4(), uuid.uuid4()
    await _send(arq_redis, quiz, "test")
    await _send(arq_redis, review, "task")
    ran: list[tuple[uuid.UUID, datetime]] = []

    async def body(ctx: dict[str, Any], job_id: str, submission_id: str) -> None:
        name = uuid.UUID(submission_id)
        ran.append((name, datetime.now()))
        if name == quiz and ctx["job_try"] == 1:
            raise Retry(defer=0.7)

    worker = await _run(body)

    assert [name for name, _ in ran] == [quiz, review, quiz]
    assert (ran[2][1] - ran[0][1]).total_seconds() >= 0.6
    assert (worker.jobs_complete, worker.jobs_failed) == (2, 0)
