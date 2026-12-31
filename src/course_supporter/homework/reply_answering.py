"""One reply of the student answered at once (M-74): what the job does.

Purpose:
    The Mentor reads the work already reviewed once more and answers one reply
    to its review. ``homework/answer_now.py`` started the job and reserved its
    units; ``workers/reply_answer.py`` runs :func:`answer_reply`.

The steps:
    1. **Judge the reply** as the check of a new submission would
       (``homework/reply_screen.py``), unless it is judged already: is it
       hostile, is it about the work, what is it. The mark is committed at
       once, so nobody pays for it twice.
    2. **Choose the way** by the very plan of a check
       (:func:`~course_supporter.homework.student_replies.plan_replies`): an
       answer, a joke or the plain rule to a hostile reply, a fold of a talk
       off the topic. A hostile reply goes to the answering model by its
       category, never by its words. The fourth round off the topic gets the
       phrasebook's sentence, and no model is asked.
    3. **Ask** — :class:`~course_supporter.agents.reply_answerer.ReplyAnswererAgent`,
       shown the task, the guide, the work read from its file by the doors' own
       code, the verdicts and the remark.
    4. **Keep** — in ONE transaction, under the lock of the review's replies:
       the answer as the Mentor's comment of this review, the reply's mark, and
       the charge. Just before it the job and the reply are read again: a job
       ended meanwhile (another press took over) or lost (its units may be back)
       and a reply another review answered get no answer of this job.

What never happens here:
    A verdict, a score, a remark's state are not touched. The one consequence
    an answer has is ``remark_was_wrong``: the objection then stays open for
    the next check (``remark_comments.admitted_objections``).

A failure at any step raises: the seam fails the job, its units return and the
student may ask again. A run repeated by the queue (a worker restarted) starts
from step 1 and pays for no judgment again; one that finds the reply answered
does nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import update

from course_supporter.agents.reply_answerer import (
    ReplyAnswererAgent,
    ReplyAnswerInput,
    ReviewWords,
)
from course_supporter.billing import reply_answers
from course_supporter.homework import remark_comments
from course_supporter.homework.author_guide import load_author_guide
from course_supporter.homework.earlier_review import DoorsEarlierWork
from course_supporter.homework.explanation_read import read_stored_explanation
from course_supporter.homework.judged_list import judged_layer, read_judged_list
from course_supporter.homework.path_config import (
    REPLY_ANSWER_STAGE,
    ModelStage,
    get_path_config,
)
from course_supporter.homework.path_stages import router_stage_config
from course_supporter.homework.remark_comments import MentorAnswer, ThreadScope
from course_supporter.homework.reply_core import repeated_attempt
from course_supporter.homework.reply_screen import screen_reply_at_once
from course_supporter.homework.reply_source import course_name, thread_entry
from course_supporter.homework.review_explanation import replies_plan
from course_supporter.homework.review_language import review_language_of
from course_supporter.homework.student_replies import AnswerWay
from course_supporter.homework.task_context import load_task_context
from course_supporter.homework.verdict_explanation import (
    PreviousRemark,
    example_limits,
    explanation_facts,
    settle_reply_answer,
)
from course_supporter.language import display_name
from course_supporter.llm.stage_router import StageExecution
from course_supporter.remark_kinds import WORK_ITEM_ID, CommentAuthor, CommentTopic
from course_supporter.storage.orm import HomeworkSubmission, Job, RemarkComment
from course_supporter.storage.reply_answer_jobs import ReplyAnswerJobs, is_lost
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.homework.earlier_review import EarlierWorkSource
    from course_supporter.homework.path_config import PathConfig
    from course_supporter.homework.remark_comments import (
        CommentRecord,
        RemarkCommentRepository,
    )
    from course_supporter.homework.student_replies import (
        AskedReply,
        RepliesView,
        ThreadEntry,
    )
    from course_supporter.llm.stage_router import StageRouter
    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger(__name__)


class ReplyNotAnsweredError(Exception):
    """The job has no answer to give; the message says why, without a word of it."""


@dataclass(frozen=True, slots=True)
class _Given:
    """The answer ready to be kept, and what the log and the job say of it."""

    text: str
    remark_was_wrong: bool
    way: AnswerWay
    model: str | None


async def answer_reply(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    router: StageRouter,
    s3: S3Client,
    job_id: uuid.UUID,
    reply_id: uuid.UUID,
    config: PathConfig | None = None,
    work: EarlierWorkSource | None = None,
) -> dict[str, Any]:
    """Answer the reply ``reply_id`` for the job ``job_id`` (module docstring).

    Returns:
        What the seam keeps in ``Job.result_data``; no word of the student's or
        of the answer's.

    Raises:
        ReplyNotAnsweredError: The job is lost or ended, the reply could not be
            judged, or another review answered it.
        LadderExhaustedError: No model gave an answer.
    """
    config = config if config is not None else get_path_config()
    async with session_factory() as session:
        await _start(session, job_id)
        submission = await _submission_of(session, reply_id)
        store = remark_comments.build_remark_comment_repository(session)
        scope = _scope_of(submission)
        reply = await _reply_of(session, store, scope, reply_id)
        if reply.answered_in_submission_id is not None:
            return {"state": "already_answered"}
        if reply.topic is None:
            mark = await screen_reply_at_once(
                session,
                reply,
                submission=submission,
                router=router,
                config=config,
                comments=store,
            )
            await session.commit()
            if mark is None:
                raise ReplyNotAnsweredError("the reply could not be judged")
        given = await _answer(
            session,
            submission,
            [
                thread_entry(comment, pending=comment.id == reply_id)
                for comment in await store.thread(scope, (reply.item_id,))
                if comment.author is CommentAuthor.MENTOR or comment.topic is not None
            ],
            router=router,
            config=config,
            work=work if work is not None else DoorsEarlierWork(s3),
        )
        # What was read is read again below, under the lock.
        await session.rollback()

    async with session_factory() as session:
        await _keep(session, given, job_id=job_id, reply_id=reply_id)
        await session.commit()
    logger.info(
        "reply_answered_at_once",
        job_id=str(job_id),
        comment_id=str(reply_id),
        way=given.way.value,
        remark_was_wrong=given.remark_was_wrong,
        model=given.model,
    )
    return {
        "state": "answered",
        "way": given.way.value,
        "remark_was_wrong": given.remark_was_wrong,
        "model": given.model,
    }


async def _start(session: AsyncSession, job_id: uuid.UUID) -> None:
    """Take the job up, or refuse a lost one: another may have replaced it.

    A lost job reads as failed to everyone else — the student may have asked
    again, a check may have taken the reply. The time of a repeated run starts
    anew, so that it is not taken for lost while it works.
    """
    job = await session.get(Job, job_id)
    now = datetime.now(UTC)
    if job is None or is_lost(job, now) or _waited_too_long(job):
        raise ReplyNotAnsweredError("the job was lost before it began")
    await session.execute(update(Job).where(Job.id == job_id).values(started_at=now))
    await session.commit()


def _waited_too_long(job: Job) -> bool:
    """Was the job lost in the queue before this run made it active?"""
    if job.started_at is None:
        return False
    waited = Job(status="queued", queued_at=job.queued_at, arq_job_id=job.arq_job_id)
    return is_lost(waited, job.started_at)


async def _submission_of(
    session: AsyncSession, reply_id: uuid.UUID
) -> HomeworkSubmission:
    """The submission whose review the reply is to; the seam checked it is alive."""
    comment = await session.get(RemarkComment, reply_id)
    submission = (
        await session.get(HomeworkSubmission, comment.submission_id)
        if comment is not None
        else None
    )
    if submission is None:
        raise ReplyNotAnsweredError("the reply is gone")
    return submission


def _scope_of(submission: HomeworkSubmission) -> ThreadScope:
    if submission.task_version is None:
        raise ReplyNotAnsweredError("the review has no recorded version")
    return ThreadScope(
        tenant_id=submission.tenant_id,
        student_id=submission.student_id,
        authored_document_id=submission.authored_document_id,
        task_version=submission.task_version,
    )


async def _reply_of(
    session: AsyncSession,
    store: RemarkCommentRepository,
    scope: ThreadScope,
    reply_id: uuid.UUID,
) -> CommentRecord:
    """The reply as the store reads it: whether its mark counts included."""
    row = await session.get(RemarkComment, reply_id)
    for reply in await store.thread(scope, (row.item_id,) if row is not None else ()):
        if reply.id == reply_id:
            return reply
    raise ReplyNotAnsweredError("the reply is gone")


async def _answer(
    session: AsyncSession,
    submission: HomeworkSubmission,
    entries: list[ThreadEntry],
    *,
    router: StageRouter,
    config: PathConfig,
    work: EarlierWorkSource,
) -> _Given:
    """The answer to the one pending entry, by its way; nothing is written."""
    language = await review_language_of(session, submission)
    if language is None:
        raise ReplyNotAnsweredError("no language to answer in")
    plan, phrases = replies_plan(
        entries, language=language, course=await course_name(session, submission)
    )
    [asked] = plan.asked
    said, wrong, model = None, False, None
    if asked.how is not AnswerWay.CANNED:
        shown = await _shown(
            session,
            submission,
            asked,
            conversation=plan.view,
            language=language,
            work=work,
        )
        answered = await ReplyAnswererAgent(router).answer(
            shown, execution=_execution(config)
        )
        said, model = answered.answer, answered.model
        # Only the work bears an objection out: beside it nothing was judged.
        wrong = answered.remark_was_wrong and asked.entry.topic is CommentTopic.ON_TOPIC
    settled = settle_reply_answer(asked, said, phrases=phrases)
    if settled.faults:
        logger.info(
            "reply_answer_joke_replaced",
            comment_id=settled.comment_id,
            way=settled.way.value,
            faults=[fault.value for fault in settled.faults],
        )
    return _Given(
        text=settled.answer, remark_was_wrong=wrong, way=asked.how, model=model
    )


async def _shown(
    session: AsyncSession,
    submission: HomeworkSubmission,
    asked: AskedReply,
    *,
    conversation: RepliesView,
    language: str,
    work: EarlierWorkSource,
) -> ReplyAnswerInput:
    """What the model reads: the review as it was given, and the work under it.

    A review repeated for the same work has no verdicts of its own: they are
    those of the attempt it repeats, as is its text.
    """
    verdicts = SubmissionVerdictRepository(session)
    reviewed = await _reviewed_attempt(session, submission)
    rows = await verdicts.list_for_submission(
        tenant_id=submission.tenant_id, submission_id=reviewed.id
    )
    stored = await verdicts.get_explanation(
        tenant_id=submission.tenant_id, submission_id=reviewed.id
    )
    if not rows or stored is None:
        raise ReplyNotAnsweredError("the review has no verdicts or no text")
    facts = explanation_facts(
        await read_judged_list(session, reviewed, rows), rows, layer=judged_layer(rows)
    )
    review = read_stored_explanation(
        stored.body, submission_id=reviewed.id, whose="explanation"
    )
    item = asked.entry.item_id
    # A point ("c3.p2") is read on its criterion.
    about = None if item == WORK_ITEM_ID else item.partition(".")[0]
    said = next((r for r in review.remarks if r.id == about), None)
    title, description, text = await load_task_context(
        session, submission.authored_document_id
    )
    guide = await load_author_guide(
        session, submission.authored_document_id, tenant_id=submission.tenant_id
    )
    told = facts.told
    return ReplyAnswerInput(
        task_title=title,
        task_description=description,
        task_text=text,
        author_guide=guide.text,
        submission_text=(await work.read(session, submission)).text,
        # With the criterion asked about even when it is a "may" the work lacks,
        # which the review does not tell of.
        criteria=tuple(
            c for c in facts.criteria if c in told or c.criterion.id == about
        ),
        about=about,
        remark=(
            PreviousRemark(what=said.what, why=said.why, todo=said.todo)
            if said is not None
            else None
        ),
        review=ReviewWords(review.why, review.mentor_voice) if about is None else None,
        hint_rung=next((r.hint_rung for r in rows if r.item_id == about), None),
        example_limit=example_limits(len(facts.criteria)).reply,
        conversation=conversation,
        language=display_name(language),
    )


async def _reviewed_attempt(
    session: AsyncSession, submission: HomeworkSubmission
) -> HomeworkSubmission:
    source = await repeated_attempt(session, submission)
    if source is None:
        return submission
    return await session.get(HomeworkSubmission, source) or submission


def _execution(config: PathConfig) -> StageExecution:
    stage = config.stages.get(REPLY_ANSWER_STAGE)
    if not isinstance(stage, ModelStage):
        msg = f"no model stage {REPLY_ANSWER_STAGE!r} for an answer at once"
        raise TypeError(msg)
    return StageExecution(
        stage=router_stage_config(stage),
        stage_name=REPLY_ANSWER_STAGE,
        stop_on_output_ceiling=True,
        money_ceiling_usd=stage.ceilings.money_usd,
    )


async def _keep(
    session: AsyncSession, given: _Given, *, job_id: uuid.UUID, reply_id: uuid.UUID
) -> None:
    """The answer, the mark and the charge, or nothing (module docstring, 4)."""
    submission = await _submission_of(session, reply_id)
    store = remark_comments.build_remark_comment_repository(session)
    await store.lock_replies(submission.id)
    if not await ReplyAnswerJobs(session).still_answers(job_id, datetime.now(UTC)):
        raise ReplyNotAnsweredError("the job was ended or lost while it worked")
    reply = await _reply_of(session, store, _scope_of(submission), reply_id)
    if reply.answered_in_submission_id is not None:
        raise ReplyNotAnsweredError("another review answered the reply meanwhile")
    await store.answer_replies(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        answers=[
            MentorAnswer(
                reply_id=reply_id,
                body=given.text,
                remark_was_wrong=given.remark_was_wrong,
            )
        ],
    )
    await store.mark_answered_by(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    job = await session.get(Job, job_id)
    price = (job.input_params or {}).get("price_units") if job is not None else None
    if price is not None:
        await reply_answers.settle(
            session, submission, job_id=job_id, price_units=int(price)
        )
