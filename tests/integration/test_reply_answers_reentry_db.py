"""M-44/M-47, task 1: the answers to the replies and a run that fails late.

Finding No 13, zone 1 of the review. The explanation stage keeps the Mentor's
answers to the student's replies, committed with the checkpoint that marks the
stage done, BEFORE the result is built. The mark that a reply is answered
(``answered_in_submission_id``) waits for the result: the body sets it in the
commit that stores the review (M-47). A failure between the two ends the
submission ``failed`` with its replies still pending, and the next attempt
answers them.

M-49, d: a thread shows the Mentor's answers of a review the student has
(``completed``, ``delivered``) only. The answer the failed review kept is not
shown beside the next review's -- not to the student, not to the author, not
to the next review's stages -- nor an answer of a review still under way.

Built on the walks of ``test_reply_answers_e2e_db.py``.
Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.routes.portal_submissions import read_portal_remark_threads
from course_supporter.api.routes.student_submissions import (
    get_student_submission_comments,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION_WITH_REPLIES,
    REVIEW_EXPLANATION_WITH_REPLIES,
)
from course_supporter.homework.remark_comments import build_remark_comment_repository
from course_supporter.remark_kinds import CommentAuthor
from course_supporter.storage.orm import HomeworkSubmission, RemarkComment
from course_supporter.storage.remark_comment_repository import ThreadScope
from tests.integration import test_reply_answers_e2e_db as replies
from tests.integration.test_attempt_dedup_db import _first_review
from tests.integration.test_attempt_ledger_db import _row
from tests.integration.test_reply_answers_e2e_db import (
    _ON_THE_WORK,
    _REPLIES_ON,
    _comments,
    _RepliesRouter,
    _reply,
    _walk_with_replies,
)

pytestmark = pytest.mark.requires_db

task_world = replies.task_world  # a ``task`` with a list in force, and a student


class _BuildFails:
    """A result builder that fails: the worker dies after the stages' commit."""

    async def build(self, context: Any) -> Any:
        raise RuntimeError("the worker went away while building the result")

    async def after_delivery(self, context: Any) -> None:
        return None


class TestARunThatFailsAfterTheAnswersWereKept:
    async def test_the_next_attempt_answers_the_reply_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        on_work = await _reply(
            session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0
        )

        router = _RepliesRouter(session_factory)
        with patch(
            "course_supporter.homework.path_runner.get_result_builder",
            return_value=_BuildFails(),
        ):
            second_id = await _walk_with_replies(
                session_factory, task_world, tmp_path, router
            )
        assert REVIEW_EXPLANATION_WITH_REPLIES in router.calls, "the answer was made"
        second = await _row(session_factory, second_id)
        assert second.status == "failed"

        third_id = await _walk_with_replies(
            session_factory, task_world, tmp_path, _RepliesRouter(session_factory)
        )

        rows = await _comments(session_factory, task_world["student_id"])
        (reply,) = [
            r
            for r in rows
            if r.id == on_work and r.author == CommentAuthor.STUDENT.value
        ]
        assert reply.answered_in_submission_id == third_id, {
            "second (failed)": second_id,
            "third": third_id,
            "marked by": reply.answered_in_submission_id,
        }


# ── M-49, d: whose answers a thread shows ─────────────────────────────

_FAILED_ANSWER = "Відповідь рецензії, яка впала до результату."
"""The words of the failed review's answer, unlike any answer a review makes."""


