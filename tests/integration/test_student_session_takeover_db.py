"""One stolen portal session token does not take a student's account over.

Code review 2026-12-17, zone 1, No. 1, 2 and 17, over the real app and a
committed database:

* No. 1 — a new password, another recovery address, a revoke and a restore end
  every session issued before them; a token without the ``sv`` claim is
  refused as an expired one.
* No. 2 — another recovery address needs the current password, and a replaced
  confirmed address gets a notice.
* No. 17 — a new password or address burns every unused recovery link of the
  account, one asked for at the same moment included.
* The migration ``student_session_version`` goes down and up over existing
  logins.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from httpx import AsyncClient, Response
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.student_passwords import hash_password
from course_supporter.config import get_settings
from course_supporter.storage.orm import StudentCredential
from course_supporter.storage.student_credential_repository import (
    StudentCredentialRepository,
)
from tests._helpers.open_courses import (
    PASSWORD,
    FakeArq,
    World,
    add_login,
    app_client,
    auth,
    drop_world,
    enroll_by_link,
    make_world,
    open_link,
    portal_token,
)

pytestmark = pytest.mark.requires_db

NEW_PASSWORD = "brand new pass 20"
LOGIN = "victim"
VICTIM = "victim@example.com"
ATTACKER = "attacker@example.net"
EXPIRED = {"detail": "Invalid or expired session"}
REVISION = "student_session_version"
BELOW = "bilpay_checkout_test_purchase"

type Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncIterator[World]:
    made = await make_world(session_factory)
    yield made
    await drop_world(session_factory, made)


@pytest.fixture()
def arq() -> FakeArq:
    return FakeArq()


@pytest.fixture()
async def client(
    world: World, session_factory: Sessions, arq: FakeArq
) -> AsyncIterator[AsyncClient]:
    async with app_client(world, session_factory, arq) as http:
        yield http


@pytest.fixture()
async def student(world: World, session_factory: Sessions) -> uuid.UUID:
    """The victim: a login with a confirmed recovery address."""
    return await add_login(session_factory, world.tenant_a, LOGIN, email=VICTIM)


# ── steps ───────────────────────────────────────────────────────────────────


async def _me(client: AsyncClient, token: str) -> Response:
    return await client.get("/api/v1/portal/me", headers=auth(token))


async def _set_email(
    client: AsyncClient, token: str, email: str, password: str | None = None
) -> Response:
    body = {"email": email}
    if password is not None:
        body["current_password"] = password
    return await client.post(
        "/api/v1/portal/recovery-email", json=body, headers=auth(token)
    )


async def _forgot(client: AsyncClient, world: World) -> None:
    resp = await client.post(
        "/api/v1/portal/password/forgot",
        json={"tenant_id": str(world.tenant_a), "login": LOGIN},
    )
    assert resp.status_code == 202, resp.text


async def _reset(client: AsyncClient, link_token: str, password: str) -> Response:
    return await client.post(
        "/api/v1/portal/password/reset",
        json={"token": link_token, "password": password},
    )


async def _author_password(client: AsyncClient, student: uuid.UUID) -> None:
    resp = await client.post(
        f"/api/v1/students/{student}/password", json={"password": NEW_PASSWORD}
    )
    assert resp.status_code == 204, resp.text


async def _access(client: AsyncClient, student: uuid.UUID, action: str) -> None:
    resp = await client.post(f"/api/v1/students/{student}/{action}")
    assert resp.status_code == 204, resp.text


async def _login_status(client: AsyncClient, world: World, password: str) -> int:
    resp = await client.post(
        "/api/v1/portal/login",
        json={"tenant_id": str(world.tenant_a), "login": LOGIN, "password": password},
    )
    return resp.status_code


async def _credential(factory: Sessions, student: uuid.UUID) -> StudentCredential:
    async with factory() as session:
        found = await session.scalar(
            select(StudentCredential).where(StudentCredential.student_id == student)
        )
    assert found is not None
    return found


# ── No. 1: a change ends the sessions ───────────────────────────────────────


class TestSessionsEnd:
    async def test_after_a_password_reset(
        self, client: AsyncClient, world: World, arq: FakeArq, student: uuid.UUID
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        await _forgot(client, world)
        reset = await _reset(client, arq.last_token("password_reset"), NEW_PASSWORD)
        assert reset.status_code == 204, reset.text

        refused = await _me(client, stolen)
        assert (refused.status_code, refused.json()) == (401, EXPIRED)
        fresh = await portal_token(client, world.tenant_a, LOGIN, NEW_PASSWORD)
        assert (await _me(client, fresh)).status_code == 200

    async def test_after_the_author_sets_a_password(
        self, client: AsyncClient, world: World, student: uuid.UUID
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        await _author_password(client, student)

        refused = await _me(client, stolen)
        assert (refused.status_code, refused.json()) == (401, EXPIRED)
        fresh = await portal_token(client, world.tenant_a, LOGIN, NEW_PASSWORD)
        assert (await _me(client, fresh)).status_code == 200

    async def test_after_another_recovery_address(
        self, client: AsyncClient, world: World, student: uuid.UUID
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        own = await portal_token(client, world.tenant_a, LOGIN)
        changed = await _set_email(client, own, "new@example.com", PASSWORD)
        assert changed.status_code == 200, changed.text

        for token in (stolen, own):
            refused = await _me(client, token)
            assert (refused.status_code, refused.json()) == (401, EXPIRED)
        fresh = await portal_token(client, world.tenant_a, LOGIN)
        assert (await _me(client, fresh)).status_code == 200

    async def test_a_restore_does_not_revive_a_session(
        self, client: AsyncClient, world: World, student: uuid.UUID
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        await _access(client, student, "revoke")
        assert (await _me(client, stolen)).status_code == 401
        await _access(client, student, "restore")

        refused = await _me(client, stolen)
        assert (refused.status_code, refused.json()) == (401, EXPIRED)
        fresh = await portal_token(client, world.tenant_a, LOGIN)
        assert (await _me(client, fresh)).status_code == 200

    @pytest.mark.parametrize("action", ["revoke", "restore"])
    async def test_a_revoke_and_a_restore_each_count(
        self,
        client: AsyncClient,
        session_factory: Sessions,
        student: uuid.UUID,
        action: str,
    ) -> None:
        before = (await _credential(session_factory, student)).session_version
        await _access(client, student, action)
        after = (await _credential(session_factory, student)).session_version
        assert after == before + 1

    async def test_another_students_session_stays(
        self,
        client: AsyncClient,
        world: World,
        session_factory: Sessions,
        student: uuid.UUID,
    ) -> None:
        await add_login(session_factory, world.tenant_a, "other", email=VICTIM)
        other = await portal_token(client, world.tenant_a, "other")
        await _author_password(client, student)
        assert (await _me(client, other)).status_code == 200


class TestSessionVersionOfTheToken:
    @pytest.mark.parametrize(
        "claim",
        [{}, {"sv": 1}, {"sv": -1}, {"sv": "0"}, {"sv": None}, {"sv": False}],
        ids=["absent", "newer", "older", "a string", "null", "a boolean"],
    )
    async def test_any_other_is_refused_as_an_expired_session(
        self,
        client: AsyncClient,
        world: World,
        student: uuid.UUID,
        claim: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC)
        token = jwt.encode(
            {
                "sub": str(student),
                "tid": str(world.tenant_a),
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(hours=1)).timestamp()),
                **claim,
            },
            get_settings().portal_session_secret.get_secret_value(),
            algorithm="HS256",
        )
        refused = await _me(client, token)
        assert (refused.status_code, refused.json()) == (401, EXPIRED)

    async def test_every_way_in_issues_the_current_one(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        student: uuid.UUID,
    ) -> None:
        await _author_password(client, student)  # the number is not 0 any more

        by_login = await portal_token(client, world.tenant_a, LOGIN, NEW_PASSWORD)
        assert (await _me(client, by_login)).status_code == 200

        by_email = await client.post(
            "/api/v1/portal/login-by-email",
            json={"email": VICTIM, "password": NEW_PASSWORD},
        )
        assert by_email.status_code == 200, by_email.text
        assert (await _me(client, by_email.json()["access_token"])).status_code == 200

        key = await open_link(client, world.course)
        joined = await enroll_by_link(
            client, arq, world.tenant_a, key, "newcomer", "newcomer@example.com"
        )
        assert (await _me(client, joined["access_token"])).status_code == 200


# ── No. 2: another address needs the password ───────────────────────────────


class TestAnotherAddressNeedsThePassword:
    @pytest.mark.parametrize(
        ("password", "code"),
        [
            (None, "current_password_required"),
            ("not the password", "current_password_wrong"),
        ],
    )
    async def test_a_stolen_session_does_not_take_the_account_over(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        session_factory: Sessions,
        student: uuid.UUID,
        password: str | None,
        code: str,
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)

        refused = await _set_email(client, stolen, ATTACKER, password)

        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == code
        assert arq.calls == []
        kept = await _credential(session_factory, student)
        assert kept.recovery_email == VICTIM
        assert kept.recovery_email_confirmed_at is not None
        # The refusal ends nothing: the student stays signed in, and the link
        # of a forgotten password still goes to the student.
        assert (await _me(client, stolen)).status_code == 200
        await _forgot(client, world)
        assert [m["to"] for m in arq.emails("password_reset")] == [VICTIM]

    async def test_the_first_address_needs_it_too(
        self, client: AsyncClient, world: World, arq: FakeArq, session_factory: Sessions
    ) -> None:
        await add_login(session_factory, world.tenant_a, LOGIN, email=None)
        token = await portal_token(client, world.tenant_a, LOGIN)

        refused = await _set_email(client, token, ATTACKER)
        assert refused.status_code == 403, refused.text
        assert arq.calls == []

        accepted = await _set_email(client, token, VICTIM, PASSWORD)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json() == {
            "recovery_email": VICTIM,
            "recovery_email_confirmed": False,
        }
        # Nothing was replaced: only the confirm link goes out.
        assert [c["kwargs"]["message_id"] for c in arq.calls] == ["email_confirm"]

    async def test_another_case_of_the_address_is_another_address(
        self, client: AsyncClient, world: World, student: uuid.UUID
    ) -> None:
        token = await portal_token(client, world.tenant_a, LOGIN)
        refused = await _set_email(client, token, VICTIM.upper())
        assert refused.status_code == 403, refused.text

    @pytest.mark.parametrize("confirmed", [True, False])
    async def test_the_stored_address_again_needs_none_and_changes_nothing(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        session_factory: Sessions,
        confirmed: bool,
    ) -> None:
        student = await add_login(
            session_factory, world.tenant_a, LOGIN, email=VICTIM, confirmed=confirmed
        )
        token = await portal_token(client, world.tenant_a, LOGIN)
        before = await _credential(session_factory, student)

        again = await _set_email(client, token, VICTIM)

        assert again.status_code == 200, again.text
        assert again.json()["recovery_email_confirmed"] is confirmed
        assert [(c["kwargs"]["message_id"], c["kwargs"]["to"]) for c in arq.calls] == [
            ("email_confirm", VICTIM)
        ]
        after = await _credential(session_factory, student)
        assert after.recovery_email_confirmed_at == before.recovery_email_confirmed_at
        assert (await _me(client, token)).status_code == 200
        link = await client.post(
            "/api/v1/portal/recovery-email/confirm",
            json={"token": arq.last_token("email_confirm")},
        )
        assert link.status_code == 204, link.text

    @pytest.mark.parametrize("language", ["eng", None])
    async def test_the_replaced_confirmed_address_gets_a_notice(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        student: uuid.UUID,
        language: str | None,
    ) -> None:
        token = await portal_token(client, world.tenant_a, LOGIN)
        if language is not None:
            await client.put(
                "/api/v1/portal/me/interface-language",
                json={"language": language},
                headers=auth(token),
            )
        changed = await _set_email(client, token, "new@example.com", PASSWORD)
        assert changed.status_code == 200, changed.text

        [notice] = arq.emails("recovery_email_changed")
        assert (notice["to"], notice["language"]) == (VICTIM, language)
        # The new address is not told to the old mailbox.
        assert "new@example.com" not in str(notice)
        assert [m["to"] for m in arq.emails("email_confirm")] == ["new@example.com"]

    async def test_a_replaced_unconfirmed_address_gets_none(
        self, client: AsyncClient, world: World, arq: FakeArq, session_factory: Sessions
    ) -> None:
        await add_login(
            session_factory, world.tenant_a, LOGIN, email="typo@x.y", confirmed=False
        )
        token = await portal_token(client, world.tenant_a, LOGIN)
        changed = await _set_email(client, token, VICTIM, PASSWORD)
        assert changed.status_code == 200, changed.text
        assert arq.emails("recovery_email_changed") == []

    async def test_guesses_count_with_those_of_the_login(
        self, client: AsyncClient, world: World, student: uuid.UUID
    ) -> None:
        """10 a minute for both together, one of them spent by the sign-in."""
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        for _ in range(9):
            wrong = await _set_email(client, stolen, ATTACKER, "a wrong guess")
            assert wrong.status_code == 403, wrong.text

        over = await _set_email(client, stolen, ATTACKER, PASSWORD)
        assert over.status_code == 429, over.text
        assert int(over.headers["Retry-After"]) > 0
        assert await _login_status(client, world, PASSWORD) == 429


# ── No. 17: a change burns the mailed links ─────────────────────────────────


class TestMailedLinksBurn:
    async def test_a_reset_link_after_the_author_sets_a_password(
        self, client: AsyncClient, world: World, arq: FakeArq, student: uuid.UUID
    ) -> None:
        await _forgot(client, world)
        await _author_password(client, student)

        late = await _reset(client, arq.last_token("password_reset"), "late pass 30")
        assert late.status_code == 400, late.text
        assert await _login_status(client, world, NEW_PASSWORD) == 200

    async def test_a_reset_link_after_another_address(
        self, client: AsyncClient, world: World, arq: FakeArq, student: uuid.UUID
    ) -> None:
        await _forgot(client, world)
        token = await portal_token(client, world.tenant_a, LOGIN)
        changed = await _set_email(client, token, "new@example.com", PASSWORD)
        assert changed.status_code == 200, changed.text

        late = await _reset(client, arq.last_token("password_reset"), "late pass 30")
        assert late.status_code == 400, late.text
        assert await _login_status(client, world, PASSWORD) == 200

    @pytest.mark.parametrize("by", ["reset", "author"])
    async def test_a_confirm_link_after_a_new_password(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        student: uuid.UUID,
        by: str,
    ) -> None:
        token = await portal_token(client, world.tenant_a, LOGIN)
        assert (await _set_email(client, token, VICTIM)).status_code == 200
        if by == "reset":
            await _forgot(client, world)
            done = await _reset(client, arq.last_token("password_reset"), NEW_PASSWORD)
            assert done.status_code == 204, done.text
        else:
            await _author_password(client, student)

        late = await client.post(
            "/api/v1/portal/recovery-email/confirm",
            json={"token": arq.last_token("email_confirm")},
        )
        assert late.status_code == 400, late.text

    async def test_another_students_link_stays(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        session_factory: Sessions,
        student: uuid.UUID,
    ) -> None:
        other = await add_login(session_factory, world.tenant_a, "other", email=VICTIM)
        await _forgot(client, world)
        await _author_password(client, other)
        reset = await _reset(client, arq.last_token("password_reset"), NEW_PASSWORD)
        assert reset.status_code == 204, reset.text


class TestAtTheSameMoment:
    """A change not yet committed: the other request waits, then sees it."""

    @staticmethod
    async def _while_changing[T](
        factory: Sessions,
        change: Callable[[AsyncSession], Awaitable[None]],
        request: Awaitable[T],
    ) -> T:
        """``request`` sent after ``change`` and before its commit."""
        async with factory() as session:
            await change(session)
            running = asyncio.ensure_future(request)
            waiting = text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND datname = current_database()"
            )
            async with factory() as probe:
                for _ in range(200):
                    if running.done() or await probe.scalar(waiting):
                        break
                    await probe.rollback()  # a fresh pg_stat_activity snapshot
                    await asyncio.sleep(0.02)
            await session.commit()
        return await asyncio.wait_for(running, timeout=10)

    async def test_no_reset_link_goes_to_an_address_being_replaced(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        session_factory: Sessions,
        student: uuid.UUID,
    ) -> None:
        async def change(session: AsyncSession) -> None:
            repo = StudentCredentialRepository(session)
            credential = await repo.get_by_student_id(student, for_update=True)
            assert credential is not None
            await repo.set_recovery_email(credential, recovery_email="new@example.com")

        await self._while_changing(session_factory, change, _forgot(client, world))
        assert arq.emails("password_reset") == []

    async def test_a_reset_link_used_while_the_password_changes(
        self,
        client: AsyncClient,
        world: World,
        arq: FakeArq,
        session_factory: Sessions,
        student: uuid.UUID,
    ) -> None:
        await _forgot(client, world)
        new_hash = hash_password(NEW_PASSWORD)

        async def change(session: AsyncSession) -> None:
            await StudentCredentialRepository(session).set_password(
                student, password_hash=new_hash
            )

        late = await self._while_changing(
            session_factory,
            change,
            _reset(client, arq.last_token("password_reset"), "late pass 30"),
        )
        assert late.status_code == 400, late.text
        assert await _login_status(client, world, NEW_PASSWORD) == 200

    async def test_the_password_being_replaced_does_not_set_an_address(
        self,
        client: AsyncClient,
        world: World,
        session_factory: Sessions,
        student: uuid.UUID,
    ) -> None:
        stolen = await portal_token(client, world.tenant_a, LOGIN)
        new_hash = hash_password(NEW_PASSWORD)

        async def change(session: AsyncSession) -> None:
            await StudentCredentialRepository(session).set_password(
                student, password_hash=new_hash
            )

        refused = await self._while_changing(
            session_factory, change, _set_email(client, stolen, ATTACKER, PASSWORD)
        )
        assert refused.status_code == 403, refused.text
        kept = await _credential(session_factory, student)
        assert kept.recovery_email == VICTIM

    async def test_a_locked_credential_is_read_afresh(
        self, session_factory: Sessions, student: uuid.UUID
    ) -> None:
        """Not the copy the session read before another one changed it."""
        async with session_factory() as session:
            repo = StudentCredentialRepository(session)
            held = await repo.get_by_student_id(student)
            assert held is not None
            async with session_factory() as other:
                await StudentCredentialRepository(other).set_password(
                    student, password_hash="changed"
                )
                await other.commit()
            locked = await repo.get_by_student_id(student, for_update=True)
            assert locked is held
            assert (locked.password_hash, locked.session_version) == ("changed", 1)


# ── the migration ───────────────────────────────────────────────────────────


def test_one_head_and_the_revision_follows_the_checkout_mark() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = script.get_revision(REVISION)
    assert len(script.get_heads()) == 1
    assert revision is not None
    assert revision.down_revision == BELOW


def test_the_migration_goes_down_and_up_over_existing_logins() -> None:
    cfg = Config("alembic.ini")
    engine = create_engine(get_settings().database_url)
    tenant, student = uuid.uuid4(), uuid.uuid4()

    def columns() -> dict[str, Any]:
        with engine.connect() as conn:
            found = inspect(conn).get_columns("student_credentials")
        return {c["name"]: c for c in found}

    def insert_login(login: str, of: uuid.UUID) -> None:
        """As the code below the revision does: without the column."""
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO students (id, tenant_id, external_id) "
                    "VALUES (:s, :t, :l)"
                ),
                {"s": of, "t": tenant, "l": login},
            )
            conn.execute(
                text(
                    "INSERT INTO student_credentials (id, student_id, tenant_id, "
                    "login, password_hash, is_active) "
                    "VALUES (:c, :s, :t, :l, 'kept', true)"
                ),
                {"c": uuid.uuid4(), "s": of, "t": tenant, "l": login},
            )

    try:
        command.downgrade(cfg, BELOW)
        assert "session_version" not in columns()
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (id, name, is_active) VALUES (:t, :n, true)"),
                {"t": tenant, "n": f"sv-mig-{tenant.hex[:8]}"},
            )
        insert_login("before", student)

        command.upgrade(cfg, REVISION)
        column = columns()["session_version"]
        assert column["nullable"] is False
        assert (
            column["comment"] == StudentCredential.__table__.c.session_version.comment
        )
        insert_login("old-code", uuid.uuid4())
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE student_credentials SET session_version = 5 "
                    "WHERE student_id = :s"
                ),
                {"s": student},
            )

        command.downgrade(cfg, BELOW)
        assert "session_version" not in columns()
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT login, password_hash, session_version "
                    "FROM student_credentials WHERE tenant_id = :t ORDER BY login"
                ),
                {"t": tenant},
            ).all()
        assert [tuple(r) for r in rows] == [
            ("before", "kept", 0),
            ("old-code", "kept", 0),
        ]
    finally:
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant})
        engine.dispose()
