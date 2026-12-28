"""Shared helpers for the student-portal routes (Phase 6, KD17).

Small, behaviour-neutral projections reused across the portal route modules
(the submissions read-path and the materials-listing overlay). Extracted here
(Phase 6 T4a, Q3) so the curated verdict projection is neither imported as a
module-private ``_``-name across route modules nor duplicated — both modules
import the one public helper. The extraction is a pure refactor: the projection
logic is byte-identical to the prior ``portal_submissions._curated_verdict``.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final

import structlog
from pydantic import ValidationError

from course_supporter.api.schemas import (
    PortalNotOpened,
    PortalPassRule,
    PortalPresentation,
    PortalRejection,
    PortalVerdict,
)
from course_supporter.homework.project_submission import (
    NO_CHANGES,
    NO_READABLE_CHANGES,
)
from course_supporter.homework.test_scoring import (
    Correctness,
    correctness,
    correctness_from_counts,
)
from course_supporter.models.review_schema import (
    REVIEW_SCHEMA_VERSION,
    review_schema_version,
)
from course_supporter.models.review_structure import ReviewStructureV1
from course_supporter.models.stored_read import problems_without_values, read_stored
from course_supporter.security.exceptions import ErrorCategory
from course_supporter.security.schemas import ViolationCategory
from course_supporter.storage.orm import HomeworkStatus

if TYPE_CHECKING:
    from course_supporter.storage.orm import HomeworkSubmission


logger = structlog.get_logger(__name__)


def curated_structure(
    review_result: dict[str, object] | None,
    *,
    submission_id: uuid.UUID | None = None,
) -> ReviewStructureV1 | None:
    """The review structure, when the stored review is one (task 04).

    One projection for two surfaces — the portal detail and the ``reviewed``
    webhook both come through here, so neither can drift into reading the
    column its own way.

    Unlike :func:`curated_verdict`, this is not a slice of the trace: a
    version-1 review IS the structure, written for the student, and it goes out
    whole. Which of the two a row holds is answered by the version key, not by
    guessing from content — a review written before the rebuild reads as
    ``pre-rebuild`` and gets ``None`` here.

    A row that claims version 1 and does not validate is our own bad data, not
    the student's problem: it is logged and read as absent, so the rest of the
    page still renders. So is a row whose version key is there but is not a
    string — neither a version-1 review nor a pre-rebuild one. Raising would
    turn one bad row into a broken page; dropping it without a word would make
    it unfindable.

    A row is read, not written: a field the models do not know — a newer
    release wrote it, and this one is older — is left out of what is read, with
    a warning (:func:`~course_supporter.models.stored_read.read_stored`), not a
    reason to show the student an empty review. ``submission_id`` is only for
    that warning.
    """
    if not review_result:
        return None
    if _stored_version(review_result, submission_id) != REVIEW_SCHEMA_VERSION:
        return None
    try:
        return read_stored(
            ReviewStructureV1, review_result, submission_id=submission_id
        )
    except ValidationError as exc:
        # The place and the kind of each error, never ``str(exc)``: pydantic
        # puts the value of the failed field into it, and that is the review.
        logger.error(
            "review_structure_invalid",
            errors=exc.error_count(),
            problems=problems_without_values(exc),
            submission_id=None if submission_id is None else str(submission_id),
        )
        return None


def _stored_version(
    review_result: dict[str, object], submission_id: uuid.UUID | None
) -> str | None:
    """The stored review's schema version; ``None`` when the key is not a string.

    Such a row is our own bad data: logged — without the value — and read as
    no review, never raised into a whole page.
    """
    try:
        return review_schema_version(review_result)
    except ValueError:
        logger.error(
            "review_schema_version_invalid",
            submission_id=None if submission_id is None else str(submission_id),
        )
        return None


def version_1_outcome(
    structure: ReviewStructureV1, score: int | None
) -> tuple[bool, Correctness]:
    """``passed`` and ``correctness`` of a version-1 review (task 07, decision 14).

    One function for both surfaces — the portal's verdict below and the
    ``reviewed`` webhook — so the two cannot read the same row two ways.

    * ``passed`` is the review's own verdict. A test's verdict is its pass mark
      applied to its score (``homework/test_scoring.py``), so a TEST with no
      verdict is a test with no pass mark: nobody set a bar to fail, and a
      caller gating on the boolean must not be held back — ``True``. Any other
      review without a verdict reads ``False``: the safe value a missing
      verdict read as before task 07, and not a pass nobody decided.
    * ``correctness`` of a TEST comes from its counts — how many of its
      questions are answered right: all correct, none incorrect, anything
      between partially correct. Not from its score: the score is rounded
      down, so one right answer of 150 scores 0 and would read as none.
    * ``correctness`` of any other review comes from the score column, the
      same number the caller is sent as ``score``: 100 correct, 0 incorrect,
      anything between partially correct. A row without a score reads as 0, as
      the webhook's ``score`` does. A text task's review reads by this rule
      (task 09b, decision 17): its score is the share of the met criteria's
      weights, so 100 means every criterion is met, while ``passed`` — every
      "must" met — is its verdict, shown apart.
    """
    if structure.verdict is not None:
        passed = structure.verdict.passed
    else:
        passed = structure.test is not None
    if structure.test is not None:
        questions = structure.test.questions
        right = sum(question.correct for question in questions)
        return passed, correctness_from_counts(right, len(questions))
    return passed, correctness(score or 0)


def _curated_pass_rule(structure: ReviewStructureV1) -> PortalPassRule | None:
    """The pass rule the review recorded, as the student needs it.

    Read, never recounted: the thresholds may have changed since.
    """
    rule = structure.verdict.rule if structure.verdict is not None else None
    if rule is None:
        return None
    return PortalPassRule(
        threshold=rule.threshold, required_unmet=rule.basis == "author_musts_unmet"
    )


def curated_verdict(
    review_result: dict[str, object] | None,
    *,
    score: int | None,
    submission_id: uuid.UUID | None = None,
) -> PortalVerdict | None:
    """Extract ONLY the caller-facing verdict from ``review_result``.

    For a pre-rebuild review, ``review_result`` is the internal trace and never
    goes out; only its ``verdict`` block does, and only once a review has
    written it (``None`` otherwise). That branch is today's Mentor, read as it
    always was.

    A version-1 review is a structure written for the student, not a trace; its
    outcome is :func:`version_1_outcome` of the structure and ``score`` — the
    submission's score column, which is why every caller passes it. A row that
    claims version 1 and does not validate reads as no verdict, as it does in
    :func:`curated_structure`; so does a row whose version key is not a string.
    """
    if not review_result:
        return None
    version = _stored_version(review_result, submission_id)
    if version is None:
        return None
    if version == REVIEW_SCHEMA_VERSION:
        structure = curated_structure(review_result, submission_id=submission_id)
        if structure is None:
            return None
        passed, correct = version_1_outcome(structure, score)
        return PortalVerdict(
            passed=passed, correctness=correct, pass_rule=_curated_pass_rule(structure)
        )
    verdict = review_result.get("verdict")
    if not isinstance(verdict, dict):
        return None
    return PortalVerdict(
        passed=bool(verdict.get("passed", False)),
        correctness=str(verdict.get("correctness", "incorrect")),
    )


# The normalizer categories the read-path phrases (DD-6-Z, partial): the
# oversize refusal (step E) and the new path's refusals of a project without a
# change of the student's and without one the doors could read (chain K6).
_NORMALIZER_CODED: Final[frozenset[str]] = frozenset(
    {ErrorCategory.OVER_BUDGET.value, NO_CHANGES, NO_READABLE_CHANGES}
)


_PRESENTATION_STATE: Final[dict[str, str]] = {
    # Nothing was opened: the doors refused it, or the run broke.
    HomeworkStatus.REJECTED.value: "not_opened",
    HomeworkStatus.FAILED.value: "not_opened",
    # It was read, and it did not look like an answer to this task.
    HomeworkStatus.MISMATCH.value: "not_an_attempt",
    # Nothing was spent, and nothing will be until the account is funded.
    HomeworkStatus.AWAITING_FUNDS.value: "awaiting_funds",
    # Being checked. WHICH gate it has passed is internal.
    HomeworkStatus.RECEIVED.value: "in_progress",
    # Waiting for its task's criteria list (task 09b): still being checked, and
    # true to say so; the reason code below lets the surface say why it takes
    # longer, once it has words for it.
    HomeworkStatus.AWAITING_CRITERIA.value: "in_progress",
    HomeworkStatus.SAFETY_OK.value: "in_progress",
    HomeworkStatus.SANITY_OK.value: "in_progress",
    HomeworkStatus.REVIEWING.value: "in_progress",
    # A review exists, whether or not it reached the caller.
    HomeworkStatus.COMPLETED.value: "reviewed",
    HomeworkStatus.DELIVERED.value: "reviewed",
}
"""Every stored milestone, mapped to the one thing the student is told.

