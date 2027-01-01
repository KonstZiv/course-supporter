"""Prices before an action (BIL-E, part B): what a screen shows, what a route checks.

Purpose:
    The estimate routes and the gates of the submission routes ask the same
    question — what will this action cost its payer, and may it start — and
    get the answer from here. The price is :func:`.charging.price_of`, the one
    function of the threshold; the payer is :func:`.payer.find_payer` — a
    quote is a read and creates no account (BIL-E3): a payer without one reads
    as an empty account. The account comes with the first action that changes
    state (for a review, the start of its run).

    * :func:`review_quote` — a student's review of a task: from the file the
      student is about to send (basis ``file``: the doors read it as the path
      will, nothing is stored) or without one (basis ``typical``: the median
      size of this task's earlier submissions; without them, the configured
      typical size, ``typical_submission.chars`` of
      ``config/cost_estimate.yaml``). 0 for a test, always enough, and 0 for
      the same work again (the fingerprint of the file matches an
      earlier attempt that was reviewed; a project's archive is not unpacked:
      it is known by its bytes and priced by its table of contents,
      :class:`SentArchive`). An author paying under a rule: no
      numbers at all, ``enough`` always — the submission is taken; whether
      its review starts is decided by its run (operator 2026-11-15, 5a, item 1).
    * :func:`review_price` — P of a review whoever pays it, the number behind
      :func:`review_quote` and the continuation of held reviews. When
      anything on the way fails — the choice of the path, the reading of the
      file (a refusal of the doors is not a failure: the route answers it with
      422), the typical size, the estimate, the rate K — the price is the
      ceiling N (basis ``ceiling``, :func:`.charging.ceiling_units`): "no more
      than N", and the fact is charged (BIL-E2, 4a). One WARNING
      ``billing_quote_ceiling`` per failed estimate names the reason, never
      the work.
    * :func:`ceiling_threshold` — what a review priced at its ceiling needs to
      start: the task's typical price, else ``available > 0``; the reserve
      is ``min(N, available)`` (operator 2026-11-15).
    * :func:`author_quote` — an author's processing or task preparation from
      its expected cost; :func:`author_price_quote` — from its price.
    * :func:`accepted_price` — the price a submission is taken at, kept with
      it: from there on the student is charged no more (the rule:
      :mod:`.charging`, "Taken"). :class:`PriceChangedError` — its refusal, when
      the price is above the one the form showed: a route answers it with 409
      ``{"detail": {"code": "price_changed", "details": {"price_units",
      "shown_price_units", "available_units"}}}``.
    * :class:`UnitsRefusedError` — the refusal of an action for want of
      units; a route answers it with 402 in the project's form of a refusal
      with a code: ``{"detail": {"code": "insufficient_units", "details":
      {"price_units", "available_units", "missing_units"}}}``
      (:meth:`UnitsRefusedError.detail_body`).

    ``charging_enabled`` is: charging applies to the payer of this action
    (:func:`.charging.charging_applies` — every payer, or a marked one), AND,
    for a student's review, the path not in test mode; while it is false
    nothing is refused and ``enough`` is true.
"""

from __future__ import annotations

import hashlib
import statistics
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, BinaryIO, Final, Literal

import structlog
from sqlalchemy import Integer, select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.billing import charging
from course_supporter.billing.estimates import CEILING_WARNING, review_e_usd
from course_supporter.billing.kinds import ActionKind
from course_supporter.homework.author_guide import load_author_guide
from course_supporter.homework.path_config import (
    PathConfig,
    PathKey,
    ServedBy,
    get_path_config,
    in_test_mode,
    model_stages,
    path_ceiling_estimate,
)
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    HomeworkSubmission,
)

logger = structlog.get_logger(__name__)

INSUFFICIENT_UNITS: Final = "insufficient_units"
"""The reason code of a refusal for want of units (a screen picks its words)."""

PRICE_CHANGED: Final = "price_changed"
"""The reason code of a refusal of a price higher than the one shown."""

TYPICAL_HISTORY: Final = 20
"""How many of a task's latest review estimates make its typical size."""

Basis = Literal["typical", "file", "ceiling"]
PaidBy = Literal["self", "author"]


