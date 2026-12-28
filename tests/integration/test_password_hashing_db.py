"""Portal passwords are hashed off the event loop, over the real app.

A stub stands in for argon2 (``StubHasher``): it remembers the thread of every
call and, when told to, waits — so nothing here measures time.

* Every place that hashes or verifies a password does it outside the event
  loop's thread.
* A burst of passwords holds no database connection while it waits: with more
  requests waiting than the pool has connections, another request still reads.
* A password over 1024 characters is a 422 at every door, before any hashing,
  and the answer does not repeat it.
* The password reset hashes only for a token it would redeem, keeps the token
  of a too-short password, and is limited per address.

Requires ``docker compose up -d`` (PostgreSQL, Redis); ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from argon2.exceptions import VerifyMismatchError
from arq.connections import ArqRedis
from httpx import AsyncClient, Response
from sqlalchemy import update
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_tenant
from course_supporter.api.routes import portal_join
from course_supporter.auth import student_passwords
from course_supporter.auth.keys import generate_api_key
from course_supporter.auth.rate_limits import RedisRateLimiter
from course_supporter.auth.recovery_tokens import (
    PURPOSE_EMAIL_CONFIRM,
    PURPOSE_PASSWORD_RESET,
    generate_token,
    hash_token,
)
from course_supporter.auth.student_session import issue_session_token
from course_supporter.config import RateLimit, get_settings
from course_supporter.storage.orm import APIKey, StudentCredential
from course_supporter.storage.student_credential_repository import (
    StudentCredentialRepository,
)
from course_supporter.storage.student_credential_token_repository import (
    StudentCredentialTokenRepository,
)
from tests._helpers.open_courses import (
    FakeArq,
    World,
    add_login,
    app_client,
    auth,
    drop_world,
    make_world,
    open_link,
    signup,
)

pytestmark = pytest.mark.requires_db

type Sessions = async_sessionmaker[AsyncSession]

LONGEST: Final = "Zq7#" * 256
"""1024 characters: the longest password accepted — every login here has it."""

TOO_LONG: Final = LONGEST + "x"
BURST: Final = 6
POOL: Final = 2
"""Connections of the app in these tests: fewer than ``BURST``."""

GIVE_UP_S: Final = 10
"""How long a held stub waits before it fails the test instead of hanging it."""


class StubHasher:
    """Stands in for ``argon2.PasswordHasher``."""

    def __init__(self) -> None:
        self.threads: list[int] = []
        self.gate = threading.Event()
        self.gate.set()

    def _called(self) -> None:
        self.threads.append(threading.get_ident())
        if not self.gate.wait(GIVE_UP_S):
            self.gate.set()  # let the rest go: one failure is enough
            raise TimeoutError("nobody opened the gate: the event loop is blocked")

    def hash(self, password: str) -> str:
        self._called()
        return f"stub:{hash_token(password)}"

    def verify(self, stored: str, password: str) -> bool:
        self._called()
        if stored != f"stub:{hash_token(password)}":
            raise VerifyMismatchError
        return True


@pytest.fixture()
def hasher(monkeypatch: pytest.MonkeyPatch) -> StubHasher:
    stub = StubHasher()
    monkeypatch.setattr(student_passwords, "_hasher", stub)
    # Computed once a process: the stub's must not outlive the test.
    monkeypatch.setattr(portal_join, "_decoy", [], raising=False)
    # A contended asyncio.Lock belongs to its loop, and each test has its own.
    monkeypatch.setattr(portal_join, "_decoy_lock", asyncio.Lock(), raising=False)
    return stub


@dataclass(frozen=True)
class Portal:
    """The app over a small pool, with ``BURST`` logins of author A."""

    client: AsyncClient
    world: World
    sessions: Sessions
    course_key: str
    api_key: str
    students: list[uuid.UUID]

    def session(self, n: int) -> dict[str, str]:
        return auth(
            issue_session_token(
                student_id=self.students[n],
                tenant_id=self.world.tenant_a,
                session_version=0,
            )
        )


async def make_token(
    sessions: Sessions,
    student: uuid.UUID,
    *,
    purpose: str = PURPOSE_PASSWORD_RESET,
    expires_in: timedelta = timedelta(minutes=30),
) -> str:
    """A mailed token of the student's login, straight in the database."""
    raw = generate_token()
    async with sessions() as session:
        credential = await StudentCredentialRepository(session).get_by_student_id(
            student
        )
        assert credential is not None
        await StudentCredentialTokenRepository(session).issue(
            credential_id=credential.id,
            purpose=purpose,
            token_hash=hash_token(raw),
            expires_at=datetime.now(UTC) + expires_in,
        )
        await session.commit()
    return raw


