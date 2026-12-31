"""Delete a student's account at the student's request (Б-2, terms 1.2).

What is erased, what is kept (step 1 of Б-2, ``README.md`` beside this file):

* **Sign-in and person** — the login becomes ``deleted-<student id>``, the
  password hash one that matches no password, the e-mail addresses go, the
  one-use tokens and the self-enrollment requests carrying an address the
  student CONFIRMED are deleted (a request under another address may be
  another person's), the credential is switched off; on the student row the
  caller's ``external_id`` becomes ``deleted-<student id>`` and the name,
  metadata and standing preferences go. A portal session is a stateless token
  checked against the credential and ``students.deleted_at`` on every request
  (``api/deps.py``), so it stops working with the commit; nothing to erase.
* **Personal, outside the work** — the comment on a submission and its own
  webhook address, the student's replies to remarks and their copies in later
  reviews (:mod:`.reply_texts`), the free text of feedback; the NAME of the
  submitted file (owner's decisions of 25.11, option A, and of 26.11):
  ``original_filename`` becomes ``submission.<extension>``, and every other
  place that names the old file — the verdicts' ``quote_file``, the review's
  positions and text, the call register's errors, the job rows — has the old
  name replaced by the new one (:mod:`.file_names`). An object stored under
  the name (before #777) is copied to
  ``…/<submission>/submission.<extension>`` byte for byte, ``file_url``
  follows it and the old key is deleted after the commit; a key of today,
  ``upload.<extension>``, carries no name and stays, and so does the key that
  is also the project's snapshot. The recorded input and output of the calls
  made for the submissions can repeat the student's comment and replies:
  both become :data:`DELETED_TEXT`. So do the texts that can repeat them
  besides (:data:`_TRACE_TEXTS`): the error texts of the submissions and of
  their jobs, and the reasons the safety and sanity checks gave. A submission
  the run itself ends keeps the platform's reason for that.
* **The work** — the file's bytes, test answers, reviews, verdicts, quotes,
  explanations — stays, tied to the student row, which is now a
  marker without personal data (``deleted_at`` set); of them only the old file
  name and the student's replies, where a review repeats them, are replaced.
  Submission rows keep counting for the author's statistics and for billing.
* **Legal evidence** — consents and the billing audit log (opaque ids only)
  are not touched. The student's billing accounts are closed and anonymized
  by :func:`.billing.accounts.anonymize_student_accounts` in the same
  transaction; unused units are not refunded here (the command's dry run shows
  what a refund through the payment provider would be).
* **Enrollments** — deleted, as an author's unbind deletes them.
* **Openings** — which materials the student opened, and when first: deleted.

Held submissions — waiting, with no job in flight — are ended by the run
itself; work under way, another active reserve or a checkout opened in the last
24 hours refuses it (:mod:`.holds`).

The database part is one transaction; the copies of the renamed files are
made, and checked by SHA-256 against the original, before it commits — a copy
that fails or differs aborts everything. A run that failed asks the database,
under the student's lock, whether the student is deleted before it deletes
those copies (:func:`_undo_copies`): the connection can drop during a COMMIT
that went through, and another run can have made the same copies since. After
the commit the old objects and the student's rate-limit counters in Redis are
deleted, with retries; a step that still fails is an ERROR line (submission
ids, never keys) and the caller's non-zero exit. :func:`finish_storage`
repeats the storage step for an already deleted student.
"""

from __future__ import annotations

import asyncio
import hashlib
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from redis.exceptions import RedisError
from sqlalchemy import and_, case, delete, func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.upload_validation import file_extension
from course_supporter.auth.rate_limits import counter_key
from course_supporter.billing.accounts import anonymize_student_accounts
from course_supporter.billing.journal import lock_account, positions
from course_supporter.billing.kinds import (
    AccountKind,
    ActionKind,
    BatchSource,
    ReservationState,
    RuleScope,
)
from course_supporter.billing.refunds import refund_amount
from course_supporter.cost_estimate.shadow import review_key
from course_supporter.homework.submission_core import (
    ALLOWED_HOMEWORK_EXTENSIONS,
    TEST_ANSWERS_FILENAME,
    homework_upload_key,
)
from course_supporter.remark_kinds import COMMENT_MAX_CHARS, CommentAuthor
from course_supporter.storage.orm import (
    ActionCostEstimate,
    BillingAccount,
    BillingPaymentRule,
    BillingReservation,
    BillingTestBatch,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    MaterialOpening,
    PortalSignup,
    RemarkComment,
    Student,
    StudentCredential,
    StudentCredentialToken,
    StudentEnrollment,
    StudentFeedback,
    SubmissionCourseLinkCandidates,
    SubmissionCriterionVerdict,
    SubmissionExplanation,
    Tenant,
)
from course_supporter.storage.reply_answer_jobs import about_submission
from course_supporter.student_deletion.file_names import NameReplacer, name_replacer
from course_supporter.student_deletion.holds import (
    FINISHED_STATUSES,
    IdleSubmissions,
    cancel_idle,
    fresh,
    idle_submissions,
    open_checkouts,
)
from course_supporter.student_deletion.leftovers import find_leftovers
from course_supporter.student_deletion.reply_texts import blank_replies

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger(__name__)

DELETED_TEXT: Final = "[deleted at the student's request]"
"""What the student's own texts become where a text is required (a reply)."""

NEUTRAL_STEM: Final = "submission"
"""The stem of a renamed submission file: ``submission.<extension>``."""

PLATFORM_NAMES: Final = frozenset(
    {TEST_ANSWERS_FILENAME}
    | {
        PurePosixPath(homework_upload_key("t", "s", f"x{extension}")).name
        for extension in (*ALLOWED_HOMEWORK_EXTENSIONS, ".tar.gz", "")
    }
)
"""The names the platform itself stores files under: ``upload.<extension>``
and a test's ``answers.json``. They say nothing about the student and can
stand in anyone's text, so they are neither renamed nor replaced."""

UNUSABLE_PASSWORD_HASH: Final = "!deleted"  # noqa: S105 - a marker, no secret
"""Not an argon2 hash: :func:`.auth.student_passwords.verify_password` answers
False for every password."""

EMAIL_COUNTERS: Final = ("login_by_email_email",)
"""Rate-limit counters keyed by an e-mail (``api/routes/portal_join.py``)."""

STUDENT_COUNTERS: Final = ("join_course_student",)
"""Rate-limit counters keyed by the student id (``api/routes/portal_join.py``)."""

RETRY_DELAYS_S: tuple[float, ...] = (1.0, 3.0, 9.0)
"""Pauses between the attempts of an after-commit step (len + 1 attempts)."""