async def _answered_then_failed(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A reply; a review that answers it and fails before its result.

    Returns the reply and the failed submission. The failed review's answer
    is given words of its own, so a reader that shows it can be told apart.
    """
    first = await _first_review(session_factory, world, tmp_path)
    on_work = await _reply(
        session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0
    )
    router = _RepliesRouter(session_factory)
    with patch(
        "course_supporter.homework.path_runner.get_result_builder",
        return_value=_BuildFails(),
    ):
        failed_id = await _walk_with_replies(session_factory, world, tmp_path, router)
    assert (await _row(session_factory, failed_id)).status == "failed"
    async with session_factory() as session:
        changed = await session.execute(
            update(RemarkComment)
            .where(
                RemarkComment.submission_id == failed_id,
                RemarkComment.parent_id == on_work,
                RemarkComment.author == CommentAuthor.MENTOR.value,
            )
            .values(body=_FAILED_ANSWER)
        )
        assert changed.rowcount == 1, "the failed review kept its answer"  # type: ignore[attr-defined]
        await session.commit()
    return on_work, failed_id


def _mentor_under(threads: Any, reply_id: uuid.UUID) -> list[Any]:
    return [
        c
        for thread in threads.threads
        for c in thread.comments
        if c.author == CommentAuthor.MENTOR and c.parent_id == reply_id
    ]


class TestTheThreadShowsTheAnswersOfAReviewGiven:
    async def test_the_student_and_the_author_read_one_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(4) Two answers are kept under the reply -- the failed review's and
        the next one's -- and both doors show the one of the review given."""
        on_work, failed_id = await _answered_then_failed(
            session_factory, task_world, tmp_path
        )
        third_id = await _walk_with_replies(
            session_factory, task_world, tmp_path, _RepliesRouter(session_factory)
        )
        third = await _row(session_factory, third_id)
        assert third.status in {"completed", "delivered"}
        kept = [
            r
            for r in await _comments(session_factory, task_world["student_id"])
            if r.parent_id == on_work and r.author == CommentAuthor.MENTOR.value
        ]
        assert {r.submission_id for r in kept} == {failed_id, third_id}

        class _Student:
            student_id = task_world["student_id"]

        tenant = SimpleNamespace(tenant_id=task_world["tenant_id"])
        async with session_factory() as session:
            with patch(
                "course_supporter.homework.path_config.get_path_config",
                return_value=_REPLIES_ON,
            ):
                portal = await read_portal_remark_threads(
                    _Student(),  # type: ignore[arg-type]
                    session,
                    build_remark_comment_repository(session),
                    third_id,
                )
                author = await get_student_submission_comments(
                    task_world["student_id"],
                    third_id,
                    tenant,  # type: ignore[arg-type]
                    session,
                    build_remark_comment_repository(session),
                )

        for read in (portal, author):
            (answer,) = _mentor_under(read, on_work)
            assert answer.submission_id == third_id
            assert answer.body != _FAILED_ANSWER
            replies = [
                c
                for thread in read.threads
                for c in thread.comments
                if c.author == CommentAuthor.STUDENT
            ]
            assert on_work in {c.id for c in replies}, "the reply is never hidden"

    async def test_the_next_review_is_not_shown_the_failed_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(5) The stages of the next review read the reply, not the answer
        the failed review kept."""
        await _answered_then_failed(session_factory, task_world, tmp_path)
        router = _RepliesRouter(session_factory)

        await _walk_with_replies(session_factory, task_world, tmp_path, router)

        assert REVIEW_EXPLANATION_WITH_REPLIES in router.read
        for stage_name in (
            CRITERIA_EVALUATION_WITH_REPLIES,
            REVIEW_EXPLANATION_WITH_REPLIES,
        ):
            if stage_name in router.read:
                assert _FAILED_ANSWER not in router.read[stage_name], stage_name
        assert _ON_THE_WORK in router.read[REVIEW_EXPLANATION_WITH_REPLIES]

    @pytest.mark.parametrize("under_way", ["received", "reviewing"])
    async def test_an_answer_of_a_review_under_way_is_not_shown(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        under_way: str,
    ) -> None:
        """(6) A review keeps its answers with its stages, before its result:
        until the result, the thread does not show them."""
        on_work, failed_id = await _answered_then_failed(
            session_factory, task_world, tmp_path
        )
        failed = await _row(session_factory, failed_id)
        assert failed.task_version is not None
        scope = ThreadScope(
            tenant_id=failed.tenant_id,
            student_id=failed.student_id,
            authored_document_id=failed.authored_document_id,
            task_version=failed.task_version,
        )

        async def _answers_in_thread(status: str) -> list[uuid.UUID]:
            async with session_factory() as session:
                await session.execute(
                    update(HomeworkSubmission)
                    .where(HomeworkSubmission.id == failed_id)
                    .values(status=status)
                )
                await session.commit()
                found = await build_remark_comment_repository(session).thread(
                    scope, ["c3"]
                )
            assert on_work in {c.id for c in found}, "the reply is never hidden"
            return [
                c.submission_id
                for c in found
                if c.author == CommentAuthor.MENTOR and c.parent_id == on_work
            ]

        assert await _answers_in_thread(under_way) == []
        # The review completes: the commit of its result has marked the reply
        # (M-52: an answer is shown only from the review the mark names).
        async with session_factory() as session:
            await session.execute(
                update(RemarkComment)
                .where(RemarkComment.id == on_work)
                .values(answered_in_submission_id=failed_id)
            )
            await session.commit()
        assert await _answers_in_thread("completed") == [failed_id]


# ── Ultrareview of #779, 1 and 3: when a reply IS answered ────────────


async def _portal(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    submission_id: uuid.UUID,
) -> Any:
    """The threads the student reads in the portal, on ``submission_id``."""

    class _Student:
        student_id = world["student_id"]

    async with session_factory() as session:
        with patch(
            "course_supporter.homework.path_config.get_path_config",
            return_value=_REPLIES_ON,
        ):
            return await read_portal_remark_threads(
                _Student(),  # type: ignore[arg-type]
                session,
                build_remark_comment_repository(session),
                submission_id,
            )


def _reply_in(threads: Any, reply_id: uuid.UUID) -> Any:
    (reply,) = [
        c for thread in threads.threads for c in thread.comments if c.id == reply_id
    ]
    return reply


async def _unanswered(
    session_factory: async_sessionmaker[AsyncSession],
    first: HomeworkSubmission,
) -> set[uuid.UUID]:
    async with session_factory() as session:
        found = await build_remark_comment_repository(
            session
        ).unanswered_student_replies(
            tenant_id=first.tenant_id, submission_ids=[first.id]
        )
    return {r.id for r in found}


class TestAReplyIsAnsweredByAReviewTheStudentHas:
    async def test_a_review_failed_on_its_last_attempt_leaves_the_reply_to_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(a) The marks are committed with the result; ``completed`` cannot
        be written, and on the queue's last attempt the review fails. Its mark
        counts for nothing: the reply waits, the next review answers it, and
        the thread holds that one answer."""
        from course_supporter.config import get_settings
        from course_supporter.storage.homework_repository import HomeworkRepository

        first = await _first_review(session_factory, task_world, tmp_path)
        on_work = await _reply(
            session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0
        )
        updates = HomeworkRepository.update_status

        async def _completed_fails(self: Any, sid: Any, status: str, **kw: Any) -> Any:
            if status == "completed":
                raise RuntimeError("the database went away before completed")
            return await updates(self, sid, status, **kw)

        with monkeypatch.context() as last_attempt:
            last_attempt.setattr(get_settings(), "worker_max_tries", 1)
            last_attempt.setattr(HomeworkRepository, "update_status", _completed_fails)
            failed_id = await _walk_with_replies(
                session_factory, task_world, tmp_path, _RepliesRouter(session_factory)
            )
        assert (await _row(session_factory, failed_id)).status == "failed"
        (stale,) = [
            r
            for r in await _comments(session_factory, task_world["student_id"])
            if r.id == on_work
        ]
        assert stale.answered_in_submission_id == failed_id, "the mark was committed"
        assert on_work in await _unanswered(session_factory, first)
        reply = _reply_in(await _portal(session_factory, task_world, first.id), on_work)
        assert reply.answered_in_submission_id is None

        router = _RepliesRouter(session_factory)
        third_id = await _walk_with_replies(
            session_factory, task_world, tmp_path, router
        )

        assert _ON_THE_WORK in router.read[REVIEW_EXPLANATION_WITH_REPLIES]
        assert on_work not in await _unanswered(session_factory, first)
        read = await _portal(session_factory, task_world, third_id)
        assert _reply_in(read, on_work).answered_in_submission_id == third_id
        (answer,) = _mentor_under(read, on_work)
        assert answer.submission_id == third_id

    async def test_a_mark_of_a_failed_review_left_by_older_code_counts_for_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(b) Older data: the code before this change marked a reply at the
        stage of the answers, and the review failed after. The reply reads as
        unanswered, and no reader shows it answered."""
        on_work, failed_id = await _answered_then_failed(
            session_factory, task_world, tmp_path
        )
        async with session_factory() as session:
            await session.execute(
                update(RemarkComment)
                .where(RemarkComment.id == on_work)
                .values(answered_in_submission_id=failed_id)
            )
            await session.commit()
        first = await _row(
            session_factory,
            next(
                r.submission_id
                for r in await _comments(session_factory, task_world["student_id"])
                if r.id == on_work
            ),
        )

        assert on_work in await _unanswered(session_factory, first)
        reply = _reply_in(await _portal(session_factory, task_world, first.id), on_work)
        assert reply.answered_in_submission_id is None
        assert (
            _mentor_under(await _portal(session_factory, task_world, first.id), on_work)
            == []
        )

    async def test_a_mark_of_a_review_given_counts(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(v) The mark of a review the student has: the reply is answered."""
        first = await _first_review(session_factory, task_world, tmp_path)
        on_work = await _reply(
            session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0
        )
        second_id = await _walk_with_replies(
            session_factory, task_world, tmp_path, _RepliesRouter(session_factory)
        )
        assert (await _row(session_factory, second_id)).status in {
            "completed",
            "delivered",
        }

        assert on_work not in await _unanswered(session_factory, first)
        read = await _portal(session_factory, task_world, second_id)
        assert _reply_in(read, on_work).answered_in_submission_id == second_id
        (answer,) = _mentor_under(read, on_work)
        assert answer.submission_id == second_id


# ── M-52, the bot's review of #779: one answer under a reply ──────────


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    status: str,
) -> None:
    """Put a submission in ``status`` as a run would leave it (no event)."""
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(status=status)
        )
        await session.commit()