@asynccontextmanager
async def open_portal(
    world: World, sessions: Sessions, limiter: RedisRateLimiter | None = None
) -> AsyncIterator[Portal]:
    """The app as itself: the author's requests authenticate by a real key."""
    students = [
        await add_login(
            sessions, world.tenant_a, f"s{n}", email=f"s{n}@x.io", password=LONGEST
        )
        for n in range(BURST)
    ]
    full_key, key_hash, prefix = generate_api_key("test")
    async with sessions() as session:
        session.add(
            APIKey(
                tenant_id=world.tenant_a,
                key_hash=key_hash,
                key_prefix=prefix,
                scopes=["prep", "check"],
            )
        )
        await session.commit()
    async with app_client(world, sessions, FakeArq(), limiter) as client:
        course_key = await open_link(client, world.course)
        app.dependency_overrides.pop(get_current_tenant)
        yield Portal(client, world, sessions, course_key, full_key, students)


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncIterator[World]:
    made = await make_world(session_factory)
    yield made
    await drop_world(session_factory, made)


@pytest.fixture()
async def small_pool() -> AsyncIterator[Sessions]:
    engine = create_async_engine(
        get_settings().database_url, pool_size=POOL, max_overflow=0
    )
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture()
async def portal(
    hasher: StubHasher, world: World, small_pool: Sessions
) -> AsyncIterator[Portal]:
    async with open_portal(world, small_pool) as opened:
        hasher.threads.clear()
        yield opened


# ── Every door that takes a password ────────────────────────────────────────


async def _signup(p: Portal, n: int, password: str) -> Response:
    return await signup(
        p.client,
        p.world.tenant_a,
        p.course_key,
        f"new{n}",
        f"new{n}@x.io",
        password=password,
    )


async def _login(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        "/api/v1/portal/login",
        json={
            "tenant_id": str(p.world.tenant_a),
            "login": f"s{n}",
            "password": password,
        },
    )


async def _login_by_email(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        "/api/v1/portal/login-by-email",
        json={"email": f"s{n}@x.io", "password": password},
    )


async def _login_by_unknown_email(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        "/api/v1/portal/login-by-email",
        json={"email": f"nobody{n}@x.io", "password": password},
    )


async def _recovery_email(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        "/api/v1/portal/recovery-email",
        json={"email": f"other{n}@x.io", "current_password": password},
        headers=p.session(n),
    )


async def _reset(p: Portal, n: int, password: str) -> Response:
    token = await make_token(p.sessions, p.students[n])
    return await _reset_with(p, token, password)


async def _reset_with(p: Portal, token: str, password: str) -> Response:
    return await p.client.post(
        "/api/v1/portal/password/reset", json={"token": token, "password": password}
    )


async def _provision(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        "/api/v1/students",
        json={"mode": "generate", "login": f"made{n}", "password": password},
        headers={"X-API-Key": p.api_key},
    )


async def _provision_existing(p: Portal, n: int, password: str) -> Response:
    """A body refused as a whole (no ``student_id``)."""
    return await p.client.post(
        "/api/v1/students",
        json={"mode": "existing", "login": f"made{n}", "password": password},
        headers={"X-API-Key": p.api_key},
    )


async def _set_password(p: Portal, n: int, password: str) -> Response:
    return await p.client.post(
        f"/api/v1/students/{p.students[n]}/password",
        json={"password": password},
        headers={"X-API-Key": p.api_key},
    )


