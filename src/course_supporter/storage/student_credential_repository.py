"""Repository for StudentCredential operations (Phase 6 T1, KD17)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.storage.orm import StudentCredential
from course_supporter.storage.student_credential_token_repository import (
    StudentCredentialTokenRepository,
)

_NEXT_VERSION = StudentCredential.session_version + 1


class StudentCredentialRepository:
    """Repository for native portal login credentials.

    A credential is 1:1-optional with a Student; ``login`` is unique per
    tenant. Tenant isolation is enforced at the API layer.

    A change of the password, the recovery address or the access through this
    class adds one to ``session_version`` in the same statement or flush, which
    ends the sessions issued before it; a change of the password or the address
    also burns the unused recovery tokens of every purpose. Both are done here,
    not in the routes, so that no caller can leave them out. Only the student's
    deletion writes these columns past this class: it needs neither, since it
    deletes the tokens and ``students.deleted_at`` refuses every session.

    Lock order: the credential row first, then its tokens. A flow that decides
    by the credential and then writes tokens reads it with ``for_update``.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        student_id: uuid.UUID,
        tenant_id: uuid.UUID,
        login: str,
        password_hash: str,
    ) -> StudentCredential:
        """Create a credential.

        Raises ``IntegrityError`` on a duplicate ``(tenant_id, login)`` or a
        student that already has a credential (UNIQUE ``student_id``) — the
        route maps either to 409.
        """
        credential = StudentCredential(
            student_id=student_id,
            tenant_id=tenant_id,
            login=login,
            password_hash=password_hash,
        )
        self._session.add(credential)
        await self._session.flush()
        return credential

    async def get_active_by_tenant_login(
        self,
        tenant_id: uuid.UUID,
        login: str,
        *,
        for_update: bool = False,
    ) -> StudentCredential | None:
        """Get an ACTIVE credential by (tenant_id, login) — the login lookup.

        Returns None for an unknown login OR a revoked (``is_active=False``)
        credential; the login route returns the same generic 401 for both so
        existence is not leaked. ``for_update`` — see :meth:`_one`.
        """
        stmt = select(StudentCredential).where(
            StudentCredential.tenant_id == tenant_id,
            StudentCredential.login == login,
            StudentCredential.is_active.is_(True),
        )
        return await self._one(stmt, for_update=for_update)

    async def get_by_student_id(
        self,
        student_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> StudentCredential | None:
        """Get a student's credential (1:1), active or not.

        ``for_update`` — see :meth:`_one`.
        """
        stmt = select(StudentCredential).where(
            StudentCredential.student_id == student_id,
        )
        return await self._one(stmt, for_update=for_update)

    async def _one(
        self, stmt: Select[tuple[StudentCredential]], *, for_update: bool
    ) -> StudentCredential | None:
        """The credential ``stmt`` finds; with ``for_update`` its row is locked
        until the transaction ends and read afresh, over a copy the session
        already holds."""
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def set_active(
        self,
        student_id: uuid.UUID,
        *,
        is_active: bool,
    ) -> bool:
        """Toggle a credential's ``is_active`` (revoke / restore access).

        Returns True if a credential row was updated, False if the student has
        none. Revoke (``is_active=False``) keeps the Student and history
        (DD-6-A). Both directions end the existing sessions: a restore does
        not bring back a token issued before the revoke.
        """
        stmt = (
            update(StudentCredential)
            .where(StudentCredential.student_id == student_id)
            .values(is_active=is_active, session_version=_NEXT_VERSION)
        )
        result: CursorResult[Any] = await self._session.execute(stmt)  # type: ignore[assignment]
        await self._session.flush()
        return result.rowcount > 0

    async def get_by_id(
        self,
        credential_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> StudentCredential | None:
        """Get a credential by its own id (Phase 6 R2).

        Used by the token flows, which carry the token's ``credential_id``:
        they load the credential to live-check ``is_active`` (the redemption
        gate). ``for_update`` — see :meth:`_one`.
        """
        stmt = select(StudentCredential).where(StudentCredential.id == credential_id)
        return await self._one(stmt, for_update=for_update)

    async def set_password(
        self,
        student_id: uuid.UUID,
        *,
        password_hash: str,
    ) -> bool:
        """Rotate a credential's ``password_hash`` (Phase 6 R2).

        Returns True if a credential row was updated, False if the student has
        none. Backs both the author-side reset (DD-6-J, by ``student_id``) and
        the self-service reset (the route passes the token credential's
        ``student_id``). Rotating the secret never touches ``is_active`` — a
        reset does not revive revoked access. Ends the existing sessions and
        burns the unused recovery tokens (class docstring).
        """
        stmt = (
            update(StudentCredential)
            .where(StudentCredential.student_id == student_id)
            .values(password_hash=password_hash, session_version=_NEXT_VERSION)
            .returning(StudentCredential.id)
        )
        credential_id = (await self._session.execute(stmt)).scalar_one_or_none()
        if credential_id is None:
            return False
        await StudentCredentialTokenRepository(self._session).burn_unused(credential_id)
        return True

    async def set_recovery_email(
        self,
        credential: StudentCredential,
        *,
        recovery_email: str,
    ) -> None:
        """Set another student-owned recovery email (Phase 6 R2).

        Changing the address resets ``recovery_email_confirmed_at`` to NULL —
        the new address is unverified until confirmed — ends the existing
        sessions and burns the unused recovery tokens (class docstring).
        ``credential`` is read with ``for_update``: the caller decided by it
        that the address is another one.
        """
        credential.recovery_email = recovery_email
        credential.recovery_email_confirmed_at = None
        credential.session_version += 1
        await self._session.flush()
        await StudentCredentialTokenRepository(self._session).burn_unused(credential.id)

    async def confirm_recovery_email(
        self,
        credential_id: uuid.UUID,
    ) -> bool:
        """Mark a credential's recovery email confirmed (Phase 6 R2).

        Called after a valid ``email_confirm`` token is redeemed. Stamps
        ``recovery_email_confirmed_at`` with the DB clock. Returns True if a
        row was updated. Because changing the address burns outstanding confirm
        tokens, a redeemed token always confirms the current address.
        """
        stmt = (
            update(StudentCredential)
            .where(StudentCredential.id == credential_id)
            .values(recovery_email_confirmed_at=func.now())
        )
        result: CursorResult[Any] = await self._session.execute(stmt)  # type: ignore[assignment]
        await self._session.flush()
        return result.rowcount > 0
