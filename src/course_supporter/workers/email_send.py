"""Email send ARQ task: the letters of the student portal.

Fourth ARQ enqueue form. Unlike the ingestion / s3-cleanup / homework tasks,
this job creates NO ``Job`` row: a transactional email is fire-and-forget
notification, not a durable user-facing artifact with queryable status. It is
enqueued by ``enqueue.enqueue_email`` on the ``mail`` queue, which a process of
its own serves (``mail_worker``), and carries no DB tracking.

Retry:
    ARQ repeats a job only when the job raises ``arq.Retry`` (any other
    exception fails it at once), so the task decides itself. A temporary
    failure — a 4xx answer, of the recipient too (greylisting), a lost or
    refused connection, a timeout — is tried again after the pauses of
    :data:`RETRY_PAUSES_S`. A 5xx answer or an unusable address is final.

Log:
    ``message_id``, the attempt, the server's code or the error's type; never
    the address, its domain, the letter, or the server's own text (it may
    quote the address). A final failure that is not about the address — login,
    sender, a limit of the service, attempts used up — is an ERROR: then no
    letter goes out. A bad address is a WARNING. ARQ's own line with the job's
    arguments is off in the mail process only; the default worker, which still
    runs letters of an older version, writes it.
"""

from __future__ import annotations

from typing import Any, Final

import aiosmtplib
import structlog
from arq import Retry

from course_supporter.email_address import single_email_address
from course_supporter.services.email_service import send_email
from course_supporter.services.email_text import render_email

logger = structlog.get_logger(__name__)

RETRY_PAUSES_S: Final = (15, 60, 300, 900)
"""Seconds before the 2nd, 3rd, 4th and 5th attempt: a dropped connection
passes in seconds, greylisting asks for minutes; the person is waiting for the
letter, so there is no point in trying for hours."""

MAX_TRIES: Final = len(RETRY_PAUSES_S) + 1
"""Attempts in all; the mail worker's ``max_tries``."""

_AUTH_REQUIRED = 530
"""The one answer to a recipient that is about our login, not the address."""


def _response_code(exc: Exception) -> int | None:
    """The server's code, or None when the failure is not an answer."""
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        # One recipient per letter (``single_email_address``).
        return exc.recipients[0].code if exc.recipients else None
    if isinstance(exc, aiosmtplib.SMTPResponseException):
        return exc.code
    return None


def _is_temporary(exc: Exception, code: int | None) -> bool:
    """Whether trying again may help: any answer but 5xx, or no connection.

    aiosmtplib's lost connections and timeouts are ``OSError`` too.
    """
    if code is not None:
        return not 500 <= code < 600
    return isinstance(exc, OSError)


def _is_about_address(exc: Exception, code: int | None) -> bool:
    """Whether a final failure is this one address's, not every letter's."""
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        return code != _AUTH_REQUIRED
    # A non-ASCII mailbox name the server does not take.
    return isinstance(exc, aiosmtplib.SMTPNotSupported)


async def arq_send_email(
    ctx: dict[str, Any],
    *,
    message_id: str,
    to: str,
    context: dict[str, str] | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    """Render a transactional email template by message-id and send it via SMTP.

    ``ctx["job_try"]`` is the number of this attempt, counted by ARQ.

    ``to`` must be exactly one plain address (:func:`single_email_address`),
    checked before rendering and SMTP: a list of addresses would be mailed to
    every one of them.

    Returns:
        ``{"sent": True}``, or ``{"sent": False, "error": <str>}`` on a final
        failure (module docstring) — logged and returned, not raised, so ARQ
        does not log it again with the server's text.

    Raises:
        Retry: a temporary failure with attempts left.
    """
    attempt: int = ctx.get("job_try", 1)
    log = logger.bind(message_id=message_id, attempt=attempt)
    try:
        to = single_email_address(to)
    except ValueError:
        log.warning("email_send.bad_recipient")
        return {"sent": False, "error": "bad_recipient"}

    try:
        rendered = render_email(message_id, language=language, **(context or {}))
    except Exception:
        # A mistake in our template or its values: the traceback names it and
        # carries no address.
        log.exception("email_send.render_failed")
        return {"sent": False, "error": "render_failed"}

    try:
        await send_email(to=to, subject=rendered.subject, body=rendered.body)
    except Exception as exc:
        code = _response_code(exc)
        log = log.bind(code=code, error=type(exc).__name__)
        if _is_temporary(exc, code):
            if attempt < MAX_TRIES:
                pause = RETRY_PAUSES_S[attempt - 1]
                log.warning("email_send.retry", pause_s=pause)
                raise Retry(defer=pause) from None
            log.error("email_send.attempts_exhausted")
        elif _is_about_address(exc, code):
            log.warning("email_send.recipient_refused")
        else:
            log.error("email_send.failed")
        return {"sent": False, "error": str(code or type(exc).__name__)}

    log.info("email_send.complete")
    return {"sent": True}