type Door = Callable[[Portal, int, str], Coroutine[Any, Any, Response]]

DOORS: Final[dict[str, tuple[Door, int]]] = {
    "signup": (_signup, 202),
    "login": (_login, 200),
    "login_by_email": (_login_by_email, 200),
    "login_by_unknown_email": (_login_by_unknown_email, 401),
    "recovery_email": (_recovery_email, 200),
    "reset": (_reset, 204),
    "provision": (_provision, 201),
    "set_password": (_set_password, 204),
}
"""Every request that hashes a password, with its answer to ``LONGEST``."""

every_door = pytest.mark.parametrize(
    ("door", "status"), list(DOORS.values()), ids=list(DOORS)
)


@every_door
async def test_hashing_is_not_in_the_event_loop_thread(
    portal: Portal, hasher: StubHasher, door: Door, status: int
) -> None:
    resp = await door(portal, 0, LONGEST)
    assert resp.status_code == status, resp.text
    assert hasher.threads
    assert threading.get_ident() not in hasher.threads


@every_door
async def test_the_longest_password_is_accepted_and_a_longer_one_is_422(
    portal: Portal, hasher: StubHasher, door: Door, status: int
) -> None:
    """The first half is what keeps the bound from being off by one."""
    assert (await door(portal, 0, LONGEST)).status_code == status
    hasher.threads.clear()

    refused = await door(portal, 1, TOO_LONG)

    assert refused.status_code == 422, refused.text
    assert hasher.threads == []
    assert "Zq7#" not in refused.text
    [error] = refused.json()["detail"]
    assert error["type"] == "string_too_long"
    assert error["loc"][-1] in ("password", "current_password")


async def test_a_body_refused_as_a_whole_does_not_repeat_the_password(
    portal: Portal,
) -> None:
    refused = await _provision_existing(portal, 0, LONGEST)
    assert refused.status_code == 422, refused.text
    assert "student_id is required" in refused.text
    assert "Zq7#" not in refused.text


