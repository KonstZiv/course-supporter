"""The comments on a review's remarks, as the rest of the code sees them (task 12a, K3).

Purpose:
    A student replies to a remark of their review; the next review answers the
    reply (product owner's decision, 2026-11-16). Every such comment is a row
    of K1's table ``remark_comments``. This module is what the reply core, the
    reply screen, the submission's state and the rule of the same work depend
    on instead of that table: the port that stores and reads the comments,
    the one place its store is chosen, and the ONE definition of "the replies
    the next review has to answer" — so the four cannot come to mean four
    different sets of replies.

Interface:
    :class:`CommentRecord`, :class:`NewReply`, :class:`ScreenMark`,
    :class:`ThreadScope`, :class:`MentorAnswer`, :class:`AnsweredReply` — the
    values the port speaks in, defined beside the store
    (``storage/remark_comment_repository.py``) and named here for the port's
    readers.
    :class:`RemarkCommentRepository` — the port (a structural ``Protocol``):
    ten methods — the last three, the Mentor's answers, K4's and M-74's — the
    contract of each in its docstring; every read and write is scoped by the
    tenant.
    :func:`build_remark_comment_repository` — the one place the store is
    chosen: the store over K1's table. Tests of other modules substitute it.
    :func:`pending_replies` — the replies the submission is to answer.
    :func:`admitted_objections` — the objections it is to check the work by:
    the Mentor has already owned, in an answer given at once, that the remark
    was wrong, and no check has read the work since (M-74).

What "the replies to answer" are:
    The student's replies that no review has answered yet
    (``answered_in_submission_id`` empty, or naming no live submission in
    ``completed`` / ``delivered``; a review marks the replies it answered
    only with its result, so a review that failed — before its result or
    after it — leaves a reply to answer: M-47, finding 13; ultrareview of
    #779, 1 and 3) to the
    remarks of ANY of their
    attempts at the task read against the version of the task in force now
    — every live submission of theirs on the task that got a review, the
    attempt ledger's own notion
    (:meth:`~course_supporter.storage.homework_repository.HomeworkRepository.attempts_at_version`),
    but the one asking — not of the previous attempt alone: a reply the
    reply screen could not judge during one submission is left unanswered by
    it, and the next submission picks it up (product owner's decision,
    2026-11-20). The student's replies only, never the Mentor's comments;
    each reply once, oldest first; live submissions and a live student,
    within the tenant. Replies to a review of another version are not
    answered: after the author changed the task, its criteria — and so the
    remarks — may be other ones under the same ids. An attempt with no
    recorded version (one reviewed before the attempt ledger) has no
    replies: K1's table keys every comment by a version. A type that takes
    no replies
    (:func:`~course_supporter.homework.path_config.replies_enabled`) has
    none, and nothing is asked of the store.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import select

from course_supporter.homework.path_config import replies_enabled
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import AuthoredDocument
from course_supporter.storage.remark_comment_repository import (
    AnsweredReply,
    CommentRecord,
    MentorAnswer,
    NewReply,
    ScreenMark,
    SqlRemarkCommentRepository,
    ThreadScope,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.path_config import PathConfig
    from course_supporter.models.source import AssignmentType

__all__ = [
    "AnsweredReply",
    "CommentRecord",
    "MentorAnswer",
    "NewReply",
    "RemarkCommentRepository",
    "ScreenMark",
    "ThreadScope",
    "admitted_objections",
    "build_remark_comment_repository",
    "current_task_version",
    "pending_replies",
]


class RemarkCommentRepository(Protocol):
    """The store of comments on remarks — the port of this module.

    Writes ``flush`` and never commit: the caller owns the transaction (the
    route commits the reply, the body of the path commits the screen's marks
    with what it writes next). Reads keep to live submissions and live
    students.
    """

    async def lock_replies(self, submission_id: uuid.UUID) -> None:
        """Hold back every other writer of this submission's replies.

        Until the caller's transaction ends. The limit of replies per remark
        is a count followed by an insert; two requests that counted before
        either inserted would both pass it, so the core takes this before it
        counts.
        """
        ...

    async def count_student_replies(
        self, *, tenant_id: uuid.UUID, submission_id: uuid.UUID, item_id: str
    ) -> int:
        """How many replies the student wrote on this remark of this review."""
        ...

    async def add_student_reply(self, reply: NewReply) -> CommentRecord:
        """Store a student's reply, unanswered and not yet judged."""
        ...

    async def thread(
        self, scope: ThreadScope, item_ids: Collection[str]
    ) -> list[CommentRecord]:
        """Every comment of the scope's work on these remarks.

        Every reply of the student, but under a reply only the Mentor's answer
        of the submission its mark names, ``completed`` or ``delivered``;
        oldest first (by ``created_at``, then by ``id``). A reply's
        ``answered_in_submission_id`` is handed back only while it names a
        live submission ``completed`` or ``delivered``; otherwise it is empty,
        and the reply unanswered.
        """
        ...

    async def unanswered_student_replies(
        self, *, tenant_id: uuid.UUID, submission_ids: Collection[uuid.UUID]
    ) -> list[CommentRecord]:
        """The student's replies on these submissions no review has answered.

        No mark, or a mark that names no live submission ``completed`` or
        ``delivered``. Each reply once, oldest first across the submissions,
        judged or not; no submissions, no replies. Not one being answered at
        once, nor a question about the work as a whole (M-74).
        """
        ...

    async def admitted_objections(
        self, scope: ThreadScope, *, excluding: uuid.UUID
    ) -> list[CommentRecord]:
        """The objections the Mentor owned were right, not checked since (M-74).

        No attempt sent after that answer has been checked, ``excluding`` — the
        submission that asks — left out; oldest first.
        """
        ...

    async def mark_screened(
        self, *, tenant_id: uuid.UUID, comment_id: uuid.UUID, mark: ScreenMark
    ) -> None:
        """Record what the reply screen decided about one student's reply.

        The kind too, when the mark determines one; else it stays as it was.
        """
        ...

    async def answer_replies(
        self,
        *,
        tenant_id: uuid.UUID,
        submission_id: uuid.UUID,
        answers: Sequence[MentorAnswer],
    ) -> None:
        """Keep the Mentor's answers given in the review of ``submission_id``.

        Each under its reply; once per reply and review — an answer given
        again is rewritten in place (task 12a, K4). The reply is not marked
        answered here: the body of the path marks it in the commit that
        stores the review's result (M-47, finding 13).
        """
        ...

    async def mark_answered_by(
        self, *, tenant_id: uuid.UUID, submission_id: uuid.UUID
    ) -> None:
        """Mark each reply the review of ``submission_id`` answered (the store)."""
        ...

    async def answers_in_review(
        self, *, tenant_id: uuid.UUID, submission_id: uuid.UUID
    ) -> list[AnsweredReply]:
        """The answers the review of ``submission_id`` gave, each with its reply.

        In the order of the replies.
        """
        ...