Total by construction and guarded below: a milestone without a decision about
what to say would otherwise be discovered as a ``KeyError`` on someone's
attempt, or — worse — quietly default to the wrong sentence.
"""

_OFF_TOPIC_STATE: Final = "not_an_attempt"
"""The state a read-but-off-topic submission gets, whatever its status says.

Named against the map above rather than written as a literal at the use site,
and checked below: a state nobody has a phrase for would reach a student as
"Стан невідомий".
"""

if _OFF_TOPIC_STATE not in set(_PRESENTATION_STATE.values()):  # pragma: no cover
    msg = f"Off-topic state {_OFF_TOPIC_STATE!r} is not one the portal knows"
    raise RuntimeError(msg)

_unmapped_statuses = {s.value for s in HomeworkStatus} - set(_PRESENTATION_STATE)
if _unmapped_statuses:  # pragma: no cover — test-locked
    msg = (
        f"HomeworkStatus values without a presentation state: "
        f"{sorted(_unmapped_statuses)}. Decide what the student is told before "
        f"the status can be written."
    )
    raise RuntimeError(msg)

OFF_TOPIC_REASON_CODE: Final = ViolationCategory.OFF_TOPIC.value
"""A submission the checker read and found to be about something else.

Given ONLY when off-topic is the whole of what Stage 2 found. The gate can
return several categories at once, and beside a real violation this phrase
would make light of it — so a submission that is both off-topic and, say, a
prompt injection keeps the phrase about safety.