# ── The wait holds no connection ────────────────────────────────────────────


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(GIVE_UP_S):
        while not condition():  # noqa: ASYNC110 — set by another thread
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("door", "status"),
    [pair for name, pair in DOORS.items() if name != "recovery_email"],
    ids=[name for name in DOORS if name != "recovery_email"],
)
async def test_passwords_waiting_for_a_hash_hold_no_connection(
    portal: Portal,
    hasher: StubHasher,
    door: Door,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``recovery_email`` is left out: it keeps its row locked on purpose."""
    # The decoy is ready, so unknown emails too take both hashing threads.
    monkeypatch.setattr(portal_join, "_decoy", ["stub:decoy"], raising=False)
    hasher.gate.clear()
    burst = [asyncio.create_task(door(portal, n, LONGEST)) for n in range(BURST)]
    try:
        await _until(lambda: len(hasher.threads) >= POOL)
        async with asyncio.timeout(GIVE_UP_S / 2):
            other = await portal.client.get(
                f"/api/v1/portal/join/{portal.world.tenant_a}/{portal.course_key}"
            )
        assert other.status_code == 200, other.text
        assert not any(task.done() for task in burst)
    finally:
        hasher.gate.set()
        answers = await asyncio.gather(*burst, return_exceptions=True)
    assert [getattr(a, "status_code", a) for a in answers] == [status] * BURST


async def test_unknown_emails_at_once_share_one_decoy_hash(
    portal: Portal, hasher: StubHasher
) -> None:
    """A fresh process: the decoy is hashed once, then each email is checked."""
    hasher.gate.clear()
    burst = [
        asyncio.create_task(_login_by_unknown_email(portal, n, LONGEST))
        for n in range(BURST)
    ]
    try:
        await _until(lambda: bool(hasher.threads))
        await asyncio.sleep(0.2)  # everybody reaches the decoy meanwhile
    finally:
        hasher.gate.set()
        answers = await asyncio.gather(*burst)
    assert [a.status_code for a in answers] == [401] * BURST
    assert len(hasher.threads) == 1 + BURST


# ── Password reset ──────────────────────────────────────────────────────────


async def _unknown(p: Portal) -> str:
    return "no-such-token"


async def _expired(p: Portal) -> str:
    return await make_token(p.sessions, p.students[0], expires_in=timedelta(seconds=-1))


async def _used(p: Portal) -> str:
    token = await make_token(p.sessions, p.students[0])
    assert (await _reset_with(p, token, LONGEST)).status_code == 204
    return token


async def _of_another_purpose(p: Portal) -> str:
    return await make_token(p.sessions, p.students[0], purpose=PURPOSE_EMAIL_CONFIRM)


async def _of_a_revoked_login(p: Portal) -> str:
    token = await make_token(p.sessions, p.students[0])
    async with p.sessions() as session:
        await session.execute(
            update(StudentCredential)
            .where(StudentCredential.student_id == p.students[0])
            .values(is_active=False)
        )
        await session.commit()
    return token


class TestReset:
    @pytest.mark.parametrize(
        "bad_token",
        [_unknown, _expired, _used, _of_another_purpose, _of_a_revoked_login],
    )
    async def test_a_token_that_does_not_work_is_400_without_a_hash(
        self,
        portal: Portal,
        hasher: StubHasher,
        bad_token: Callable[[Portal], Awaitable[str]],
    ) -> None:
        token = await bad_token(portal)
        hasher.threads.clear()

        resp = await _reset_with(portal, token, "brand new pass 20")

        assert resp.status_code == 400, resp.text
        assert resp.json() == {"detail": "Invalid or expired token"}
        assert hasher.threads == []

    async def test_a_short_password_keeps_the_token(
        self, portal: Portal, hasher: StubHasher
    ) -> None:
        token = await make_token(portal.sessions, portal.students[0])
        assert (await _reset_with(portal, token, "short")).status_code == 422
        assert hasher.threads == []

        done = await _reset_with(portal, token, "brand new pass 20")
        assert done.status_code == 204, done.text
        assert (await _login(portal, 0, "brand new pass 20")).status_code == 200
        assert (await _login(portal, 0, LONGEST)).status_code == 401

    async def test_a_token_used_during_the_wait_works_once(
        self, portal: Portal, hasher: StubHasher
    ) -> None:
        """The check before the hash consumes nothing: redemption decides."""
        token = await make_token(portal.sessions, portal.students[0])
        hasher.gate.clear()
        both = [
            asyncio.create_task(_reset_with(portal, token, password))
            for password in ("brand new pass 20", "brand new pass 30")
        ]
        try:
            await _until(lambda: len(hasher.threads) == 2)
        finally:
            hasher.gate.set()
            answers = await asyncio.gather(*both)
        assert sorted(a.status_code for a in answers) == [204, 400]

    @pytest.mark.requires_redis
    async def test_the_31st_request_of_an_address_is_429(
        self,
        hasher: StubHasher,
        world: World,
        small_pool: Sessions,
        arq_redis: ArqRedis,
    ) -> None:
        limiter = RedisRateLimiter(arq_redis)
        async with open_portal(world, small_pool, limiter) as p:
            for _ in range(30):
                assert (await _reset_with(p, "nope", LONGEST)).status_code == 400
            token = await make_token(small_pool, p.students[0])
            hasher.threads.clear()

            refused = await _reset_with(p, token, LONGEST)

        assert refused.status_code == 429, refused.text
        assert refused.json()["detail"]["code"] == "rate_limited"
        assert 1 <= int(refused.headers["Retry-After"]) <= 900
        assert hasher.threads == []

    async def test_without_redis_the_request_passes(
        self,
        hasher: StubHasher,
        world: World,
        small_pool: Sessions,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tight: Any = RateLimit(limit=1, window_s=60)
        monkeypatch.setattr(
            get_settings(), "rate_limit_password_reset_ip", tight, raising=False
        )
        async with open_portal(world, small_pool, RedisRateLimiter(None)) as p:
            for n in range(2):
                assert (await _reset(p, n, LONGEST)).status_code == 204
