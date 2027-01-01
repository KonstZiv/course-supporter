"""The Mentor's answer to a reply at once, on the student's portal (M-74).

``POST /portal/submissions/{submission_id}/comments/{comment_id}/answer`` — the
button; and what ``GET /portal/submissions/{submission_id}/comments`` says of
it. The rules are ``homework/answer_now.py``'s. While ``reply_answers_enabled``
is off the route answers 404. The school's channel (``/feedback/…``) has
neither.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import get_arq_redis, get_current_student, get_session
from course_supporter.api.routes._feedback_shared import (
    remark_comments,
    to_remark_comment,
)
from course_supporter.api.schemas import RemarkComment
from course_supporter.auth.context import StudentContext
from course_supporter.billing.quotes import UnitsRefusedError
from course_supporter.billing.reply_answers import AnswerPriceChangedError
from course_supporter.homework.answer_now import (
    AnswersRead,
    AnswerState,
    answers_enabled,
    press,
)
from course_supporter.homework.remark_comments import RemarkCommentRepository
from course_supporter.homework.reply_core import ReplyThreads
from course_supporter.storage.homework_repository import HomeworkRepository

router = APIRouter(tags=["portal"])


class PortalAnswerNow(BaseModel):
    """The button "answer now" of one review: one price for any reply."""

    available: bool = Field(
        description="Whether an answer may be asked for now, the units aside.",
    )
    price_units: int | None = Field(
        description="The price of one answer; send it as shown_price_units. "
        "Null when the author pays or it cannot be told now.",
    )
    available_units: int | None = Field(
        description="What the student can spend; null when the author pays.",
    )
    charging_enabled: bool = Field(description="Whether units are charged at all.")
    free_left: int = Field(description="Answers of this review still free.")


class PortalRemarkComment(RemarkComment):
    """A comment on the portal: a reply also says where its answer stands."""

    answer_state: AnswerState | None = Field(
        description="none, answering, failed or answered; null for the Mentor's "
        "own comment.",
    )


class PortalRemarkThread(BaseModel):
    """The comments on one remark, or on the work as a whole (``work``)."""

    item_id: str
    comments: list[PortalRemarkComment]


class PortalRemarkThreads(BaseModel):
    """The threads of a review on the portal, and the button "answer now"."""

    accepting_replies: bool = Field(
        description="Whether a reply to this review would be taken now.",
    )
    threads: list[PortalRemarkThread]
    answer_now: PortalAnswerNow


class PortalAnswerRequested(BaseModel):
    """What became of the press: answering (202) or answered already (200)."""

    answer_state: AnswerState


def to_portal_threads(read: ReplyThreads, answers: AnswersRead) -> PortalRemarkThreads:
    """The threads with the state of every reply, and the button."""
    now = answers.answer_now
    return PortalRemarkThreads(
        accepting_replies=read.accepting_replies,
        threads=[
            PortalRemarkThread(
                item_id=thread.item_id,
                comments=[
                    PortalRemarkComment(
                        **to_remark_comment(comment).model_dump(),
                        answer_state=answers.states.get(comment.id),
                    )
                    for comment in thread.comments
                ],
            )
            for thread in read.threads
        ],
        answer_now=PortalAnswerNow(
            available=now.available,
            price_units=now.price_units,
            available_units=now.available_units,
            charging_enabled=now.charging_enabled,
            free_left=now.free_left,
        ),
    )


@router.post(
    "/portal/submissions/{submission_id}/comments/{comment_id}/answer",
    response_model=PortalAnswerRequested,
    status_code=202,
)
async def answer_portal_reply_now(
    student: Annotated[StudentContext, Depends(get_current_student)],
    session: Annotated[AsyncSession, Depends(get_session)],
    arq: Annotated[ArqRedis, Depends(get_arq_redis)],
    comments: Annotated[RemarkCommentRepository, Depends(remark_comments)],
    response: Response,
    submission_id: Annotated[uuid.UUID, Path(description="The review's submission.")],
    comment_id: Annotated[uuid.UUID, Path(description="The student's reply to it.")],
    shown_price_units: Annotated[
        int | None,
        Query(ge=0, description="The price the button showed; no more is charged."),
    ] = None,
) -> PortalAnswerRequested:
    """Ask the Mentor to answer this reply now, without a new check.

    202 — being answered; pressed again, nothing more is started or charged.
    200 — answered already. 402 ``insufficient_units``, 409 ``price_changed``,
    422 ``not_latest_review`` / ``answer_limit_reached``, 503
    ``answer_not_started``: the reply waits for the next check, as before.
    """
    if not answers_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        state = await press(
            session,
            arq,
            submission=await HomeworkRepository(session).get_owned(
                submission_id, student.student_id
            ),
            student_id=student.student_id,
            comment_id=comment_id,
            shown_price_units=shown_price_units,
            comments=comments,
        )
    except UnitsRefusedError as exc:
        raise HTTPException(status_code=402, detail=exc.detail_body()) from exc
    except AnswerPriceChangedError as exc:
        raise HTTPException(status_code=409, detail=exc.detail_body()) from exc
    if state is AnswerState.ANSWERED:
        response.status_code = 200
    return PortalAnswerRequested(answer_state=state)