It also decides the STATE (below), and that is the half that matters. Measured
against today's portal: with the state left at ``not_opened``, the student reads
"Роботу не перевірено. Спробуйте надіслати ще раз." — an invitation to send the
same foreign file again. With ``not_an_attempt`` they read "Надіслане не схоже
на рішення цього завдання. Перевірте, що подаєте правильний файл.", which is
the sentence this is for, and it is already in the portal's state family: no
interface change is needed for it, today or before this code is known there.
"""

FAILED_REASON_CODE: Final = "processing_failed"
"""The code for a run that broke — the surface pairs it with "send it again"."""

AWAITING_FUNDS_REASON_CODE: Final = "awaiting_funds"
"""The code for a revision held before its first paid call, for the student's
own units."""

AWAITING_AUTHOR_FUNDS_REASON_CODE: Final = "awaiting_author_funds"
"""The code for a revision held for its AUTHOR's units (BIL-E2, 5a, item 2).

The author pays for it under a payment rule and has no units left: the work
is taken, its review starts once the author tops up. The same state
``awaiting_funds``; the code lets the portal say whose units it waits for.
Who pays is :func:`course_supporter.billing.held.waiting_for_author` — the
continuation's own answer.
"""

AWAITING_CRITERIA_REASON_CODE: Final = "awaiting_criteria"
"""The code for a revision whose review waits for its task's criteria list.