async def _a_then_b(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
) -> tuple[HomeworkSubmission, uuid.UUID, uuid.UUID, uuid.UUID]:
    """A reply; review A commits its result and is still ``reviewing`` when
    review B answers the same reply. Returns the first attempt, the reply, A
    and B; A is still ``reviewing``."""
    first = await _first_review(session_factory, world, tmp_path)
    on_work = await _reply(
        session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0
    )
    a_id = await _walk_with_replies(
        session_factory, world, tmp_path, _RepliesRouter(session_factory)
    )
    # A's result and marks are committed; its finish has not committed
    # ``completed`` yet (a re-queue waits): it is ``reviewing``.
    await _set_status(session_factory, a_id, "reviewing")
    assert on_work in await _unanswered(session_factory, first)
    b_id = await _walk_with_replies(
        session_factory, world, tmp_path, _RepliesRouter(session_factory)
    )
    kept = [
        r
        for r in await _comments(session_factory, world["student_id"])
        if r.parent_id == on_work and r.author == CommentAuthor.MENTOR.value
    ]
    assert {r.submission_id for r in kept} == {a_id, b_id}, "both answered"
    marked = next(
        r
        for r in await _comments(session_factory, world["student_id"])
        if r.id == on_work
    )
    assert marked.answered_in_submission_id == b_id, "B's mark replaces A's"
    return first, on_work, a_id, b_id


