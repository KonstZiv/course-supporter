"""Who runs one stage of a submission path, and how one is added (task 03).

Purpose:
    The body of the new path walks a list of stage NAMES and knows nothing about
    what any of them means (architectural invariant 2). This module is the other
    half of that: a name resolves to an executor, the executor is handed one
    stage description and one submission context, and it answers what the stage
    decided.

Interface:
    An executor is ``async (StageContext) -> StageOutcome``. It receives the
    stage's own description from ``config/submission_paths.yaml`` — for a
    model stage its ladder, ceilings, prompt and limits; for a code stage only
    that it is code (task 10, K5) — and returns one of three answers: "carry on",
    "the path ends here, in this state, for this reason", or "hold the revision
    here, for this reason" (task 09b). It writes its own verdict and nothing
    else: the submission's state and the run's checkpoint are the body's, and
    what happens next is the body's decision, never the executor's. The one
    thing beyond its verdict an executor may do is put OTHER revisions back in
    the queue (``StageContext.arq``; the evaluation stage, task 09b).

    :func:`register_stage_executor` adds one under a name,
    :func:`get_stage_executor` resolves one, and
    :func:`missing_stage_executors` is the startup check: a stage the
    configuration lists and nobody can run — of either kind — stops the boot
    instead of a submission (the same rule as a hole in the file,
    mentor-rebuild task 02).

Replacing one:
    Register a different function under the same name before the first
    submission is routed — the body resolves the name at each stage, so nothing
    else changes. The executors here are thin on purpose. The first two ask
    today's own function to do the work, through the ONE additive argument that
    function grew (:class:`~course_supporter.llm.stage_router.StageExecution`),
    so the new path and today's Mentor cannot drift into two ideas of what a
    safety check or an attempt classifier is. The evaluation of a text task's
    criteria and the explanation of its verdicts have no counterpart in
    today's Mentor; their work lives in
    :mod:`course_supporter.homework.criteria_evaluation` and
    :mod:`course_supporter.homework.review_explanation`, each handed the same
    argument. The search for course links is a code stage, with no router to
    hand anything to; its work lives in
    :mod:`course_supporter.homework.course_links`.

    A project's evaluation and explanation (chain K4) are the same two
    executors under their own names — ``project_criteria_evaluation`` and
    ``project_review_explanation`` — so the stages take their own prompts and
    ceilings from the configuration and no logic is copied: the door already
    hands the evaluation a project's student files as the work, its base for
    the rule on the author's quotes and its delta context as the text.

    A text type's submission that carries the student's replies (task 12a,
    K4) is judged and explained by the same two executors under two more
    names — ``criteria_evaluation_with_replies`` and
    ``review_explanation_with_replies`` — each with its own prompt; the work
    each name adds (the replies shown, the answers kept) lives beside the
    work it adds to, switched on by the stage's name.

Extending:
    A new stage is a definition in the configuration plus a function registered
    here. Nothing in the body changes, and the startup check refuses the
    configuration until the function exists.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import structlog

from course_supporter.homework.path_checkpoint import FreezeReason
from course_supporter.homework.path_config import (
    REPLY_ANSWER_STAGE,
    REPLY_TOPIC_STAGE,
    ModelStage,
)
from course_supporter.llm.ladder_config import LadderEntry, StageConfig
from course_supporter.llm.stage_router import StageExecution
from course_supporter.models.source import AssignmentType

if TYPE_CHECKING:
    from collections.abc import Collection

    from arq.connections import ArqRedis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.homework.criteria_verdicts import WorkFile
    from course_supporter.homework.doors import DoorReading
    from course_supporter.homework.earlier_review import EarlierWorkSource
    from course_supporter.homework.path_config import PathConfig, PathKey, PathStage
    from course_supporter.llm.stage_router import StageRouter
    from course_supporter.security.schemas import CourseContext
    from course_supporter.storage.orm import HomeworkSubmission

logger = structlog.get_logger(__name__)

SAFETY = "safety"
ATTEMPT_CLASSIFIER = "attempt_classifier"
CRITERIA_EVALUATION = "criteria_evaluation"
COURSE_LINK_LOOKUP = "course_link_lookup"
REVIEW_EXPLANATION = "review_explanation"
PROJECT_CRITERIA_EVALUATION = "project_criteria_evaluation"
PROJECT_REVIEW_EXPLANATION = "project_review_explanation"
CRITERIA_EVALUATION_WITH_REPLIES = "criteria_evaluation_with_replies"
REVIEW_EXPLANATION_WITH_REPLIES = "review_explanation_with_replies"


@dataclass(frozen=True, slots=True)
class StageContext:
    """Everything an executor is given, and nothing it is not.

    No job id: an executor records its OWN verdict — the safety result, the
    classifier's verdict, the verdicts on criteria, their explanation —
    because that trace belongs to the stage that produced it and to nothing
    else. What it must NOT touch is the submission's state or the run's
    checkpoint: those say where the whole path stands, and the body writes
    them in one place so they cannot be written from two.

    ``session_factory`` is for work that must not run inside the body's
    session: the criteria list is composed in short sessions of its own, none
    held across the model call (task 08).

    ``door`` is what the doors read (task 11, decision 9): ``submission_text``
    is its text, and the rest -- what was not opened, how the file was read,
    what the signal screen noticed -- is for the safety stage and the trace,
    never for a stage that reviews the work. The safety stage reads
    ``door.safety_text`` instead: the same files without the block naming what
    was not opened, which is written for the reviewing stages; for a project,
    ``door.student_files_text`` -- its student's files alone (chain K4).
    ``work`` is the work file by file, for a stage that has to find a quote in
    it (task 09b): the files the text carries for a file or an archive; for a
    project, the student's files new or changed against the author's base
    (project chain K1), while ``door.base_files`` is the base itself, which a
    quote is told apart from (chain K3) and ``submission_text`` the delta
    context in its frames. Empty only for a test, whose door reads no files.

    ``arq`` is the queue, for the one thing an executor may do beyond its own
    verdict: put OTHER revisions back in it. The evaluation stage, having got
    the criteria list its task waited for, continues the revisions of the same
    task held for that list (task 09b, ``PRE-FLIGHT.md`` 9.2, entry 1). It is
    never used for this submission, whose state stays the body's. ``None``
    where no queue is at hand (a test that does not need one); the stage then
    leaves the others to the other two entries.

    ``config`` is the submission-path file the body chose the path by: a
    stage that reads the student's replies asks it whether the type takes
    them, as the body did (task 12a, K4). ``None`` — the cached file, the one
    the body reads in production.

    ``earlier_work`` is where the work of the student's earlier attempt is
    read from, for the evaluation of a repeated attempt of a text type (task
    13, K4; ``homework/earlier_review.py``): the body hands production's, the
    attempt's file in S3 read by the doors' own code. ``None`` — no source at
    hand (a test that does not need one): the earlier work is then
    unavailable, and the memory says so.
    """

    session: AsyncSession
    router: StageRouter
    submission: HomeworkSubmission
    submission_text: str
    language: str | None
    path_key: PathKey
    stage_name: str
    stage: PathStage
    session_factory: async_sessionmaker[AsyncSession]
    door: DoorReading | None = None
    work: tuple[WorkFile, ...] = ()
    arq: ArqRedis | None = None
    config: PathConfig | None = None
    earlier_work: EarlierWorkSource | None = None


@dataclass(frozen=True, slots=True)
class StageOutcome:
    """What a stage decided: carry on, end the path here, or hold it here.

    ``terminal_status`` is a stored submission status (``mismatch``,
    ``rejected``…) and means the path is finished — not frozen, not failed:
    the stage reached an answer and that answer ends the submission.
    ``reason_code`` travels with it to the surface, which picks the words.

    ``freeze_reason`` means the stage cannot run YET and has spent nothing: the
    body holds the revision at this stage, unfinished, exactly as it holds one
    at a spent ceiling, and a continuation runs the stage again later.
    """

    carry_on: bool
    terminal_status: str | None = None
    reason_code: str | None = None
    freeze_reason: FreezeReason | None = None

    @classmethod
    def ok(cls) -> StageOutcome:
        """The stage is done and the next one may run."""
        return cls(carry_on=True)

    @classmethod
    def ends_path(cls, status: str, reason_code: str) -> StageOutcome:
        """The stage reached an answer that finishes the submission."""
        return cls(carry_on=False, terminal_status=status, reason_code=reason_code)

    @classmethod
    def freezes(cls, reason: FreezeReason) -> StageOutcome:
        """The stage cannot run yet: hold the revision here, for ``reason``."""
        return cls(carry_on=False, freeze_reason=reason)


StageExecutor = Callable[[StageContext], Awaitable[StageOutcome]]

_EXECUTORS: dict[str, StageExecutor] = {}


def register_stage_executor(name: str, executor: StageExecutor) -> None:
    """Register (or replace) the executor for one stage name."""
    _EXECUTORS[name] = executor


def get_stage_executor(name: str) -> StageExecutor:
    """The executor for ``name``.

    Raises:
        KeyError: when no executor is registered — a configuration the startup
            check should have refused (:func:`missing_stage_executors`).
    """
    return _EXECUTORS[name]


_RUN_BY_THE_REPLY_SCREEN: Final = frozenset({REPLY_TOPIC_STAGE})
"""A stage the file defines that no path lists and the reply screen runs itself.