Paired with the state ``in_progress`` rather than a state of its own (task 09b,
decided 2026-10-02): a state the portal has no phrase for would reach the
student as "Стан невідомий", while "being checked" is true today and the code
gets its sentence in the portal's own small request.
"""


def curated_presentation(
    submission: HomeworkSubmission, *, held_for_author: bool = False
) -> PortalPresentation:
    """The one answer to "what do we say about this attempt?" (task 03).

    Computed here, once, and carried by all three portal responses, so the tree
    and the lists cannot phrase the same attempt differently — and so the rule
    stops living in two repositories at once (``DD-SP-AS``).

    The reason code comes from whoever knows it:

    * ``rejected`` — from :func:`curated_rejection`, unchanged: the doors and
      the safety check already answer "why" in a vocabulary the surface has
      articles for;
    * ``mismatch`` — the same ``mismatch`` code it has carried since the doors
      pass, so the article keyed on it keeps working;
    * ``failed`` — a new code, because a run that broke told the student
      nothing before: the surface pairs it with "send it again";
    * ``awaiting_funds`` — a new code for a state that did not exist; when
      the author pays for the review and it waits for the author's units
      (``held_for_author``, from
      :func:`course_supporter.billing.held.waiting_for_author`) —
      ``awaiting_author_funds``;
    * ``awaiting_criteria`` — the code of the second hold, on the state
      ``in_progress`` (see :data:`AWAITING_CRITERIA_REASON_CODE`);
    * everything in flight, and everything reviewed — no code: the state is the
      whole answer.
    """
    state = _PRESENTATION_STATE[submission.status]
    if submission.status == HomeworkStatus.FAILED.value:
        return PortalPresentation(state=state, reason_code=FAILED_REASON_CODE)
    if submission.status == HomeworkStatus.AWAITING_FUNDS.value:
        code = (
            AWAITING_AUTHOR_FUNDS_REASON_CODE
            if held_for_author
            else AWAITING_FUNDS_REASON_CODE
        )
        return PortalPresentation(state=state, reason_code=code)
    if submission.status == HomeworkStatus.AWAITING_CRITERIA.value:
        return PortalPresentation(
            state=state, reason_code=AWAITING_CRITERIA_REASON_CODE
        )
    rejection = curated_rejection(submission)
    if rejection is not None and rejection.code == OFF_TOPIC_REASON_CODE:
        # The one case where the code decides the state rather than the status
        # doing it (task 04). Stage 2 stores this as a rejection, and every
        # rejection maps to "not opened" — but it WAS opened and read, and that
        # is exactly how we know it is about something else. Derived from the
        # code and not decided a second time, so the two cannot disagree.
        state = _OFF_TOPIC_STATE
    return PortalPresentation(
        state=state, reason_code=rejection.code if rejection else None
    )


def curated_rejection(
    submission: HomeworkSubmission,
) -> PortalRejection | None:
    """Derive the caller-facing reason code, or ``None`` if there is none.

    Three sources write a terminal outcome and each says "why" in its own
    shape, so the code is read from whichever one applies rather than from a
    fourth column that would have to be kept in step (``DD-SP-Q`` records the
    choice and the debt of the two families differing):

    * Stage 1 — ``safety_result`` with ``source='stage1'`` carries an
      ``ErrorCategory`` in ``category``: the extension, the magic, the
      encoding, the budget, the file's name (``suspicious_file_name``).
      :func:`curated_not_opened` names the files left closed of an
      ``empty_document`` and the member of an archive with a refused name.
    * Sanity — a ``mismatch`` status means the work did not answer the task;
      the code is the verdict itself.
    * Stage 2 — ``safety_result`` with ``source='stage2'`` and ``is_safe``
      false is the LLM safety refusal.

    * Normalizer — ``safety_result`` with ``source='normalizer'`` carries a
      category only for the project branch's oversize refusal (step E) and
      for the new path's refusals of a project without a change of the
      student's (``no_changes``, project chain K6) and of one whose new and
      changed files could none be read (``no_readable_changes``); all three
      are phrased. The oversize refusal's ``details`` is the character pair
      rather than a filename; the other two have none -- the files of
      ``no_readable_changes`` come by :func:`curated_not_opened`.

    Anything else (the remaining normalizer rejections, ``DD-6-Z``) returns
    ``None`` and the interface falls back to its status phrase — the same
    behaviour as today, rather than inventing a code this function cannot
    honestly derive.

    ``details`` carries only the filename. The internal ``error_message`` is
    never read here: it is a developer string, and putting it on the wire is
    exactly what ``DD-6-D`` forbids.
    """
    if submission.status == "mismatch":
        return PortalRejection(code="mismatch", details=submission.original_filename)

    safety = submission.safety_result
    if not isinstance(safety, dict):
        return None

    source = safety.get("source")
    if source == "stage1":
        category = safety.get("category")
        if isinstance(category, str):
            return PortalRejection(code=category, details=submission.original_filename)
        return None
    if source == "stage2" and safety.get("is_safe") is False:
        code = (
            OFF_TOPIC_REASON_CODE
            if _off_topic_alone(safety.get("violations"))
            else ErrorCategory.STAGE2_REJECTED.value
        )
        return PortalRejection(code=code, details=submission.original_filename)
    category = safety.get("category")
    if source == "normalizer" and category in _NORMALIZER_CODED:
        # Partial close of DD-6-Z (step E): the project branch's oversize
        # refusal has both a category the dictionary already phrases and
        # specifics worth showing, so it gets a code instead of the bare
        # status phrase. Its ``details`` is the pair of numbers the refusal is
        # about, not a filename -- the sentence that wraps them lives in the
        # portal dictionary. ``no_changes`` and ``no_readable_changes``
        # (chain K6) are codes with no specifics here: the latter's files are
        # in ``not_opened``. The other normalizer reasons still return None: their
        # text is library vocabulary and DD-6-D keeps it off the wire.
        details = safety.get("details")
        return PortalRejection(
            code=str(category),
            details=details if isinstance(details, str) else None,
        )
    return None


def _off_topic_alone(violations: object) -> bool:
    """Whether off-topic is the WHOLE of what Stage 2 found.

    Read off the stored verdict, not out of a column of its own: the category
    is already in ``safety_result``, and a fourth place to keep in step is what
    ``DD-SP-Q`` records the cost of.

    Several categories at once means a real violation stands beside this one,
    and the sentence about a foreign file would make light of it. So this is
    deliberately an equality, not a membership test.
    """
    if not isinstance(violations, list):
        return False
    return [str(v) for v in violations] == [OFF_TOPIC_REASON_CODE]


def curated_not_opened(
    submission: HomeworkSubmission,
) -> list[PortalNotOpened]:
    """List the files the checker skipped, on a passing attempt as on a refused one.

    Read from ``safety_result``, where Stage 1 recorded them alongside the
    verdict. A student whose archive was reviewed still needs to know that
    three of their files were not part of that review. Two refusals store
    their files there in the same shape, and they come back here: the doors'
    own (nothing left to read, a member's name refused) and the new path's
    of a project whose changes could none be read (``no_readable_changes``).
    """
    safety = submission.safety_result
    if not isinstance(safety, dict):
        return []
    return portal_not_opened(safety.get("not_opened"))


def portal_not_opened(raw: object) -> list[PortalNotOpened]:
    """The files named in a stored ``not_opened`` list, in its order.

    One conversion for a stored attempt and for a file refused before it became
    one (``billing_estimates``), so the student reads the same thing of the
    same file. An entry of another shape is left out.
    """
    if not isinstance(raw, list):
        return []
    out: list[PortalNotOpened] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        arcname, reason, size = (
            item.get("arcname"),
            item.get("reason"),
            item.get("size"),
        )
        if (
            isinstance(arcname, str)
            and isinstance(reason, str)
            and isinstance(size, int)
        ):
            out.append(PortalNotOpened(path=arcname, reason=reason, size=size))
    return out


def curated_recovered_encoding(submission: HomeworkSubmission) -> str | None:
    """The encoding the submitted file was actually read as, if that is known.

    Same column and same reason as :func:`curated_not_opened`: Stage 1 knows
    how the file was read, and the student is the one who needs told. A name
    other than ``utf-8`` means the bytes were not UTF-8, an encoding was
    established and verified, and the review was written from that reading —
    which the student should hear once, so the next file is saved right.

    Three values, three different facts, and the interface has to tell them
    apart: ``"utf-8"`` (read directly — the ordinary case), another name
    (recovered), and ``None`` (the question does not apply — an archive
    recovers its members one by one, and a document arrives already decoded
    from the extractor).

    Not covered by DD-6-D: that ban is on ``error_message``, a developer
    string with library vocabulary in it. This is an encoding name.
    """
    safety = submission.safety_result
    if not isinstance(safety, dict):
        return None
    value = safety.get("recovered_encoding")
    return value if isinstance(value, str) and value else None


def material_label(
    *,
    title: str | None,
    summary_title: str | None,
    filename: str | None,
    source_type: str,
    order: int,
) -> str:
    """Display label for an authored document: the name its author gave it, else
    the title of its active summary, else the filename, else a derived
    ``{source_type} #{order}``.

    ``title`` is the author's word only: the summary's title is read when the
    label is composed and never copied into that column, so a reprocessing
    renames a document its author left alone and no other. A blank summary
    title is none. A test written in the system always has a ``title`` —
    nothing creates it without, and it has no summary to be named by.

    One helper for these surfaces (6.HC), so the homework-cost drill-down
    composes the SAME task label the portal materials tree shows (same house
    rule as :func:`curated_verdict`). The spending reports are not among them:
    ``billing.costs.task_titles`` still names a task by its ``title`` or its
    filename, never by its summary. Field-based rather than doc-based so the
    cost route, which holds only the aggregated raw columns, can call it
    without materialising an ORM object. ``summary_title`` has no default: a
    caller that does not read it would call the same material something else.
    """
    return (
        title or (summary_title or "").strip() or filename or f"{source_type} #{order}"
    )