@dataclass(frozen=True, slots=True)
class Quote:
    """The answer of an estimate route (and of a gate).

    ``price_units`` is ``None`` for a review the author pays for, and for an
    action whose price cannot be told now.
    """

    price_units: int | None
    available_units: int | None
    enough: bool
    missing_units: int | None
    charging_enabled: bool
    basis: Basis | None = None
    paid_by: PaidBy | None = None
    copy_of: uuid.UUID | None = None
    """The attempt whose review the student is given again: what a price of 0
    promises, kept with the submission (:mod:`.charging`, "Taken")."""


class UnitsRefusedError(Exception):
    """A route refuses an action its payer cannot cover (402)."""

    def __init__(self, quote: Quote, detail: str) -> None:
        super().__init__(detail)
        self.quote = quote
        self.detail = detail

    def detail_body(self) -> dict[str, Any]:
        """The ``detail`` of the 402: the code and the numbers (``{code, details}``,
        as ``api/routes/_author_shared.py`` and ``criteria.py`` refuse)."""
        return {
            "code": INSUFFICIENT_UNITS,
            "details": {
                "price_units": self.quote.price_units,
                "available_units": self.quote.available_units,
                "missing_units": self.quote.missing_units,
            },
        }


class PriceChangedError(Exception):
    """A route refuses an action whose price is above the one shown (409)."""

    def __init__(self, quote: Quote, shown_price_units: int) -> None:
        super().__init__(
            f"the price is {quote.price_units} units, {shown_price_units} were shown"
        )
        self.quote = quote
        self.shown_price_units = shown_price_units

    def detail_body(self) -> dict[str, Any]:
        """The ``detail`` of the 409: the code and the numbers."""
        return {
            "code": PRICE_CHANGED,
            "details": {
                "price_units": self.quote.price_units,
                "shown_price_units": self.shown_price_units,
                "available_units": self.quote.available_units,
            },
        }


def accepted_price(quote: Quote, shown_price_units: int | None) -> int | None:
    """C, the price a work is taken at (:mod:`.charging`): ``quote``'s own.

    ``None`` where the price is not the student's: charging does not apply, or
    the author pays. Raises :class:`PriceChangedError` when it is above
    ``shown_price_units`` — the number the form showed, ``None`` if it named
    none. A shown number above the price is not kept: C is what was counted.
    """
    if not quote.charging_enabled or quote.paid_by != "self":
        return None
    price = quote.price_units
    shown = shown_price_units
    if shown is not None and price is not None and price > shown:
        raise PriceChangedError(quote, shown)
    return price


def require_enough(quote: Quote, what: str) -> None:
    """Raise :class:`UnitsRefusedError` when ``quote`` says no start."""
    if not quote.enough:
        raise UnitsRefusedError(
            quote,
            f"{what}: the price is {quote.price_units} units, "
            f"{quote.available_units} are available",
        )


# ── A student's review ────────────────────────────────────────────────


def typical_submission_chars() -> int:
    """The configured typical size of a student's work (``typical_submission``)."""
    from course_supporter.cost_estimate.settings import get_estimate_settings

    return get_estimate_settings().typical_submission.chars


async def _typical_chars(session: AsyncSession, task_id: uuid.UUID) -> int:
    """The median submission size of the task's latest review estimates; without
    any, the configured typical size (``typical_submission.chars``)."""
    sizes = (
        await session.execute(
            select(ActionCostEstimate.inputs["submission_chars"].astext.cast(Integer))
            .join(
                HomeworkSubmission,
                HomeworkSubmission.id == ActionCostEstimate.submission_id,
            )
            .where(
                ActionCostEstimate.action_kind == ActionKind.REVIEW.value,
                HomeworkSubmission.authored_document_id == task_id,
            )
            .order_by(ActionCostEstimate.created_at.desc())
            .limit(TYPICAL_HISTORY)
        )
    ).scalars()
    known = [size for size in sizes if size is not None]
    return int(statistics.median(known)) if known else typical_submission_chars()


_PIECE: Final = 1024 * 1024
"""How much of an archive is in memory at a time while it is hashed."""


