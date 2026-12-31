"""The student's earlier attempt, as the review of the next one reads it (task 13).

Purpose:
    A review of a repeated attempt looks back at the attempt before it: the
    evaluation stage counts the state of each remark from its rows (task 12a),
    the review's builder words a fixed criterion by its explanation (or, for
    one still "open" there, by the explanation of the attempt that raised the
    remark), the
    explanation is shown its own remark on a criterion still open (task 13,
    explanation side; the product owner's decision A of 2026-11-23) and, on
    the stage with replies, on a criterion a reply of the student stands under
    in whatever state (Z-5, 2026-12-19), and the
    evaluation of a text type is shown what changed in the work and what the
    earlier review found (task 13, K4; the operator's decisions П1 and П2 of
    2026-11-23). The earlier attempt is read here, in one place, so every
    reader looks at the same attempt by the same rules.

Interface:
    :class:`EarlierReview` — the earlier attempt: its verdict rows and the
    remarks of its explanation, with that explanation's language.
    :func:`read_earlier_review` — reads it; ``None`` when there is none.
    :func:`previous_remarks` — the remarks the explanation of THIS attempt is
    shown, by criterion id: pure, no session.
    :class:`AttemptMemory` — what the evaluation of a repeated attempt is
    shown of the earlier one (K4): its verdicts, the difference of the work,
    and the notes on what is not shown and why.
    :func:`read_attempt_memory` — reads it; ``None`` when there is nothing to
    show. :func:`attempt_memory` — the same from what was read: pure.
    :func:`fit_memory`, :class:`FittedMemory` — the memory under the ceiling
    of the request's growth, and why it is cut.
    :class:`EarlierWorkSource` — where the earlier attempt's work is read
    from; :class:`DoorsEarlierWork` — production's: the attempt's file in S3,
    read by the doors' own code.
    :func:`read_work_changes` — the blocks of the work removed, added and
    changed since the earlier attempt, as the explanation is shown them
    (task 13b): the same attempt the memory reads.

The rule of :func:`previous_remarks` — a criterion's earlier remark is shown
only when all of these hold, and never otherwise:

* the criterion is on the same list as the earlier attempt was judged against
  (``homework/same_list.py``: the same row, or the same criteria in another
  one): an item id names an item in ONE list, and a list composed anew under
  the same version of the task starts again at ``c1``
  (Z-5, 2026-12-19; also the rule the states of the remarks are counted by,
  :func:`~course_supporter.homework.criteria_verdicts.with_remark_states`);
* the criterion's remark is ``open`` on its row now — credited neither at the
  earlier attempt nor now — **or** a reply of the student stands under that
  remark and this review answers it (``replied``; Z-5): then the earlier
  remark is shown whatever the state is now, a "fixed" one included, because
  the reply is about THAT remark and an honest answer first says whether it
  was right then. Another state without a reply, a point of a criterion, a
  criterion without a state: never;
* there is an earlier attempt (``SubmissionVerdictRepository.earlier_attempt``
  — the same read the evaluation stage counts the states against);
* it has a stored explanation that reads, written in the language of this
  request: a remark in another language would be quoted to the student in it.
  An explanation that does not read gives no remarks and is logged, never a
  failure: the earlier remark is a hint (:func:`read_earlier_review`);
* that explanation has a remark with the criterion's id.

The memory of the evaluation (task 13, K4):
    Only the attempts of one student at one task, and only ``task`` and
    ``short_task`` — the evaluation stage asks for it on their two stages
    alone; a test has none, a project comes later. The earlier attempt is the
    LATEST earlier attempt that got a review with verdict rows, at any version
    of the task (``SubmissionVerdictRepository.earlier_attempt`` with
    ``same_version=False``): the version is one of the notes, not a key. The
    memory is a hint (П2): the model decides every item itself, nothing is
    carried over by code, and less is shown rather than something false:

    * no such attempt — no memory: the request is a first attempt's;
    * the criteria list changed since — not the same list by
      ``homework/same_list.py``: its
      verdicts are not shown, since an item id may name another item now; the
      difference and the note ``criteria_changed`` stay;
    * the task changed since (``task_version``; an unknown version is never
      the same) — the note ``task_changed``; verdicts and difference stay;
    * the work was rewritten — (lines added + lines removed) / the larger of
      the two attempts' line counts above ``attempt_memory.rewritten_share``
      (``config/submission_paths.yaml``; 0.5): the difference is not shown,
      the note ``rewritten``; the verdicts stay;
    * the earlier work cannot be read — the difference is not shown, the note
      ``earlier_work_unavailable``; the verdicts stay. The log gets one line
      with the ids and the kind of the error — never its message, which may
      quote the work;
    * nothing left to show — neither verdicts nor difference (the list
      changed, and the work was rewritten or cannot be read): no memory.

    The difference shows ``attempt_memory.diff_context_lines`` (1) unchanged
    lines around a change: the work itself is in the request whole.

    The ceiling (:func:`fit_memory`, the operator's decision of 2026-11-23,
    21:42): the memory may grow the stage's request by
    ``attempt_memory.max_growth`` (0.33) of the request without it at most —
    in characters of the rendered system and user messages, both rendered
    the same way by the stage. Above it the same memory goes without its
    difference, marked ``rewritten`` (for the model the same sense: judge
    every item anew from the work, the verdicts a hint); above it still, no
    memory at all. Why the difference or the memory is not shown is logged
    apart from the share of changed lines — ``rewritten_share``,
    ``diff_over_growth``, ``memory_over_growth`` — with the numbers and no
    text of the work.

    The verdicts are those of the items the model is asked about now
    (:func:`~course_supporter.homework.criteria_verdicts.judged_items`), as
    stored: a "met" with its quote, a "not met" with its sentence, and
    ``unconfirmed`` for a "met" no line bore out (``quote_not_found``). The
    text of the earlier review's remarks is never shown. The difference is
    :meth:`~course_supporter.homework.attempts.TextAttemptSnapshotter.diff` of
    the two attempts' snapshots — the line difference of their normalized
    texts, both read by the doors' own code.

The changes of the work's structure (task 13b, step 2):
    The explanation of a text type is shown which blocks of the work
    (``homework/work_blocks.py``) were removed, added or changed since the
    earlier attempt — the attempt the memory reads, at any version of the
    task — as their keys alone, at most ``work_blocks.MAX_CHANGE_LINES``
    lines and ``work_blocks.MAX_CHANGE_CHARS`` characters of the slot's
    JSON: a cause several criteria not met may share. Its work is read by
    the same :class:`EarlierWorkSource`. No such attempt, no source, a work
    that cannot be read, or no work of this attempt — nothing is shown; an
    error is logged by its kind alone.

Replacing:
    The readers depend on :func:`read_earlier_review`,
    :func:`read_run_start_remarks`, :func:`read_attempt_memory` and their
    value types alone; another way of
    finding the earlier attempt replaces a function's body, not its
    signature. Another place the earlier work is kept in is another
    :class:`EarlierWorkSource`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

import structlog

from course_supporter.criteria_kinds import ListAddress, VerdictItemKind, VerdictValue
from course_supporter.homework.attempts import (
    AttemptWork,
    TextAttemptSnapshotter,
    line_count,
)
from course_supporter.homework.criteria_verdicts import is_credited
from course_supporter.homework.explanation_read import read_stored_explanation
from course_supporter.homework.result_builders import ResultNotBuiltError
from course_supporter.homework.same_list import address_of
from course_supporter.homework.verdict_explanation import (
    CriterionRemark,
    PreviousRemark,
)
from course_supporter.homework.work_blocks import WorkBlocks, change_lines, compare
from course_supporter.remark_kinds import RemarkState
from course_supporter.storage.orm import HomeworkSubmission
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.criteria_verdicts import WorkFile
    from course_supporter.homework.doors import DoorReading
    from course_supporter.storage.orm import (
        SubmissionCriterionVerdict,
        SubmissionExplanation,
    )
    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger(__name__)


class StatedRow(Protocol):
    """What :func:`previous_remarks` reads of a verdict row of this attempt."""

    @property
    def item_id(self) -> str: ...

    @property
    def item_kind(self) -> str: ...

    @property
    def remark_state(self) -> str | None: ...

    @property
    def criteria_layer(self) -> str: ...

    @property
    def criteria_source_id(self) -> uuid.UUID: ...


@dataclass(frozen=True, slots=True)
class EarlierReview:
    """The student's earlier attempt this one is compared with.

    Attributes:
        submission_id: The earlier attempt's submission.
        rows: Its verdict rows, in the order they were written.
        lists: The addresses that are the list judged NOW: a row of ``rows`` on
            none of them is another list's, and its item id another item's.
        language: The language of its explanation (ISO 639-3); ``None`` when
            it has no stored explanation, or one that does not read.
        remarks: Its explanation's remarks by criterion id; empty without an
            explanation that reads.
    """

    submission_id: uuid.UUID
    rows: tuple[SubmissionCriterionVerdict, ...]
    lists: Collection[ListAddress]
    language: str | None
    remarks: Mapping[str, CriterionRemark]


async def read_earlier_review(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    lists: Collection[ListAddress],
) -> EarlierReview | None:
    """The attempt ``submission`` is compared with, and its explanation.

    The attempt is ``SubmissionVerdictRepository.earlier_attempt``'s — the
    latest earlier live attempt of the same student at the same task that has
    verdict rows, at the same version of the task or on the same list; its
    explanation, the row the explanation stage kept for it, read as every
    stored row is
    (:func:`~course_supporter.homework.explanation_read.read_stored_explanation`):
    a field the model does not know is left out and logged by its path. One
    that does not read at all — a row written before a change of the schema of
    the explanation, say — is no reason to fail the attempt that came after:
    the earlier remarks are only a hint, so it gives none and the log names the
    two submissions (never a value of the row; Z-5, 2026-12-19). Reads only.

    Args:
        lists: The addresses that are the list ``submission`` was judged
            against (:func:`~course_supporter.homework.same_list.same_lists`).

    Returns:
        ``None`` when there is nothing to compare with.
    """
    stored = SubmissionVerdictRepository(session)
    attempt = await stored.earlier_attempt(
        tenant_id=submission.tenant_id, submission_id=submission.id, lists=lists
    )
    if attempt is None:
        return None
    explained = await stored.get_explanation(
        tenant_id=submission.tenant_id, submission_id=attempt.submission_id
    )
    remarks = (
        _remarks_of(explained, attempt.submission_id, submission)
        if explained is not None
        else None
    )
    return EarlierReview(
        submission_id=attempt.submission_id,
        rows=attempt.rows,
        lists=lists,
        language=explained.language if explained and remarks is not None else None,
        remarks=MappingProxyType(remarks or {}),
    )


def _remarks_of(
    explained: SubmissionExplanation,
    attempt_id: uuid.UUID,
    submission: HomeworkSubmission,
) -> dict[str, CriterionRemark] | None:
    """An earlier explanation's remarks by criterion id; ``None`` — it does not read.

    ``attempt_id`` is the submission the explanation is of; ``submission``,
    the one being reviewed, is named in the log beside it.
    """
    # The boundary of every reader of a stored explanation: a field a newer
    # release added is left out, a row that does not read fails without values.
    try:
        remarks = read_stored_explanation(
            explained.body,
            submission_id=attempt_id,
            whose="earlier explanation",
        ).remarks
    except ResultNotBuiltError:
        # The reader has logged where the row fails, without its values.
        logger.warning(
            "earlier_explanation_unreadable",
            submission_id=str(submission.id),
            earlier_submission_id=str(attempt_id),
        )
        return None
    return {remark.id: remark for remark in remarks}


async def read_run_start_remarks(
    session: AsyncSession,
    submission: HomeworkSubmission,
    earlier: EarlierReview,
    *,
    rows: Sequence[StatedRow],
    language: str,
) -> dict[str, CriterionRemark]:
    """The remark of a fixed criterion as it was worded when first raised.

    Only for the criteria ``rows`` name fixed that were "open" on the earlier
    attempt, matched by the list and the id as
    :func:`previous_remarks` matches them: the remark there is written as a
    continuation ("still missing") and, under "fixed", would deny the heading.
    Its words are taken from the attempt where the criterion's unbroken run of
    "not met" began — walking back from the earlier attempt, the latest one
    where its state is not "open" (``SubmissionVerdictRepository.run_starts``).

    A criterion has no entry — the caller keeps the earlier attempt's words —
    when that attempt cannot be named (it was deleted; the row found is a
    credited one, so the run began somewhere no longer there), or its
    explanation is absent, does not read, is written in another language than
    ``language`` or has no remark on the criterion.

    At most two queries, and none when no fixed criterion was open.

    Args:
        earlier: The attempt :func:`read_earlier_review` read.
        rows: This attempt's verdict rows, with their states.
        language: The language of this review's explanation.
    """
    fixed = {
        row.item_id
        for row in rows
        if row.remark_state == RemarkState.FIXED and address_of(row) in earlier.lists
    }
    still_open = [
        row
        for row in earlier.rows
        if row.remark_state == RemarkState.OPEN
        and row.item_id in fixed
        and address_of(row) in earlier.lists
    ]
    if not still_open:
        return {}
    stored = SubmissionVerdictRepository(session)
    found = await stored.run_starts(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        lists=earlier.lists,
        item_ids=[row.item_id for row in still_open],
    )
    starts = {
        item_id: row.submission_id
        for item_id, row in found.items()
        if not is_credited(row)
    }
    explanations = await stored.get_explanations(
        tenant_id=submission.tenant_id, submission_ids=set(starts.values())
    )
    remarks = {
        attempt_id: _remarks_of(explained, attempt_id, submission) or {}
        for attempt_id, explained in explanations.items()
        if explained.language == language
    }
    return {
        item_id: remarks[attempt_id][item_id]
        for item_id, attempt_id in starts.items()
        if item_id in remarks.get(attempt_id, {})
    }


def previous_remarks(
    rows: Iterable[StatedRow],
    earlier: EarlierReview | None,
    *,
    language: str,
    replied: Iterable[str] = (),
) -> dict[str, PreviousRemark]:
    """The earlier remarks the explanation is shown, by criterion id.

    See the module for the rule.

    Args:
        rows: This attempt's verdict rows, with the states the evaluation
            stage wrote on them.
        earlier: The earlier attempt (:func:`read_earlier_review`).
        language: The language of this request (ISO 639-3).
        replied: The items under whose remark a reply of the student stands
            that this review answers — a criterion's id or one of its points'
            (``c3.p2`` counts for ``c3``). Their earlier remark is shown
            whatever the state is now; ``()`` — the stage without replies.
    """
    if earlier is None or earlier.language != language:
        return {}
    if not any(address_of(row) in earlier.lists for row in earlier.rows):
        return {}
    asked = {item.partition(".")[0] for item in replied}
    shown: dict[str, PreviousRemark] = {}
    for row in rows:
        if row.item_kind != VerdictItemKind.CRITERION:
            continue
        if address_of(row) not in earlier.lists:
            continue
        if row.remark_state != RemarkState.OPEN and row.item_id not in asked:
            continue
        remark = earlier.remarks.get(row.item_id)
        if remark is not None:
            shown[row.item_id] = PreviousRemark(
                what=remark.what, why=remark.why, todo=remark.todo
            )
    return shown


# ── The memory of the evaluation (task 13, K4) ──


class MemoryRow(Protocol):
    """What :func:`attempt_memory` reads of a verdict row of the earlier attempt."""

    @property
    def item_id(self) -> str: ...

    @property
    def verdict(self) -> str: ...

    @property
    def quote(self) -> str | None: ...

    @property
    def missing(self) -> str | None: ...

    @property
    def quote_not_found(self) -> bool: ...

    @property
    def criteria_layer(self) -> str: ...

    @property
    def criteria_source_id(self) -> uuid.UUID: ...


@dataclass(frozen=True, slots=True)
class PreviousVerdict:
    """The earlier review's verdict on one item, as the evaluation is shown it.

    Attributes:
        id: The item, as the list names it.
        verdict: As stored: ``met`` or ``not_met``.
        quote: A "met"'s quote of the earlier work; ``None`` for a "not met".
        missing: A "not met"'s sentence on what was missing (``None`` when it
            has none); ``None`` for a "met".
        unconfirmed: The model said "met" and no line of the work bore it out
            (the row's ``quote_not_found``): it counted as "not met".
    """

    id: str
    verdict: VerdictValue
    quote: str | None
    missing: str | None
    unconfirmed: bool


@dataclass(frozen=True, slots=True)
class AttemptMemory:
    """What the evaluation of a repeated attempt is shown of the earlier one.

    Attributes:
        earlier_submission_id: The earlier attempt.
        verdicts: Its verdicts on the items judged now, in their order;
            ``None`` when not shown — the criteria list changed.
        diff: The difference of the work, earlier against now, as a unified
            diff (``""`` — the same work); ``None`` when not shown — the work
            was rewritten, or the earlier work could not be read.
        criteria_changed: The list judged now is not the one the earlier
            attempt was judged against.
        task_changed: The task's version is not the earlier attempt's, or
            either is unknown.
        rewritten: More of the work changed than the share allowed.
        earlier_work_unavailable: The earlier work could not be read.
        changed_share: (lines added + lines removed) / the larger line count;
            ``None`` without the earlier work.
        lines_added: Lines only in this attempt (``0`` without the earlier work).
        lines_removed: Lines only in the earlier attempt (likewise).
    """

    earlier_submission_id: uuid.UUID
    verdicts: tuple[PreviousVerdict, ...] | None
    diff: str | None
    criteria_changed: bool
    task_changed: bool
    rewritten: bool
    earlier_work_unavailable: bool
    changed_share: float | None = None
    lines_added: int = 0
    lines_removed: int = 0


class EarlierWorkSource(Protocol):
    """Where the work of an earlier attempt is read from.

    ``read`` returns the work as the doors read it, or raises — whatever the
    cause, the memory then says the earlier work is unavailable.
    """

    async def read(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> DoorReading: ...


class DoorsEarlierWork:
    """The earlier attempt's file from S3, read by the doors' own code.

    The parts of the doors that only read (``homework/path_runner.py``):
    :func:`~course_supporter.homework.path_runner.door_languages` for the
    attempt's own languages and
    :func:`~course_supporter.homework.path_runner.read_text_work` for the
    file — the code the body read it with when it was sent, as
    ``scripts/record_evaluation_input.py`` reads a submission. A project's
    file is read by its own door's reading parts
    (:func:`~course_supporter.homework.project_submission.read_project_work`,
    task 13b, step 2): the student's files against the submission's own
    base, as its evaluation was handed them — the safeguard's origin alone
    reads a project's earlier work. The download is a temporary file,
    deleted once read; nothing else is read from S3.
    """

    def __init__(self, s3: S3Client) -> None:
        self._s3 = s3

    async def read(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> DoorReading:
        from course_supporter.homework.path_runner import (
            door_languages,
            read_text_work,
        )
        from course_supporter.homework.project_submission import read_project_work
        from course_supporter.models.source import AssignmentType

        key = self._s3.extract_key(submission.file_url)
        if key is None:
            msg = "the earlier attempt's file_url names no S3 key"
            raise ValueError(msg)
        path = await self._s3.download_file(key)
        try:
            languages = await door_languages(session, submission)
            task = languages.task
            if task is not None and task.task_type == AssignmentType.PROJECT.value:
                return await read_project_work(
                    session,
                    submission,
                    file_bytes=path.read_bytes(),
                    languages=languages.verify,
                )
            return read_text_work(
                filename=submission.original_filename or path.name,
                file_bytes=path.read_bytes(),
                languages=languages.verify,
                note_flags=(),
            )
        finally:
            path.unlink(missing_ok=True)


async def read_attempt_memory(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    current: DoorReading,
    lists: Collection[ListAddress],
    judged: Sequence[str],
    source: EarlierWorkSource | None,
    rewritten_share: float,
    context_lines: int,
) -> AttemptMemory | None:
    """What the evaluation of ``submission`` is shown of the earlier attempt.

    See the module for the rules. Reads only; the earlier work is read from
    ``source`` (``None`` — no source at hand: the work is unavailable).

    Args:
        current: The work of this attempt, as the doors read it.
        lists: The addresses that are the list judged now
            (``CriteriaInForce.addresses``).
        judged: The items the model is asked about now, in their order.
        rewritten_share: ``attempt_memory.rewritten_share`` of the path file.
        context_lines: ``attempt_memory.diff_context_lines`` of the path file.

    Returns:
        ``None`` when there is nothing to show.
    """
    stored = SubmissionVerdictRepository(session)
    attempt = await stored.earlier_attempt(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        same_version=False,
    )
    if attempt is None:
        return None
    earlier = await session.get(HomeworkSubmission, attempt.submission_id)
    if earlier is None:  # pragma: no cover - the row was just read by id
        return None
    earlier_work: DoorReading | None = None
    if source is not None:
        try:
            earlier_work = await _read_held(source, session, earlier)
        except Exception as exc:
            # One line, and no text of the work: an error's message may quote
            # the bytes it failed on, so only its kind is written.
            logger.warning(
                "attempt_memory_earlier_work_unavailable",
                submission_id=str(submission.id),
                earlier_submission_id=str(earlier.id),
                error=type(exc).__name__,
                category=_category(exc),
            )
    else:
        logger.warning(
            "attempt_memory_earlier_work_unavailable",
            submission_id=str(submission.id),
            earlier_submission_id=str(earlier.id),
            error="no_source",
            category=None,
        )
    return attempt_memory(
        attempt.submission_id,
        attempt.rows,
        lists=lists,
        judged=judged,
        task_changed=_task_changed(earlier.task_version, submission.task_version),
        earlier_work=earlier_work,
        current_work=current,
        rewritten_share=rewritten_share,
        context_lines=context_lines,
    )


async def read_work_changes(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    current: Sequence[WorkFile],
    source: EarlierWorkSource | None,
) -> tuple[str, ...]:
    """The blocks changed since the earlier attempt, as the explanation reads them.

    See the module ("The changes of the work's structure"). Reads only.

    Args:
        current: This attempt's files, as the doors read them.
        source: Where the earlier attempt's work is read from; ``None`` —
            nothing is shown.

    Returns:
        ``work_blocks.change_lines`` of the two works, earlier against now;
        empty when there is nothing to compare.
    """
    if not current:
        return ()
    attempt = await SubmissionVerdictRepository(session).earlier_attempt(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        same_version=False,
    )
    if attempt is None or source is None:
        return ()
    earlier = await session.get(HomeworkSubmission, attempt.submission_id)
    if earlier is None:  # pragma: no cover - the row was just read by id
        return ()
    try:
        reading = await _read_held(source, session, earlier)
    except Exception as exc:
        logger.warning(
            "work_changes_earlier_work_unavailable",
            submission_id=str(submission.id),
            earlier_submission_id=str(earlier.id),
            error=type(exc).__name__,
            category=_category(exc),
        )
        return ()
    return change_lines(compare(WorkBlocks(reading.files), WorkBlocks(current)))


async def _read_held(
    source: EarlierWorkSource, session: AsyncSession, submission: HomeworkSubmission
) -> DoorReading:
    """The earlier work, read inside a savepoint of its own.

    The read asks the database too (``door_languages``) and its failure is
    caught by the callers — the work is then "unavailable" and the stage goes
    on. A statement the database refuses aborts the whole transaction, though,
    so without a savepoint the caller that caught the error would go on in a
    session where every statement, the stage's own write included, is refused
    (Z-5, 2026-12-19). The savepoint undoes the read alone: released when the
    read stands, rolled back to when it fails — and the error goes on to the
    caller, who logs it.
    """
    savepoint = await session.begin_nested()
    try:
        reading = await source.read(session, submission)
    except Exception:
        await savepoint.rollback()
        raise
    await savepoint.commit()
    return reading


def attempt_memory(
    earlier_submission_id: uuid.UUID,
    rows: Sequence[MemoryRow],
    *,
    lists: Collection[ListAddress],
    judged: Sequence[str],
    task_changed: bool,
    earlier_work: DoorReading | None,
    current_work: DoorReading,
    rewritten_share: float,
    context_lines: int,
) -> AttemptMemory | None:
    """The memory from what was read: pure, no session.

    Args:
        rows: The earlier attempt's verdict rows.
        earlier_work: Its work as the doors read it; ``None`` — unavailable.
        current_work: This attempt's work as the doors read it.
        Others: as :func:`read_attempt_memory`.

    Returns:
        ``None`` when neither verdicts nor difference are left to show.
    """
    criteria_changed = not rows or any(address_of(row) not in lists for row in rows)
    verdicts = None if criteria_changed else _previous_verdicts(rows, judged)

    diff: str | None = None
    rewritten = False
    share: float | None = None
    added = removed = 0
    if earlier_work is not None:
        snapshotter = TextAttemptSnapshotter()
        before = snapshotter.snapshot(AttemptWork(reading=earlier_work))
        after = snapshotter.snapshot(AttemptWork(reading=current_work))
        change = snapshotter.diff(before, after, context_lines=context_lines)
        added, removed = change.lines_added, change.lines_removed
        share = changed_share(
            added,
            removed,
            lines_before=line_count(str(before.body)),
            lines_after=line_count(str(after.body)),
        )
        rewritten = share > rewritten_share
        diff = None if rewritten else change.unified_diff

    if verdicts is None and diff is None:
        return None
    return AttemptMemory(
        earlier_submission_id=earlier_submission_id,
        verdicts=verdicts,
        diff=diff,
        criteria_changed=criteria_changed,
        task_changed=task_changed,
        rewritten=rewritten,
        earlier_work_unavailable=earlier_work is None,
        changed_share=share,
        lines_added=added,
        lines_removed=removed,
    )


def changed_share(
    lines_added: int, lines_removed: int, *, lines_before: int, lines_after: int
) -> float:
    """(added + removed) / the larger of the two line counts; 0 for two empties.

    >>> changed_share(5, 5, lines_before=20, lines_after=20)
    0.5
    >>> changed_share(0, 0, lines_before=0, lines_after=0)
    0.0
    """
    larger = max(lines_before, lines_after)
    return (lines_added + lines_removed) / larger if larger else 0.0


REWRITTEN_SHARE: Final = "rewritten_share"
"""Why no difference: more lines changed than ``attempt_memory.rewritten_share``."""

DIFF_OVER_GROWTH: Final = "diff_over_growth"
"""Why no difference: with it the request would grow past the ceiling."""

MEMORY_OVER_GROWTH: Final = "memory_over_growth"
"""Why no memory: even without the difference it grows the request too much."""


@dataclass(frozen=True, slots=True)
class FittedMemory:
    """The memory the request goes with, under the ceiling, and why.

    Attributes:
        memory: What goes; ``None`` — no memory (the request is a first
            attempt's).
        reason: Why the difference or the memory is not shown —
            :data:`REWRITTEN_SHARE`, :data:`DIFF_OVER_GROWTH`,
            :data:`MEMORY_OVER_GROWTH` — or ``None``: everything is shown, or
            the difference is missing for a reason of its own (the earlier
            work could not be read, the work is the same).
        base_chars: Characters of the request without the memory.
        growth: The growth the memory as read would bring, as a share of
            ``base_chars``.
        sent_growth: The growth of what goes; 0 without a memory.
    """

    memory: AttemptMemory | None
    reason: str | None
    base_chars: int
    growth: float
    sent_growth: float


def fit_memory(
    memory: AttemptMemory,
    *,
    request_chars: Callable[[AttemptMemory | None], int],
    max_growth: float,
) -> FittedMemory:
    """The memory under the ceiling of the request's growth: pure.

    ``request_chars`` renders the stage's request — system and user message
    — with the memory given (``None`` — without one) and counts its
    characters; the stage renders both by the same means
    (:func:`~course_supporter.agents.criteria_evaluator.request_chars`).
    The memory fits when ``with - without <= max_growth * without``; one
    that does not goes without its difference, marked ``rewritten``, if that
    fits; otherwise none goes.
    """
    base = request_chars(None)
    added = request_chars(memory) - base
    growth = added / base
    if _fits(added, base, max_growth):
        reason = REWRITTEN_SHARE if memory.rewritten else None
        return FittedMemory(memory, reason, base, growth, growth)
    if memory.diff:
        lighter = replace(memory, diff=None, rewritten=True)
        lighter_added = request_chars(lighter) - base
        if _fits(lighter_added, base, max_growth):
            return FittedMemory(
                lighter, DIFF_OVER_GROWTH, base, growth, lighter_added / base
            )
    return FittedMemory(None, MEMORY_OVER_GROWTH, base, growth, 0.0)


def _fits(added: int, base: int, max_growth: float) -> bool:
    """The growth is the ceiling's share of the request or less."""
    return added <= max_growth * base


def _previous_verdicts(
    rows: Sequence[MemoryRow], judged: Sequence[str]
) -> tuple[PreviousVerdict, ...]:
    """The rows of the items judged now, in their order, as stored.

    A criterion checked by points is judged through its points: its own row
    is the code's and is not one of them.
    """
    by_id = {row.item_id: row for row in rows}
    shown: list[PreviousVerdict] = []
    for item_id in judged:
        row = by_id.get(item_id)
        if row is None:
            continue
        verdict = VerdictValue(row.verdict)
        met = verdict is VerdictValue.MET
        shown.append(
            PreviousVerdict(
                id=item_id,
                verdict=verdict,
                quote=row.quote if met else None,
                missing=None if met else row.missing,
                unconfirmed=bool(row.quote_not_found),
            )
        )
    return tuple(shown)


def _task_changed(earlier: str | None, current: str | None) -> bool:
    """Another version of the task — or an unknown one, never the same."""
    return earlier is None or current is None or earlier != current


def _category(exc: Exception) -> str | None:
    """The doors' category of a refusal; ``None`` for any other error."""
    category = getattr(exc, "category", None)
    value = getattr(category, "value", None)
    return value if isinstance(value, str) else None
