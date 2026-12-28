"""The kind of a student's reply is the model's to say, end to end (M-61).

The student writes a reply and need not say what it is; the next submission's
reply screen asks the decision model — a question, an objection or a comment —
and everything after it in the same run reads the model's word. Walked here on
a real database, through both doors of a reply and the real ARQ task, with the
production topic adapter (``GeminiDecisionTopic``) over a router double: no
model is called.

* the kind reaches the evaluation, the explanation, the review and the threads
  of the API in the run that judged the reply;
* a kind that does not read leaves the topic valid and the reply answered;
* a reply judged before keeps the student's kind;
* the Mentor's answer to a reply on the work opens with the phrasebook's
  sentence — and the model is shown that answer later without it;
* the kind moves no verdict, no score and no path.

Run with ``--run-db``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_current_student,
    get_current_tenant,
    get_session,
)
from course_supporter.auth.context import StudentContext, TenantContext
from course_supporter.homework import path_config
from course_supporter.homework.path_config import REPLY_TOPIC_ACTION
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION_WITH_REPLIES,
    REVIEW_EXPLANATION_WITH_REPLIES,
)
from course_supporter.llm.ladder_config import StageConfig
from course_supporter.llm.stage_router import StageResult
from course_supporter.models.review_structure import ReviewStructureV1
from course_supporter.remark_kinds import CommentAuthor
from course_supporter.storage.orm import HomeworkSubmission, Student
from tests.integration.test_attempt_dedup_db import _UTF8_LF, _first_review, _walk
from tests.integration.test_attempt_ledger_db import _drop_world, _make_world, _row
from tests.integration.test_reply_answers_e2e_db import (
    _REPLIES_ON,
    _RepliesRouter,
)
from tests.integration.test_text_review_e2e_db import _ListSource

pytestmark = pytest.mark.requires_db

_REPLY = "Але ж докстрінг у рядку 1 є, хіба ні?"
_REPLY_LABEL = "Репліка студента: "
_UNDERSTOOD_OBJECTION = "Я зрозумів це як заперечення."


class _KindRouter(_RepliesRouter):
    """The walks' router, and the decision model that judges the replies.

    Answers the topic stage as the model does: ``topic`` and ``influence``,
    and ``kind`` — by default ``objection``, whatever the student chose.
    ``kind`` replaces that one answer; ``None`` leaves it out.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        kind: Any = "objection",
    ) -> None:
        super().__init__(session_factory)
        self._kind = kind
        self.judged: list[str] = []

    async def execute_stage(
        self, stage: StageConfig, stage_name: str, /, **kwargs: Any
    ) -> StageResult:
        if stage_name != REPLY_TOPIC_ACTION:
            return await super().execute_stage(stage, stage_name, **kwargs)
        self.calls.append(stage_name)
        self.judged.append(kwargs["input"].rpartition(_REPLY_LABEL)[2])
        answers: dict[str, Any] = {
            "topic": {"type": "choice", "choice": "on_topic", "confidence": 0.9},
            "influence": {"type": "noul", "noul": 0.02},
        }
        if self._kind is not None:
            answers["kind"] = {
                "type": "choice",
                "choice": self._kind,
                "confidence": 0.8,
            }
        return await self._answer(stage, stage_name, json.dumps(answers), kwargs)


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[dict[str, Any]]:
    """A ``task`` taking replies — where the doors read the switch too."""
    monkeypatch.setattr(path_config, "_config", _REPLIES_ON)
    world = await _make_world(session_factory, task_type="task")
    yield world
    await _drop_world(session_factory, world)