@dataclass(frozen=True, slots=True)
class SentArchive:
    """A project about to be sent, as the price knows it: never unpacked.

    The bytes, the kind of archive they are read as and the base are the same
    work. The stated limit: the same files packed another way are other bytes,
    so the price is the usual one, while the run — it compares the files —
    still makes the copy and charges nothing.
    """

    file_hash: str
    """SHA-256 of the bytes, as ``homework_submissions.file_hash``."""
    kind: str | None
    """The kind of archive the project's doors read a file of this name as
    (``security.stage1.archive_kind_for_filename``): the same bytes may be a zip
    of one project and a tar.gz of another."""
    base_id: uuid.UUID | None
    """The version of the task's base the project is sent on; ``None`` — no base."""
    chars: int
    """How much of it its review will read, at most
    (:func:`~course_supporter.homework.project_submission.listed_project_chars`);
    all a review can read when that is not known: a tar.gz, a broken zip or one
    too large to list."""

    @staticmethod
    def hash_of(file: BinaryIO) -> str:
        """:attr:`file_hash` of a file on the disk, read by pieces."""
        digest = hashlib.sha256()
        file.seek(0)
        while piece := file.read(_PIECE):
            digest.update(piece)
        return digest.hexdigest()


async def _same_work(
    session: AsyncSession,
    *,
    task: AuthoredDocument,
    student_id: uuid.UUID,
    tenant_id: uuid.UUID,
    reading: Any | None,
    archive: SentArchive | None,
    config: PathConfig,
    response_language: str | None,
) -> uuid.UUID | None:
    """The earlier attempt whose review answers this file, if any (task 13, K3).

    The one decision that a work sent at 0 is the same work: the doors keep the
    attempt with the submission, and the run gives its review without deciding
    anything (:mod:`~course_supporter.homework.attempt_dedup`).

    The attempt dedup's own rule — fingerprint, task version, criteria list in
    force, evaluator version, the language of the review (V-6: a copy only
    in the same language) and the student's replies waiting for an answer —
    read for a work not yet stored. The language is the one its review will
    be written in, from the same function as the dedup's
    (:func:`~course_supporter.homework.review_language.review_language_of`)
    over a probe made of the student, the task and ``response_language``, the
    language the form names (``None``: none named). No language at all is no
    copy, and neither is an earlier review the dedup could not read.

    The fingerprint is that of ``reading``; of a project — the one its earlier
    attempt with the same ``archive`` left.

    The replies are the dedup's own read
    (:func:`~course_supporter.homework.remark_comments.pending_replies`), for
    a submission not yet stored; any reply waiting makes the work no copy. The
    dedup goes on to the screen's marks (``beside_the_work``) and still makes
    a copy when every reply is off the topic or hostile; the price does not
    read them: a reply is marked in the doors of the submission it rides
    with, so before that submission its mark may be missing or stale. The
    price thus errs one way only — a submission the marks later turn into a
    copy is charged 0, less than the review price shown — and a student short
    of that price is refused at the doors, as for any review.

    Any error reads as "none": the price is then the usual one. Its reads run in
    a savepoint, so a failed one leaves the session usable.
    """
    from course_supporter.homework.attempt_dedup import (
        _JUDGED_AGAINST_A_LIST,
        _version_1_review,
    )
    from course_supporter.homework.attempt_ledger import task_version_of
    from course_supporter.homework.attempts import (
        AttemptWork,
        attempt_snapshotter_for,
    )
    from course_supporter.homework.criteria_list_service import load_in_force
    from course_supporter.homework.evaluator_version import evaluator_version
    from course_supporter.homework.remark_comments import pending_replies
    from course_supporter.homework.review_language import review_language_of
    from course_supporter.storage.homework_repository import HomeworkRepository
    from course_supporter.storage.orm import HomeworkSubmission

    try:
        task_type = task.task_type or ""
        snapshotter = attempt_snapshotter_for(task_type)
        if not snapshotter.dedup_enabled:
            return None
        # Without a reading — a project, whose version task_version_of answers
        # with content_hash too.
        version = task.content_hash
        if reading is not None:
            version = task_version_of(task_type, task.content_hash, reading)
        evaluator = evaluator_version(AssignmentType(task_type), config)
        async with session.begin_nested():
            attempts = HomeworkRepository(session)
            fingerprint: str | None = None
            if archive is not None:
                fingerprint = await attempts.fingerprint_of_file(
                    tenant_id=tenant_id,
                    student_id=student_id,
                    authored_document_id=task.id,
                    file_hash=archive.file_hash,
                    archive_kind=archive.kind,
                    base_id=archive.base_id,
                )
            elif reading is not None:
                work = AttemptWork(reading=reading, snapshot_hash=None, manifest=None)
                fingerprint = snapshotter.snapshot(work).fingerprint
            if fingerprint is None or version is None or evaluator is None:
                return None
            criteria_list: tuple[str, uuid.UUID] | None = None
            if task_type in _JUDGED_AGAINST_A_LIST:
                in_force = await load_in_force(session, task.id)
                if in_force is None:
                    return None
                criteria_list = (in_force.layer, in_force.source_id)
            probe = HomeworkSubmission(
                student_id=student_id,
                authored_document_id=task.id,
                course_node_id=task.course_root_id,
                response_language=response_language,
            )
            review_language = await review_language_of(session, probe)
            if review_language is None:
                return None
            source = await attempts.latest_unchanged_attempt(
                tenant_id=tenant_id,
                student_id=student_id,
                authored_document_id=task.id,
                excluding=uuid.uuid4(),
                fingerprint=fingerprint,
                task_version=version,
                criteria_list=criteria_list,
                evaluator_version=evaluator,
                review_language=review_language,
            )
            if source is None or source.attempt_no is None:
                return None
            if _version_1_review(source.review_result, submission_id=source.id) is None:
                return None
            replies = await pending_replies(
                session,
                tenant_id=tenant_id,
                submission_id=uuid.uuid4(),
                student_id=student_id,
                authored_document_id=task.id,
                task_type=AssignmentType(task_type),
                config=config,
            )
    except Exception:
        logger.warning("billing_quote_same_work_failed", exc_info=True)
        return None
    return None if replies else source.id


