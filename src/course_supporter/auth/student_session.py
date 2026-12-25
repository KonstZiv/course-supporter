"""HS256 stateless bearer session tokens for the student portal (Phase 6 T1).

The token carries ``student_id`` + ``tenant_id`` + the credential's
``session_version`` + expiry — it is NOT a server session record. Revocation is
immediate regardless of TTL because ``get_current_student`` re-checks the
credential on every request (mirror of the API-key path): its ``is_active``,
and that its ``session_version`` is still the token's. Adding one to that
number (a change of the password, the recovery address or the access) ends
every session issued before it, so no session table is needed. Secret + TTL
come from settings (KD17 ratify Q1).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import jwt

from course_supporter.config import get_settings

_ALGORITHM = "HS256"


class SessionTokenError(Exception):
    """Raised when a session token is missing, malformed, or expired."""


class SessionClaims(NamedTuple):
    """Whose session a token is, and the number it was issued under."""

    student_id: uuid.UUID
    tenant_id: uuid.UUID
    session_version: int


def issue_session_token(
    *,
    student_id: uuid.UUID,
    tenant_id: uuid.UUID,
    session_version: int,
    now: datetime | None = None,
) -> str:
    """Issue a signed bearer token for a student session.

    Args:
        student_id: Authenticated student.
        tenant_id: Owning tenant (the portal is tenant-scoped).
        session_version: The credential's number, read in the same row as the
            password that was checked: a password changed meanwhile leaves the
            new token with the old number, that is, refused.
        now: Override for the issue time (testing).

    Returns:
        A compact HS256 JWT string.
    """
    settings = get_settings()
    issued_at = now or datetime.now(UTC)
    expires_at = issued_at + timedelta(hours=settings.portal_session_ttl_hours)
    payload = {
        "sub": str(student_id),
        "tid": str(tenant_id),
        "sv": session_version,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(
        payload,
        settings.portal_session_secret.get_secret_value(),
        algorithm=_ALGORITHM,
    )


def decode_session_token(token: str) -> SessionClaims:
    """Verify and decode a session token.

    The caller still compares ``session_version`` with the credential's.

    Raises:
        SessionTokenError: if the token is invalid, expired, or malformed — a
            token without ``sv`` (issued before the claim existed) included.
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.portal_session_secret.get_secret_value(),
            algorithms=[_ALGORITHM],
        )
    except jwt.PyJWTError as exc:
        raise SessionTokenError(str(exc)) from exc

    try:
        student_id, tenant_id = uuid.UUID(payload["sub"]), uuid.UUID(payload["tid"])
        session_version = payload["sv"]
    except (KeyError, ValueError, TypeError) as exc:
        raise SessionTokenError("malformed session token payload") from exc
    if type(session_version) is not int:
        raise SessionTokenError("malformed session token payload")
    return SessionClaims(student_id, tenant_id, session_version)
