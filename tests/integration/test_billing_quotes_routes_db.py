"""BIL-E parts B and C over HTTP, on a live database: prices, 402, reminders.

Numbers: K = 900, margin 0.20 (``config/cost_estimate.yaml``). Charging is
switched on and the path's test mode off for each test, unless a test says
otherwise; every world is a fresh tenant.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import io
import math
import threading
import uuid
import zipfile
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import UploadFile
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile as StarletteUploadFile
from structlog.testing import capture_logs

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_arq_redis,
    get_current_student,
    get_current_tenant,
    get_s3_client,
)
from course_supporter.api.routes.public_numbers import current_numbers
from course_supporter.auth.context import StudentContext, TenantContext
from course_supporter.billing import admin, charging, estimates, ledger, quotes
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.journal import add_months
from course_supporter.billing.kinds import ActionKind, PayerSource, RuleScope
from course_supporter.billing.quotes import SentArchive
from course_supporter.cost_estimate.settings import get_estimate_settings
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework import path_runner
from course_supporter.homework.attempts import AttemptWork, attempt_snapshotter_for
from course_supporter.homework.evaluator_version import (
    EVALUATOR_VERSION_RECEIPT_KEY,
    evaluator_version,
)
from course_supporter.homework.path_config import (
    PathConfig,
    PathKey,
    SubmissionState,
    get_path_config,
    model_stages,
    path_ceiling_estimate,
)
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.homework.submission_core import (
    MAX_HOMEWORK_SIZE,
    PROJECT_SUBMISSION_MAX_UPLOAD_BYTES,
)
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import ReviewStructureV1, Verdict
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import CommentAuthor, CommentKind
from course_supporter.storage.database import get_session
from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSummary,
    HomeworkSubmission,
    Student,
    StudentEnrollment,
    TaskCriteriaList,
    Tenant,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests._helpers.author_guide import add_material
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.criteria import give_criteria
from tests._helpers.path_config import shipped_without_replies
from tests._helpers.public_numbers import serve_numbers_of
from tests._helpers.remark_comments import a_stored_comment
from tests._helpers.work_cleanup import drop_work_of_tenant

pytestmark = pytest.mark.requires_db

ACTOR = "test-admin"
WORK = b"def add(a, b):\n    return a + b\n" * 40
PROJECT_READ = "a project, by pieces"
CHANGED_WORK = WORK.replace(b"add", b"sub")  # another work, the same size


@dataclass(frozen=True)
class World:
    tenant_id: uuid.UUID
    course_id: uuid.UUID
    task_id: uuid.UUID
    test_id: uuid.UUID
    student_id: uuid.UUID
    student: uuid.UUID
    author: uuid.UUID


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[World]:
    async with session_factory() as session:
        tenant = Tenant(name=f"bil-e-routes-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        course = make_root_course_node(tenant_id=tenant.id, title="Курс", order=0)
        session.add(course)
        await session.flush()
        docs = [
            AuthoredDocument(
                course_node_id=course.id,
                course_root_id=course.id,
                source_type="text",
                source_url=f"https://example.com/{uuid.uuid4().hex}",
                task_type=task_type,
                language="ukr",
                content_hash=uuid.uuid4().hex * 2,
            )
            for task_type in ("task", "test")
        ]
        student = Student(tenant_id=tenant.id, external_id=f"s-{uuid.uuid4().hex[:8]}")
        session.add_all([*docs, student])
        await session.flush()
        for doc in docs:
            session.add(
                DocumentSummary(
                    authored_document_id=doc.id,
                    course_root_id=course.id,
                    title="Завдання",
                    status="ready",
                )
            )
        await give_criteria(session, docs[0])
        session.add(StudentEnrollment(student_id=student.id, course_node_id=course.id))
        student_account = await get_or_create_student_account(
            session, tenant_id=tenant.id, student_id=student.id
        )
        author_account = await get_or_create_author_account(
            session, tenant_id=tenant.id
        )
        await session.commit()
        made = World(
            tenant.id,
            course.id,
            docs[0].id,
            docs[1].id,
            student.id,
            student_account.id,
            author_account.id,
        )
    yield made
    await drop_work_of_tenant(session_factory, made.tenant_id)
    await drop_billing_of_tenant(session_factory, made.tenant_id)


@pytest.fixture(autouse=True)
def _charging_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(quotes, "in_test_mode", lambda *a, **k: False)


@pytest.fixture()
def signed_in(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> Iterator[None]:
    async def _session() -> Any:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=world.student_id,
        tenant_id=world.tenant_id,
        login="s",
        display_name=None,
    )
    app.dependency_overrides[get_current_tenant] = lambda: TenantContext(
        tenant_id=world.tenant_id,
        tenant_name="t",
        scopes=["prep"],
        plan_id="basic",
        key_prefix="cs_test",
    )
    app.dependency_overrides[get_s3_client] = lambda: MagicMock()
    app.dependency_overrides[get_arq_redis] = lambda: AsyncMock()
    app.dependency_overrides[current_numbers] = serve_numbers_of(
        session_factory, world.tenant_id
    )
    yield
    app.dependency_overrides.clear()


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def buy(
    session_factory: async_sessionmaker[AsyncSession],
    account: uuid.UUID,
    units: int,
    *,
    at: datetime | None = None,
) -> uuid.UUID:
    async with session_factory() as session:
        done = await ledger.credit_purchase(
            session,
            account_id=account,
            units=units,
            amount_paid_minor=500,
            currency="EUR",
            provider="fake",
            now=at,
        )
        await session.commit()
        return done.batch.id


async def course_rule(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> None:
    async with session_factory() as session:
        await admin.create_payment_rule(
            session,
            actor=ACTOR,
            tenant_id=world.tenant_id,
            scope=RuleScope.COURSE,
            action_kind=ActionKind.REVIEW,
            course_node_id=world.course_id,
        )
        await session.commit()


# ── B1: a student's review ────────────────────────────────────────────


@pytest.mark.usefixtures("signed_in")
class TestReviewEstimate:
    async def test_typical_and_file_basis(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await buy(session_factory, world.student, 10_000)
        async with _client() as client:
            typical = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/estimate"
            )
            with_file = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/estimate",
                files={"file": ("work.py", WORK, "text/x-python")},
            )

        assert typical.status_code == 200, typical.text
        body = typical.json()
        assert body["basis"] == "typical"
        assert body["paid_by"] == "self"
        assert body["charging_enabled"] is True
        assert body["price_units"] > 0
        assert body["available_units"] == 10_000
        assert (body["enough"], body["missing_units"]) == (True, 0)
        assert with_file.status_code == 200, with_file.text
        assert with_file.json()["basis"] == "file"
        assert with_file.json()["price_units"] < body["price_units"], (
            "a file of 1 280 characters is priced on its own size, below the "
            "typical 7 912"
        )

    async def test_typical_without_history_is_the_configured_size(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No earlier estimates of the task: ``typical_submission.chars``
        (7 912, config/cost_estimate.yaml), not a work of no text."""
        from course_supporter.cost_estimate.settings import get_estimate_settings

        async with session_factory() as session:
            chars = await quotes._typical_chars(session, world.task_id)
        url = f"/api/v1/portal/tasks/{world.task_id}/estimate"
        async with _client() as client:
            configured = (await client.post(url)).json()["price_units"]
            monkeypatch.setattr(quotes, "typical_submission_chars", lambda: 0)
            empty = (await client.post(url)).json()["price_units"]

        assert chars == get_estimate_settings().typical_submission.chars == 7_912
        assert configured > empty, "a typical work is priced, not an empty one"

    async def test_the_file_is_read_on_the_event_loop(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A PDF is read by PyMuPDF, which must not run in two threads at once.

        The API's other PyMuPDF read, the slide cap of a presentation
        (``documents.py``), runs on the loop's thread: this one stays there too.
        """
        threads: list[int] = []
        read = path_runner.read_text_work

        def reading(**kwargs: Any) -> Any:
            threads.append(threading.get_ident())
            return read(**kwargs)

        monkeypatch.setattr(path_runner, "read_text_work", reading)
        async with _client() as client:
            response = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/estimate",
                files={"file": ("work.py", WORK, "text/x-python")},
            )

        assert response.json()["basis"] == "file"
        assert threads == [threading.get_ident()]

    async def test_short_says_what_is_missing(self, world: World) -> None:
        async with _client() as client:
            body = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()

        assert body["enough"] is False
        assert body["available_units"] == 0
        assert body["missing_units"] == body["price_units"] > 0

    async def test_the_author_pays_no_numbers_of_the_author(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await course_rule(session_factory, world)
        async with _client() as client:
            body = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()

        assert body["paid_by"] == "author"
        assert body["price_units"] is None, "no numbers when the author pays"
        assert body["available_units"] is None
        assert body["missing_units"] is None
        assert body["enough"] is True, (
            "the submission is always taken; whether its review starts is the "
            "run's to decide (BIL-E2, part A item 6)"
        )

    async def test_the_author_pays_no_numbers_with_a_file_or_for_a_test(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await course_rule(session_factory, world)
        async with _client() as client:
            with_file = (
                await client.post(
                    f"/api/v1/portal/tasks/{world.task_id}/estimate",
                    files={"file": ("work.py", WORK, "text/x-python")},
                )
            ).json()
            a_test = (
                await client.post(f"/api/v1/portal/tasks/{world.test_id}/estimate")
            ).json()

        for body in (with_file, a_test):
            assert (
                body["price_units"],
                body["available_units"],
                body["missing_units"],
                body["enough"],
                body["paid_by"],
            ) == (None, None, None, True, "author")
        assert with_file["basis"] == "file"

    async def test_the_same_work_costs_nothing(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def same(*_: Any, **__: Any) -> bool:
            return True

        monkeypatch.setattr(quotes, "_same_work", same)
        async with _client() as client:
            body = (
                await client.post(
                    f"/api/v1/portal/tasks/{world.task_id}/estimate",
                    files={"file": ("work.py", WORK, "text/x-python")},
                )
            ).json()

        assert (body["price_units"], body["enough"]) == (0, True)

    async def test_the_same_work_with_a_reply_waiting_has_the_usual_price(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The student's reply under the earlier attempt waits for an answer:
        the submission is reviewed in full (the dedup makes no copy) on the
        path with replies, so the price shown is that review's, not 0 (prod
        21.12: shown 0, charged 82)."""
        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _a_reply(session_factory, earlier)

        same = await _estimate_work(world)

        assert (same["price_units"], same["basis"]) == (
            _path_price(SubmissionState.REPEAT_WITH_REPLIES),
            "file",
        )
        assert same["enough"] is False  # the student has no units

    async def test_a_changed_work_with_a_reply_waiting_is_priced_on_its_path(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The review answers the reply on ``repeat_with_replies``, whose
        stages cost more: the price shown is that path's, so the charge, capped
        by the review's own P, is never above it."""
        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _a_reply(session_factory, earlier)

        changed = await _estimate_work(world, data=CHANGED_WORK)

        with_replies = _path_price(SubmissionState.REPEAT_WITH_REPLIES)
        assert changed["price_units"] == with_replies
        assert with_replies > _path_price(SubmissionState.REPEAT_WITHOUT_REPLIES)

    async def test_the_typical_price_with_a_reply_waiting_is_on_its_path(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """No file: the typical size, on the same path as a file's price."""
        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _a_reply(session_factory, earlier)
        async with _client() as client:
            body = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()

        assert (body["price_units"], body["basis"]) == (
            _path_price(
                SubmissionState.REPEAT_WITH_REPLIES,
                chars=get_estimate_settings().typical_submission.chars,
            ),
            "typical",
        )

    async def test_a_changed_work_without_replies_keeps_its_path(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await _earlier_review(session_factory, world, language="ukr")

        changed = await _estimate_work(world, data=CHANGED_WORK)

        assert changed["price_units"] == _path_price(
            SubmissionState.REPEAT_WITHOUT_REPLIES
        )

    async def test_the_same_work_with_the_reply_answered_costs_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _a_reply(session_factory, earlier, answered=True)

        body = await _estimate_work(world)

        assert (body["price_units"], body["enough"]) == (0, True)

    async def test_a_type_without_replies_ignores_a_stored_reply(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``replies_enabled: false``: no reply waits — the copy is free and a
        changed work is priced on the path without replies, as before."""
        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _a_reply(session_factory, earlier)
        monkeypatch.setattr(quotes, "get_path_config", shipped_without_replies)

        body = await _estimate_work(world)
        changed = await _estimate_work(world, data=CHANGED_WORK)

        assert (body["price_units"], body["enough"]) == (0, True)
        assert changed["price_units"] == _path_price(
            SubmissionState.REPEAT_WITHOUT_REPLIES, config=shipped_without_replies()
        )

    async def test_a_test_is_free_and_open_whatever_the_balance(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        url = f"/api/v1/portal/tasks/{world.test_id}/estimate"
        async with _client() as client:
            empty = (await client.post(url)).json()
            await buy(session_factory, world.student, 3)
            funded = (await client.post(url)).json()

        assert [
            (
                body["price_units"],
                body["available_units"],
                body["enough"],
                body["missing_units"],
            )
            for body in (empty, funded)
        ] == [(0, 0, True, 0), (0, 3, True, 0)]

    async def test_charging_off_or_test_mode_refuses_nothing(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(quotes, "in_test_mode", lambda *a, **k: True)
        async with _client() as client:
            test_mode = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()
        monkeypatch.setattr(quotes, "in_test_mode", lambda *a, **k: False)
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)
        async with _client() as client:
            off = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()

        for body in (test_mode, off):
            assert body["charging_enabled"] is False
            assert body["enough"] is True
            assert body["price_units"] > 0, "the price is still shown"


# ── The file sent for a price passes the doors' gate before it is read ─


def _zip_of_size(size: int) -> bytes:
    """``WORK`` in an archive of exactly ``size`` bytes, the rest a skipped file."""

    def packed(padding: int) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("work.py", WORK)
            archive.writestr("node_modules/pad.js", b" " * padding)
        return buf.getvalue()

    made = packed(size - len(packed(0)))
    assert len(made) == size
    return made


@pytest.mark.usefixtures("signed_in")
class TestTheFileOfAnEstimate:
    """The extension and the size, asked as a submission asks them, before the
    file is in memory: nginx lets through far more than either limit."""

    @pytest.fixture()
    def reads(self, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
        """The names of the uploads whose content was read, by any class."""
        seen: list[str | None] = []
        for owner in (UploadFile, StarletteUploadFile):
            original = owner.read

            async def read(
                self: Any, size: int = -1, *, _read: Any = original
            ) -> bytes:
                seen.append(self.filename)
                content: bytes = await _read(self, size)
                return content

            monkeypatch.setattr(owner, "read", read)

        hash_of = SentArchive.hash_of

        def hashed(file: BinaryIO) -> str:
            """A project's content is read here, by pieces."""
            seen.append(PROJECT_READ)
            return hash_of(file)

        monkeypatch.setattr(SentArchive, "hash_of", staticmethod(hashed))
        return seen

    async def _post(self, world: World, route: str, name: str, data: bytes) -> Response:
        async with _client() as client:
            return await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/{route}",
                files={"file": (name, data, "application/octet-stream")},
            )

    async def _as_a_project(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == world.task_id)
                .values(task_type=AssignmentType.PROJECT.value)
            )
            await session.commit()

    @pytest.mark.parametrize(
        ("project", "limit"),
        [
            pytest.param(False, MAX_HOMEWORK_SIZE, id="task"),
            pytest.param(True, PROJECT_SUBMISSION_MAX_UPLOAD_BYTES, id="project"),
        ],
    )
    async def test_a_byte_over_the_limit_is_refused_unread(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        reads: list[str | None],
        project: bool,
        limit: int,
    ) -> None:
        if project:
            await self._as_a_project(session_factory, world)
        over = b"a" * (limit + 1)

        refused = await self._post(world, "estimate", "work.zip", over)

        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "size_limit"
        assert reads == [], "refused by its size, the content never read"
        sent = await self._post(world, "submissions", "work.zip", over)
        assert (sent.status_code, sent.json()) == (422, refused.json())

    async def test_a_file_at_the_limit_is_priced(
        self, world: World, reads: list[str | None]
    ) -> None:
        """An archive: a loose text has a lower limit of its own in the doors."""
        archive = _zip_of_size(MAX_HOMEWORK_SIZE)

        priced = await self._post(world, "estimate", "work.zip", archive)

        assert priced.status_code == 200, priced.text
        assert priced.json()["price_units"] > 0
        assert reads, "read for the price"

    async def test_a_project_has_the_limit_of_a_project(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        reads: list[str | None],
    ) -> None:
        """Up to its own limit, ten times a task's."""
        await self._as_a_project(session_factory, world)
        archive = b"a" * PROJECT_SUBMISSION_MAX_UPLOAD_BYTES

        priced = await self._post(world, "estimate", "project.zip", archive)

        assert priced.status_code == 200, priced.text
        assert priced.json()["price_units"] > 0
        assert reads == [PROJECT_READ], "never whole"

    async def test_a_forbidden_extension_is_refused_as_by_the_submission(
        self, world: World, reads: list[str | None]
    ) -> None:
        refused = await self._post(world, "estimate", "work.exe", WORK)
        sent = await self._post(world, "submissions", "work.exe", WORK)

        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "forbidden_type"
        assert (sent.status_code, sent.json()) == (422, refused.json())
        assert reads == []

    async def test_a_task_the_student_cannot_see_stays_missing(
        self, world: World
    ) -> None:
        """Access first: the size says nothing about a task of another course."""
        async with _client() as client:
            missing = await client.post(
                f"/api/v1/portal/tasks/{uuid.uuid4()}/estimate",
                files={"file": ("work.py", b"a" * (MAX_HOMEWORK_SIZE + 1))},
            )

        assert missing.status_code == 404, missing.text

    async def test_without_a_file_the_price_is_the_typical_one(
        self, world: World
    ) -> None:
        async with _client() as client:
            typical = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/estimate"
            )

        assert typical.status_code == 200, typical.text
        assert typical.json()["basis"] == "typical"
        assert typical.json()["price_units"] > 0


# ── BIL-E2, 4a: the price could not be estimated — the ceiling ────────


def _n_of(state_paths: list[SubmissionState] | None = None) -> int:
    """N from the settings: the ceiling of a ``task`` path, in units, no margin.

    One path — its own ceiling; several — the widest of them.
    """
    config = get_path_config()
    states = state_paths or [SubmissionState.FIRST]
    ceiling = max(
        Decimal(str(path_ceiling_estimate(config, PathKey(AssignmentType.TASK, s))))
        for s in states
    )
    k = get_estimate_settings().units_per_usd
    assert k is not None
    return math.ceil(ceiling * k)


def _boom(*_: Any, **__: Any) -> Any:
    raise RuntimeError("estimate broke")


async def _aboom(*_: Any, **__: Any) -> Any:
    raise RuntimeError("estimate broke")


@pytest.mark.usefixtures("signed_in")
class TestTheCeiling:
    async def _estimate(self, world: World, *, with_file: bool = False) -> Any:
        async with _client() as client:
            return await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/estimate",
                files={"file": ("work.py", WORK, "text/x-python")}
                if with_file
                else None,
            )

    async def test_the_estimate_fails(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(estimates, "estimate_review", _boom)
        with capture_logs() as logs:
            response = await self._estimate(world)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["basis"], body["price_units"]) == ("ceiling", _n_of())
        ceiling = [e for e in logs if e["event"] == "billing_quote_ceiling"]
        assert [e["reason"] for e in ceiling] == ["estimate_failed"], (
            "one warning, with its reason"
        )
        assert "def add" not in str(ceiling), "never the work's text"

    async def test_the_choice_of_the_path_fails(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import course_supporter.homework.path_selection as selection

        monkeypatch.setattr(selection, "choose_path", _aboom)
        with capture_logs() as logs:
            response = await self._estimate(world, with_file=True)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["basis"] == "ceiling"
        assert body["price_units"] == _n_of(list(SubmissionState)), (
            "no path chosen: the widest of the type's paths"
        )
        reasons = [e["reason"] for e in logs if e["event"] == "billing_quote_ceiling"]
        assert set(reasons) == {"path_choice_failed"}, (
            "a warning for each failed estimate: the file's and the typical one "
            "the threshold needs"
        )

    async def test_reading_the_file_fails(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.api.routes import billing_estimates

        monkeypatch.setattr(billing_estimates, "read_for_quote", _aboom)
        response = await self._estimate(world, with_file=True)

        assert response.status_code == 200, response.text
        assert (response.json()["basis"], response.json()["price_units"]) == (
            "ceiling",
            _n_of(),
        )

    async def test_the_typical_size_fails(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(quotes, "_typical_chars", _aboom)
        response = await self._estimate(world)

        assert (response.json()["basis"], response.json()["price_units"]) == (
            "ceiling",
            _n_of(),
        )

    async def test_no_rate_is_set(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without K nothing can be priced — and nothing is charged (F is 0 too):
        "no more than 0" is true."""
        monkeypatch.setattr(charging, "units_per_usd", lambda: None)
        response = await self._estimate(world)

        assert response.status_code == 200, response.text
        assert (response.json()["basis"], response.json()["price_units"]) == (
            "ceiling",
            0,
        )

    async def test_the_doors_refusal_stays_422(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.api.routes import billing_estimates
        from course_supporter.security.exceptions import (
            ErrorCategory,
            SecurityRejectedError,
        )

        async def refused(*_: Any, **__: Any) -> Any:
            raise SecurityRejectedError(ErrorCategory.FORBIDDEN_TYPE, "x")

        monkeypatch.setattr(billing_estimates, "read_for_quote", refused)
        response = await self._estimate(world, with_file=True)

        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "forbidden_type"

    async def test_neither_priced_a_balance_above_zero_is_enough(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Operator 2026-11-15: neither the price nor the typical price — the
        start needs only a balance above 0; the screen still says N."""
        monkeypatch.setattr(estimates, "estimate_review", _boom)
        empty = (await self._estimate(world)).json()
        await buy(session_factory, world.student, 1)
        one = (await self._estimate(world)).json()

        assert (empty["price_units"], empty["enough"], empty["missing_units"]) == (
            _n_of(),
            False,
            1,
        )
        assert (one["price_units"], one["enough"], one["missing_units"]) == (
            _n_of(),
            True,
            0,
        )

    async def test_the_threshold_of_a_failed_file_is_the_typical_price(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from course_supporter.api.routes import billing_estimates

        typical = (await self._estimate(world)).json()["price_units"]
        monkeypatch.setattr(billing_estimates, "read_for_quote", _aboom)
        await buy(session_factory, world.student, typical - 1)
        short = (await self._estimate(world, with_file=True)).json()
        await buy(session_factory, world.student, 1)
        enough = (await self._estimate(world, with_file=True)).json()

        assert 0 < typical < _n_of()
        assert (short["basis"], short["price_units"]) == ("ceiling", _n_of())
        assert (short["enough"], short["missing_units"]) == (False, 1)
        assert (enough["enough"], enough["missing_units"]) == (True, 0), (
            "the typical price is enough; N is not needed"
        )

    async def test_the_author_pays_no_numbers_even_at_the_ceiling(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(estimates, "estimate_review", _boom)
        await course_rule(session_factory, world)
        body = (await self._estimate(world)).json()

        assert (body["price_units"], body["enough"], body["paid_by"]) == (
            None,
            True,
            "author",
        )


# ── B3: the refusal ───────────────────────────────────────────────────


@pytest.mark.usefixtures("signed_in")
class TestRefusal:
    async def test_a_student_short_of_the_price_gets_402_and_nothing_is_stored(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/submissions",
                files={"file": ("work.py", WORK, "text/x-python")},
            )

        assert response.status_code == 402, response.text
        refusal = response.json()["detail"]
        assert refusal["code"] == "insufficient_units"
        numbers = refusal["details"]
        assert set(numbers) == {"price_units", "available_units", "missing_units"}
        assert numbers["available_units"] == 0
        assert numbers["missing_units"] == numbers["price_units"] > 0
        async with session_factory() as session:
            stored = await session.scalar(
                HomeworkSubmission.__table__.select()
                .where(HomeworkSubmission.student_id == world.student_id)
                .with_only_columns(HomeworkSubmission.id)
            )
        assert stored is None

    async def test_a_task_without_criteria_is_refused_before_the_price(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """409, not the 402 of the test above: no unit is asked for (M-71)."""
        async with session_factory() as session:
            await session.execute(
                delete(TaskCriteriaList).where(
                    TaskCriteriaList.authored_document_id == world.task_id
                )
            )
            await session.commit()
        async with _client() as client:
            response = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/submissions",
                files={"file": ("work.py", WORK, "text/x-python")},
            )

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "criteria_not_ready"

    async def test_only_a_test_is_let_in_without_units(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """A ``short_task`` is paid like any task; a ``test`` is free."""

        async def _kind_of_the_task(task_type: str) -> None:
            async with session_factory() as session:
                await session.execute(
                    update(AuthoredDocument)
                    .where(AuthoredDocument.id == world.task_id)
                    .values(task_type=task_type)
                )
                await session.commit()

        await _kind_of_the_task("short_task")
        async with session_factory() as session:
            # Its criteria, of this kind: without them it takes no works (M-71).
            await session.execute(
                update(TaskCriteriaList)
                .where(TaskCriteriaList.authored_document_id == world.task_id)
                .values(source_task_type="short_task")
            )
            await session.commit()
        async with _client() as client:
            response = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/submissions",
                files={"file": ("work.py", WORK, "text/x-python")},
            )

        assert response.status_code == 402, response.text
        assert response.json()["detail"]["code"] == "insufficient_units"

        await _kind_of_the_task("test")
        await _gate(session_factory, world, with_file=True)  # no refusal

    async def test_the_gate_takes_the_same_work_and_refuses_it_with_a_reply_waiting(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """Units below a review's price: the copy is taken at 0; once a reply
        waits under the earlier attempt the work is a paid review — 402."""
        from fastapi import HTTPException

        earlier = await _earlier_review(session_factory, world, language="ukr")
        await _gate(session_factory, world, with_file=True)  # a copy: taken at 0
        await _a_reply(session_factory, earlier)
        price = (await _estimate_work(world))["price_units"]
        assert price > 0, "a reply waits: the work is a review, not a free copy"
        await buy(session_factory, world.student, price - 1)

        with pytest.raises(HTTPException) as refused:
            await _gate(session_factory, world, with_file=True)

        detail: Any = refused.value.detail  # the coded refusal, a dict
        assert refused.value.status_code == 402
        assert detail["code"] == "insufficient_units"
        assert detail["details"] == {
            "price_units": price,
            "available_units": price - 1,
            "missing_units": 1,
        }

    async def test_the_author_paying_never_gets_the_student_refused(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        from course_supporter.api.routes.portal_submissions import _require_units

        await course_rule(session_factory, world)
        async with session_factory() as session:
            task = await session.get(AuthoredDocument, world.task_id)
            assert task is not None
            await _require_units(
                session,
                task,
                StudentContext(
                    student_id=world.student_id,
                    tenant_id=world.tenant_id,
                    login="s",
                    display_name=None,
                ),
                file=None,
                response_language=None,
            )  # the author has 0 units: no refusal

    async def test_at_the_ceiling_the_gate_needs_the_typical_price(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Operator 2026-11-15: the file's price fell to the ceiling — between
        the typical price and N the submission is taken; below it, 402."""
        from fastapi import HTTPException

        from course_supporter.api.routes import billing_estimates

        async with _client() as client:
            typical = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()["price_units"]
        monkeypatch.setattr(billing_estimates, "read_for_quote", _aboom)
        await buy(session_factory, world.student, typical - 1)
        with pytest.raises(HTTPException) as refused:
            await _gate(session_factory, world, with_file=True)
        await buy(session_factory, world.student, 1)
        await _gate(session_factory, world, with_file=True)  # taken

        detail: Any = refused.value.detail  # the coded refusal, a dict
        assert 0 < typical < _n_of()
        assert refused.value.status_code == 402
        assert detail["details"] == {
            "price_units": _n_of(),
            "available_units": typical - 1,
            "missing_units": 1,
        }

    async def test_neither_priced_the_gate_needs_a_balance_above_zero(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from fastapi import HTTPException

        monkeypatch.setattr(estimates, "estimate_review", _boom)
        with pytest.raises(HTTPException) as refused:
            await _gate(session_factory, world, with_file=True)
        await buy(session_factory, world.student, 1)
        await _gate(session_factory, world, with_file=True)  # taken

        assert refused.value.status_code == 402

    async def test_off_nothing_is_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from course_supporter.api.routes.portal_submissions import _require_units

        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)
        async with session_factory() as session:
            task = await session.get(AuthoredDocument, world.task_id)
            assert task is not None
            await _require_units(
                session,
                task,
                StudentContext(
                    student_id=world.student_id,
                    tenant_id=world.tenant_id,
                    login="s",
                    display_name=None,
                ),
                file=None,
                response_language=None,
            )


async def _gate(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    *,
    with_file: bool,
    response_language: str | None = None,
) -> None:
    """The submission's gate (``_require_units``) on the world's task."""
    import io

    from fastapi import UploadFile

    from course_supporter.api.routes.portal_submissions import _require_units

    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world.task_id)
        assert task is not None
        await _require_units(
            session,
            task,
            StudentContext(
                student_id=world.student_id,
                tenant_id=world.tenant_id,
                login="s",
                display_name=None,
            ),
            file=UploadFile(io.BytesIO(WORK), filename="work.py")
            if with_file
            else None,
            response_language=response_language,
        )
        await session.commit()


# ── B2: an author's own action ────────────────────────────────────────


@pytest.mark.usefixtures("signed_in")
class TestAuthorEstimate:
    async def test_processing_without_credit_is_short_with_credit_enough(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        url = f"/api/v1/nodes/{world.course_id}/documents/estimate"
        payload = {"kind": "text", "text_chars": 20_000}
        async with _client() as client:
            short = await client.post(url, json=payload)
            async with session_factory() as session:
                await admin.update_author_settings(
                    session, world.tenant_id, actor=ACTOR, credit_allowed=True
                )
                await session.commit()
            credit = await client.post(url, json=payload)

        assert short.status_code == 200, short.text
        body = short.json()
        assert set(body) == {
            "price_units",
            "available_units",
            "enough",
            "missing_units",
            "charging_enabled",
            "unpriced_reason",
            "missing_features",
        }
        assert body["price_units"] > 0
        assert (body["enough"], body["missing_units"]) == (False, body["price_units"])
        assert (body["unpriced_reason"], body["missing_features"]) == (None, None)
        assert credit.json()["enough"] is True

    @pytest.mark.parametrize(
        ("payload", "missing"),
        [
            ({"kind": "audio"}, ["duration_sec"]),
            ({"kind": "audio", "text_chars": 900}, ["duration_sec"]),
            ({"kind": "video", "slides": 3}, ["duration_sec"]),
            ({"kind": "presentation"}, ["slides", "text_chars"]),
            ({"kind": "presentation", "slides": 12}, ["text_chars"]),
            ({"kind": "presentation", "text_chars": 4000}, ["slides"]),
            ({"kind": "text", "duration_sec": 60}, ["text_chars"]),
            ({"kind": "web"}, ["text_chars"]),
            ({"kind": "code", "text_chars": 9000}, ["files"]),
            ({"kind": "code", "files": 3}, ["text_chars"]),
            ({"kind": "code"}, ["files", "text_chars"]),
        ],
    )
    async def test_a_body_without_a_needed_feature_is_not_priced(
        self, world: World, payload: dict[str, Any], missing: list[str]
    ) -> None:
        """BIL-E3, part A: no price rather than a price of 0 — and which fields
        of the body the kind needs; nothing is refused in advance."""
        async with _client() as client:
            response = await client.post(
                f"/api/v1/nodes/{world.course_id}/documents/estimate", json=payload
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body == {
            "price_units": None,
            "available_units": 0,
            "enough": True,
            "missing_units": None,
            "charging_enabled": True,
            "unpriced_reason": "missing_features",
            "missing_features": missing,
        }

    @pytest.mark.parametrize(
        "payload",
        [
            {"kind": "audio", "duration_sec": 600},
            {"kind": "video", "duration_sec": 600},
            {"kind": "presentation", "slides": 12, "text_chars": 4000},
            {"kind": "text", "text_chars": 20_000},
            {"kind": "web", "text_chars": 20_000},
            {"kind": "code", "files": 3, "text_chars": 9000},
        ],
    )
    async def test_a_full_body_is_priced_as_before(
        self, world: World, payload: dict[str, Any]
    ) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/nodes/{world.course_id}/documents/estimate", json=payload
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["price_units"] > 0
        assert (body["enough"], body["missing_units"]) == (False, body["price_units"])
        assert (body["unpriced_reason"], body["missing_features"]) == (None, None)

    async def test_a_failed_processing_estimate_is_estimate_failed(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.api.routes import billing_estimates

        monkeypatch.setattr(billing_estimates, "processing_e_usd", lambda **_: None)
        async with _client() as client:
            response = await client.post(
                f"/api/v1/nodes/{world.course_id}/documents/estimate",
                json={"kind": "text", "text_chars": 20_000},
            )
        body = response.json()
        assert (body["price_units"], body["missing_units"], body["enough"]) == (
            None,
            None,
            True,
        )
        assert (body["unpriced_reason"], body["missing_features"]) == (
            "estimate_failed",
            None,
        )

    async def test_key_explanations_without_an_estimate_are_estimate_failed(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.api.routes import billing_estimates

        monkeypatch.setattr(billing_estimates, "preparation_e_usd", lambda **_: None)
        async with _client() as client:
            response = await client.post(
                f"/api/v1/documents/{world.test_id}/reference/estimate"
            )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "price_units": None,
            "available_units": 0,
            "enough": True,
            "missing_units": None,
            "charging_enabled": True,
            "unpriced_reason": "estimate_failed",
            "missing_features": None,
        }

    async def test_key_explanations_of_a_foreign_task_are_404(
        self, world: World
    ) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/documents/{uuid.uuid4()}/reference/estimate"
            )
        assert response.status_code == 404

    async def test_key_explanations_are_priced(self, world: World) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/documents/{world.test_id}/reference/estimate"
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["price_units"] > 0
        assert (body["unpriced_reason"], body["missing_features"]) == (None, None)


# ── C: reminders ──────────────────────────────────────────────────────


async def charged_reviews(
    session_factory: async_sessionmaker[AsyncSession],
    account: uuid.UUID,
    beneficiary: uuid.UUID,
    units: list[int],
) -> None:
    """Reviews charged to the account, without a reserve (settle with a payer)."""
    async with session_factory() as session:
        for charge in units:
            await ledger.settle(
                session,
                action_kind=ActionKind.REVIEW,
                action_key=str(uuid.uuid4()),
                fact_units=charge,
                beneficiary_account_id=beneficiary,
                payer_source=PayerSource.DEFAULT,
                account_id=account,
            )
        await session.commit()


@pytest.mark.usefixtures("signed_in")
class TestStudentOutlook:
    async def test_reviews_left_from_the_average_and_the_warnings(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The doors let in at P (the course task's typical price) and charge
        the average fact 100: N = 1 + (available - P) // 100."""
        async with _client() as client:
            price = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()["price_units"]
            await buy(session_factory, world.student, price + 400)
            await charged_reviews(
                session_factory, world.student, world.student, [100, 100]
            )
            three = (await client.get("/api/v1/portal/billing/outlook")).json()
            await charged_reviews(
                session_factory, world.student, world.student, [100, 100]
            )
            one = (await client.get("/api/v1/portal/billing/outlook")).json()
            await charged_reviews(session_factory, world.student, world.student, [100])
            none = (await client.get("/api/v1/portal/billing/outlook")).json()

        assert (three["reviews_left"], three["warning"], three["paid_by"]) == (
            3,
            None,
            "self",
        )
        assert (one["reviews_left"], one["warning"]) == (1, "low")
        assert (none["reviews_left"], none["warning"]) == (0, "next_may_fail")

    async def test_without_history_the_typical_price_of_a_course_task(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """No charges, no estimates: the price of the course's task at the
        typical size of a student's work, as the estimate route shows it."""
        await buy(session_factory, world.student, 5000)
        async with _client() as client:
            body = (await client.get("/api/v1/portal/billing/outlook")).json()
            typical = (
                await client.post(f"/api/v1/portal/tasks/{world.task_id}/estimate")
            ).json()

        assert typical["price_units"] > 0
        assert body["reviews_left"] == 5000 // typical["price_units"]

    async def test_a_course_without_a_task_says_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await buy(session_factory, world.student, 500)
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.course_root_id == world.course_id)
                .values(deleted_at=datetime.now(UTC))
            )
            await session.commit()
        async with _client() as client:
            body = (await client.get("/api/v1/portal/billing/outlook")).json()
        assert (body["reviews_left"], body["warning"]) == (None, None)

    async def test_the_author_paying_hides_the_numbers(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await course_rule(session_factory, world)
        async with _client() as client:
            body = (
                await client.get(
                    "/api/v1/portal/billing/outlook",
                    params={"course_id": str(world.course_id)},
                )
            ).json()
        assert body == {
            "reviews_left": None,
            "warning": None,
            "expiring_soon": None,
            "paid_by": "author",
            "charging_enabled": True,
        }

    async def test_units_expiring_within_14_days(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        now = datetime.now(UTC)
        # Bought so that it expires in about 10 days (a batch lasts 6 months).
        # The expected date is computed with the product's own arithmetic, not
        # as ``now + 10 days``: ``add_months`` clamps to the last day of a
        # shorter month, so the round trip (-6, then +6) does not always land
        # on the same day at a month end (31 Dec -> 30 Jun -> 30 Dec).
        bought = add_months(now + timedelta(days=10), -6)
        expected = add_months(bought, 6).date().isoformat()
        async with _client() as client:
            await buy(session_factory, world.student, 30)  # expires in 6 months
            later = (await client.get("/api/v1/portal/billing/outlook")).json()
            await buy(session_factory, world.student, 40, at=bought)
            soon = (await client.get("/api/v1/portal/billing/outlook")).json()

        assert later["expiring_soon"] is None
        assert soon["expiring_soon"] == {
            "units": 40,
            "expires_on": expected,
        }


@pytest.mark.usefixtures("signed_in")
class TestAuthorOutlook:
    async def test_days_left_at_the_weeks_pace(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        async with _client() as client:
            idle = (await client.get("/api/v1/billing/outlook")).json()
            await buy(session_factory, world.author, 1000)
            await charged_reviews(session_factory, world.author, world.student, [140])
            ok = (await client.get("/api/v1/billing/outlook")).json()
            await charged_reviews(session_factory, world.author, world.student, [700])
            low = (await client.get("/api/v1/billing/outlook")).json()

        assert idle == {
            "days_left": None,
            "warning": None,
            "expiring_soon": None,
            "held_reviews": {"count": 0, "oldest_at": None, "missing_units": 0},
            "charging_enabled": True,
        }
        assert (ok["days_left"], ok["warning"]) == (43, None)  # 860 / (140/7)
        assert (low["days_left"], low["warning"]) == (1, "runs_out_soon")  # 160/120


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    "url", ["/api/v1/portal/billing/outlook", "/api/v1/billing/outlook"]
)
async def test_the_outlooks_say_whether_charging_is_on(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """BIL-E3, part C: ``charging_enabled`` is the switch, as in
    ``GET /billing/spending``; every other field is the same either way."""
    await buy(session_factory, world.student, 500)
    await buy(session_factory, world.author, 1000)
    await charged_reviews(session_factory, world.student, world.student, [100])
    await charged_reviews(session_factory, world.author, world.student, [140])
    seen: dict[bool, dict[str, Any]] = {}
    async with _client() as client:
        for enabled in (False, True):
            monkeypatch.setattr(
                charging, "charging_enabled", lambda settings=None, on=enabled: on
            )
            response = await client.get(url)
            assert response.status_code == 200, response.text
            seen[enabled] = response.json()
            spending = (await client.get("/api/v1/billing/spending")).json()
            assert seen[enabled]["charging_enabled"] is spending["charging_enabled"]

    assert (seen[False]["charging_enabled"], seen[True]["charging_enabled"]) == (
        False,
        True,
    )
    off = {k: v for k, v in seen[False].items() if k != "charging_enabled"}
    on = {k: v for k, v in seen[True].items() if k != "charging_enabled"}
    assert off == on, "the reminders do not depend on the switch"
    assert off.get("reviews_left", off.get("days_left")) is not None


@pytest.mark.usefixtures("signed_in")
async def test_the_authors_outlook_shows_the_reviews_held_for_their_units(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> None:
    """BIL-E2, 5a item 2: the author's panel warns of students' reviews waiting
    for the author's units; held for the student's own units — not counted."""
    async with session_factory() as session:
        held = HomeworkSubmission(
            tenant_id=world.tenant_id,
            student_id=world.student_id,
            course_node_id=world.course_id,
            node_id=world.course_id,
            authored_document_id=world.task_id,
            file_url="s3://bucket/work.py",
            file_type="text/plain",
            original_filename="work.py",
            status="awaiting_funds",
        )
        session.add(held)
        await session.commit()
    async with _client() as client:
        own = (await client.get("/api/v1/billing/outlook")).json()["held_reviews"]
        await course_rule(session_factory, world)
        authors = (await client.get("/api/v1/billing/outlook")).json()["held_reviews"]

    assert own == {"count": 0, "oldest_at": None, "missing_units": 0}
    assert authors["count"] == 1
    assert authors["oldest_at"] is not None
    assert authors["missing_units"] > 0, "the author has no units"


def test_the_new_billing_routes() -> None:
    """Parts B and C add these routes and no other (B-5: and the price of the
    Methodist's regeneration of node summaries)."""
    paths = {
        (route.path, method)
        for route in app.routes
        if isinstance(route, APIRoute)
        and ("estimate" in route.path or "outlook" in route.path)
        for method in route.methods
    }
    assert paths == {
        ("/api/v1/portal/tasks/{authored_document_id}/estimate", "POST"),
        ("/api/v1/nodes/{node_id}/documents/estimate", "POST"),
        ("/api/v1/nodes/{node_id}/summary/estimate", "POST"),
        ("/api/v1/documents/{document_id}/reference/estimate", "POST"),
        ("/api/v1/portal/billing/outlook", "GET"),
        ("/api/v1/billing/outlook", "GET"),
    }


# ── V-6: the same work asked for in another language is a new, paid review ──


async def _earlier_review(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    *,
    language: str,
) -> uuid.UUID:
    """The student's attempt 1 at ``WORK``, reviewed in ``language``; its id.

    As the body leaves one: numbered, fingerprinted as the doors read ``WORK``,
    its receipt naming today's evaluator, its verdicts judged against the list
    in force — so the copy rule finds it unless the language differs.
    """
    from course_supporter.api.routes.billing_estimates import read_for_quote

    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world.task_id)
        assert task is not None
        reading = await read_for_quote(
            session, task, world.student_id, filename="work.py", data=WORK
        )
        fingerprint = (
            attempt_snapshotter_for("task")
            .snapshot(AttemptWork(reading=reading, snapshot_hash=None, manifest=None))
            .fingerprint
        )
        assert task.content_hash is not None
        listed = await TaskCriteriaListRepository(session).get_live(task.id)
        assert listed is not None, "the world's task has its criteria"
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language=language,
            verdict=Verdict(passed=True, why="Усе на місці."),
        )
        earlier = HomeworkSubmission(
            tenant_id=world.tenant_id,
            student_id=world.student_id,
            course_node_id=world.course_id,
            node_id=world.course_id,
            authored_document_id=task.id,
            file_url="s3://bucket/homework/work.py",
            file_type="text/plain",
            original_filename="work.py",
            status="delivered",
            attempt_no=1,
            fingerprint=fingerprint,
            task_version=task.content_hash,
            attempt_receipt={
                "attempt_no": 1,
                "fingerprint": fingerprint,
                EVALUATOR_VERSION_RECEIPT_KEY: evaluator_version(
                    AssignmentType.TASK, get_path_config()
                ),
            },
            review_result=review.model_dump(mode="json"),
            review_markdown=assemble_review(review),
            score=100,
        )
        session.add(earlier)
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO submission_criterion_verdicts (id, tenant_id,"
                " submission_id, criteria_layer, criteria_source_id, item_id,"
                " item_kind, weight, verdict, model_verdict, quote) VALUES"
                " (:id, :tenant, :submission, :layer, :source, 'c1',"
                " 'criterion', 'must', 'met', 'met', 'def solve(n):')"
            ),
            {
                "id": uuid.uuid4(),
                "tenant": world.tenant_id,
                "submission": earlier.id,
                "layer": CriteriaLayer.MODEL.value,
                "source": listed.id,
            },
        )
        await session.commit()
        return earlier.id


async def _a_reply(
    session_factory: async_sessionmaker[AsyncSession],
    attempt_id: uuid.UUID,
    *,
    answered: bool = False,
) -> None:
    """The student's question on remark ``c1`` of the attempt's review.

    ``answered``: the Mentor's answer under it, the reply marked answered by
    that attempt's review — no reply waits any more.
    """
    async with session_factory() as session:
        attempt = await session.get(HomeworkSubmission, attempt_id)
        assert attempt is not None
        reply = await a_stored_comment(
            session, attempt, answered_in=attempt.id if answered else None
        )
        if answered:
            await a_stored_comment(
                session,
                attempt,
                author=CommentAuthor.MENTOR,
                kind=CommentKind.ANSWER,
                parent_id=reply.id,
                body="Критерій виконано: функція є.",
                minute=1,
            )
        await session.commit()


def _path_price(
    state: SubmissionState,
    *,
    chars: int = len(WORK),
    config: PathConfig | None = None,
) -> int:
    """P of a review of ``chars`` characters on the ``task`` path of ``state``,
    from the settings alone — what the quote is to show on that path."""
    cfg = config if config is not None else get_path_config()
    priced = model_stages(cfg)
    stages = cfg.task_types[AssignmentType.TASK].paths[state]
    e_usd = estimates.review_e_usd(
        stage_names=[name for name in stages if name in priced],
        path_stages=priced,
        submission_chars=chars,
        fallback_usd=Decimal(
            str(path_ceiling_estimate(cfg, PathKey(AssignmentType.TASK, state)))
        ),
    )
    assert e_usd is not None
    return charging.price_of(e_usd)


async def _estimate_work(
    world: World, *, data: bytes = WORK, **form: str
) -> dict[str, Any]:
    """The estimate route's answer for ``data``, ``form`` as the form fields."""
    async with _client() as client:
        response = await client.post(
            f"/api/v1/portal/tasks/{world.task_id}/estimate",
            files={"file": ("work.py", data, "text/x-python")},
            data=form,
        )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.usefixtures("signed_in")
class TestTheSameWorkInAnotherLanguage:
    """The price follows the copy rule: free only in the earlier review's
    language, and the gate of a submission asks the same price."""

    async def test_the_same_work_in_the_same_language_costs_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await _earlier_review(session_factory, world, language="ukr")

        nothing_named = await _estimate_work(world)  # the task's language: ukr
        named_by_its_other_code = await _estimate_work(world, response_language="uk")

        for body in (nothing_named, named_by_its_other_code):
            assert (body["price_units"], body["enough"]) == (0, True)

    async def test_the_same_work_asked_in_another_language_has_the_usual_price(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        await _earlier_review(session_factory, world, language="ukr")
        # Another work of the same size, the earlier attempt behind it: the
        # price of a new review on the path the student's next attempt takes.
        usual = await _estimate_work(world, data=CHANGED_WORK)

        in_english = await _estimate_work(world, response_language="en")

        assert usual["price_units"] > 0
        assert in_english["price_units"] == usual["price_units"]
        assert in_english["enough"] is False  # the student has no units

    async def test_an_empty_language_is_the_course_root_s_as_the_review_is(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """A task with no language of its own, no stored language, none named:
        the review is written in the root's (ukr), and the price knows it."""
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == world.task_id)
                .values(language=None)
            )
            await session.commit()
        await _earlier_review(session_factory, world, language="ukr")

        body = await _estimate_work(world)

        assert (body["price_units"], body["enough"]) == (0, True)

    async def test_the_gate_refuses_another_language_and_takes_the_same(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """A student with no units: the same work in the earlier review's
        language is taken (it is a copy, nothing is paid); in another language
        it is a new review — 402 ``insufficient_units`` — through the route."""
        from fastapi import HTTPException

        await _earlier_review(session_factory, world, language="ukr")

        await _gate(session_factory, world, with_file=True, response_language="uk")
        with pytest.raises(HTTPException) as refused:
            await _gate(session_factory, world, with_file=True, response_language="en")
        async with _client() as client:
            over_the_route = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/submissions",
                files={"file": ("work.py", WORK, "text/x-python")},
                data={"response_language": "en"},
            )

        assert refused.value.status_code == 402
        assert over_the_route.status_code == 402, over_the_route.text
        detail = over_the_route.json()["detail"]
        assert detail["code"] == "insufficient_units"
        assert detail["details"]["available_units"] == 0
        assert (
            detail["details"]["missing_units"] == detail["details"]["price_units"] > 0
        )
        async with session_factory() as session:
            stored = (
                await session.scalars(
                    select(HomeworkSubmission.id).where(
                        HomeworkSubmission.student_id == world.student_id
                    )
                )
            ).all()
        assert len(stored) == 1  # the earlier attempt alone; nothing new


# ── The author's guide in the price (M-66) ────────────────────────────


async def _add_guide(
    session_factory: async_sessionmaker[AsyncSession], world: World, chars: int
) -> None:
    """A guide of ``chars`` characters in the task's section, its name included."""
    async with session_factory() as session:
        await add_material(
            session,
            node_id=world.course_id,
            root_id=world.course_id,
            title="М",
            text="х" * (chars - len("М\n\n")),
        )
        await session.commit()


@pytest.mark.usefixtures("signed_in")
class TestTheGuideInThePrice:
    async def test_a_guide_raises_the_price_shown(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """By the file and by the typical size, over the route."""

        async def typical() -> int:
            async with _client() as client:
                response = await client.post(
                    f"/api/v1/portal/tasks/{world.task_id}/estimate"
                )
            price: int = response.json()["price_units"]
            return price

        without = (await _estimate_work(world))["price_units"], await typical()
        await _add_guide(session_factory, world, 21_600)

        with_guide = (await _estimate_work(world))["price_units"], await typical()

        # 6 171 tokens at qwen3.7-max's 0.00165 $ per 1 000: 0.0102 $ of E,
        # 11 units of P (margin 0.20, 900 units a dollar).
        assert all(price > 0 for price in without)
        assert [new - old for new, old in zip(with_guide, without, strict=True)] == [
            pytest.approx(11, abs=1),
            pytest.approx(11, abs=1),
        ]