NO_SUCH_OBJECT: Final = frozenset({"NoSuchKey", "404"})
"""The storage's answers that say the object is not there. Another 404,
``NoSuchBucket``, is a wrong setting and says nothing about the object."""

_DELETED: Final = "deleted"
"""``PlaceCount.fields`` of a place whose rows are deleted."""


COPIES_LOCK_TIMEOUT: Final = "10s"
"""How long one look at the student's row waits for another transaction."""


class DeletionRefusedError(Exception):
    """The deletion is refused; nothing was written. The message says why and
    names no person."""


class CommitStateUnknownError(Exception):
    """The commit failed and the database cannot be asked whether it went
    through. Both copies of every file are kept."""


@dataclass(slots=True)
class RunProgress:
    """How far a run got, for a caller that has to explain an exception."""

    committed: bool = False
    """The student is deleted; what failed is a step after the commit."""


# ── Results ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PlaceCount:
    """How many rows of one place change (or would change)."""

    place: str
    fields: str
    """The fields written, comma-separated, or ``deleted``."""
    rows: int
    unit: str = "row(s)"
    """What ``rows`` counts: rows, or occurrences of the old file name."""


@dataclass(frozen=True, slots=True)
class BatchRefund:
    """One valid batch of the student's: its unused units and what returning
    them through the payment provider would be (decision 4 of Б-2)."""

    batch_id: uuid.UUID
    account_id: uuid.UUID
    kind: str
    """``purchase``; ``gift`` (an administrator's credit, no money paid);
    ``test`` (marked as a test purchase). Only a purchase is refunded."""
    units: int
    unused: int
    """Free units: neither spent, reserved nor held for a refund."""
    held: int
    amount_paid_minor: int | None
    currency: str | None
    refund_minor: int
    """amount paid x unused / units, rounded down; 0 for a gift or a test."""


@dataclass(slots=True)
class DeletionReport:
    """What a run did, or (dry) would do."""

    tenant_id: uuid.UUID
    student_id: uuid.UUID
    dry_run: bool
    places: list[PlaceCount]
    unfinished_submissions: int
    active_reserves: int
    batches: list[BatchRefund]
    same_email_elsewhere: list[tuple[uuid.UUID, uuid.UUID]]
    """(student id, tenant id) of live students elsewhere whose confirmed
    e-mail is one of this student's."""
    held_submissions: int = 0
    """Held submissions the run ends, their reserves released."""
    stuck_submissions: int = 0
    """The same for those stuck in an intermediate status."""
    checkouts: list[datetime] = field(default_factory=list)
    """When each checkout that no purchase answered was opened."""
    fresh_checkouts: int = 0
    """Those a payment may still arrive for: the real run refuses."""
    unconfirmed_signups: int = 0
    """Pending signup requests under an address of the student's that they
    never confirmed: left as they are."""
    missing_files: list[uuid.UUID] = field(default_factory=list)
    """Submissions whose file the storage does not have: nothing was copied,
    ``file_url`` names the neutral key all the same. Known after a real run."""
    redis_checked: bool = True
    failed_steps: list[str] = field(default_factory=list)
    """After-commit steps that failed after every retry: ``storage``, ``redis``."""

    def rows(self, place: str) -> int:
        """Rows of ``place`` (0 when it is not in the report)."""
        return sum(p.rows for p in self.places if p.place == place)


@dataclass(frozen=True, slots=True)
class StorageCleanup:
    """What :func:`finish_storage` removed, and where it failed."""

    removed: int
    failed_submission_ids: list[uuid.UUID]
    missing_submission_ids: list[uuid.UUID] = field(default_factory=list)
    """Submissions whose own file is not in the storage: their old objects
    were kept, since one of them may be the only copy of the work."""


@dataclass(frozen=True, slots=True)
class _Rename:
    submission_id: uuid.UUID
    old_key: str
    new_key: str
    """``old_key`` itself when the key carries no name: the object stays."""
    old_names: frozenset[str]
    """The file's old names: the original, its last part, the old key's one."""
    new_name: str

    @property
    def moves(self) -> bool:
        return self.new_key != self.old_key


@dataclass(frozen=True, slots=True)
class _Place:
    place: str
    fields: str
    model: Any
    where: tuple[Any, ...]
    values: dict[Any, Any] | None
    """None — the rows are deleted."""


@dataclass(frozen=True, slots=True)
class _NameChange:
    """One row whose texts name the old file or can repeat the student's words:
    its new values, how many occurrences of the name each column had, and which
    columns of :data:`_TRACE_TEXTS` are blanked."""

    model: Any
    row_id: uuid.UUID
    values: dict[Any, Any]
    occurrences: dict[str, int]
    replies: int = 0
    blanked: frozenset[Any] = frozenset()


@dataclass(frozen=True, slots=True)
class _NameTarget:
    """A table whose text and JSON columns can name the submitted file, and
    how its rows of the student's are found."""

    model: Any
    columns: tuple[Any, ...]
    scope: Callable[[list[uuid.UUID], list[uuid.UUID]], tuple[Any, ...]]
    """(submission ids, job ids) → the WHERE of the student's rows."""


_NAME_TARGETS: Final = (
    _NameTarget(
        HomeworkSubmission,
        (
            HomeworkSubmission.review_result,
            HomeworkSubmission.review_markdown,
            HomeworkSubmission.sanity_result,
            HomeworkSubmission.safety_result,
            HomeworkSubmission.attempt_receipt,
            HomeworkSubmission.error_message,
        ),
        lambda subs, _: (HomeworkSubmission.id.in_(subs),),
    ),
    _NameTarget(
        SubmissionCriterionVerdict,
        (
            SubmissionCriterionVerdict.quote_file,
            SubmissionCriterionVerdict.quote,
            SubmissionCriterionVerdict.missing,
        ),
        lambda subs, _: (SubmissionCriterionVerdict.submission_id.in_(subs),),
    ),
    _NameTarget(
        SubmissionExplanation,
        (SubmissionExplanation.body,),
        lambda subs, _: (SubmissionExplanation.submission_id.in_(subs),),
    ),
    _NameTarget(
        SubmissionCourseLinkCandidates,
        (SubmissionCourseLinkCandidates.body,),
        lambda subs, _: (SubmissionCourseLinkCandidates.submission_id.in_(subs),),
    ),
    _NameTarget(
        RemarkComment,
        (RemarkComment.body,),
        # The student's own replies become DELETED_TEXT (a place of its own).
        lambda subs, _: (
            RemarkComment.submission_id.in_(subs),
            RemarkComment.author == CommentAuthor.MENTOR.value,
        ),
    ),
    _NameTarget(
        Job,
        (Job.input_params, Job.result_data, Job.stage_progress, Job.error_message),
        lambda _, jobs: (Job.id.in_(jobs),),
    ),
    _NameTarget(
        ExternalServiceCall,
        # The recorded input and output are blanked whole (_places).
        (ExternalServiceCall.error_message,),
        lambda _, jobs: (ExternalServiceCall.job_id.in_(jobs),),
    ),
    _NameTarget(
        ActionCostEstimate,
        (ActionCostEstimate.inputs, ActionCostEstimate.breakdown),
        lambda subs, _: (ActionCostEstimate.submission_id.in_(subs),),
    ),
)
"""Every place, besides the stored file and ``file_url`` / ``original_filename``,
where the old file name can stand (addendum 1, step 3 of the inventory). Not
``snapshot_manifest``: its paths are files inside the archive, the work's."""

