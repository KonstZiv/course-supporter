"""A student with a reviewed work and the button "answer now" (M-74).

For ``test_reply_answer_now_db.py`` and ``test_reply_answer_now_money_db.py``:
the submissions go by the walks of the submission path, the replies and the
presses over HTTP of the portal, the job by its real queue body. The queue, the
router, the topic port and S3 are doubles.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_arq_redis,
    get_current_student,
    get_session,
)
from course_supporter.auth.context import StudentContext
from course_supporter.homework.path_config import (
    REPLY_ANSWER_SAFETY_ACTION,
    REPLY_ANSWER_STAGE,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    REVIEW_EXPLANATION,
)
from course_supporter.llm.error_categories import LadderExhaustedError
from course_supporter.llm.ladder_config import StageConfig
from course_supporter.llm.stage_router import StageResult
from course_supporter.service_logging import _persist
from course_supporter.storage.orm import Job, Student, Tenant
from course_supporter.workers.reply_answer import arq_answer_reply
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.priced import priced_exact
from tests._helpers.work_cleanup import drop_work_of_tenant
from tests.integration.test_attempt_dedup_db import _s3
from tests.integration.test_attempt_ledger_db import _drop_world, _make_world
from tests.integration.test_reply_answers_e2e_db import (
    _HOSTILE,
    _SAFE,
    _UNSAFE,
    _rendered,
    _RepliesRouter,
    _Topics,
    _walk_with_replies,
)
from tests.integration.test_text_review_e2e_db import (
    _evaluation,
    _RouterDouble,
    _submit,
    _verdict,
)

_NOT_RENDERED = frozenset(
    {
        "response_validator",
        "contents",
        "expects_json",
        "response_schema",
        "stop_on_output_ceiling",
        "money_ceiling_usd",
        "repeat_on_rung",
    }
)


class Killed(BaseException):
    """The process is gone: nothing after this runs, no ``except Exception``."""


def answer_text() -> str:
    """What the router's double answers with."""
    return "Докстрінг має стояти одразу під рядком def, а не над ним."


