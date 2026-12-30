"""The mail process: an ARQ worker of the ``mail`` queue, letters only.

A letter must not wait for the default worker, which runs one job at a time and
may spend an hour on a video: without the confirm letter a student cannot
enroll, without the reset letter — cannot sign in.

Run with::

    arq course_supporter.mail_worker.MailWorkerSettings

The process is light on purpose: no model ladders, database, S3 or processors
(``tests/unit/test_mail_worker.py`` holds the imports), and none of what the
other workers' ``startup`` does — no boot checks, no sweep of stranded jobs —
and no periodic tasks.
"""

from __future__ import annotations

from typing import Any, ClassVar, Final

import structlog
from arq.connections import RedisSettings

from course_supporter.config import get_settings
from course_supporter.logging_config import configure_logging, silence_job_arguments
from course_supporter.queue_names import MAIL_QUEUE
from course_supporter.workers.email_send import MAX_TRIES, arq_send_email

MAIL_MAX_JOBS: Final = 4
"""Letters sent at once. The mail service accepts 10 letters a second; one
letter takes a good part of a second (its own connection, TLS, login), so four
at a time stay under that and still send hundreds a minute."""

MAIL_JOB_TIMEOUT_S: Final = 60
"""Longer than one send may take (``email_service.SEND_BUDGET_S`` and closing
the connection): a job ARQ itself times out is not retried."""

MAIL_STOP_WAIT_S: Final = 8
"""How long a stop lets the letters being sent finish: a letter cut after the
mail service took it goes out again after the start. Under the 10 s Docker gives
a container before it kills it (``docker-compose.prod.yaml`` sets no other). A
slower letter is cut, by this or by Docker, and is sent again while it has
attempts left (``MAX_TRIES``)."""


async def startup(ctx: dict[str, Any]) -> None:
    """Configure logging; the process needs nothing else."""
    s = get_settings()
    configure_logging(environment=str(s.environment), log_level=s.log_level)
    # Here they are the recipient and the link of the letter. The task logs its
    # own outcome (``email_send.*``) without them.
    silence_job_arguments()
    structlog.get_logger().info("mail_worker_started", max_jobs=MAIL_MAX_JOBS)


class MailWorkerSettings:
    """ARQ worker settings for the mail queue."""

    _settings = get_settings()

    redis_settings: RedisSettings = RedisSettings.from_dsn(_settings.redis_url)
    functions: ClassVar[list[Any]] = [arq_send_email]
    on_startup = startup

    queue_name: str = MAIL_QUEUE
    max_jobs: int = MAIL_MAX_JOBS
    job_timeout: int = MAIL_JOB_TIMEOUT_S
    max_tries: int = MAX_TRIES
    job_completion_wait: int = MAIL_STOP_WAIT_S

    # As the other workers (``worker.WorkerSettings``).
    expires_extra_ms: int = _settings.intake_job_expires_ms
    keep_result: int = 3600
    poll_delay: float = 0.5
    health_check_interval: int = 120