_TRACE_TEXTS: Final[dict[Any, str | None]] = {
    HomeworkSubmission.error_message: None,
    HomeworkSubmission.safety_result: "reasoning",
    HomeworkSubmission.sanity_result: "reason",
    Job.error_message: None,
}
"""The texts of the internal traces that can repeat the student's words: an
error text carries the values of the statement that failed, and a check gives
its reason in the model's words. A column with None becomes
:data:`DELETED_TEXT` whole; in a JSON column only the named key does, so the
verdicts, codes and numbers stay. Each column is one of
:data:`_NAME_TARGETS`, which finds the rows."""


@dataclass(slots=True)
class _Context:
    tenant_id: uuid.UUID
    student: Student
    places: list[_Place]
    renames: list[_Rename]
    name_changes: list[_NameChange]
    account_ids: list[uuid.UUID]
    student_rules: int
    idle: IdleSubmissions
    unfinished: int
    reserves: int
    checkouts: list[datetime]
    unconfirmed_signups: int
    batches: list[BatchRefund]
    same_email_elsewhere: list[tuple[uuid.UUID, uuid.UUID]]
    redis_keys: list[str]

    @property
    def moves(self) -> list[_Rename]:
        """The renames whose stored object moves to a new key."""
        return [r for r in self.renames if r.moves]


# ── The file name ──────────────────────────────────────────────────────


def neutral_name(original: str) -> str:
    """``submission`` + the original's extension when the upload door accepts
    it (``.tar.gz`` whole); an unknown extension is dropped (it could be a
    word of the name)."""
    if original.lower().endswith(".tar.gz"):
        return f"{NEUTRAL_STEM}.tar.gz"
    extension = file_extension(original)
    if extension in ALLOWED_HOMEWORK_EXTENSIONS:
        return NEUTRAL_STEM + extension
    return NEUTRAL_STEM


def neutral_key(key: str, original_filename: str | None) -> tuple[str, str] | None:
    """The neutral key and name for a submission's stored file, or None when
    the key carries no name of the student's.

    A key from before #777, ``homework/<tenant>/<id>/<the file's name>``,
    becomes ``homework/<tenant>/<id>/submission.<extension>``. A key under one
    of :data:`PLATFORM_NAMES` is neutral already and stays.
    """
    name = PurePosixPath(key).name
    new_name = neutral_name(original_filename or name)
    parts = key.split("/", 3)
    in_folder = len(parts) == 4 and parts[0] == "homework"
    if (parts[3] if in_folder else name) in PLATFORM_NAMES:
        return None
    if in_folder:
        new_key = "/".join([*parts[:3], new_name])
    else:
        new_key = str(PurePosixPath(key).parent / new_name)
    if new_key == key:
        return None
    return new_key, new_name


# ── Checks ─────────────────────────────────────────────────────────────


def check_reason(reason: str) -> str:
    """The reason, stripped; refused when empty or when it holds an address."""
    stripped = reason.strip()
    if not stripped:
        raise DeletionRefusedError("the reason is empty")
    if "@" in stripped:
        raise DeletionRefusedError(
            "the reason holds '@': write the ground (a ticket number), "
            "not an e-mail address"
        )
    return stripped


async def resolve_tenant(session: AsyncSession, value: str) -> uuid.UUID:
    """The tenant's id from its id or its name."""
    try:
        return uuid.UUID(value)
    except ValueError:
        pass
    tenant_id = (
        await session.execute(select(Tenant.id).where(Tenant.name == value))
    ).scalar_one_or_none()
    if tenant_id is None:
        raise DeletionRefusedError(f"tenant {value!r} not found")
    return tenant_id


async def _load_student(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID,
    *,
    lock: bool,
) -> Student:
    student = await session.get(Student, student_id, with_for_update=lock)
    if student is None:
        raise DeletionRefusedError(f"student {student_id} not found")
    if student.tenant_id != tenant_id:
        raise DeletionRefusedError(
            f"student {student_id} belongs to another tenant, not {tenant_id}"
        )
    return student


async def _submissions(
    session: AsyncSession, student_id: uuid.UUID
) -> list[HomeworkSubmission]:
    return list(
        (
            await session.execute(
                select(HomeworkSubmission)
                .where(HomeworkSubmission.student_id == student_id)
                .order_by(HomeworkSubmission.created_at, HomeworkSubmission.id)
            )
        ).scalars()
    )


async def _refuse_deleted(
    session: AsyncSession, s3: S3Client, student: Student
) -> None:
    """Refuse a student already deleted, saying whether the storage step of
    that deletion is still to be finished."""
    if student.deleted_at is None:
        return
    found = await find_leftovers(s3, await _submissions(session, student.id))
    if found.stale or found.file_missing:
        storage = (
            f"; {len(found.stale)} old object(s) are left in the storage"
            + (
                f", and {len(found.file_missing)} submission(s) miss their file"
                if found.file_missing
                else ""
            )
            + ": run finish-storage"
        )
    elif found.unread:
        storage = "; the storage could not be checked: run finish-storage"
    else:
        storage = ""
    raise DeletionRefusedError(
        f"student {student.id} already deleted at "
        f"{student.deleted_at.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC; "
        f"nothing changed{storage}"
    )


# ── What would change ──────────────────────────────────────────────────


async def _count(session: AsyncSession, place: _Place) -> int:
    stmt = select(func.count()).select_from(place.model).where(*place.where)
    return int((await session.execute(stmt)).scalar_one())


def _addresses(values: Sequence[str | None]) -> set[str]:
    """Every address as stored and lower-cased (a counter's subject is the
    address as typed; the stored ones are already lower-cased)."""
    found: set[str] = set()
    for value in values:
        if value:
            found |= {value, value.lower()}
    return found