@dataclass(frozen=True, slots=True)
class ReviewPrice:
    """P of a review, whoever pays it, and what it was priced from."""

    units: int
    basis: Basis
    copy_of: uuid.UUID | None = None
    """The attempt whose review is given again (:func:`_same_work`): 0 units."""


def _widest_ceiling(config: PathConfig, task_type: AssignmentType) -> Decimal:
    """The largest money ceiling among the paths of ``task_type``.

    The ceiling of a review whose path could not be chosen; 0 for a type the
    new path does not serve (today's Mentor charges nothing, S2).
    """
    declared = config.task_types.get(task_type)
    if declared is None or declared.served_by is not ServedBy.NEW_PATH:
        return Decimal(0)
    return max(
        (
            Decimal(str(path_ceiling_estimate(config, PathKey(task_type, state))))
            for state in declared.paths
        ),
        default=Decimal(0),
    )


def _at_ceiling(
    ceiling_usd: Decimal, *, task: AuthoredDocument, reason: str, error: str | None
) -> ReviewPrice:
    """The price N of a review whose estimate failed, with its one WARNING."""
    logger.warning(
        CEILING_WARNING,
        reason=reason,
        error=error,
        task_id=str(task.id),
        task_type=task.task_type,
        ceiling_usd=str(ceiling_usd),
    )
    return ReviewPrice(charging.ceiling_units(ceiling_usd), "ceiling")


def _chars_sent(reading: Any | None, archive: SentArchive | None) -> int | None:
    """The size the file about to be sent is priced at; ``None`` — none is sent."""
    if reading is not None:
        return len(reading.text)
    return archive.chars if archive is not None else None