def build_remark_comment_repository(
    session: AsyncSession,
) -> RemarkCommentRepository:
    """The production store of comments over ``session``: K1's table.

    The one place the store is chosen; tests of other modules substitute this
    factory, and the reply screen reaches it through this module so that one
    substitution serves every reader.
    """
    return SqlRemarkCommentRepository(session)


async def current_task_version(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> str | None:
    """The version of the task in force now, as the attempt ledger records one.

    ``AuthoredDocument.content_hash`` — the ledger's version of a text or
    project task (:func:`~course_supporter.homework.attempt_ledger.task_version_of`).
    A test's version is another key, and a test takes no replies
    (:func:`~course_supporter.homework.path_config.validate_path_config`).
    """
    version: str | None = await session.scalar(
        select(AuthoredDocument.content_hash).where(
            AuthoredDocument.id == authored_document_id
        )
    )
    return version


async def pending_replies(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    submission_id: uuid.UUID,
    student_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    task_type: AssignmentType,
    config: PathConfig | None = None,
    comments: RemarkCommentRepository | None = None,
) -> list[CommentRecord]:
    """The replies the submission ``submission_id`` is to answer (module docstring).

    Asked by the submission's state (``path_selection``), by the reply screen
    in the doors, by the rule of the same work (``attempt_dedup``) and by the
    source of the Mentor's answers (``reply_source``) — one definition for
    the four. A type that takes no replies costs nothing:
    the switch is read before any query. ``comments`` defaults to the store
    :func:`build_remark_comment_repository` chooses; ``config`` to the cached
    submission-path file. Three queries at most — the version in force,
    the attempts at it, their replies — and each step that finds nothing
    ends the read.
    """
    if not replies_enabled(task_type, config):
        return []
    version = await current_task_version(session, authored_document_id)
    if version is None:
        return []
    attempts = await HomeworkRepository(session).attempts_at_version(
        tenant_id=tenant_id,
        student_id=student_id,
        authored_document_id=authored_document_id,
        task_version=version,
        excluding=submission_id,
    )
    if not attempts:
        return []
    store = (
        comments if comments is not None else build_remark_comment_repository(session)
    )
    return await store.unanswered_student_replies(
        tenant_id=tenant_id, submission_ids=attempts
    )


async def admitted_objections(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    submission_id: uuid.UUID,
    student_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    task_type: AssignmentType,
    config: PathConfig | None = None,
    comments: RemarkCommentRepository | None = None,
) -> list[CommentRecord]:
    """The objections ``submission_id`` is to be checked by (M-74).

    The student objected, the Mentor answered at once and owned that the remark
    was wrong (``remark_was_wrong``), and no attempt sent since has been checked
    at the version of the task in force. While there is one:

    * the same work sent again is no copy of its review (``attempt_dedup``), and
      its price is a check's (``billing/quotes``);
    * the submission goes the path with replies (``path_selection``), and its
      evaluation reads the objection as it reads a reply (``reply_source``).

    They are not answered again. Asked beside :func:`pending_replies`, on the
    same terms: a type that takes no replies costs no query.
    """
    if not replies_enabled(task_type, config):
        return []
    version = await current_task_version(session, authored_document_id)
    if version is None:
        return []
    store = (
        comments if comments is not None else build_remark_comment_repository(session)
    )
    return await store.admitted_objections(
        ThreadScope(
            tenant_id=tenant_id,
            student_id=student_id,
            authored_document_id=authored_document_id,
            task_version=version,
        ),
        excluding=submission_id,
    )
