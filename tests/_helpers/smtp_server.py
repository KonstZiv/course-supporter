"""A local SMTP server for the mail tests: answers by a script, keeps letters."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from email import message_from_bytes, policy
from email.message import EmailMessage
from typing import Any

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, AuthResult
from pydantic import SecretStr

from course_supporter.config import get_settings

DROP = "drop"
"""An answer of the script: close the connection instead of answering."""


class ScriptedMailbox:
    """Answers each attempt's RCPT or DATA by the next line of its script.

    The last line repeats; an empty script accepts. ``attempts`` counts the
    letters offered, ``letters`` keeps the accepted ones. ``slow_s`` — by
    address, how long after taking a letter the server is silent before it says so.
    """

    def __init__(self) -> None:
        self.at_recipient: list[str] = []
        self.at_data: list[str] = []
        self.attempts = 0
        self.letters: list[EmailMessage] = []
        self.slow_s: dict[str, float] = {}

    @staticmethod
    def _next(script: list[str]) -> str | None:
        if not script:
            return None
        return script.pop(0) if len(script) > 1 else script[0]

    async def handle_RCPT(  # noqa: N802
        self, server: SMTP, session: Any, envelope: Any, address: str, options: Any
    ) -> str:
        self.attempts += 1
        answer = self._next(self.at_recipient)
        if answer == DROP:
            assert isinstance(server.transport, asyncio.Transport)
            server.transport.abort()
        if answer in (None, "250"):
            envelope.rcpt_tos.append(address)
            return "250 OK"
        # A real server quotes the address in its answer.
        return f"{answer} <{address}> refused"

    async def handle_DATA(self, server: SMTP, session: Any, envelope: Any) -> str:  # noqa: N802
        answer = self._next(self.at_data)
        if answer not in (None, "250"):
            return f"{answer} not for {envelope.rcpt_tos[0]}"
        parsed = message_from_bytes(envelope.content, policy=policy.default)
        assert isinstance(parsed, EmailMessage)
        self.letters.append(parsed)
        await asyncio.sleep(self.slow_s.get(envelope.rcpt_tos[0], 0))
        return "250 OK"


def _refuse_login(*_: Any) -> AuthResult:
    return AuthResult(success=False, handled=False)


@contextmanager
def smtp_server(
    monkeypatch: pytest.MonkeyPatch, *, refuse_login: bool = False
) -> Iterator[tuple[ScriptedMailbox, int]]:
    """A running server the application's settings point at; its port."""
    mailbox = ScriptedMailbox()
    controller = _AnyPortController(
        mailbox,
        hostname="127.0.0.1",
        port=0,
        authenticator=_refuse_login if refuse_login else None,
        auth_require_tls=False,
    )
    controller.start()
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "127.0.0.1")
    monkeypatch.setattr(settings, "smtp_port", controller.port)
    monkeypatch.setattr(settings, "smtp_start_tls", False)
    if refuse_login:
        monkeypatch.setattr(settings, "smtp_user", "sender")
        monkeypatch.setattr(settings, "smtp_password", SecretStr("wrong"))
    try:
        yield mailbox, controller.port
    finally:
        controller.stop()


class _AnyPortController(Controller):
    """The controller connects to its own port once at the start: with port 0
    it has to learn the port the system gave it first."""

    def _trigger_server(self) -> None:
        assert isinstance(self.server, asyncio.Server)
        self.port = self.server.sockets[0].getsockname()[1]
        super()._trigger_server()  # type: ignore[no-untyped-call]
