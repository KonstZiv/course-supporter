"""Open courses (O-1): rate limits in Redis, privacy, and the cleanup task.

Locks of the task:

* (є) over a limit — 429 ``rate_limited`` with ``Retry-After`` and no numbers
  of the limit in the answer, counted in Redis (the tests' own database);
  without Redis the request passes and a WARNING is logged.
* letters to one mailbox: 20 a day over every course, both authors, signup and
  resend together; a refused resend leaves the mailed link valid. The 429 of
  signup and resend names the limit, the others do not.
* (і) privacy: signup, resend, confirm, login by email (success and refusal),
  joining a course and the cleanup run with a marker in the email, the login
  and the password — the marker is in no log line and in no 4xx body.
* (ж) the cleanup deletes the expired requests and the confirmed ones older
  than 30 days, and keeps the fresh ones.

Requires ``docker compose up -d`` (PostgreSQL, Redis); ``--run-db --run-redis``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from itertools import count

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.routes import portal_join
from course_supporter.auth.rate_limits import (
    KEY_PREFIX,
    RedisRateLimiter,
    counter_key,
)
from course_supporter.auth.recovery_tokens import hash_token
from course_supporter.config import RateLimit, get_settings
from course_supporter.open_courses.cleanup import PORTAL_SIGNUPS_CLEANUP
from course_supporter.periodic.runner import run_task
from course_supporter.storage.orm import CourseNode, PortalSignup
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.open_courses import (
    PASSWORD,
    TEXT_SHA,
    FakeArq,
    World,
    app_client,
    auth,
    confirm,
    drop_world,
    make_world,
    open_link,
    portal_token,
    provision,
    signup,
    terms,
)

pytestmark = pytest.mark.requires_db


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[World]:
    made = await make_world(session_factory)
    yield made
    await drop_world(session_factory, made)


def _tight(monkeypatch: pytest.MonkeyPatch, name: str, limit: int = 1) -> None:
    monkeypatch.setattr(get_settings(), name, RateLimit(limit=limit, window_s=60))


def _assert_limited(
    resp: Response, kind: str | None = None, *, window_s: int = 60
) -> None:
    """429 with the wait; ``kind`` — the limit it must name, None: no field."""
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"]["code"] == "rate_limited"
    assert resp.json()["detail"].get("limit") == kind
    assert ("limit" in resp.json()["detail"]) is (kind is not None)
    assert 1 <= int(resp.headers["Retry-After"]) <= window_s
    assert not any(ch.isdigit() for ch in resp.json()["detail"]["details"])


# ── (є) Rate limits ─────────────────────────────────────────────────────────


@pytest.mark.requires_redis
class TestRateLimits:
    @pytest.fixture()
    async def client(
        self,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
        arq_redis: ArqRedis,
    ) -> AsyncIterator[AsyncClient]:
        limiter = RedisRateLimiter(arq_redis)
        async with app_client(world, session_factory, FakeArq(), limiter) as http:
            yield http

    async def test_signup_per_ip(
        self,
        client: AsyncClient,
        world: World,
        arq_redis: ArqRedis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _tight(monkeypatch, "rate_limit_join_signup_ip")
        key = await open_link(client, world.course)
        assert (
            await signup(client, world.tenant_a, key, "one", "1@x.io")
        ).status_code == 202
        _assert_limited(
            await signup(client, world.tenant_a, key, "two", "2@x.io"), "network"
        )
        stored = [k.decode() for k in await arq_redis.keys(f"{KEY_PREFIX}*")]
        assert stored and all("127.0.0.1" not in k for k in stored)

    async def test_signup_per_course_key(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tight(monkeypatch, "rate_limit_join_signup_key")
        key = await open_link(client, world.course)
        assert (
            await signup(client, world.tenant_a, key, "one", "1@x.io")
        ).status_code == 202
        with capture_logs() as logs:
            _assert_limited(
                await signup(client, world.tenant_a, key, "two", "2@x.io"), "course"
            )
        [lost] = [e for e in logs if e["log_level"] == "warning"]
        assert lost["event"] == "portal_signup_course_limit"
        assert lost["course_id"] == str(world.course)
        other = await open_link(client, world.other_course)
        assert (
            await signup(client, world.tenant_a, other, "three", "3@x.io")
        ).status_code == 202

    async def test_resend_once_a_minute(
        self, client: AsyncClient, world: World
    ) -> None:
        key = await open_link(client, world.course)
        made = await signup(client, world.tenant_a, key, "one", "1@x.io")
        body = {"signup_id": made.json()["signup_id"]}
        assert (
            await client.post("/api/v1/portal/join/resend", json=body)
        ).status_code == 202
        _assert_limited(await client.post("/api/v1/portal/join/resend", json=body))

    async def test_login_by_email_per_email(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tight(monkeypatch, "rate_limit_login_by_email_email")
        body = {"email": "who@x.io", "password": "whatever pass"}
        first = await client.post("/api/v1/portal/login-by-email", json=body)
        assert first.status_code == 401
        _assert_limited(await client.post("/api/v1/portal/login-by-email", json=body))

    async def test_course_join_per_student(
        self, client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tight(monkeypatch, "rate_limit_join_course_student")
        key = await open_link(client, world.course)
        await provision(client, "busy")
        token = await portal_token(client, world.tenant_a, "busy")
        body = {
            "tenant_id": str(world.tenant_a),
            "key": key,
            "adult": True,
            "terms_version": terms(),
            "text_sha256": TEXT_SHA,
        }
        url = "/api/v1/portal/courses/join"
        first = await client.post(url, json=body, headers=auth(token))
        assert first.status_code == 409  # no confirmed email — but counted
        _assert_limited(await client.post(url, json=body, headers=auth(token)))


DAY_S = 86400
HOUR_S = 3600
MAILBOX = "someone@x.io"


@pytest.mark.requires_redis
class TestLettersPerMailbox:
    """The numbers of the settings themselves: 20 letters a day to a mailbox,
    500 requests a day by a link, 100 an hour from an address."""

    @pytest.fixture()
    def arq(self) -> FakeArq:
        return FakeArq()

    @pytest.fixture()
    async def client(
        self,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
        arq_redis: ArqRedis,
        arq: FakeArq,
    ) -> AsyncIterator[AsyncClient]:
        limiter = RedisRateLimiter(arq_redis)
        async with app_client(world, session_factory, arq, limiter) as http:
            yield http

    @pytest.fixture()
    def every_request_from_a_new_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[None]:
        numbers = count(1)
        monkeypatch.setattr(
            portal_join, "client_ip", lambda _request: f"10.0.0.{next(numbers)}"
        )
        yield

    @staticmethod
    async def _used(redis: ArqRedis, name: str, subject: str, times: int) -> None:
        """The counter as after ``times`` requests of a window just begun."""
        await redis.set(counter_key(name, subject), times, ex=HOUR_S)

    @staticmethod
    async def _resend(client: AsyncClient, redis: ArqRedis, signup_id: str) -> Response:
        """A resend a minute later: the limit of one a minute is not at issue."""
        await redis.delete(counter_key("join_resend_signup", signup_id))
        return await client.post(
            "/api/v1/portal/join/resend", json={"signup_id": signup_id}
        )

    async def test_signups_to_many_courses_from_many_addresses(
        self,
        client: AsyncClient,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
        arq_redis: ArqRedis,
        arq: FakeArq,
        every_request_from_a_new_address: None,
    ) -> None:
        first = await open_link(client, world.course)
        second = await open_link(client, world.other_course)
        for n in range(20):
            made = await signup(
                client,
                world.tenant_a,
                (first, second)[n % 2],
                f"login-{n}",
                (MAILBOX, MAILBOX.upper(), "SomeOne@X.io")[n % 3],
            )
            assert made.status_code == 202, made.text

        refused = await signup(client, world.tenant_a, first, "another", "SOMEONE@x.io")

        _assert_limited(refused, "email", window_s=DAY_S)
        assert len(arq.emails()) == 20
        by_link = await arq_redis.get(counter_key("join_signup_key", first))
        assert int(by_link) == 10, "a refused letter does not use up the link"
        other = await signup(client, world.tenant_a, first, "other", "other@x.io")
        assert other.status_code == 202

    async def test_the_counter_is_one_for_every_author(
        self,
        client: AsyncClient,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
        arq_redis: ArqRedis,
    ) -> None:
        async with session_factory() as session:
            course_b = await session.get(CourseNode, world.course_b)
            assert course_b is not None
            course_b.enroll_key = key_b = uuid.uuid4().hex
            await session.commit()
        key = await open_link(client, world.course)
        await self._used(arq_redis, "join_letters_email", MAILBOX, 18)
        for tenant, link in ((world.tenant_a, key), (world.tenant_b, key_b)):
            made = await signup(client, tenant, link, "one", MAILBOX)
            assert made.status_code == 202, made.text

        for tenant, link in ((world.tenant_a, key), (world.tenant_b, key_b)):
            refused = await signup(client, tenant, link, "two", MAILBOX)
            _assert_limited(refused, "email", window_s=HOUR_S)

    async def test_resends_count_and_a_refused_one_keeps_the_link(
        self,
        client: AsyncClient,
        world: World,
        arq_redis: ArqRedis,
        arq: FakeArq,
    ) -> None:
        key = await open_link(client, world.course)
        made = await signup(client, world.tenant_a, key, "one", "SomeOne@x.io")
        signup_id = made.json()["signup_id"]
        for _ in range(19):
            sent = await self._resend(client, arq_redis, signup_id)
            assert sent.status_code == 202, sent.text
        mailed = arq.last_token()

        refused = await self._resend(client, arq_redis, signup_id)

        _assert_limited(refused, "email", window_s=DAY_S)
        assert len(arq.emails()) == 20
        done = await confirm(client, mailed)
        assert done.status_code == 200, done.text

    async def test_signups_and_resends_together(
        self,
        client: AsyncClient,
        world: World,
        arq_redis: ArqRedis,
        arq: FakeArq,
    ) -> None:
        key = await open_link(client, world.course)
        for n in range(10):
            made = await signup(client, world.tenant_a, key, f"login-{n}", MAILBOX)
            assert made.status_code == 202, made.text
            again = await self._resend(client, arq_redis, made.json()["signup_id"])
            assert again.status_code == 202, again.text
        assert len(arq.emails()) == 20

        by_signup = await signup(client, world.tenant_a, key, "another", MAILBOX)
        by_resend = await self._resend(client, arq_redis, made.json()["signup_id"])

        _assert_limited(by_signup, "email", window_s=DAY_S)
        _assert_limited(by_resend, "email", window_s=DAY_S)

    async def test_an_unknown_signup_is_the_same_404(
        self, client: AsyncClient, arq_redis: ArqRedis
    ) -> None:
        resp = await self._resend(client, arq_redis, str(uuid.uuid4()))
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "signup_not_found"
        assert not await arq_redis.keys(f"{KEY_PREFIX}join_letters_email:*")

    async def test_ten_courses_in_a_day_from_one_mailbox(
        self,
        client: AsyncClient,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as session:
            courses = [
                make_root_course_node(
                    tenant_id=world.tenant_a,
                    title=f"C{n}",
                    order=n + 10,
                    enroll_key=uuid.uuid4().hex,
                )
                for n in range(10)
            ]
            session.add_all(courses)
            await session.commit()
            keys = [c.enroll_key for c in courses]
        answers = [
            await signup(client, world.tenant_a, str(key), f"login-{n}", MAILBOX)
            for n, key in enumerate(keys)
        ]
        assert [a.status_code for a in answers] == [202] * 10

    async def test_the_501st_by_a_link_and_the_101st_from_an_address(
        self, client: AsyncClient, world: World, arq_redis: ArqRedis
    ) -> None:
        key = await open_link(client, world.course)
        await self._used(arq_redis, "join_signup_key", key, 499)
        made = await signup(client, world.tenant_a, key, "one", "1@x.io")
        assert made.status_code == 202, made.text
        _assert_limited(
            await signup(client, world.tenant_a, key, "two", "2@x.io"),
            "course",
            window_s=DAY_S,
        )

        other = await open_link(client, world.other_course)
        for name in ("join_signup_ip", "join_resend_ip"):
            await self._used(arq_redis, name, "127.0.0.1", 99)
        last = await signup(client, world.tenant_a, other, "three", "3@x.io")
        assert last.status_code == 202, last.text
        _assert_limited(
            await signup(client, world.tenant_a, other, "four", "4@x.io"),
            "network",
            window_s=HOUR_S,
        )
        signup_id = last.json()["signup_id"]
        assert (await self._resend(client, arq_redis, signup_id)).status_code == 202
        _assert_limited(
            await self._resend(client, arq_redis, signup_id),
            "network",
            window_s=HOUR_S,
        )

    async def test_openapi_describes_the_field(self, client: AsyncClient) -> None:
        paths = (await client.get("/openapi.json")).json()["paths"]
        described = {
            path: ops["post"]["responses"]["429"]["description"]
            for path, ops in paths.items()
            if "429" in ops.get("post", {}).get("responses", {})
        }
        named = {path for path, text in described.items() if "detail.limit" in text}
        assert named == {
            "/api/v1/portal/join/{tenant_id}/{key}/signup",
            "/api/v1/portal/join/resend",
        }


class TestWithoutRedis:
    async def test_the_request_passes_with_a_warning(
        self,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _tight(monkeypatch, "rate_limit_join_signup_ip")
        down = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
        try:
            async with app_client(
                world, session_factory, FakeArq(), RedisRateLimiter(down)
            ) as client:
                key = await open_link(client, world.course)
                with capture_logs() as logs:
                    answers = [
                        await signup(client, world.tenant_a, key, f"u{n}", f"{n}@x.io")
                        for n in range(3)
                    ]
        finally:
            await down.aclose()
        assert [a.status_code for a in answers] == [202, 202, 202]
        warnings = [e for e in logs if e["event"] == "rate_limit_unavailable"]
        assert warnings and {w["log_level"] for w in warnings} == {"warning"}


# ── (і) Privacy ─────────────────────────────────────────────────────────────

MARK = "zq7mark"
MARK_EMAIL = f"{MARK}.user@{MARK}-mail.example"
MARK_LOGIN = f"{MARK}-login"
MARK_PASSWORD = f"{MARK}-password-123"


class TestPrivacy:
    async def test_no_email_login_token_or_password_in_logs_or_4xx(
        self,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        arq = FakeArq()
        refused: list[Response] = []
        async with app_client(world, session_factory, arq) as client:
            key = await open_link(client, world.course)
            other_key = await open_link(client, world.other_course)
            join_url = f"/api/v1/portal/join/{world.tenant_a}/{key}/signup"
            with capture_logs() as logs:
                made = await signup(
                    client,
                    world.tenant_a,
                    key,
                    MARK_LOGIN,
                    MARK_EMAIL,
                    password=MARK_PASSWORD,
                )
                assert made.status_code == 202, made.text
                refused.append(
                    await signup(client, world.tenant_a, key, MARK_LOGIN, MARK_EMAIL)
                )
                refused.append(
                    await client.post(
                        join_url,
                        json={
                            "login": f"{MARK}-x",
                            "password": MARK_PASSWORD,
                            "email": f"{MARK}-no-at",
                            "adult": True,
                            "terms_version": terms(),
                            "text_sha256": TEXT_SHA,
                        },
                    )
                )
                resent = await client.post(
                    "/api/v1/portal/join/resend",
                    json={"signup_id": made.json()["signup_id"]},
                )
                assert resent.status_code == 202
                token = arq.last_token()
                refused.append(await confirm(client, f"{MARK}-token"))
                refused.append(
                    await client.post(
                        f"/api/v1/portal/join/{made.json()['signup_id']}/login",
                        json={"login": f"{MARK}-other", "token": f"{MARK}-token"},
                    )
                )
                done = await confirm(client, token)
                assert done.status_code == 200, done.text
                session_token = done.json()["access_token"]

                ok = await client.post(
                    "/api/v1/portal/login-by-email",
                    json={"email": MARK_EMAIL, "password": MARK_PASSWORD},
                )
                assert ok.status_code == 200, ok.text
                refused.append(
                    await client.post(
                        "/api/v1/portal/login-by-email",
                        json={"email": MARK_EMAIL, "password": f"{MARK}-wrong-pass"},
                    )
                )
                refused.append(
                    await client.post(
                        "/api/v1/portal/login-by-email",
                        json={
                            "email": MARK_EMAIL,
                            "password": MARK_PASSWORD,
                            "tenant_id": str(world.tenant_a),
                            "login": f"{MARK}-nope",
                        },
                    )
                )
                joined = await client.post(
                    "/api/v1/portal/courses/join",
                    json={
                        "tenant_id": str(world.tenant_a),
                        "key": other_key,
                        "adult": True,
                        "terms_version": terms(),
                        "text_sha256": TEXT_SHA,
                    },
                    headers=auth(session_token),
                )
                assert joined.status_code == 201, joined.text
                refused.append(
                    await client.post(
                        "/api/v1/portal/courses/join",
                        json={
                            "tenant_id": str(world.tenant_a),
                            "key": f"{MARK}-key",
                            "adult": True,
                            "terms_version": terms(),
                            "text_sha256": TEXT_SHA,
                        },
                        headers=auth(session_token),
                    )
                )
                await run_task(PORTAL_SIGNUPS_CLEANUP, session_factory)

        async with session_factory() as session:
            stored_hash = await session.scalar(
                select(PortalSignup.password_hash).where(
                    PortalSignup.id == uuid.UUID(made.json()["signup_id"])
                )
            )
        assert [r.status_code for r in refused] == [409, 422, 404, 404, 401, 401, 404]
        for resp in refused:
            assert MARK not in resp.text, resp.text
        logged = repr(logs)
        assert logs
        for secret in (MARK, token, hash_token(token), stored_hash, PASSWORD):
            assert secret and secret not in logged
        masked = [e for e in logs if e.get("email_masked")]
        assert masked and {e["email_masked"] for e in masked} == {"z***@z***.example"}


# ── (ж) Cleanup ─────────────────────────────────────────────────────────────


class TestCleanup:
    async def test_expired_and_old_confirmed_go_fresh_stay(
        self,
        world: World,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        now = datetime.now(UTC)

        def row(login: str, created_days_ago: int, *, confirmed: bool) -> PortalSignup:
            created = now - timedelta(days=created_days_ago)
            return PortalSignup(
                tenant_id=world.tenant_a,
                course_node_id=world.course,
                login=login,
                password_hash="argon2-placeholder",
                email=f"{login}@x.io",
                adult_confirmed_at=created,
                terms_version=terms(),
                text_sha256=TEXT_SHA,
                token_hash=hash_token(uuid.uuid4().hex),
                created_at=created,
                expires_at=created + timedelta(days=7),
                confirmed_at=created + timedelta(hours=1) if confirmed else None,
            )

        rows = {
            "expired": row("expired", 8, confirmed=False),
            "fresh": row("fresh", 6, confirmed=False),
            "old-confirmed": row("old-confirmed", 31, confirmed=True),
            "new-confirmed": row("new-confirmed", 29, confirmed=True),
        }
        async with session_factory() as session:
            session.add_all(rows.values())
            await session.commit()
            ids = {name: r.id for name, r in rows.items()}

        with capture_logs() as logs:
            run = await run_task(PORTAL_SIGNUPS_CLEANUP, session_factory, now=now)
        assert run.error is None
        [line] = [e for e in logs if e["event"] == "periodic_task_run"]
        assert line["task"] == "portal_signups_cleanup"
        assert line["expired"] >= 1 and line["confirmed"] >= 1
        assert line["processed"] == line["expired"] + line["confirmed"]

        async with session_factory() as session:
            left = set(
                (
                    await session.scalars(
                        select(PortalSignup.id).where(PortalSignup.id.in_(ids.values()))
                    )
                ).all()
            )
        assert left == {ids["fresh"], ids["new-confirmed"]}