async def review_price(
    session: AsyncSession,
    *,
    task: AuthoredDocument,
    student_id: uuid.UUID,
    tenant_id: uuid.UUID,
    reading: Any | None = None,
    archive: SentArchive | None = None,
    read_error: str | None = None,
    config: PathConfig | None = None,
    response_language: str | None = None,
) -> ReviewPrice:
    """P of a review of ``task`` (not a test), whoever pays it (module docstring).

    ``reading`` — the doors' reading of the file about to be sent, ``None``
    for the typical size; ``archive`` — a project about to be sent
    (:class:`SentArchive`): 0 if it is the same work, else priced by what its
    review will read; ``read_error`` — the class of the error that broke the
    reading of the file sent: the price is the ceiling. 0 for a type
    today's Mentor serves (S2) and for the same work again — in the language
    its review will be written in; asked in another, the work is a new review
    and has the usual price. ``response_language`` — the language the form
    names, ``None`` if none (the student's stored one, the task's and the
    course root's then decide, as for the dedup).

    The path is chosen for a new submission of this student (a fresh id and
    ``tenant_id``), as the body chooses it for the stored one: a repeat with
    the student's replies waiting is priced on ``repeat_with_replies``, the
    path its review takes. Priced on the path without replies, the price
    shown would be below the review's own P (№788), and the platform would
    carry the difference.
    The file's price and the typical one go the same path, and both count the
    author's guide of the task's section (M-66) as the run reads and counts it.
    """
    from course_supporter.homework.path_selection import choose_path

    config = config if config is not None else get_path_config()
    task_type = AssignmentType(task.task_type or "")
    try:
        async with session.begin_nested():
            choice = await choose_path(
                session,
                task_type=task_type,
                student_id=student_id,
                authored_document_id=task.id,
                config=config,
                submission_id=uuid.uuid4(),
                tenant_id=tenant_id,
            )
    except Exception as exc:
        return _at_ceiling(
            _widest_ceiling(config, task_type),
            task=task,
            reason="path_choice_failed",
            error=type(exc).__name__,
        )
    read = _chars_sent(reading, archive)
    if choice is None:
        return ReviewPrice(0, "typical" if read is None else "file")
    ceiling = Decimal(str(path_ceiling_estimate(config, choice.key)))
    if read_error is not None:
        return _at_ceiling(
            ceiling, task=task, reason="file_read_failed", error=read_error
        )
    if charging.units_per_usd() is None:
        return _at_ceiling(ceiling, task=task, reason="rate_not_set", error=None)
    basis: Basis
    if reading is not None or archive is not None:
        copy_of = await _same_work(
            session,
            task=task,
            student_id=student_id,
            tenant_id=tenant_id,
            reading=reading,
            archive=archive,
            config=config,
            response_language=response_language,
        )
        if copy_of is not None:
            return ReviewPrice(0, "file", copy_of)
    if read is not None:
        chars, basis = read, "file"
    else:
        try:
            async with session.begin_nested():
                chars = await _typical_chars(session, task.id)
        except Exception as exc:
            return _at_ceiling(
                ceiling,
                task=task,
                reason="typical_size_failed",
                error=type(exc).__name__,
            )
        basis = "typical"
    priced = model_stages(config)
    guide = await load_author_guide(session, task.id, tenant_id=tenant_id)
    e_usd = review_e_usd(
        stage_names=[name for name in choice.stages if name in priced],
        path_stages=priced,
        submission_chars=chars,
        author_guide_chars=guide.chars,
        fallback_usd=ceiling,
    )
    if e_usd is None:  # review_e_usd has warned
        return ReviewPrice(charging.ceiling_units(ceiling), "ceiling")
    return ReviewPrice(charging.price_of(e_usd), basis)


NOTHING_PRICED_THRESHOLD: Final = 1
"""The threshold of a review that cannot be priced at all: ``available > 0``."""


async def ceiling_threshold(
    session: AsyncSession,
    *,
    task: AuthoredDocument,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID,
    typical: ReviewPrice | None = None,
    config: PathConfig | None = None,
) -> int:
    """The threshold of a review priced at its ceiling (operator 2026-11-15).

    The price shown is N, the most the review can cost; the start needs only
    the task's typical price — basis ``typical``, the median size of its
    history or ``typical_submission.chars``, margin included. When even that
    cannot be priced, ``available > 0``
    (:data:`NOTHING_PRICED_THRESHOLD`). The reserve is then the smaller of N
    and what is available, the fact is charged, and what it costs over the
    reserve is the platform's — as for any payer without credit.

    The ONE answer for the gate of a submission (:func:`review_quote`), the
    start of its run (``funds.LedgerFundsPort``) and the continuation of a
    held review (:func:`.held.price_of_held`). ``typical`` — the typical price
    already tried (a review sent without a file); ``None`` — it is priced here.
    """
    if typical is None:
        typical = await review_price(
            session,
            task=task,
            tenant_id=tenant_id,
            student_id=student_id,
            config=config,
        )
    if typical.basis == "typical":
        return typical.units
    return NOTHING_PRICED_THRESHOLD


