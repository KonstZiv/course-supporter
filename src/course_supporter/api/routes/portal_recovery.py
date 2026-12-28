"""Student portal password-recovery endpoints (Phase 6 R2).

Routes
------
- ``POST /portal/recovery-email``          — set / change the recovery email
  (protected: student session; another address than the stored one also needs
  the current password). Issues a fresh confirm token and mails its link.
- ``POST /portal/recovery-email/confirm``  — confirm the recovery email from
  the mailed token (public).
- ``POST /portal/password/forgot``         — request a reset link (public).
  Always returns a generic 202; a link is only sent to a CONFIRMED recovery
  address of an ACTIVE credential (anti-enumeration).
- ``POST /portal/password/reset``          — set a new password from the mailed
  token (public).

Two-tier model: access (``is_active`` / enrollment) is the tenant's territory,
the secret (password) is the student's. A reset rotates only the secret and
only for an active credential — it never revives revoked access. The redemption
gate live-checks ``is_active`` for BOTH purposes (mirror of get_current_student).

A session alone does not take an account over: whoever holds the recovery
address can set the password, so changing the address needs the password. A new
password or address ends every session issued before it and burns the unused
links of both purposes (``StudentCredentialRepository``); each route here locks
the credential before it decides by the address or writes a token, so a change
made at the same moment is either seen or waits.

A 422 on the request names the fields, not the values sent
(``PrivateValidationRoute``): the bodies carry passwords and tokens.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Final

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import (
    get_arq_redis,
    get_current_student,
    get_rate_limiter,
    get_session,
)
from course_supporter.api.routes._join_shared import (
    JoinRefusal,
    PrivateValidationRoute,
    client_ip,
    limit,
    responses,
)
from course_supporter.api.routes.portal_auth import limit_password_attempts
from course_supporter.api.schemas import (
    ConfirmRecoveryEmailRequest,
    ForgotPasswordRequest,
    RecoveryEmailRequest,
    RecoveryEmailResponse,
    ResetPasswordRequest,
)
from course_supporter.auth.context import StudentContext
from course_supporter.auth.rate_limits import RedisRateLimiter
from course_supporter.auth.recovery_tokens import (
    PURPOSE_EMAIL_CONFIRM,
    PURPOSE_PASSWORD_RESET,
    generate_token,
    hash_token,
    ttl_display,
    ttl_for,
)
from course_supporter.auth.scopes import rate_limiter
from course_supporter.auth.student_passwords import (
    WeakPasswordError,
    hash_password_async,
    validate_password_length,
    verify_password_async,
)
from course_supporter.config import get_settings
from course_supporter.enqueue import enqueue_email
from course_supporter.storage.orm import StudentCredential
from course_supporter.storage.student_credential_repository import (
    StudentCredentialRepository,
)
from course_supporter.storage.student_credential_token_repository import (
    StudentCredentialTokenRepository,
)
from course_supporter.storage.student_repository import StudentRepository

logger = structlog.get_logger()

router = APIRouter(tags=["portal"], route_class=PrivateValidationRoute)

SessionDep = Annotated[AsyncSession, Depends(get_session)]
StudentDep = Annotated[StudentContext, Depends(get_current_student)]
ArqDep = Annotated[ArqRedis, Depends(get_arq_redis)]
LimiterDep = Annotated[RedisRateLimiter, Depends(get_rate_limiter)]

# forgot-password throttle — reuse the login limiter (60s window), keyed per
# (tenant, login). Lower than login (10): forgot triggers an email, so the spam
# surface is larger. Residual (IP / rotating-login / multi-process) — DD-6-C.
_FORGOT_RATE_LIMIT = 3

# One generic message for every token failure — never leak whether a token is
# unknown, already used, expired, or belongs to a revoked credential.
_INVALID_TOKEN = "Invalid or expired token"  # noqa: S105 — user-facing message, not a secret

# email_text id of the notice to the address that was replaced.
_MAIL_EMAIL_CHANGED: Final = "recovery_email_changed"


class PasswordRefusal(StrEnum):
    """Why another recovery address was refused — the code a screen reads
    (``detail.code``, the form of ``_join_shared``). 403, not 401: a 401 on a
    portal route means the session is over, and here it is not."""

    REQUIRED = "current_password_required"
    """The request carries no current password."""

    WRONG = "current_password_wrong"
    """The current password does not match."""


_REFUSAL_DETAILS: Final[dict[PasswordRefusal, str]] = {
    PasswordRefusal.REQUIRED: (
        "Enter your current password to set another recovery email."
    ),
    PasswordRefusal.WRONG: "The current password is wrong; check it and try again.",
}


def _password_refusal(code: PasswordRefusal) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": code.value, "details": _REFUSAL_DETAILS[code]},
    )


async def _check_current_password(
    credential: StudentCredential, password: str | None
) -> None:
    """Refuse unless ``password`` is the login's: the check of POST
    /portal/login, under its limit of attempts too. The caller's lock on the
    credential is held through the check on purpose: the address is changed by
    the same row the password was checked against."""
    if password is None:
        raise _password_refusal(PasswordRefusal.REQUIRED)
    limit_password_attempts(credential.tenant_id, credential.login)
    if not await verify_password_async(password, credential.password_hash):
        raise _password_refusal(PasswordRefusal.WRONG)


async def _require_redeemable(
    session: AsyncSession, *, raw_token: str, purpose: str
) -> None:
    """400 for a token :func:`_redeem` would refuse now; consumes and locks
    nothing, so only :func:`_redeem` decides."""
    credential_id = await StudentCredentialTokenRepository(session).find_redeemable(
        token_hash=hash_token(raw_token), purpose=purpose
    )
    credential = (
        await StudentCredentialRepository(session).get_by_id(credential_id)
        if credential_id is not None
        else None
    )
    if credential is None or not credential.is_active:
        raise HTTPException(status_code=400, detail=_INVALID_TOKEN)


async def _redeem(
    session: AsyncSession, *, raw_token: str, purpose: str
) -> StudentCredential:
    """Consume a mailed token; return its active credential, locked.

    400 with one text for an unknown, used or expired token and for a revoked
    credential; the token of a revoked credential is not consumed (the
    transaction is not committed).
    """
    token_repo = StudentCredentialTokenRepository(session)
    token_hash = hash_token(raw_token)
    token = await token_repo.get_by_hash(token_hash)
    credential = (
        await StudentCredentialRepository(session).get_by_id(
            token.credential_id, for_update=True
        )
        if token is not None
        else None
    )
    redeemed = await token_repo.redeem(token_hash=token_hash, purpose=purpose)
    if redeemed is None or credential is None or not credential.is_active:
        raise HTTPException(status_code=400, detail=_INVALID_TOKEN)
    return credential


def _recovery_link(*, tenant_id: uuid.UUID, route: str, raw_token: str) -> str:
    """Build a portal recovery link ``{base}/{tenant_id}/{route}?token=...``.

    Mirrors the DD-6-M portal login link shape; the token is URL-safe
    (``secrets.token_urlsafe``) so it needs no escaping.
    """
    base = get_settings().portal_base_url.rstrip("/")
    return f"{base}/{tenant_id}/{route}?token={raw_token}"


@router.post(
    "/portal/recovery-email",
    response_model=RecoveryEmailResponse,
    responses={
        403: {
            "description": "Another address without the right current password; "
            f"detail.code: {', '.join(PasswordRefusal)}"
        },
        429: {"description": "Too many password checks (as POST /portal/login)."},
    },
)
async def set_recovery_email(
    body: RecoveryEmailRequest,
    student: StudentDep,
    session: SessionDep,
    arq: ArqDep,
) -> RecoveryEmailResponse:
    """Set / change the student's recovery email and mail a confirm link.

    An address other than the stored one (the first one too) needs
    ``current_password``; it is unconfirmed until its link is used, the
    replaced address gets a notice if it was confirmed, and every session of
    the student ends, this one included. The stored address again only mails a
    new link: no password, and its confirmed state stays, since otherwise a
    session alone could switch the student's password recovery off. The
    student is authenticated, so a missing credential is not expected —
    treated as 404 defensively.
    """
    cred_repo = StudentCredentialRepository(session)
    credential = await cred_repo.get_by_student_id(student.student_id, for_update=True)
    if credential is None:
        raise HTTPException(status_code=404, detail="No credential for this student")

    replaced: str | None = None
    changed = body.email != credential.recovery_email
    if changed:
        await _check_current_password(credential, body.current_password)
        if credential.recovery_email_confirmed_at is not None:
            replaced = credential.recovery_email
        await cred_repo.set_recovery_email(credential, recovery_email=body.email)
    confirmed = credential.recovery_email_confirmed_at is not None

    raw_token = generate_token()
    expires_at = datetime.now(UTC) + ttl_for(PURPOSE_EMAIL_CONFIRM)
    token_repo = StudentCredentialTokenRepository(session)
    await token_repo.issue(
        credential_id=credential.id,
        purpose=PURPOSE_EMAIL_CONFIRM,
        token_hash=hash_token(raw_token),
        expires_at=expires_at,
    )
    # Commit the token before the mail side-effect so the redemption target
    # exists when the student clicks the link.
    await session.commit()

    # The notice goes first: a lost confirm link can be asked for again.
    if replaced is not None:
        await enqueue_email(
            arq=arq,
            message_id=_MAIL_EMAIL_CHANGED,
            to=replaced,
            context={},
            language=student.interface_language,
        )
    confirm_url = _recovery_link(
        tenant_id=student.tenant_id,
        route="confirm-email",
        raw_token=raw_token,
    )
    await enqueue_email(
        arq=arq,
        message_id=PURPOSE_EMAIL_CONFIRM,
        to=body.email,
        context={
            "confirm_url": confirm_url,
            "ttl": ttl_display(PURPOSE_EMAIL_CONFIRM, student.interface_language),
        },
        language=student.interface_language,
    )
    logger.info(
        "portal_recovery_email_set",
        student_id=str(student.student_id),
        changed=changed,
    )
    return RecoveryEmailResponse(
        recovery_email=body.email,
        recovery_email_confirmed=confirmed,
    )


@router.post(
    "/portal/recovery-email/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def confirm_recovery_email(
    body: ConfirmRecoveryEmailRequest,
    session: SessionDep,
) -> None:
    """Confirm the recovery email from the mailed token (public)."""
    credential = await _redeem(
        session, raw_token=body.token, purpose=PURPOSE_EMAIL_CONFIRM
    )
    await StudentCredentialRepository(session).confirm_recovery_email(credential.id)
    await session.commit()
    logger.info("portal_recovery_email_confirmed", credential_id=str(credential.id))


@router.post(
    "/portal/password/forgot",
    status_code=status.HTTP_202_ACCEPTED,
)
async def forgot_password(
    body: ForgotPasswordRequest,
    session: SessionDep,
    arq: ArqDep,
) -> None:
    """Request a password-reset link (public, anti-enumeration).

    Always returns a generic 202. A link is sent only when the credential is
    active AND has a CONFIRMED recovery email; an unknown login, a pending or
    absent recovery address, or a revoked credential all take the same silent
    202 path — an unverified address is never a channel for a reset token.
    """
    rate_key = f"portal_forgot:{body.tenant_id}:{body.login}"
    allowed, retry_after = rate_limiter.check(rate_key, _FORGOT_RATE_LIMIT)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many requests",
            headers={"Retry-After": str(retry_after)},
        )

    cred_repo = StudentCredentialRepository(session)
    credential = await cred_repo.get_active_by_tenant_login(
        body.tenant_id, body.login, for_update=True
    )
    if (
        credential is None
        or credential.recovery_email is None
        or credential.recovery_email_confirmed_at is None
    ):
        # No eligible confirmed recovery address — silent generic 202.
        return None

    raw_token = generate_token()
    expires_at = datetime.now(UTC) + ttl_for(PURPOSE_PASSWORD_RESET)
    token_repo = StudentCredentialTokenRepository(session)
    await token_repo.issue(
        credential_id=credential.id,
        purpose=PURPOSE_PASSWORD_RESET,
        token_hash=hash_token(raw_token),
        expires_at=expires_at,
    )
    await session.commit()

    student = await StudentRepository(session).get_by_id(credential.student_id)
    language = (
        student.interface_language
        if student is not None and student.tenant_id == credential.tenant_id
        else None
    )

    reset_url = _recovery_link(
        tenant_id=body.tenant_id,
        route="reset-password",
        raw_token=raw_token,
    )
    await enqueue_email(
        arq=arq,
        message_id=PURPOSE_PASSWORD_RESET,
        to=credential.recovery_email,
        context={
            "reset_url": reset_url,
            "ttl": ttl_display(PURPOSE_PASSWORD_RESET, language),
        },
        language=language,
    )
    logger.info("portal_forgot_sent", credential_id=str(credential.id))
    return None


@router.post(
    "/portal/password/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=responses(JoinRefusal.RATE_LIMITED),
)
async def reset_password(
    body: ResetPasswordRequest,
    request: Request,
    session: SessionDep,
    limiter: LimiterDep,
) -> None:
    """Set a new password from the mailed reset token (public).

    The password is hashed only for a token that would be redeemed, and each
    address is limited: the route is public, and a hash is expensive. In order:
    the limit, the password's length, the token (read, not consumed), the hash,
    the redemption. So a too-short password (422) does not burn the token, and
    the hash waits with no database connection held; the token is judged again
    at redemption, which is single-use.

    The credential is live-checked for ``is_active`` — a reset rotates only the
    secret and never revives a revoked credential. Every session issued before
    ends, and the account's other unused links stop working.
    """
    await limit(
        limiter,
        "password_reset_ip",
        client_ip(request),
        get_settings().rate_limit_password_reset_ip,
    )
    try:
        validate_password_length(body.password)
    except WeakPasswordError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await _require_redeemable(
        session, raw_token=body.token, purpose=PURPOSE_PASSWORD_RESET
    )
    await session.commit()  # frees the connection for the wait below
    password_hash = await hash_password_async(body.password)

    credential = await _redeem(
        session, raw_token=body.token, purpose=PURPOSE_PASSWORD_RESET
    )
    await StudentCredentialRepository(session).set_password(
        credential.student_id, password_hash=password_hash
    )
    await session.commit()
    logger.info("portal_password_reset", student_id=str(credential.student_id))