class AtOnceRouter(_RepliesRouter):
    """The router of one answer: the reply's safety check, then the answer.

    Args:
        wrong: ``remark_was_wrong`` of the answer.
        cost: What the answer costs, dollars; the safety check costs 0.0005.
        killed_at: The stage the worker is killed at, its call paid for.
        fails: No rung gives an answer; the attempt is paid for all the same.
        meanwhile: Awaited while the model answers.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        wrong: bool = False,
        cost: float = 0.002,
        killed_at: str | None = None,
        fails: bool = False,
        meanwhile: Callable[[], Awaitable[None]] | None = None,
        screen: Callable[[str], str] = lambda text: (
            _UNSAFE if text == _HOSTILE else _SAFE
        ),
    ) -> None:
        super().__init__(session_factory, screen=screen)
        self._wrong = wrong
        self._cost = cost
        self._killed_at = killed_at
        self._fails = fails
        self._meanwhile = meanwhile

    async def execute_stage(
        self, stage: StageConfig, stage_name: str, /, **kwargs: Any
    ) -> StageResult:
        self.calls.append(stage_name)
        rung = stage.ladder[0]
        assert stage_name in (REPLY_ANSWER_SAFETY_ACTION, REPLY_ANSWER_STAGE)
        judging = stage_name == REPLY_ANSWER_SAFETY_ACTION
        await _persist(
            self._session_factory,
            action=stage_name,
            strategy="default",
            provider=rung.provider,
            model_id=rung.model,
            unit_type="tokens",
            priced=priced_exact(0.0005 if judging else self._cost),
        )
        if stage_name == self._killed_at:
            raise Killed
        if judging:
            self.screened.append(kwargs["submission_text"])
            content = self._screen(kwargs["submission_text"])
        else:
            render = {k: v for k, v in kwargs.items() if k not in _NOT_RENDERED}
            self.rendered[stage_name] = render
            self.read[stage_name] = _rendered(stage, render)
            if self._meanwhile is not None:
                await self._meanwhile()
            content = json.dumps(
                {"answer": answer_text(), "remark_was_wrong": self._wrong},
                ensure_ascii=False,
            )
        if not content or (self._fails and not judging):
            raise LadderExhaustedError(stage_name, [(rung.provider, rung.model, "x")])
        validator = kwargs.get("response_validator")
        if validator is not None:
            validator(content)
        return StageResult(
            content=content,
            provider_used=rung.provider,
            model_used=rung.model,
            attempt_count=1,
        )


@dataclass
class AnswerWorld:
    """A course with a ``task``, its student, and what the queue was handed."""

    sessions: async_sessionmaker[AsyncSession]
    tmp_path: Path
    raw: dict[str, Any]
    sent: list[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=list)
    """``(job, reply)`` of every answer handed to the queue."""
    tenants: list[uuid.UUID] = field(default_factory=list)
    """Other tenants a test made; dropped with the world."""
    queue_fails_with: BaseException | None = None

    @property
    def tenant_id(self) -> uuid.UUID:
        return uuid.UUID(str(self.raw["tenant_id"]))

    @property
    def student_id(self) -> uuid.UUID:
        return uuid.UUID(str(self.raw["student_id"]))

    # ── The checks ──

    async def review(self, work: bytes, *, router: Any = None) -> uuid.UUID:
        """One submission of ``work`` by the whole path; its id."""
        self.raw["last_work"] = work
        return await _walk_with_replies(
            self.sessions,
            self.raw,
            self.tmp_path,
            router if router is not None else _RepliesRouter(self.sessions),
            raw=work,
        )

    async def submit(self) -> uuid.UUID:
        """A submission sent and not checked yet."""
        submission_id, _ = await _submit(self.sessions, self.raw)
        return submission_id

    def all_met_router(self) -> _RouterDouble:
        """The router of a review with every criterion met."""
        router = _RepliesRouter(self.sessions)
        router.content[CRITERIA_EVALUATION] = _evaluation(
            _verdict("c1", "met", quote="def solve(n):"),
            _verdict("c2.p1", "met", quote="return n * 2"),
            _verdict("c2.p2", "met", quote="return n * 2"),
            _verdict("c3", "met", quote="def solve(n):"),
        )
        router.content[REVIEW_EXPLANATION] = json.dumps(
            {
                "passed": True,
                "why": "Робота зарахована: усе потрібне в ній є.",
                "remarks": [],
                "mentor_voice": None,
            },
            ensure_ascii=False,
        )
        return router

    # ── The portal ──

    async def reply(
        self,
        client: AsyncClient,
        submission_id: uuid.UUID,
        item_id: str,
        body: str,
        *,
        kind: str = "question",
    ) -> uuid.UUID:
        response = await client.post(
            f"/api/v1/portal/submissions/{submission_id}/comments",
            json={"item_id": item_id, "kind": kind, "body": body},
        )
        assert response.status_code == 201, response.text
        return uuid.UUID(response.json()["id"])

    async def threads(
        self, client: AsyncClient, submission_id: uuid.UUID
    ) -> dict[str, Any]:
        response = await client.get(
            f"/api/v1/portal/submissions/{submission_id}/comments"
        )
        assert response.status_code == 200, response.text
        read: dict[str, Any] = response.json()
        return read

    async def state(
        self, client: AsyncClient, submission_id: uuid.UUID, reply_id: uuid.UUID
    ) -> str:
        [state] = [
            comment["answer_state"]
            for comment in comments_of(await self.threads(client, submission_id))
            if comment["id"] == str(reply_id)
        ]
        return str(state)

    async def press(
        self,
        client: AsyncClient,
        submission_id: uuid.UUID,
        comment_id: uuid.UUID,
        *,
        shown: int | None = None,
    ) -> Response:
        """The button; without ``shown`` — at the price it shows now."""
        if shown is None:
            button = (await self.threads(client, submission_id))["answer_now"]
            shown = button["price_units"]
        return await client.post(
            f"/api/v1/portal/submissions/{submission_id}/comments/{comment_id}/answer",
            params={} if shown is None else {"shown_price_units": shown},
        )

    # ── The job ──

    async def run(self, sent: tuple[uuid.UUID, uuid.UUID], router: Any) -> None:
        """The queue's body of one answer."""
        job_id, reply_id = sent
        ctx = {
            "session_factory": self.sessions,
            "stage_router": router,
            "s3_client": _s3(
                self.raw["last_work"], self.tmp_path / f"answer-{uuid.uuid4().hex}.py"
            ),
            "job_try": 1,
        }
        with patch(
            "course_supporter.homework.reply_screen.build_reply_topic_classifier",
            return_value=_Topics(),
        ):
            await arq_answer_reply(ctx, str(job_id), str(reply_id))

    async def job(self, job_id: uuid.UUID) -> Job:
        async with self.sessions() as session:
            job = await session.get(Job, job_id)
        assert job is not None
        return job

    async def jobs(self, reply_id: uuid.UUID) -> list[Job]:
        """The jobs about the reply, the first one first."""
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(Job)
                    .where(Job.subject_id == reply_id)
                    .order_by(Job.queued_at, Job.id)
                )
            )

    async def another_student(self, *, tenant_id: uuid.UUID | None = None) -> uuid.UUID:
        async with self.sessions() as session:
            student = Student(
                tenant_id=tenant_id or self.tenant_id,
                external_id=f"s-{uuid.uuid4().hex[:8]}",
            )
            session.add(student)
            await session.commit()
            return student.id