async def review_quote(
    session: AsyncSession,
    *,
    task: AuthoredDocument,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID,
    reading: Any | None = None,
    archive: SentArchive | None = None,
    read_error: str | None = None,
    config: PathConfig | None = None,
    response_language: str | None = None,
) -> Quote:
    """What the student's review of ``task`` costs, and whether it may start.

    ``response_language`` — the language the form of the submission names
    (``None``: none named); the price of the same work again depends on it
    (:func:`review_price`).

    ``reading`` — the doors' reading of the file about to be sent
    (:class:`~course_supporter.homework.doors.DoorReading`), or ``None`` for
    the typical price (:func:`_typical_chars`); ``archive`` — a project about
    to be sent (:class:`SentArchive`); ``read_error`` — reading the
    file sent failed (:func:`review_price`). The threshold is the run's own
    (:func:`.charging.threshold_applies`): ``available >= P``; at the ceiling
    the price shown is N and the threshold is :func:`ceiling_threshold`.
    """
    config = config if config is not None else get_path_config()
    task_type = AssignmentType(task.task_type or "")
    payer = await charging.find_payer_of(
        session,
        action_kind=ActionKind.REVIEW,
        tenant_id=tenant_id,
        course_node_id=task.course_root_id,
        student_id=student_id,
    )
    enabled = await charging.charging_applies(
        session, payer.account_id
    ) and not in_test_mode(task_type, config)
    sent = _chars_sent(reading, archive) is not None or read_error is not None
    basis: Basis = "file" if sent else "typical"
    if payer.for_someone_else:
        return Quote(None, None, True, None, enabled, basis, "author")
    available = await charging.available_units(session, payer.account_id)
    copy_of: uuid.UUID | None = None
    if task_type is AssignmentType.TEST:
        price, enough, missing = 0, True, 0
    else:
        found = await review_price(
            session,
            task=task,
            student_id=student_id,
            tenant_id=tenant_id,
            reading=reading,
            archive=archive,
            read_error=read_error,
            config=config,
            response_language=response_language,
        )
        price, basis, copy_of = found.units, found.basis, found.copy_of
        threshold = price
        if basis == "ceiling":
            threshold = await ceiling_threshold(
                session,
                task=task,
                tenant_id=tenant_id,
                student_id=student_id,
                typical=None if sent else found,
                config=config,
            )
        missing = max(0, threshold - available)
        enough = missing == 0
    if not enabled:
        return Quote(price, available, True, 0, enabled, basis, "self")
    return Quote(price, available, enough, missing, enabled, basis, "self", copy_of)


# ── An author's own action ────────────────────────────────────────────


async def author_quote(
    session: AsyncSession,
    *,
    action_kind: ActionKind,
    tenant_id: uuid.UUID,
    course_node_id: uuid.UUID | None,
    e_usd: Decimal | None,
) -> Quote:
    """What an author's processing or task preparation costs, and may it start:
    :func:`author_price_quote` for the price of an expected cost.

    ``e_usd=None`` (no estimate): no price.
    """
    return await author_price_quote(
        session,
        action_kind=action_kind,
        tenant_id=tenant_id,
        course_node_id=course_node_id,
        price_units=charging.price_of(e_usd) if e_usd is not None else None,
    )


async def author_price_quote(
    session: AsyncSession,
    *,
    action_kind: ActionKind,
    tenant_id: uuid.UUID,
    course_node_id: uuid.UUID | None,
    price_units: int | None,
) -> Quote:
    """A price against what the author has: may the action start.

    The price is of one action or the sum of several asked for at once (M-67).
    The threshold of the author's own action: an author with credit is never
    stopped. ``price_units=None`` (no estimate): no price — ``price_units`` and
    ``missing_units`` are ``None`` and ``enough`` is true; the action is not
    refused in advance, its start checks the threshold on its real features
    (BIL-E3; the route says why there is no price).
    """
    payer = await charging.find_payer_of(
        session,
        action_kind=action_kind,
        tenant_id=tenant_id,
        course_node_id=course_node_id,
        student_id=None,
    )
    enabled = await charging.charging_applies(session, payer.account_id)
    if price_units is None:
        available = await charging.available_units(session, payer.account_id)
        return Quote(None, available, True, None, enabled)
    found = await charging.quote(
        session,
        action_kind=action_kind,
        payer=payer,
        price_units=price_units,
        own_action=True,
    )
    if not enabled:
        return Quote(price_units, found.available_units, True, 0, enabled)
    return Quote(
        price_units, found.available_units, found.enough, found.missing_units, enabled
    )
