"""Repository for HomeworkSubmission CRUD and lifecycle management."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import bindparam, exists, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from course_supporter.security.stage1 import archive_kind_for_filename
from course_supporter.storage.orm import (
    AuthoredDocument,
    HomeworkStatus,
    HomeworkSubmission,
    Job,
    SubmissionCriterionVerdict,
)

logger = structlog.get_logger()

ATTEMPT_STATUSES: frozenset[str] = frozenset(
    {HomeworkStatus.COMPLETED.value, HomeworkStatus.DELIVERED.value}
)
"""The statuses of a revision that got a review: an attempt (task 13, K2).

The same two :meth:`HomeworkRepository.has_reviewed_revision` reads. A refusal
(``rejected``), an off-task submission (``mismatch``), a failure, a hold and a
revision still in flight are not attempts.
"""

# Homework lifecycle, reconciled to the KD15 §1298 vocabulary in sprint-mentor
# T7. The status is the MILESTONE the submission has REACHED (so ``safety_ok`` /
# ``sanity_ok``, not the old in-progress ``safety_check``). Pipeline:
# safety → sanity → review → delivery (task matching was dropped in T1 — the
# submission is anchored to its task, KD15; the cheap sanity gate replaces
# match). Four clean terminals:
#   - ``delivered``  — review delivered to the caller (success);
#   - ``rejected``   — safety violation (kept distinct from ``failed`` so a
#                       safety refusal is never confused with a processing error);
#   - ``mismatch``   — sanity gate judged the submission off-task (high
#                       confidence);
#   - ``failed``     — processing error (re-activate via ``failed → received``).
# Safety runs while the status is still ``received`` (it sets ``safety_ok`` only
# on pass), so ``received`` can go to ``safety_ok`` / ``rejected`` / ``failed``.
# ``awaiting_funds`` (mentor-rebuild task 03) hangs off ``received`` and leads
# back to it: the funds port is asked after the free doors and before the first
# paid call, when the submission has reached no milestone yet, and a top-up
# re-activates it the way ``failed → received`` re-activates a failure. Its
# ``failed`` edge is not decorative — a frozen submission can still be broken by
# something else, and the state machine's rule is that every non-terminal state
# can fail.
# ``awaiting_criteria`` (task 09b) is the second hold, of the same shape: the
# evaluation stage found no criteria list in force and the path waits for one
# before it pays for anything; a continuation takes it back through
# ``received``.
# The new path (mentor-rebuild task 03) adds two edges OUT of ``received`` and
# changes none. It walks a stage list it deliberately cannot read — the body
# knows names, not meanings (architectural invariant 2) — so it never writes the
# ``safety_ok`` / ``sanity_ok`` milestones, which say WHICH gate was passed. A
# stage that ends the submission therefore ends it from ``received``, and a path
# that runs out of stages reaches review from ``received``. Nothing is lost on
# the surface: all four in-flight statuses are one state to the student ("being
# checked"), and the finer progress lives in the run's checkpoint.
HOMEWORK_TRANSITIONS: dict[str, set[str]] = {
    "received": {
        "safety_ok",
        "rejected",
        "failed",
        "awaiting_funds",
        "awaiting_criteria",
        # New path only: a stage decided the submission is off-task …
        "mismatch",
        # … or every stage passed and the review may be written.
        "reviewing",
    },
    "awaiting_funds": {"received", "failed"},
    "awaiting_criteria": {"received", "failed"},
    "safety_ok": {"sanity_ok", "mismatch", "failed"},
    "sanity_ok": {"reviewing", "failed"},
    "reviewing": {"completed", "failed"},
    "completed": {"delivered", "failed"},
    "delivered": set(),
    "rejected": set(),
    "mismatch": set(),
    "failed": {"received"},
}


class HomeworkRepository:
    """Repository for homework submission operations.

    Handles CRUD, status transitions, and result storage.
    Tenant isolation is enforced at the API layer.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        course_node_id: uuid.UUID,
        node_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        file_url: str,
        file_type: str,
        original_filename: str | None = None,
        webhook_url: str | None = None,
        file_hash: str | None = None,
        response_language: str | None = None,
        student_note: str | None = None,
        delivery_mode: str = "webhook",
        base_id: uuid.UUID | None = None,
        price_cap_units: int | None = None,
        copy_of_submission_id: uuid.UUID | None = None,
    ) -> HomeworkSubmission:
        """Create a new homework submission.

        Args:
            tenant_id: Owning tenant UUID.
            student_id: FK to the student record.
            course_node_id: Root CourseNode (the course).
            node_id: Specific course node the submission targets.
            authored_document_id: FK to the AuthoredDocument (task) the
                submission answers — the single submission↔task anchor (KD15).
            file_url: S3/B2 path to the uploaded file.
            file_type: MIME type of the uploaded file.
            original_filename: Original filename from the upload.
            webhook_url: Per-submission webhook URL override.
            file_hash: SHA-256 hex digest of the uploaded file.
            response_language: Requested ISO 639-1 language for review.
            student_note: D7-local free-text note the student attached to this
                submission (steers the Mentor review of this attempt).
            delivery_mode: ``'webhook'`` (mode-1, default) or ``'in_app'``
                (mode-2 portal session submission; Phase 6 T2, KD17).
            base_id: FK → the ProjectBase version this project submission was
                echo-matched against (KD18 P3), resolved at submit-time. ``None``
                for single-file / non-project / no-base project submissions. The
                worker-time snapshot columns are set later via
                :meth:`store_snapshot`.
            price_cap_units: The price the doors took the work at, the most
                its student is charged (``billing/charging.py``); ``None`` —
                no such bound.
            copy_of_submission_id: The attempt whose review the doors decided
                to give again (``homework/attempt_dedup.py``); ``None`` — the
                run decides.

        Returns:
            The newly created HomeworkSubmission.
        """
        submission = HomeworkSubmission(
            tenant_id=tenant_id,
            student_id=student_id,
            course_node_id=course_node_id,
            node_id=node_id,
            authored_document_id=authored_document_id,
            file_url=file_url,
            file_type=file_type,
            original_filename=original_filename,
            webhook_url=webhook_url,
            file_hash=file_hash,
            response_language=response_language,
            student_note=student_note,
            delivery_mode=delivery_mode,
            base_id=base_id,
            price_cap_units=price_cap_units,
            copy_of_submission_id=copy_of_submission_id,
        )
        self._session.add(submission)
        await self._session.flush()
        return submission

    async def find_duplicate(
        self,
        *,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        file_hash: str,
    ) -> HomeworkSubmission | None:
        """Find a completed submission with the same file hash.

        Keyed on the task anchor: an existing submission from the same
        student, for the same task (``authored_document_id``), with an
        identical file hash that already has a terminal result (completed
        or delivered). This catches a genuine re-submit of the same file
        without constraining attempts — different file content for the
        same task is a new attempt and is allowed (D2).

        Args:
            student_id: Student UUID.
            authored_document_id: Task anchor UUID (the AuthoredDocument).
            file_hash: SHA-256 hex digest to match.

        Returns:
            The existing submission if found, None otherwise.
        """
        stmt = (
            select(HomeworkSubmission)
            .where(
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.file_hash == file_hash,
                HomeworkSubmission.status.in_({"completed", "delivered"}),
            )
            .order_by(HomeworkSubmission.created_at.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def has_reviewed_revision(
        self,
        *,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
    ) -> bool:
        """Has this student already had a review for this task?

        The question the rebuilt Mentor asks to tell a repeat submission from a
        first one (mentor-rebuild task 03). "Already had a review" means a
        revision that reached ``completed`` or ``delivered`` — the same two
        statuses :meth:`find_duplicate` calls a terminal result, for the same
        reason: those are the states in which a review was actually written.

        The task anchor is ``authored_document_id`` and nothing else. A new
        version of the task's text does NOT make the next submission a first one
        again: the student has seen a review of their work on this task, and
        that is what the path branches on.

        Everything that did not reach a review — ``rejected``, ``mismatch``,
        ``failed``, ``awaiting_funds``, anything still in flight — leaves the
        next submission a first one, so a student whose work was refused at the
        door meets the classifier again.

        A soft-deleted revision does NOT count. The path would otherwise skip
        the classifier on the strength of a review that is no longer there, and
        every other liveness question in the system — the execution seam's
        skip-if-dead, the curated read-path queries — reads ``deleted_at IS
        NULL`` the same way (KD3).

        Shape and cost follow :meth:`find_duplicate` minus its hash predicate
        and plus that filter, and it runs at the same point of the submission,
        so this adds one indexed lookup to a path that already pays for one.
        (:meth:`find_duplicate` itself has no soft-delete filter. Whether a
        deleted submission should keep blocking an identical re-upload is a
        question about deduplication, not about this one, and it is not changed
        here.)
        """
        stmt = (
            select(HomeworkSubmission.id)
            .where(
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.status.in_({"completed", "delivered"}),
                HomeworkSubmission.deleted_at.is_(None),
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def attempts_before(
        self,
        *,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        excluding: uuid.UUID,
    ) -> tuple[int, uuid.UUID | None, str | None]:
        """The student's attempts at the task so far (task 13, K2).

        An attempt is a live revision that got a review — the two statuses
        :meth:`has_reviewed_revision` reads, with its soft-delete filter — and
        ``excluding`` is the revision asking. Returns how many there are, and
        the latest one's id and recorded ``task_version`` (``None, None`` when
        there is none). "Latest" is by submission time, the id breaking a tie.
        """
        live_attempts = (
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.authored_document_id == authored_document_id,
            HomeworkSubmission.status.in_(ATTEMPT_STATUSES),
            HomeworkSubmission.deleted_at.is_(None),
            HomeworkSubmission.id != excluding,
        )
        count = await self._session.scalar(
            select(func.count()).select_from(HomeworkSubmission).where(*live_attempts)
        )
        latest = (
            await self._session.execute(
                select(HomeworkSubmission.id, HomeworkSubmission.task_version)
                .where(*live_attempts)
                .order_by(
                    HomeworkSubmission.created_at.desc(),
                    HomeworkSubmission.id.desc(),
                )
                .limit(1)
            )
        ).one_or_none()
        if latest is None:
            return int(count or 0), None, None
        return int(count or 0), latest.id, latest.task_version

    async def attempts_at_version(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        task_version: str,
        excluding: uuid.UUID,
    ) -> list[uuid.UUID]:
        """The student's attempts at the task read against ``task_version``.

        The attempts :meth:`attempts_before` counts — live revisions that got
        a review, ``excluding`` the one asking — whose recorded
        ``task_version`` is this one, within ``tenant_id``; an attempt with no
        recorded version is none of them. Oldest first, by the order
        :meth:`attempts_before` reads the latest by (task 12a, K3: the
        attempts whose replies a submission answers).
        """
        rows = await self._session.scalars(
            select(HomeworkSubmission.id)
            .where(
                HomeworkSubmission.tenant_id == tenant_id,
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.status.in_(ATTEMPT_STATUSES),
                HomeworkSubmission.deleted_at.is_(None),
                HomeworkSubmission.id != excluding,
                HomeworkSubmission.task_version == task_version,
            )
            .order_by(HomeworkSubmission.created_at, HomeworkSubmission.id)
        )
        return list(rows)

    async def latest_unchanged_attempt(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        excluding: uuid.UUID,
        fingerprint: str,
        task_version: str,
        criteria_list: tuple[str, uuid.UUID] | None,
        evaluator_version: str,
        review_language: str | None = None,
    ) -> HomeworkSubmission | None:
        """The latest earlier attempt of the same work, judged alike (task 13, K3).

        Among the attempts :meth:`attempts_before` counts — live revisions that
        got a review, ``excluding`` the one asking — the latest, by the same
        order, whose recorded ``fingerprint`` and ``task_version`` are these,
        which carries a number and a review, whose receipt names this
        ``evaluator_version`` (a receipt without one — every review before the
        evaluator's version — never matches),
        and — when ``criteria_list`` is a list's address (``criteria_layer``,
        ``criteria_source_id``) — whose verdicts were judged against that list.
        ``None`` for ``criteria_list`` means the type is judged against no
        list; the key is then the rest alone. Read through the partial index
        ``ix_homework_submissions_attempt_fingerprint``.

        ``review_language`` — the ISO 639-3 code the asking submission's review
        is written in (operator's decision of 2026-11-23, V-6): only an attempt
        whose stored review is written in it qualifies, and it is a condition
        of the choice, not a check on the latest attempt — the latest in the
        same language wins. ``None`` puts no condition on the language; the
        two readers of this rule — the dedup and the price of a work not yet
        sent (``billing/quotes.py``) — both ask in a language, the same one
        (:func:`~course_supporter.homework.review_language.review_language_of`).
        """
        conditions = [
            HomeworkSubmission.tenant_id == tenant_id,
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.authored_document_id == authored_document_id,
            HomeworkSubmission.fingerprint == fingerprint,
            HomeworkSubmission.status.in_(ATTEMPT_STATUSES),
            HomeworkSubmission.deleted_at.is_(None),
            HomeworkSubmission.id != excluding,
            HomeworkSubmission.task_version == task_version,
            HomeworkSubmission.attempt_no.is_not(None),
            HomeworkSubmission.review_result.is_not(None),
            HomeworkSubmission.attempt_receipt["evaluator_version"].astext
            == evaluator_version,
        ]
        if criteria_list is not None:
            layer, source_id = criteria_list
            conditions.append(
                exists().where(
                    SubmissionCriterionVerdict.submission_id == HomeworkSubmission.id,
                    SubmissionCriterionVerdict.tenant_id == tenant_id,
                    SubmissionCriterionVerdict.criteria_layer == layer,
                    SubmissionCriterionVerdict.criteria_source_id == source_id,
                )
            )
        if review_language is not None:
            conditions.append(
                HomeworkSubmission.review_result["language"].astext == review_language
            )
        stmt = (
            select(HomeworkSubmission)
            .where(*conditions)
            .order_by(
                HomeworkSubmission.created_at.desc(), HomeworkSubmission.id.desc()
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def fingerprint_of_file(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        file_hash: str,
        archive_kind: str | None,
        base_id: uuid.UUID | None,
    ) -> str | None:
        """The fingerprint of the student's latest reviewed attempt with this file.

        For the price of a project before it is sent (``billing/quotes.py``):
        the same bytes (``file_hash``) read as the same kind of archive
        (``archive_kind``) on the same version of the base (``base_id``,
        ``None`` — no base) are the same work, so its fingerprint is known
        without opening the archive. The kind is asked of the attempt's file
        name by the function the project's doors read it by
        (:func:`~course_supporter.security.stage1.archive_kind_for_filename`):
        one file can be a zip of one project and a tar.gz of another. Attempts
        as in :meth:`latest_unchanged_attempt`: the student's own, live,
        reviewed; one whose fingerprint was not recorded is passed over, as the
        dedup passes it. ``None`` — no such attempt.
        """
        stmt = (
            select(HomeworkSubmission.fingerprint, HomeworkSubmission.original_filename)
            .where(
                HomeworkSubmission.tenant_id == tenant_id,
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.file_hash == file_hash,
                HomeworkSubmission.base_id == base_id,
                HomeworkSubmission.fingerprint.is_not(None),
                HomeworkSubmission.status.in_(ATTEMPT_STATUSES),
                HomeworkSubmission.deleted_at.is_(None),
                HomeworkSubmission.review_result.is_not(None),
            )
            .order_by(
                HomeworkSubmission.created_at.desc(), HomeworkSubmission.id.desc()
            )
        )
        for fingerprint, name in await self._session.execute(stmt):
            if archive_kind_for_filename(name or "") == archive_kind:
                return str(fingerprint)
        return None

    async def store_dedup_of(
        self,
        submission_id: uuid.UUID,
        *,
        dedup_of: int,
        evaluator_version: str,
        receipt: dict[str, Any],
    ) -> None:
        """Add ``dedup_of`` to the revision's attempt receipt (task 13, K3).

        ``receipt`` is the receipt as the ledger wrote it; the number of the
        attempt whose review was repeated joins it, with the version of the
        evaluator that wrote that review — the copy's own. No status
        transition.
        """
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(
                attempt_receipt={
                    **receipt,
                    "dedup_of": dedup_of,
                    "evaluator_version": evaluator_version,
                }
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_evaluator_version(
        self, submission_id: uuid.UUID, *, evaluator_version: str | None
    ) -> None:
        """Add the evaluator's version to the revision's attempt receipt (task 13).

        Written with the review the evaluator wrote. A revision with no receipt
        (the ledger did not write one) is left as it is: without a fingerprint
        it is the source of no copy anyway. No status transition.
        """
        stmt = (
            update(HomeworkSubmission)
            .where(
                HomeworkSubmission.id == submission_id,
                HomeworkSubmission.attempt_receipt.is_not(None),
            )
            .values(
                attempt_receipt=HomeworkSubmission.attempt_receipt.op("||")(
                    bindparam(
                        "evaluator_version_entry",
                        {"evaluator_version": evaluator_version},
                        type_=JSONB,
                    )
                )
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_paid_elsewhere(
        self, submission_id: uuid.UUID, *, source_id: uuid.UUID
    ) -> None:
        """Name in the receipt the submission under which this work was paid for.

        The review stands and is charged nothing
        (``homework.attempt_dedup.PAID_ELSEWHERE_RECEIPT_KEY``). A revision with
        no receipt has no fingerprint to find such a submission by. No status
        transition.
        """
        stmt = (
            update(HomeworkSubmission)
            .where(
                HomeworkSubmission.id == submission_id,
                HomeworkSubmission.attempt_receipt.is_not(None),
            )
            .values(
                attempt_receipt=HomeworkSubmission.attempt_receipt.op("||")(
                    bindparam(
                        "paid_elsewhere_entry",
                        {"paid_elsewhere": str(source_id)},
                        type_=JSONB,
                    )
                )
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_attempt_memory(
        self, submission_id: uuid.UUID, *, memory: dict[str, Any]
    ) -> None:
        """Record whether the evaluation saw the earlier attempt (DD-SP-DP).

        Merges ``{"memory": memory}`` into ``attempt_receipt`` when a receipt
        exists (``attempt_receipt IS NOT NULL``); leaves the row untouched
        otherwise. No status transition.
        """
        stmt = (
            update(HomeworkSubmission)
            .where(
                HomeworkSubmission.id == submission_id,
                HomeworkSubmission.attempt_receipt.is_not(None),
            )
            .values(
                attempt_receipt=HomeworkSubmission.attempt_receipt.op("||")(
                    bindparam(
                        "memory_entry",
                        {"memory": memory},
                        type_=JSONB,
                    )
                )
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_attempt(
        self,
        submission_id: uuid.UUID,
        *,
        attempt_no: int,
        previous_submission_id: uuid.UUID | None,
        task_version: str | None,
        fingerprint: str,
        attempt_receipt: dict[str, Any],
    ) -> bool:
        """Write the attempt ledger of a revision once (task 13, K2).

        A single UPDATE guarded by ``attempt_no IS NULL``: a revision the
        doors open again — a continuation, a retry — keeps the record of the
        first opening. No status transition. Returns whether it wrote.
        """
        stmt = (
            update(HomeworkSubmission)
            .where(
                HomeworkSubmission.id == submission_id,
                HomeworkSubmission.attempt_no.is_(None),
            )
            .values(
                attempt_no=attempt_no,
                previous_submission_id=previous_submission_id,
                task_version=task_version,
                fingerprint=fingerprint,
                attempt_receipt=attempt_receipt,
            )
        )
        result: CursorResult[Any] = await self._session.execute(stmt)  # type: ignore[assignment]
        await self._session.flush()
        return bool(result.rowcount)

    async def get_by_id(self, submission_id: uuid.UUID) -> HomeworkSubmission | None:
        """Get a submission by primary key."""
        return await self._session.get(HomeworkSubmission, submission_id)

    async def turn_of(
        self, submission_id: uuid.UUID
    ) -> tuple[uuid.UUID, uuid.UUID, str | None] | None:
        """The student, the task and the task's type, or ``None`` when gone.

        What the order of a submission's job depends on: whose turn it takes
        (``homework.student_turn``) and where in the queue it stands
        (``enqueue.dispatch_homework``).
        """
        row = (
            await self._session.execute(
                select(
                    HomeworkSubmission.student_id,
                    HomeworkSubmission.authored_document_id,
                    AuthoredDocument.task_type,
                )
                .join(
                    AuthoredDocument,
                    AuthoredDocument.id == HomeworkSubmission.authored_document_id,
                )
                .where(HomeworkSubmission.id == submission_id)
            )
        ).one_or_none()
        return None if row is None else (row[0], row[1], row[2])

    async def get_by_id_for_tenant(
        self,
        submission_id: uuid.UUID,
        tenant_id: uuid.UUID,
    ) -> HomeworkSubmission | None:
        """Get a submission by ID with tenant isolation."""
        stmt = select(HomeworkSubmission).where(
            HomeworkSubmission.id == submission_id,
            HomeworkSubmission.tenant_id == tenant_id,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_for_student(
        self,
        student_id: uuid.UUID,
        *,
        course_node_id: uuid.UUID | None = None,
    ) -> list[HomeworkSubmission]:
        """Get submissions for a student, optionally filtered by course.

        Args:
            student_id: Student UUID.
            course_node_id: Optional filter by course root node.
        """
        stmt = (
            select(HomeworkSubmission)
            .where(HomeworkSubmission.student_id == student_id)
            .order_by(HomeworkSubmission.created_at.desc())
        )
        if course_node_id is not None:
            stmt = stmt.where(HomeworkSubmission.course_node_id == course_node_id)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_active_submissions_in_course(
        self,
        student_id: uuid.UUID,
        course_root_id: uuid.UUID,
    ) -> list[HomeworkSubmission]:
        """List a student's ACTIVE submissions across a whole course (read-path).

        Course-scoped (``course_node_id`` is the course ROOT, KD15) and
        ownership-scoped, EXCLUDING soft-deleted rows (Q7 — a soft-deleted
        attempt is invisible to the student). Powers the materials-tree overlay:
        one query per course, grouped by ``authored_document_id`` in Python (no
        N+1, Phase 6 T4a c2). Newest-first so the first row in each group is the
        latest attempt.

        Deliberately distinct from the soft-delete-AGNOSTIC
        :meth:`get_for_student` (shared with the Mentor review-graph history
        reconciliation, ``review_graph.py``), which is left untouched — the
        ``active`` in the name flags the ``deleted_at`` filter that the curated
        read-path requires but the review path must not (Q1).
        """
        stmt = (
            select(HomeworkSubmission)
            .where(
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.course_node_id == course_root_id,
                HomeworkSubmission.deleted_at.is_(None),
            )
            .order_by(HomeworkSubmission.created_at.desc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_for_student_and_task(
        self,
        student_id: uuid.UUID,
        authored_document_id: uuid.UUID,
    ) -> list[HomeworkSubmission]:
        """List a student's attempts on one task, newest first (read-path).

        Ownership-scoped (``student_id``) and task-scoped
        (``authored_document_id``, the KD15 anchor), excluding soft-deleted
        rows (Q7: a soft-deleted submission is invisible to the student). The
        portal read-path lists attempts per task; mode-1's :meth:`get_for_student`
        is course-scoped and is left untouched.
        """
        stmt = (
            select(HomeworkSubmission)
            .where(
                HomeworkSubmission.student_id == student_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.deleted_at.is_(None),
            )
            .order_by(HomeworkSubmission.created_at.desc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def held_for_criteria(
        self, *, tenant_id: uuid.UUID, authored_document_id: uuid.UUID
    ) -> list[HomeworkSubmission]:
        """The live revisions of a task waiting for its criteria list, oldest first.

        The status says it — ``awaiting_criteria`` — so the question is one
        indexed read, not a walk over every job's checkpoint. Oldest first: the
        continuations are queued in the order the students sent their work.
        """
        stmt = (
            select(HomeworkSubmission)
            .where(
                HomeworkSubmission.tenant_id == tenant_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.status == "awaiting_criteria",
                HomeworkSubmission.deleted_at.is_(None),
            )
            .order_by(HomeworkSubmission.created_at, HomeworkSubmission.id)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def count_held_for_criteria(
        self, *, tenant_id: uuid.UUID, authored_document_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """How many revisions :meth:`held_for_criteria` finds for each task.

        A task nobody waits for is absent. One query for a whole tree, none
        without ids.
        """
        if not authored_document_ids:
            return {}
        stmt = (
            select(HomeworkSubmission.authored_document_id, func.count())
            .where(
                HomeworkSubmission.tenant_id == tenant_id,
                HomeworkSubmission.authored_document_id.in_(authored_document_ids),
                HomeworkSubmission.status == "awaiting_criteria",
                HomeworkSubmission.deleted_at.is_(None),
            )
            .group_by(HomeworkSubmission.authored_document_id)
        )
        return dict((await self._session.execute(stmt)).tuples().all())

    async def count_reviewed_by(
        self,
        *,
        tenant_id: uuid.UUID,
        authored_document_id: uuid.UUID,
        criteria_layer: str,
        criteria_source_id: uuid.UUID,
    ) -> int:
        """How many live revisions of the task got a review by this list (M-67).

        The list is named as a verdict names it: its layer and its row.
        """
        judged_by_it = exists().where(
            SubmissionCriterionVerdict.submission_id == HomeworkSubmission.id,
            SubmissionCriterionVerdict.tenant_id == tenant_id,
            SubmissionCriterionVerdict.criteria_layer == criteria_layer,
            SubmissionCriterionVerdict.criteria_source_id == criteria_source_id,
        )
        count = await self._session.scalar(
            select(func.count())
            .select_from(HomeworkSubmission)
            .where(
                HomeworkSubmission.tenant_id == tenant_id,
                HomeworkSubmission.authored_document_id == authored_document_id,
                HomeworkSubmission.status.in_(ATTEMPT_STATUSES),
                HomeworkSubmission.deleted_at.is_(None),
                judged_by_it,
            )
        )
        return count or 0

    async def get_owned(
        self,
        submission_id: uuid.UUID,
        student_id: uuid.UUID,
    ) -> HomeworkSubmission | None:
        """Get a non-deleted submission owned by this student (read-path detail).

        Ownership-only authorization (Q1): a student reads only their own
        submissions, regardless of current enrollment (own history survives an
        un-enrollment). A soft-deleted submission is not returned (Q7 — the
        route maps the None to a generic 404).
        """
        stmt = select(HomeworkSubmission).where(
            HomeworkSubmission.id == submission_id,
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_for_author(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        submission_id: uuid.UUID,
    ) -> HomeworkSubmission | None:
        """A live submission of this student of this tenant, for the author.

        The author's read of one work: bounded by the tenant AND by the student
        the route names, so a submission of another student of the same tenant,
        or of another tenant, or a soft-deleted one, is ``None`` — the route
        answers all of them with one 404.
        """
        stmt = select(HomeworkSubmission).where(
            HomeworkSubmission.id == submission_id,
            HomeworkSubmission.tenant_id == tenant_id,
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_for_author(
        self,
        *,
        tenant_id: uuid.UUID,
        student_id: uuid.UUID,
        course_node_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[list[HomeworkSubmission], int]:
        """A page of a student's live submissions, newest first, and the total.

        Bounded by the tenant and the student; soft-deleted rows are left out
        of both the page and the total. ``course_node_id`` (the course root)
        narrows both. The page leaves out the columns a list never shows —
        the rendered review, the sanity trace and the project manifest — so a
        page of a hundred does not carry a hundred reviews it will not read.
        """
        conditions = [
            HomeworkSubmission.tenant_id == tenant_id,
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.deleted_at.is_(None),
        ]
        if course_node_id is not None:
            conditions.append(HomeworkSubmission.course_node_id == course_node_id)
        total = await self._session.scalar(
            select(func.count()).select_from(HomeworkSubmission).where(*conditions)
        )
        stmt = (
            select(HomeworkSubmission)
            .where(*conditions)
            .options(
                defer(HomeworkSubmission.review_markdown),
                defer(HomeworkSubmission.sanity_result),
                defer(HomeworkSubmission.snapshot_manifest),
            )
            .order_by(
                HomeworkSubmission.created_at.desc(), HomeworkSubmission.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all()), int(total or 0)

    async def completion_times(
        self, job_ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, datetime]:
        """When each of the jobs finished its work, for the jobs that did.

        One read for a page. Only a job that ended ``complete`` has a time
        that means "the run that wrote the review ended": a failed, cancelled
        or obsolete job's ``completed_at`` is the time of its termination.
        """
        ids = set(job_ids)
        if not ids:
            return {}
        stmt = select(Job.id, Job.completed_at).where(
            Job.id.in_(ids),
            Job.status == "complete",
            Job.completed_at.is_not(None),
        )
        result = await self._session.execute(stmt)
        return {
            row.id: row.completed_at for row in result if row.completed_at is not None
        }

    async def update_status(
        self,
        submission_id: uuid.UUID,
        status: str,
        *,
        error_message: str | None = None,
        now: datetime | None = None,
    ) -> HomeworkSubmission:
        """Transition submission to a new status with validation.

        Args:
            submission_id: Submission to update.
            status: Target status.
            error_message: Error description (for failed/rejected).
            now: Override for current time (testing).

        Raises:
            ValueError: If submission not found or transition invalid.
        """
        # Compute valid source statuses for the target atomically
        valid_sources = [
            src for src, targets in HOMEWORK_TRANSITIONS.items() if status in targets
        ]

        now = now or datetime.now(UTC)
        values: dict[str, object] = {"status": status}

        if error_message is not None:
            values["error_message"] = error_message

        if status == "delivered":
            values["webhook_delivered_at"] = now

        # Atomic UPDATE: only transitions from a valid source status
        stmt = (
            update(HomeworkSubmission)
            .where(
                HomeworkSubmission.id == submission_id,
                HomeworkSubmission.status.in_(valid_sources),
            )
            .values(**values)
        )
        result: CursorResult[Any] = await self._session.execute(stmt)  # type: ignore[assignment]
        await self._session.flush()

        if result.rowcount == 0:
            # Distinguish "not found" from "invalid transition"
            existing = await self.get_by_id(submission_id)
            if existing is None:
                msg = f"HomeworkSubmission {submission_id} not found"
                raise ValueError(msg)
            allowed = HOMEWORK_TRANSITIONS.get(existing.status, set())
            msg = (
                f"Invalid homework status transition: "
                f"'{existing.status}' → '{status}'. "
                f"Allowed: {allowed or 'none (terminal state)'}"
            )
            raise ValueError(msg)

        updated = await self.get_by_id(submission_id)
        if updated is None:
            msg = f"HomeworkSubmission {submission_id} disappeared after update"
            raise RuntimeError(msg)
        return updated

    async def store_safety_result(
        self,
        submission_id: uuid.UUID,
        result: dict[str, Any],
    ) -> None:
        """Store safety check result."""
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(safety_result=result)
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_sanity_result(
        self,
        submission_id: uuid.UUID,
        result: dict[str, Any],
    ) -> None:
        """Store the sanity gate result (sprint-mentor T7, KD15).

        Mirrors :meth:`store_safety_result` — a single-column UPDATE of the
        ``sanity_result`` JSONB ({verdict, confidence, reason}). Decoupled from
        the status transition so the result is persisted before the gate
        decision is acted on (the worker stores, then routes to ``mismatch``
        or ``sanity_ok``).
        """
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(sanity_result=result)
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_review_result(
        self,
        submission_id: uuid.UUID,
        *,
        result: dict[str, Any],
        review_markdown: str,
        score: int | None = None,
    ) -> None:
        """Store Mentor review result, rendered Markdown, and the score.

        The score is written in the SAME UPDATE as ``review_result`` so the
        typed ``score`` column and the ``denoised_score`` inside the JSONB
        never drift (D1 / KD15). ``score`` defaults to ``None`` (left
        unchanged) for the placeholder path; the T6 graph always passes it.
        """
        values: dict[str, Any] = {
            "review_result": result,
            "review_markdown": review_markdown,
        }
        if score is not None:
            values["score"] = score
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(**values)
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def store_snapshot(
        self,
        submission_id: uuid.UUID,
        *,
        snapshot_key: str,
        snapshot_hash: str,
        snapshot_manifest: dict[str, Any],
    ) -> None:
        """Persist the project submission's normalized snapshot (KD18 P3).

        Sets the three worker-time snapshot columns (``base_id`` is written at
        submit-time by :meth:`create`). Mirror of :meth:`store_safety_result` /
        :meth:`store_review_result` — a single UPDATE, no status transition. The
        manifest arrives already JSONB-serialized (via
        ``normalizer.manifest_to_jsonb``); this method only writes. Called once
        by the delta-submit worker before the safety stage (Commit 5).
        """
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(
                snapshot_key=snapshot_key,
                snapshot_hash=snapshot_hash,
                snapshot_manifest=snapshot_manifest,
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def set_job_id(
        self,
        submission_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> None:
        """Link submission to a background job."""
        stmt = (
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(job_id=job_id)
        )
        await self._session.execute(stmt)
        await self._session.flush()