async def _batches(
    session: AsyncSession, account_ids: list[uuid.UUID], now: datetime
) -> list[BatchRefund]:
    found: list[BatchRefund] = []
    for account_id in account_ids:
        valid = [p for p in await positions(session, account_id) if p.valid(now)]
        ids = [p.batch.id for p in valid]
        marked = set(
            (
                await session.execute(
                    select(BillingTestBatch.batch_id).where(
                        BillingTestBatch.batch_id.in_(ids)
                    )
                )
            ).scalars()
        )
        for p in valid:
            batch = p.batch
            unused = max(p.free, 0)
            if batch.id in marked:
                kind, refund = "test", 0
            elif batch.source != BatchSource.PURCHASE.value or (
                batch.amount_paid_minor is None
            ):
                kind, refund = "gift", 0
            else:
                kind = "purchase"
                refund = refund_amount(batch, unused) if unused > 0 else 0
            found.append(
                BatchRefund(
                    batch_id=batch.id,
                    account_id=account_id,
                    kind=kind,
                    units=batch.units,
                    unused=unused,
                    held=p.held,
                    amount_paid_minor=batch.amount_paid_minor,
                    currency=batch.currency,
                    refund_minor=refund,
                )
            )
    return found


async def _scalar_count(session: AsyncSession, *where: Any) -> int:
    return int((await session.execute(select(func.count()).where(*where))).scalar_one())


async def _addresses_of(
    session: AsyncSession, student_id: uuid.UUID
) -> tuple[set[str], set[str]]:
    """The student's e-mail addresses: all (as stored and lower-cased), and
    the confirmed ones (lower-cased) — the recovery address once confirmed and
    the address of the signup the student came from."""
    credential = (
        await session.execute(
            select(StudentCredential).where(StudentCredential.student_id == student_id)
        )
    ).scalar_one_or_none()
    signup_emails = list(
        (
            await session.execute(
                select(PortalSignup.email).where(PortalSignup.student_id == student_id)
            )
        ).scalars()
    )
    recovery = credential.recovery_email if credential is not None else None
    confirmed = {e.lower() for e in signup_emails}
    if recovery and credential is not None and credential.recovery_email_confirmed_at:
        confirmed.add(recovery.lower())
    return _addresses([recovery, *signup_emails]), confirmed