A path walks its stages through an executor; the screen asks the topic
question directly (``homework/reply_topic.py``) and the boot refuses a path
that lists the stage (``validate_path_config``), so an executor would never
be called.
"""

_RUN_BY_A_JOB_OF_ITS_OWN: Final = frozenset({REPLY_ANSWER_STAGE})
"""A stage no path lists either: the answer given at once to one reply (M-74,
``homework/reply_answering.py``) runs it, and the boot refuses it on a path."""


def missing_stage_executors(stage_names: Collection[str]) -> list[str]:
    """Stage names the configuration lists that nobody can run, sorted.

    Empty means every described stage has an executor, but for the stages run
    outside a path (:data:`_RUN_BY_THE_REPLY_SCREEN`,
    :data:`_RUN_BY_A_JOB_OF_ITS_OWN`). The startup
    check turns a non-empty answer into a refusal to boot: a stage discovered
    at submission time would fail one student's work for a mistake made in a
    file.
    """
    return sorted(
        name
        for name in set(stage_names)
        if name not in _EXECUTORS
        and name not in _RUN_BY_THE_REPLY_SCREEN | _RUN_BY_A_JOB_OF_ITS_OWN
    )


def validate_stage_executors(stage_names: Collection[str]) -> None:
    """Refuse to boot when a described stage has nobody to run it.

    The startup twin of the configuration's own checks (mentor-rebuild task 02):
    a hole stops the boot, never a submission. Every stage the configuration
    defines needs one, a model stage and a code stage alike. Called beside
    :func:`~course_supporter.homework.path_config.validate_path_config` in both
    processes.

    Raises:
        ValueError: naming every stage without an executor at once.
    """
    missing = missing_stage_executors(stage_names)
    if missing:
        raise ValueError(
            "Submission path stages without an executor: "
            + ", ".join(f"'{name}'" for name in missing)
            + ". Register one in homework/path_stages.py, or remove the stage "
            "from config/submission_paths.yaml."
        )


def router_stage_config(stage: ModelStage) -> StageConfig:
    """A path stage as the router runs it: the same fields, one decision added.

    ``ModelStage`` and ``StageConfig`` carry the same router-facing fields by
    construction (mentor-rebuild task 03) and their rungs the same four, so this
    is a translation and not a decision — except the stage's output ceiling on
    unpinned rungs, which the router has no notion of. ``deterministic`` is
    router-facing since 2026-11-13: until then it was dropped here, so no
    request of a path stage was sent any differently for it.
    """
    return StageConfig(
        prompt_ref=stage.prompt_ref,
        requires=list(stage.requires),
        ladder=[
            LadderEntry(
                provider=rung.provider,
                model=rung.model,
                reasoning=rung.reasoning,
                # An unpinned rung takes the stage's output ceiling, not the
                # model's: the router has no notion of a stage ceiling and
                # would fall back to the registry cap (65536 for
                # gemini-3.5-flash-lite), which then both goes on the wire
                # and prices the attempt far past the money ceiling. Pinned
                # here, the one number serves the request and the estimate.
                max_output_tokens=(
                    rung.max_output_tokens or stage.ceilings.output_tokens
                ),
            )
            for rung in stage.ladder
        ],
        input_budget_ratio=stage.input_budget_ratio,
        record_output=stage.record_output,
        deterministic=stage.deterministic,
    )


def _execution(context: StageContext) -> StageExecution:
    """Map a path stage's description onto how the router should run it.

    The stage itself through :func:`router_stage_config`. The three limits that
    have no counterpart on a ladder stage — no descent past a spent output
    ceiling, the money ceiling, and the stage's output ceiling on unpinned
    rungs — are what make it a path stage rather than a copy of one.

    Raises:
        TypeError: The stage is a code stage — it has no ladder to run.
    """
    stage = context.stage
    if not isinstance(stage, ModelStage):
        msg = f"stage {context.stage_name!r} is a code stage: no model runs it"
        raise TypeError(msg)
    return StageExecution(
        stage=router_stage_config(stage),
        stage_name=context.stage_name,
        stop_on_output_ceiling=True,
        money_ceiling_usd=stage.ceilings.money_usd,
    )


async def run_safety_stage(context: StageContext) -> StageOutcome:
    """The model safety check, as a stage of the path.

    Today's own function does the work — prompt, parse, verdict — through its
    one additive argument, so the new path and today's Mentor cannot end up with
    two ideas of what is safe. It is shown what today's Mentor shows it (task
    11, decisions 9-10): the student's files without the block naming what was
    not opened (``DoorReading.safety_text``; for a project, its student's
    files alone -- :func:`_safety_input`), the course and the topic the work
    is for, the signal screen's flags and the student's comment; and the
    verdict carries what the doors read onto the trace. What is this module's
    is the reaction: an unsafe
    verdict ends the submission at ``rejected``, and the reason code the surface
    phrases is the one the read path already knows for a Stage 2 refusal.
    """
    from course_supporter.homework.doors import carry_door_reading
    from course_supporter.security.stage2 import run_stage2_safety_check

    door = context.door
    verdict = await run_stage2_safety_check(
        _safety_input(context),
        router=context.router,
        course_context=await course_context_of(context.session, context.submission),
        execution=_execution(context),
        screen_flags=door.flags if door is not None else (),
        student_note=context.submission.student_note,
    )
    if door is not None:
        carry_door_reading(verdict, door)
    from course_supporter.storage.homework_repository import HomeworkRepository

    await HomeworkRepository(context.session).store_safety_result(
        context.submission.id, verdict.model_dump(mode="json")
    )
    if verdict.is_safe:
        return StageOutcome.ok()
    logger.info(
        "path_stage_safety_refused",
        submission_id=str(context.submission.id),
        violations=[v.value for v in verdict.violations],
    )
    return StageOutcome.ends_path("rejected", "stage2_rejected")


def _safety_input(context: StageContext) -> str:
    """What the safety check reads: the student's own text, and none of ours.

    The one branch on the type in the safety stage (chain K4). A project's
    door reads a delta context for the reviewing stages, which opens with the
    platform's trusted block and carries the author's files beside the
    student's; the check reads the student's files alone
    (:attr:`~course_supporter.homework.doors.DoorReading.student_files_text`).
    Every other type's text is its files, and the check reads them without
    the block naming what was not opened (``DoorReading.safety_text``, #619).
    Today's Mentor never comes here: its own body hands Stage 2
    ``safety_text``, as before.
    """
    door = context.door
    if door is None:
        return context.submission_text
    if context.path_key.task_type is AssignmentType.PROJECT:
        return door.student_files_text
    return door.safety_text


async def course_context_of(
    session: AsyncSession, submission: HomeworkSubmission
) -> CourseContext:
    """The course and the topic the work is for, as today's Mentor builds it.

    The same four fields from the same two nodes (``api/tasks.py``); a node
    that is gone leaves its fields empty rather than failing the stage. The
    reply screen shows the safety check the same context for a reply
    (``homework/reply_screen.py``, task 12a), so the two judge ``off_topic``
    against one course.
    """
    from course_supporter.security.schemas import CourseContext
    from course_supporter.storage.course_node_repository import (
        CourseNodeRepository,
    )

    nodes = CourseNodeRepository(session)
    course = await nodes.get_by_id(submission.course_node_id)
    target = await nodes.get_by_id(submission.node_id)
    return CourseContext(
        course_title=course.title if course else "",
        course_description=(course.description or "") if course else "",
        node_title=target.title if target else "",
        node_description=(target.description or "") if target else "",
    )


async def run_attempt_classifier_stage(context: StageContext) -> StageOutcome:
    """ "Does this look like an attempt at the task?", as a stage of the path.

    The same classifier and the same threshold as today
    (``config/sanity.yaml``): a high-confidence mismatch ends the submission,
    a match or a low-confidence mismatch carries on with nothing injected into
    what follows. The verdict is the student's answer, not an error — the
    portal has said so in those words since the doors pass, and the reason code
    is the one it already keys that article on.
    """
    from course_supporter.agents.sanity import SanityAgent
    from course_supporter.homework.sanity_config import get_sanity_config
    from course_supporter.homework.sanity_gate import is_gated
    from course_supporter.homework.task_context import load_task_context
    from course_supporter.language import display_name
    from course_supporter.storage.homework_repository import HomeworkRepository

    title, description, text = await load_task_context(
        context.session, context.submission.authored_document_id
    )
    classification = await SanityAgent(context.router).classify(
        task_title=title,
        task_description=description,
        task_text=text,
        submission_text=context.submission_text,
        language=display_name(context.language) if context.language else None,
        execution=_execution(context),
    )
    await HomeworkRepository(context.session).store_sanity_result(
        context.submission.id, classification.model_dump(mode="json")
    )
    if not is_gated(classification, get_sanity_config().confidence_threshold):
        return StageOutcome.ok()
    logger.info(
        "path_stage_attempt_classifier_gated",
        submission_id=str(context.submission.id),
        confidence=classification.confidence,
    )
    return StageOutcome.ends_path("mismatch", "mismatch")


async def run_criteria_evaluation_stage(context: StageContext) -> StageOutcome:
    """Verdicts on the criteria of a task, as a stage of the path (09b).

    The work is ``criteria_evaluation.evaluate_criteria``; this function hands
    it the stage's description translated for the router, as the two executors
    above hand theirs to today's functions. Registered three times: as
    ``criteria_evaluation`` for a text type, as
    ``project_criteria_evaluation`` for a project (chain K4) and as
    ``criteria_evaluation_with_replies`` for a text type's submission with
    the student's replies (task 12a, K4) — one function, three descriptions,
    each with its own prompt.
    """
    from course_supporter.homework.criteria_evaluation import evaluate_criteria

    return await evaluate_criteria(context, execution=_execution(context))


async def run_course_link_lookup_stage(context: StageContext) -> StageOutcome:
    """The search for course links of the failed criteria, as a stage (task 10).

    A code stage: no router, no ladder, nothing paid for. The work is
    ``course_links.look_up_course_links``; it writes what it found for the
    explanation stage that follows, and the path carries on whatever it found
    — no place to point to is an answer, not a stop.
    """
    from course_supporter.homework.course_links import look_up_course_links

    await look_up_course_links(context.session, context.submission)
    return StageOutcome.ok()


async def run_review_explanation_stage(context: StageContext) -> StageOutcome:
    """The explanation of a task's verdicts, as a stage of the path (09b).

    The work is ``review_explanation.explain_verdicts``; this function hands
    it the stage's description translated for the router. Registered three
    times, as the evaluation is: ``review_explanation``,
    ``project_review_explanation`` (chain K4) and
    ``review_explanation_with_replies`` (task 12a, K4).
    """
    from course_supporter.homework.review_explanation import explain_verdicts

    return await explain_verdicts(context, execution=_execution(context))


register_stage_executor(SAFETY, run_safety_stage)
register_stage_executor(ATTEMPT_CLASSIFIER, run_attempt_classifier_stage)
register_stage_executor(CRITERIA_EVALUATION, run_criteria_evaluation_stage)
register_stage_executor(COURSE_LINK_LOOKUP, run_course_link_lookup_stage)
register_stage_executor(REVIEW_EXPLANATION, run_review_explanation_stage)
# A project's two (chain K4): the same functions, under the names its own
# stage descriptions — prompts and ceilings — are written under.
register_stage_executor(PROJECT_CRITERIA_EVALUATION, run_criteria_evaluation_stage)
register_stage_executor(PROJECT_REVIEW_EXPLANATION, run_review_explanation_stage)
# The path with the student's replies (task 12a, K4): the same functions again.
register_stage_executor(CRITERIA_EVALUATION_WITH_REPLIES, run_criteria_evaluation_stage)
register_stage_executor(REVIEW_EXPLANATION_WITH_REPLIES, run_review_explanation_stage)
