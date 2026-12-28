"""SMTP email delivery via aiosmtplib (provider-agnostic).

Transactional email is sent through a generic SMTP endpoint configured by the
``SMTP_*`` settings group; the provider (Resend in prod) is an operational
choice with zero code coupling. Mirrors the outbound-delivery shape of
``homework/webhook.py``: a module-level async send, ``get_settings()`` read
inside, and a fresh connection per send (``aiosmtplib.send`` opens and closes
the connection each call — no pooled client).

Delivery is log-only: no ``ExternalServiceCall`` row is written. The send task
creates no ``Job`` row, so there is no ``job_id`` anchor to attribute a call to,
and the recipient address is deliberately kept out of the DB trail (PII-lean).
Which failure is tried again and what is logged is decided by the ARQ task that
calls this (``workers/email_send.py``); this function is pure transport: it lets
every failure propagate and writes no log line of its own.
"""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
from typing import Final

import aiosmtplib

from course_supporter.config import get_settings

SMTP_TIMEOUT_S: Final = 20
"""How long one step of the exchange (connect, login, ...) may take; the
library's own default is 60."""

SEND_BUDGET_S: Final = 35
"""How long the whole exchange may take: a server slow at every step would
otherwise outlive the job's own timeout (``mail_worker.MAIL_JOB_TIMEOUT_S``),
which ARQ does not retry. Closing the connection may add one more step."""


async def send_email(*, to: str, subject: str, body: str) -> None:
    """Send a plain-text email through the configured SMTP endpoint.

    Opens a fresh connection per send (mirrors the webhook per-call client).
    Any failure propagates unchanged — the caller decides whether to try again;
    an exchange over :data:`SEND_BUDGET_S` is a ``TimeoutError``.

    Args:
        to: Recipient address.
        subject: Rendered subject line.
        body: Rendered plain-text body.
    """
    settings = get_settings()

    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)

    async with asyncio.timeout(SEND_BUDGET_S):
        await aiosmtplib.send(
            message,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            # Empty dev defaults mean "no auth": pass None so aiosmtplib skips the
            # AUTH exchange entirely against a local capture server.
            username=settings.smtp_user or None,
            password=settings.smtp_password.get_secret_value() or None,
            start_tls=settings.smtp_start_tls,
            timeout=SMTP_TIMEOUT_S,
        )
