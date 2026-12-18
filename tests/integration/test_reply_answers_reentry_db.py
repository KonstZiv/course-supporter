"""M-44, task 1, step 1: the answers to the replies and a run that fails late.

Reproduction, not a fix (finding No 13, zone 1 of the review). The explanation
stage keeps the Mentor's answers to the student's replies and marks each reply
answered (``answered_in_submission_id``); the body commits both with the
checkpoint that marks the stage done, BEFORE the result is built. A failure
between that commit and the result ends the submission ``failed`` with its
replies marked answered by a review nobody sees. The test states the right
behaviour -- the next attempt answers them -- and is ``xfail(strict=True)``
while the code on ``b64732a8`` does otherwise.

Built on the walks of ``test_reply_answers_e2e_db.py``.
Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.homework.path_stages import REVIEW_EXPLANATION_WITH_REPLIES
from course_supporter.remark_kinds import CommentAuthor
from tests.integration import test_reply_answers_e2e_db as replies
from tests.integration.test_attempt_dedup_db import _first_review
from tests.integration.test_attempt_ledger_db import _row
from tests.integration.test_reply_answers_e2e_db import (
    _ON_THE_WORK,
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
    @pytest.mark.xfail(
        strict=True,
        reason=(
            "М-44 з1 № 13: відповіді на репліки комітяться з контрольною "
            "точкою до результату; після збою репліка лишається відповіденою"
        ),
    )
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