def comments_of(threads: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for thread in threads["threads"] for c in thread["comments"]]


@asynccontextmanager
async def make_answer_world(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> AsyncGenerator[AnswerWorld]:
    raw = await _make_world(sessions, task_type="task")
    world = AnswerWorld(sessions, tmp_path, raw)
    try:
        yield world
    finally:
        await drop_work_of_tenant(sessions, world.tenant_id)
        await drop_billing_of_tenant(sessions, world.tenant_id)
        await _drop_world(sessions, raw)
        async with sessions() as session:
            await session.execute(delete(Tenant).where(Tenant.id.in_(world.tenants)))
            await session.commit()


@contextmanager
def signed_in_as(tenant_id: uuid.UUID, student_id: uuid.UUID) -> Iterator[None]:
    """The portal's requests are this student's for a while."""
    before = app.dependency_overrides.get(get_current_student)
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=student_id, tenant_id=tenant_id, login="s", display_name=None
    )
    try:
        yield
    finally:
        if before is None:
            app.dependency_overrides.pop(get_current_student, None)
        else:
            app.dependency_overrides[get_current_student] = before


@asynccontextmanager
async def door(world: AnswerWorld) -> AsyncGenerator[AsyncClient]:
    """The portal over HTTP as the world's student; the queue is a double."""

    async def _session() -> AsyncGenerator[AsyncSession]:
        async with world.sessions() as session:
            yield session

    async def _enqueue(name: str, job_id: str, reply_id: str, **kwargs: Any) -> Any:
        assert (name, kwargs) == ("arq_answer_reply", {"_queue_name": "homework"})
        if world.queue_fails_with is not None:
            raise world.queue_fails_with
        world.sent.append((uuid.UUID(job_id), uuid.UUID(reply_id)))
        return MagicMock(job_id=f"arq:answer:{job_id}")

    arq = AsyncMock()
    arq.enqueue_job = AsyncMock(side_effect=_enqueue)
    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_arq_redis] = lambda: arq
    try:
        with signed_in_as(world.tenant_id, world.student_id):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client
    finally:
        app.dependency_overrides.clear()