class TestOneAnswerUnderAReply:
    async def test_a_review_finished_after_another_answered_shows_one_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(a) The bot's case: A commits its result and waits in
        ``reviewing``, B answers the same reply and marks it, then A
        finishes. The thread shows one answer under the reply: B's, the one
        of the review the mark names."""
        first, on_work, a_id, b_id = await _a_then_b(
            session_factory, task_world, tmp_path
        )
        await _set_status(session_factory, a_id, "completed")

        assert on_work not in await _unanswered(session_factory, first)
        for submission_id in (a_id, b_id):
            read = await _portal(session_factory, task_world, submission_id)
            (answer,) = _mentor_under(read, on_work)
            assert answer.submission_id == b_id
            assert _reply_in(read, on_work).answered_in_submission_id == b_id

    async def test_a_mark_that_counts_for_nothing_shows_no_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """(b) B answered and marked the reply, then failed; A is complete.
        B's mark counts for nothing: no answer is shown under the reply, and
        the reply waits for the next review."""
        first, on_work, a_id, b_id = await _a_then_b(
            session_factory, task_world, tmp_path
        )
        await _set_status(session_factory, b_id, "failed")
        await _set_status(session_factory, a_id, "completed")

        assert on_work in await _unanswered(session_factory, first)
        read = await _portal(session_factory, task_world, a_id)
        assert _mentor_under(read, on_work) == []
        assert _reply_in(read, on_work).answered_in_submission_id is None