async def _same_email_elsewhere(
    session: AsyncSession, tenant_id: uuid.UUID, confirmed: set[str]
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    if not confirmed:
        return []
    rows = await session.execute(
        select(StudentCredential.student_id, StudentCredential.tenant_id)
        .join(Student, Student.id == StudentCredential.student_id)
        .where(
            func.lower(StudentCredential.recovery_email).in_(sorted(confirmed)),
            StudentCredential.recovery_email_confirmed_at.isnot(None),
            StudentCredential.tenant_id != tenant_id,
            Student.deleted_at.is_(None),
        )
        .order_by(StudentCredential.tenant_id, StudentCredential.student_id)
    )
    return [(s, t) for s, t in rows.tuples()]


def _renames(s3: S3Client, submissions: list[HomeworkSubmission]) -> list[_Rename]:
    renames: list[_Rename] = []
    snapshots = {s.snapshot_key for s in submissions}
    for submission in submissions:
        if submission.deleted_at is not None:
            # Only a cascade from the student or the tenant soft-deletes a
            # submission; under a live student it is an inconsistency, and the
            # soft-delete trigger would refuse the scrub.
            raise DeletionRefusedError(
                f"submission {submission.id} is soft-deleted under a live "
                "student; nothing changed"
            )
        key = s3.extract_key(submission.file_url)
        if key is None:
            raise DeletionRefusedError(
                f"submission {submission.id}: its file is not in this storage; "
                "nothing changed"
            )
        original = submission.original_filename
        stored = PurePosixPath(key).name
        new_name = neutral_name(original or stored)
        # Before #777 an archive named ``snapshot.zip`` had the key of its own
        # snapshot; it names nobody, and the snapshot has to stay.
        renamed = None if key in snapshots else neutral_key(key, original)
        old_names = {original, PurePosixPath(original).name} if original else set()
        if renamed is not None:
            old_names.add(stored)
        old_names -= {new_name, *PLATFORM_NAMES}
        if renamed is None and not old_names:
            continue
        renames.append(
            _Rename(
                submission_id=submission.id,
                old_key=key,
                new_key=key if renamed is None else renamed[0],
                old_names=frozenset(old_names),
                new_name=new_name,
            )
        )
    return renames


def _pending_signups(tenant_id: uuid.UUID, addresses: set[str]) -> tuple[Any, ...]:
    """The WHERE of the tenant's pending signup requests under ``addresses``."""
    return (
        PortalSignup.tenant_id == tenant_id,
        PortalSignup.confirmed_at.is_(None),
        PortalSignup.email.in_(sorted(addresses)),
    )


def _places(
    tenant_id: uuid.UUID,
    sid: uuid.UUID,
    confirmed: set[str],
    job_ids: list[uuid.UUID],
    now: datetime,
) -> list[_Place]:
    """Every row-level change, in the order it is written: the login before its
    tokens, the lock order of ``StudentCredentialRepository`` (the other way
    round a recovery link used meanwhile deadlocks with the run); the student
    row last, since the soft-delete trigger freezes it once ``deleted_at`` is
    set."""
    marker = f"deleted-{sid}"
    signups_of = or_(
        PortalSignup.student_id == sid, and_(*_pending_signups(tenant_id, confirmed))
    )
    call_texts = (ExternalServiceCall.input_text, ExternalServiceCall.output_text)
    credential_ids = select(StudentCredential.id).where(
        StudentCredential.student_id == sid
    )
    return [
        _Place(
            "student_credentials",
            "login, password_hash, is_active, recovery_email, "
            "recovery_email_confirmed_at",
            StudentCredential,
            (StudentCredential.student_id == sid,),
            {
                StudentCredential.login: marker,
                StudentCredential.password_hash: UNUSABLE_PASSWORD_HASH,
                StudentCredential.is_active: False,
                StudentCredential.recovery_email: None,
                StudentCredential.recovery_email_confirmed_at: None,
            },
        ),
        _Place(
            "student_credential_tokens",
            _DELETED,
            StudentCredentialToken,
            (StudentCredentialToken.credential_id.in_(credential_ids),),
            None,
        ),
        _Place("portal_signups", _DELETED, PortalSignup, (signups_of,), None),
        _Place(
            "student_enrollments",
            _DELETED,
            StudentEnrollment,
            (StudentEnrollment.student_id == sid,),
            None,
        ),
        _Place(
            "material_openings",
            _DELETED,
            MaterialOpening,
            (MaterialOpening.student_id == sid,),
            None,
        ),
        _Place(
            "homework_submissions",
            "student_note, webhook_url",
            HomeworkSubmission,
            (
                HomeworkSubmission.student_id == sid,
                or_(
                    HomeworkSubmission.student_note.isnot(None),
                    HomeworkSubmission.webhook_url.isnot(None),
                ),
            ),
            # The caller's address may name the student, and finished work is
            # not delivered again.
            {
                HomeworkSubmission.student_note: None,
                HomeworkSubmission.webhook_url: None,
            },
        ),
        _Place(
            "remark_comments",
            "body (the student's replies)",
            RemarkComment,
            (
                RemarkComment.student_id == sid,
                RemarkComment.author == CommentAuthor.STUDENT.value,
                RemarkComment.body != DELETED_TEXT,
            ),
            {RemarkComment.body: DELETED_TEXT},
        ),
        _Place(
            "student_feedback",
            "text",
            StudentFeedback,
            (StudentFeedback.student_id == sid, StudentFeedback.text.isnot(None)),
            {StudentFeedback.text: None},
        ),
        _Place(
            "external_service_calls",
            "input_text, output_text",
            ExternalServiceCall,
            (
                ExternalServiceCall.job_id.in_(job_ids),
                or_(*(column.isnot(None) for column in call_texts)),
            ),
            {c: case((c.isnot(None), DELETED_TEXT)) for c in call_texts},
        ),
        _Place(
            "students",
            "external_id, display_name, metadata, mentor_preferences, deleted_at",
            Student,
            (Student.id == sid,),
            {
                Student.external_id: marker,
                Student.display_name: None,
                Student.metadata_: None,
                Student.mentor_preferences: None,
                Student.deleted_at: now,
            },
        ),
    ]


async def _gather(
    session: AsyncSession,
    s3: S3Client,
    tenant_id: uuid.UUID,
    student: Student,
    now: datetime,
    *,
    idle: IdleSubmissions,
    lock: bool,
) -> _Context:
    """Everything the run writes, and what the dry run reports, read once.

    ``idle`` — the idle submissions, already ended in a real run; they and
    their reserves refuse nothing. ``lock`` holds the student's accounts until
    the transaction ends, so that none of their units or checkouts changes
    meanwhile. A checkout the provider is being asked for right now has no row
    yet and is not seen; it waits for this lock and is then refused
    (``billing.payments.checkout.start_checkout``).
    """
    sid = student.id
    addresses, confirmed = await _addresses_of(session, sid)
    submissions = await _submissions(session, sid)
    renames = _renames(s3, submissions)
    account_ids = list(
        (
            await session.execute(
                select(BillingAccount.id)
                .where(
                    BillingAccount.kind == AccountKind.STUDENT.value,
                    BillingAccount.student_id == sid,
                    BillingAccount.anonymized_at.is_(None),
                )
                .order_by(BillingAccount.id)
            )
        ).scalars()
    )
    if lock:
        for account_id in account_ids:
            await lock_account(session, account_id)
    idle_ids = idle.ids
    idle_keys = [review_key(submission_id) for submission_id in idle_ids]
    return _Context(
        tenant_id=tenant_id,
        student=student,
        places=_places(
            tenant_id,
            sid,
            confirmed,
            await _student_job_ids(session, submissions),
            now,
        ),
        renames=renames,
        name_changes=await _scan_names(session, submissions, renames, idle_ids),
        account_ids=account_ids,
        student_rules=await _scalar_count(
            session,
            BillingPaymentRule.active.is_(True),
            BillingPaymentRule.scope == RuleScope.STUDENT.value,
            BillingPaymentRule.student_id == sid,
        ),
        idle=idle,
        unfinished=sum(
            1
            for s in submissions
            if s.status not in FINISHED_STATUSES and s.id not in idle_ids
        ),
        reserves=await _scalar_count(
            session,
            BillingReservation.account_id.in_(account_ids),
            BillingReservation.state == ReservationState.ACTIVE.value,
            or_(
                BillingReservation.action_kind != ActionKind.REVIEW.value,
                BillingReservation.action_key.not_in(idle_keys),
            ),
        ),
        checkouts=await open_checkouts(session, account_ids),
        unconfirmed_signups=await _scalar_count(
            session,
            *_pending_signups(tenant_id, {a.lower() for a in addresses} - confirmed),
        ),
        batches=await _batches(session, account_ids, now),
        same_email_elsewhere=await _same_email_elsewhere(session, tenant_id, confirmed),
        redis_keys=[
            counter_key(name, address)
            for name in EMAIL_COUNTERS
            for address in sorted(addresses)
        ]
        + [counter_key(name, str(sid)) for name in STUDENT_COUNTERS],
    )


async def _student_job_ids(
    session: AsyncSession, submissions: list[HomeworkSubmission]
) -> list[uuid.UUID]:
    """The jobs of the student's submissions: by the typed subject, the answers
    to the replies on their reviews among them (M-74), and the job each
    submission names."""
    ids = [s.id for s in submissions]
    by_subject = (
        await session.execute(
            select(Job.id)
            .join(HomeworkSubmission, about_submission())
            .where(HomeworkSubmission.id.in_(ids))
        )
    ).scalars()
    named = {s.job_id for s in submissions if s.job_id is not None}
    return sorted(set(by_subject) | named)


def _project_files(submission: HomeworkSubmission) -> set[str]:
    """The files inside the submission's project archive, by path and by bare
    name, in the form the archive's reader gives them (NFKC)."""
    manifest = submission.snapshot_manifest or {}
    paths = [
        PurePosixPath(entry["path"])
        for part in ("included", "excluded")
        for entry in manifest.get(part) or ()
    ]
    return {str(path) for path in paths} | {path.name for path in paths}


def _by_names(
    submissions: list[HomeworkSubmission], renames: list[_Rename]
) -> list[tuple[NameReplacer, list[HomeworkSubmission]]]:
    """The submissions, grouped by the old names replaced in their rows.

    All the student's old names, since a later review may name an earlier
    attempt's file — but in a project's rows not another submission's name
    that is also a file of the project: there ``main.py`` is the work.
    """
    mapping = {old: r.new_name for r in renames for old in r.old_names}
    own = {r.submission_id: r.old_names for r in renames}
    groups: dict[frozenset[str], list[HomeworkSubmission]] = {}
    for submission in submissions:
        files = _project_files(submission)
        names = frozenset(
            old
            for old in mapping
            if old in own.get(submission.id, ())
            or unicodedata.normalize("NFKC", old) not in files
        )
        groups.setdefault(names, []).append(submission)
    return [
        (name_replacer({old: mapping[old] for old in names}), group)
        for names, group in groups.items()
    ]


async def _scan_names(
    session: AsyncSession,
    submissions: list[HomeworkSubmission],
    renames: list[_Rename],
    cancelled: list[uuid.UUID],
) -> list[_NameChange]:
    """Every row of the student's that names an old file, repeats their replies
    or has a text of :data:`_TRACE_TEXTS`, with its new values.

    ``cancelled`` — the submissions the run ends: their error text is the
    platform's own reason for that, and stays.
    """
    changes: list[_NameChange] = []
    for replacer, group in _by_names(submissions, renames):
        subs = [s.id for s in group]
        jobs = await _student_job_ids(session, group)
        for target in _NAME_TARGETS:
            rows = await session.execute(
                select(target.model.id, *target.columns).where(
                    *target.scope(subs, jobs)
                )
            )
            for row in rows.tuples():
                change = _name_change(target, row, replacer, cancelled)
                if change is not None:
                    changes.append(change)
    named_jobs = [c.row_id for c in changes if c.model is Job]
    if named_jobs and await _scalar_count(
        session, Job.id.in_(named_jobs), Job.deleted_at.isnot(None)
    ):
        # The soft-delete trigger would refuse the rewrite.
        raise DeletionRefusedError(
            "a soft-deleted job of the student's submissions names the file "
            "or holds an error text; nothing changed"
        )
    return changes


def _blank_traces(values: dict[Any, Any], *, keep_error: bool) -> dict[Any, Any]:
    """The new values of the columns of :data:`_TRACE_TEXTS` among ``values``
    that still hold a text; ``keep_error`` leaves the error text as it is."""
    blanked: dict[Any, Any] = {}
    for column, value in values.items():
        if value is None or column not in _TRACE_TEXTS:
            continue
        key = _TRACE_TEXTS[column]
        if key is None:
            if not keep_error and value != DELETED_TEXT:
                blanked[column] = DELETED_TEXT
        elif isinstance(value, dict) and value.get(key) not in (None, DELETED_TEXT):
            blanked[column] = {**value, key: DELETED_TEXT}
    return blanked


def _name_change(
    target: _NameTarget,
    row: tuple[Any, ...],
    replacer: NameReplacer,
    cancelled: Collection[uuid.UUID] = (),
) -> _NameChange | None:
    """The new values of one row of ``target``, or None when nothing changes:
    the student's words blanked first, then the old file name replaced."""
    row_id, *stored = row
    values = dict(zip(target.columns, stored, strict=True))
    new_values: dict[Any, Any] = {}
    occurrences: dict[str, int] = {}
    replies = 0
    if target.model is HomeworkSubmission:
        review, markdown = (
            HomeworkSubmission.review_result,
            HomeworkSubmission.review_markdown,
        )
        # Before the names: the review holds the reply as the student wrote it.
        blanked, text_, replies = blank_replies(
            values[review], values[markdown], DELETED_TEXT
        )
        if replies:
            new_values = {review: blanked, markdown: text_}
            values |= new_values
    # Before the names too: a blanked text has no name left to replace.
    traces = _blank_traces(
        values,
        keep_error=target.model is HomeworkSubmission and row_id in cancelled,
    )
    new_values |= traces
    values |= traces
    for column, value in values.items():
        if value is None:
            continue
        rewritten, found = replacer.value(value)
        if found:
            if column is RemarkComment.body:
                # The new name can be longer than the old one.
                rewritten = rewritten[:COMMENT_MAX_CHARS]
            new_values[column] = rewritten
            occurrences[column.key] = found
    if not new_values:
        return None
    return _NameChange(
        target.model, row_id, new_values, occurrences, replies, frozenset(traces)
    )


def _name_places(changes: list[_NameChange]) -> list[PlaceCount]:
    """Occurrences of the old file name by table and column, in target order."""
    totals: dict[tuple[str, str], int] = {}
    for target in _NAME_TARGETS:
        for column in target.columns:
            totals[(target.model.__tablename__, column.key)] = 0
    for change in changes:
        for column, found in change.occurrences.items():
            totals[(change.model.__tablename__, column)] += found
    return [
        PlaceCount(table, f"{column}: old file name replaced", n, "occurrence(s)")
        for (table, column), n in totals.items()
        if n
    ]


def _trace_places(changes: list[_NameChange]) -> list[PlaceCount]:
    """Rows whose text of the traces is blanked, by table and column; a column
    with none is left out."""
    places: list[PlaceCount] = []
    for column, key in _TRACE_TEXTS.items():
        rows = sum(1 for change in changes if column in change.blanked)
        if rows:
            name = column.key if key is None else f"{column.key}.{key}"
            table = column.class_.__tablename__
            places.append(PlaceCount(table, f"{name} (text blanked)", rows))
    return places


def _report_places(
    counted: list[tuple[_Place, int]],
    *,
    renames: list[_Rename],
    name_changes: list[_NameChange],
    objects: int,
    accounts: int,
    rules: int,
    counters: int,
    cancelled: int,
) -> list[PlaceCount]:
    places = [
        PlaceCount(
            "homework_submissions", "status, error_message (cancelled)", cancelled
        ),
        *(PlaceCount(p.place, p.fields, n) for p, n in counted),
    ]
    moved = sum(1 for r in renames if r.moves)
    at = next(i for i, p in enumerate(places) if p.place == "students")
    places[at:at] = [
        PlaceCount(
            "homework_submissions",
            "review_result, review_markdown (the student's replies)",
            sum(1 for c in name_changes if c.replies),
        ),
        PlaceCount("homework_submissions", "original_filename", len(renames)),
        PlaceCount("homework_submissions", "file_url (file renamed)", moved),
        *_trace_places(name_changes),
        *_name_places(name_changes),
    ]
    places += [
        PlaceCount("billing_accounts", "closed and anonymized", accounts),
        PlaceCount("billing_payment_rules", "student rules ended", rules),
        PlaceCount("storage", "objects renamed", objects),
        PlaceCount("redis", "rate-limit counters deleted", counters),
    ]
    return places


# ── Writing ────────────────────────────────────────────────────────────


async def _write(
    session: AsyncSession, context: _Context, now: datetime
) -> list[tuple[_Place, int]]:
    written: list[tuple[_Place, int]] = []
    for place in context.places:
        if place.values is None:
            stmt: Any = delete(place.model).where(*place.where)
        else:
            stmt = update(place.model).where(*place.where).values(place.values)
        result: Any = await session.execute(
            stmt.execution_options(synchronize_session=False)
        )
        written.append((place, int(result.rowcount)))
        if place.model is Student:
            await session.refresh(context.student)
    return written


async def _rename_rows(
    session: AsyncSession, s3: S3Client, renames: list[_Rename]
) -> None:
    for rename in renames:
        values = {"original_filename": rename.new_name}
        if rename.moves:
            values["file_url"] = s3.get_object_url(rename.new_key)
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == rename.submission_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )


async def _replace_names(session: AsyncSession, changes: list[_NameChange]) -> None:
    for change in changes:
        result: Any = await session.execute(
            update(change.model)
            .where(change.model.id == change.row_id)
            .values(change.values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # pragma: no cover - the row was read above
            raise DeletionRefusedError(
                f"{change.model.__tablename__} {change.row_id} changed under "
                "the run; nothing changed"
            )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _copy_files(
    s3: S3Client, renames: list[_Rename], copied: list[_Rename]
) -> list[uuid.UUID]:
    """Copy each file to its neutral key and check the copy byte for byte;
    ``copied`` collects what was written, for the caller's undo. The answer is
    the submissions whose file the storage says it does not have: there is
    nothing to copy, and a file lost long ago must not stop the deletion
    (the operator's decision of 24.12, option A)."""
    missing: list[uuid.UUID] = []
    for rename in renames:
        try:
            try:
                await s3.copy_object(rename.old_key, rename.new_key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in NO_SUCH_OBJECT:
                    raise
                missing.append(rename.submission_id)
                continue
            copied.append(rename)
            original = await s3.get_object(rename.old_key, log_key=False)
            copy = await s3.get_object(rename.new_key)
        except (ClientError, BotoCoreError) as exc:
            raise DeletionRefusedError(
                f"submission {rename.submission_id}: its file could not be "
                f"copied ({type(exc).__name__}); nothing changed"
            ) from exc
        if _sha256(copy) != _sha256(original):
            raise DeletionRefusedError(
                f"submission {rename.submission_id}: the copy of its file "
                "differs from the original; nothing changed"
            )
    return missing


async def _retrying(step: str, op: Callable[[], Awaitable[object]]) -> bool:
    """Run ``op`` until it succeeds, at most len(RETRY_DELAYS_S) + 1 times."""
    delays: list[float | None] = [*RETRY_DELAYS_S, None]
    for delay in delays:
        try:
            await op()
        except (
            ClientError,
            BotoCoreError,
            RedisError,
            SQLAlchemyError,
            OSError,
            TimeoutError,
        ) as exc:
            logger.warning(
                "student_deletion_step_retry", step=step, error=type(exc).__name__
            )
            if delay is None:
                return False
            await asyncio.sleep(delay)
        else:
            return True
    return False  # pragma: no cover - the loop always returns


async def _delete_old_objects(s3: S3Client, renames: list[_Rename]) -> list[uuid.UUID]:
    """Delete the old keys; the submissions whose old key stayed."""
    failed: list[uuid.UUID] = []
    for rename in renames:

        async def _delete(key: str = rename.old_key) -> None:
            await s3.delete_object(key, log_key=False)

        if not await _retrying("storage", _delete):
            failed.append(rename.submission_id)
    return failed


async def _undo_copies(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    student_id: uuid.UUID,
    copied: list[_Rename],
) -> bool | None:
    """After a run that raised: delete its copies, unless the student is
    deleted all the same — then ``file_url`` names them. The answer to "is the
    student deleted?", or None when the database cannot be asked; then the
    copies stay (their names are neutral).

    Both under the student's row lock. The failed transaction held it to its
    end, so a commit still on its way is waited for; and no other run can make
    the same copies while these are deleted.
    """
    deleted: bool | None = None

    async def _undo() -> None:
        nonlocal deleted
        deleted = None
        async with session_factory() as session, session.begin():
            await session.execute(
                select(func.set_config("lock_timeout", COPIES_LOCK_TIMEOUT, True))
            )
            found = await session.execute(
                select(Student.deleted_at)
                .where(Student.id == student_id)
                .with_for_update()
            )
            if found.scalar_one() is None:
                for rename in copied:

                    async def _delete(key: str = rename.new_key) -> None:
                        await s3.delete_object(key)

                    await _retrying("storage_undo", _delete)
                deleted = False
            else:
                deleted = True

    return deleted if await _retrying("undo", _undo) else None


# ── The run ────────────────────────────────────────────────────────────


async def delete_student(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    redis: Redis | None,
    *,
    tenant: str,
    student_id: uuid.UUID,
    actor: str,
    reason: str,
    dry_run: bool,
    now: datetime | None = None,
    progress: RunProgress | None = None,
) -> DeletionReport:
    """Delete the student's account (module docstring), or with ``dry_run``
    count what would change and write nothing (a READ ONLY transaction, no
    storage or Redis write). ``progress`` hears that the deletion is
    committed, for a caller that catches what a later step raises.

    Raises:
        DeletionRefusedError: the run is refused; nothing was written.
        CommitStateUnknownError: the connection was lost during the commit
            and the database cannot be asked how it ended.
    """
    progress = progress or RunProgress()
    actor = actor.strip()
    if not actor:
        raise DeletionRefusedError("the actor is empty")
    reason = check_reason(reason)
    now = now or datetime.now(UTC)

    if dry_run:
        return await _dry_run(
            session_factory, s3, redis, tenant=tenant, student_id=student_id, now=now
        )

    copied: list[_Rename] = []
    committing = False
    try:
        async with session_factory() as session, session.begin():
            tenant_id = await resolve_tenant(session, tenant)
            student = await _load_student(session, tenant_id, student_id, lock=True)
            await _refuse_deleted(session, s3, student)
            idle = await idle_submissions(session, student_id, now, lock=True)
            await cancel_idle(session, idle.ids, now)
            context = await _gather(
                session, s3, tenant_id, student, now, idle=idle, lock=True
            )
            _refuse_under_way(context, now)
            written = await _write(session, context, now)
            await _rename_rows(session, s3, context.renames)
            await _replace_names(session, context.name_changes)
            anonymized = await anonymize_student_accounts(
                session, student_id, actor=actor, now=now
            )
            missing = await _copy_files(s3, context.moves, copied)
            committing = True
    except BaseException as exc:
        if not copied and not committing:
            raise
        deleted = await _undo_copies(session_factory, s3, student_id, copied)
        if not committing:
            raise
        logger.error(
            "student_deletion_commit_error",
            student_id=str(student_id),
            error=type(exc).__name__,
            deleted=deleted,
        )
        if deleted is None:
            raise CommitStateUnknownError(
                f"student {student_id}: whether the deletion was committed is not known"
            ) from exc
        progress.committed = deleted
        if not deleted or not isinstance(exc, Exception):
            raise
    progress.committed = True
    # At once: a later step may break, and the ground must be on record.
    logger.info(
        "student_deletion_committed",
        actor=actor,
        reason=reason,
        tenant_id=str(tenant_id),
        student_id=str(student_id),
    )

    report = DeletionReport(
        tenant_id=tenant_id,
        student_id=student_id,
        dry_run=False,
        places=[],
        unfinished_submissions=0,
        active_reserves=0,
        batches=context.batches,
        same_email_elsewhere=context.same_email_elsewhere,
        held_submissions=len(context.idle.held),
        stuck_submissions=len(context.idle.stuck),
        checkouts=context.checkouts,
        unconfirmed_signups=context.unconfirmed_signups,
        missing_files=missing,
    )
    if missing:
        logger.warning(
            "student_deletion_file_not_found",
            student_id=str(student_id),
            submission_ids=[str(i) for i in missing],
        )

    # Not the key of a missing file: should its object come back, it is the
    # only copy of the work.
    failed = await _delete_old_objects(s3, copied)
    if failed:
        report.failed_steps.append("storage")
        logger.error(
            "student_deletion_storage_failed",
            student_id=str(student_id),
            submission_ids=[str(i) for i in failed],
            hint="scripts/student_admin.py finish-storage",
        )
    counters = 0
    if redis is not None and context.redis_keys:

        async def _delete_counters() -> None:
            nonlocal counters
            counters = int(await redis.delete(*context.redis_keys))

        if not await _retrying("redis", _delete_counters):
            report.failed_steps.append("redis")
            logger.error("student_deletion_redis_failed", student_id=str(student_id))
    report.redis_checked = redis is not None

    report.places = _report_places(
        written,
        renames=context.renames,
        name_changes=context.name_changes,
        objects=len(copied),
        accounts=len(anonymized.account_ids),
        rules=len(anonymized.ended_rule_ids),
        counters=counters,
        cancelled=len(context.idle.ids),
    )
    logger.info(
        "student_deleted",
        actor=actor,
        reason=reason,
        tenant_id=str(tenant_id),
        student_id=str(student_id),
        changes={f"{p.place}: {p.fields}": p.rows for p in report.places},
        failed_steps=report.failed_steps,
    )
    return report


def _refuse_under_way(context: _Context, now: datetime) -> None:
    """Refuse while work, or a payment, of the student's is under way."""
    student_id = context.student.id
    if context.unfinished or context.reserves:
        raise DeletionRefusedError(
            f"student {student_id} has {context.unfinished} unfinished "
            f"submission(s) and {context.reserves} active reserve(s); "
            "run again once they have finished (one that no job goes on with is "
            "cancelled by the run an hour after its last change); nothing changed"
        )
    if recent := fresh(context.checkouts, now):
        raise DeletionRefusedError(
            f"student {student_id} opened {len(recent)} checkout(s) in the last "
            "24 hours: a payment may be on its way; wait until it completes or "
            "expires; nothing changed"
        )


async def _dry_run(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    redis: Redis | None,
    *,
    tenant: str,
    student_id: uuid.UUID,
    now: datetime,
) -> DeletionReport:
    async with session_factory() as session, session.begin():
        await session.execute(text("SET TRANSACTION READ ONLY"))
        tenant_id = await resolve_tenant(session, tenant)
        student = await _load_student(session, tenant_id, student_id, lock=False)
        await _refuse_deleted(session, s3, student)
        idle = await idle_submissions(session, student_id, now, lock=False)
        context = await _gather(
            session, s3, tenant_id, student, now, idle=idle, lock=False
        )
        counted = [(p, await _count(session, p)) for p in context.places]
    counters, checked = 0, redis is not None
    if redis is not None and context.redis_keys:
        try:
            counters = int(await redis.exists(*context.redis_keys))
        except (RedisError, OSError, TimeoutError):
            checked = False
    return DeletionReport(
        tenant_id=tenant_id,
        student_id=student_id,
        dry_run=True,
        places=_report_places(
            counted,
            renames=context.renames,
            name_changes=context.name_changes,
            objects=len(context.moves),
            accounts=len(context.account_ids),
            rules=context.student_rules,
            counters=counters,
            cancelled=len(context.idle.ids),
        ),
        unfinished_submissions=context.unfinished,
        active_reserves=context.reserves,
        batches=context.batches,
        same_email_elsewhere=context.same_email_elsewhere,
        held_submissions=len(context.idle.held),
        stuck_submissions=len(context.idle.stuck),
        checkouts=context.checkouts,
        fresh_checkouts=len(fresh(context.checkouts, now)),
        unconfirmed_signups=context.unconfirmed_signups,
        redis_checked=checked,
    )


async def finish_storage(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    *,
    tenant: str,
    student_id: uuid.UUID,
    actor: str,
) -> StorageCleanup:
    """For a DELETED student: delete every object left in a submission's own
    folder besides its file and its project snapshot — an old key a failed
    after-commit step left behind. A folder whose submission's file is missing
    is not touched (:mod:`.leftovers`). Keys are never logged.

    Raises:
        DeletionRefusedError: no such student in the tenant, or not deleted.
    """
    async with session_factory() as session, session.begin():
        await session.execute(text("SET TRANSACTION READ ONLY"))
        tenant_id = await resolve_tenant(session, tenant)
        student = await _load_student(session, tenant_id, student_id, lock=False)
        if student.deleted_at is None:
            raise DeletionRefusedError(
                f"student {student_id} is not deleted; run delete --execute first"
            )
        submissions = await _submissions(session, student_id)
    found = await find_leftovers(s3, submissions)
    removed = 0
    failed = found.unread
    for submission_id, key in found.stale:

        async def _delete(stale: str = key) -> None:
            await s3.delete_object(stale, log_key=False)

        if await _retrying("storage", _delete):
            removed += 1
        elif submission_id not in failed:
            failed.append(submission_id)
    if found.file_missing:
        logger.error(
            "student_deletion_file_missing",
            student_id=str(student_id),
            submission_ids=[str(i) for i in found.file_missing],
        )
    if failed:
        logger.error(
            "student_deletion_storage_failed",
            student_id=str(student_id),
            submission_ids=[str(i) for i in failed],
        )
    logger.info(
        "student_deletion_storage_finished",
        actor=actor,
        student_id=str(student_id),
        removed=removed,
    )
    return StorageCleanup(
        removed=removed,
        failed_submission_ids=failed,
        missing_submission_ids=found.file_missing,
    )