@pytest.fixture()
async def client(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> AsyncGenerator[AsyncClient]:
    """The app over HTTP on the live database, the student signed in."""

    async def _session() -> AsyncGenerator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=world["student_id"],
        tenant_id=world["tenant_id"],
        login="reply-kind",
        display_name="Student",
    )
    app.dependency_overrides[get_current_tenant] = lambda: TenantContext(
        tenant_id=world["tenant_id"],
        tenant_name="reply-kind",
        scopes=["check"],
        plan_id="basic",
        key_prefix="cs_test",
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


async def _post(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    submission_id: uuid.UUID,
    *,
    door: str = "portal",
    body: str = _REPLY,
    **extra: Any,
) -> dict[str, Any]:
    """A reply under c3 through one of the two doors; ``extra`` — the kind."""
    payload: dict[str, Any] = {"item_id": "c3", "body": body, **extra}
    if door == "portal":
        url = f"/api/v1/portal/submissions/{submission_id}/comments"
    else:
        url = f"/api/v1/feedback/submissions/{submission_id}/comments"
        async with session_factory() as session:
            payload["student_external_id"] = await session.scalar(
                select(Student.external_id).where(Student.id == world["student_id"])
            )
    response = await client.post(url, json=payload)
    assert response.status_code == 201, response.text
    stored: dict[str, Any] = response.json()
    return stored


async def _threads(client: AsyncClient, submission_id: uuid.UUID) -> dict[str, Any]:
    """The comments of the review's threads as the API serves them, by id."""
    response = await client.get(f"/api/v1/portal/submissions/{submission_id}/comments")
    assert response.status_code == 200, response.text
    return {c["id"]: c for t in response.json()["threads"] for c in t["comments"]}


async def _next_submission(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
    router: _KindRouter,
) -> HomeworkSubmission:
    """The same work again, through the real task and the production adapter."""
    submission_id = await _walk(
        session_factory,
        world,
        _UTF8_LF,
        tmp_path,
        router=router,
        source=_ListSource(world["in_force"]),
        config=_REPLIES_ON,
    )
    submission = await _row(session_factory, submission_id)
    assert submission.status == "delivered"
    return submission


def _shown_to_the_explanation(router: _KindRouter) -> list[dict[str, Any]]:
    replies = router.rendered[REVIEW_EXPLANATION_WITH_REPLIES]["replies"]
    return [entry for thread in replies["threads"] for entry in thread["entries"]]


def _answer_to(comments: dict[str, Any], reply_id: str) -> str:
    (answer,) = [
        c["body"]
        for c in comments.values()
        if c["author"] == CommentAuthor.MENTOR.value and c["parent_id"] == reply_id
    ]
    return str(answer)


class TestTheModelSaysTheKind:
    @pytest.mark.xfail(strict=True, reason="M-61: the doors require a kind")
    @pytest.mark.parametrize("door", ["portal", "channel"])
    async def test_a_reply_needs_no_kind(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
        door: str,
    ) -> None:
        first = await _first_review(session_factory, world, tmp_path)

        stored = await _post(client, session_factory, world, first.id, door=door)

        assert stored["kind"] == "comment"

    @pytest.mark.xfail(strict=True, reason="M-61: the student's kind stands")
    async def test_every_reader_of_the_run_sees_the_models_kind(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The student said ``comment``, the model says ``objection``."""
        first = await _first_review(session_factory, world, tmp_path)
        reply = await _post(client, session_factory, world, first.id, kind="comment")
        router = _KindRouter(session_factory)

        second = await _next_submission(session_factory, world, tmp_path, router)

        assert router.judged == [_REPLY]
        shown = router.rendered[CRITERIA_EVALUATION_WITH_REPLIES]["replies"]
        assert shown == [{"item_id": "c3", "kind": "objection", "text": _REPLY}]
        (entry,) = _shown_to_the_explanation(router)
        assert (entry["kind"], entry["text"]) == ("objection", _REPLY)
        review = ReviewStructureV1.model_validate(second.review_result)
        assert [r.kind for r in review.replies] == ["objection"]
        assert second.review_markdown is not None
        assert "Ваше заперечення" in second.review_markdown
        assert (await _threads(client, second.id))[reply["id"]]["kind"] == "objection"


class TestTheAnswerSaysHowTheReplyWasUnderstood:
    @pytest.mark.xfail(strict=True, reason="M-61: no opening sentence")
    async def test_an_answer_about_the_work_opens_with_the_sentence(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, world, tmp_path)
        reply = await _post(client, session_factory, world, first.id, kind="comment")

        second = await _next_submission(
            session_factory, world, tmp_path, _KindRouter(session_factory)
        )

        expected = f"{_UNDERSTOOD_OBJECTION} Відповідь Ментора на r1."
        # The review and the thread under the remark hold the one text.
        assert _answer_to(await _threads(client, second.id), reply["id"]) == expected
        review = ReviewStructureV1.model_validate(second.review_result)
        assert [r.answer for r in review.replies] == [expected]
