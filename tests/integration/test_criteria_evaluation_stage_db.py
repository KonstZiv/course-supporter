"""The evaluation stage against a live database (mentor-rebuild task 09b, K3).

The stage's own locks, with the stage's real description from
``config/submission_paths.yaml``, the real rules, the real verdict repository —
and two doubles: the router (the alternative is a paid call) and the source of
the criteria list (composing one is task 08's, locked there). ``TASK.md``
section 5:

* lock 4 — a quote the work does not have gives no "met"; only the verdicts
  that cannot stand are asked about again, each with its reason, of the rung
  that answered; a second failure reads "not met", flagged for the author;
* lock 5 — the safeguard keeps an earlier "met" of the same list whose quote
  is still in the work, says so in the row and in the log; another list's
  verdict is not kept;
* lock 6 — without a list the revision is held and no evaluation call is
  made;
* an answer cut off at the output ceiling stops the stage after one paid call
  and writes nothing;
* K4 — a stage that got the list puts back the task's revisions that wait for
  it, in a session of its own, and a queue that refuses costs this submission
  nothing;
* project chain K3 — a quote of the project's base is asked about again; a
  second one, or a "met" taken back, is written "not met" with
  ``quote_from_base``; a task without a base is asked exactly as before.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from arq.connections import ArqRedis
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.agents.criteria_evaluator import EvaluationInput
from course_supporter.agents.criteria_evaluator import (
    render_context as evaluation_render_context,
)
from course_supporter.agents.review_explainer import ExplanationInput, render_context
from course_supporter.criteria_kinds import (
    CriteriaLayer,
    RepeatReason,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework.criteria_evaluation import (
    course_language,
    evaluate_criteria,
)
from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.criteria_list_service import (
    CriteriaInForce,
    CriteriaUnavailable,
    UnavailableReason,
)
from course_supporter.homework.criteria_verdicts import (
    MAX_QUOTE_CHARS,
    RepeatItem,
    WorkFile,
    is_passed,
    score_percent,
)
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.first_answer_store import first_answer_ttl_s
from course_supporter.homework.judged_list import judged_layer
from course_supporter.homework.path_checkpoint import FreezeReason
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    load_path_config,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    StageContext,
    StageOutcome,
    _execution,
)
from course_supporter.homework.task_context import load_task_context
from course_supporter.homework.verdict_explanation import explanation_facts
from course_supporter.llm.error_categories import (
    ErrorCategory,
    LadderExhaustedError,
    LadderStop,
)
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.llm.ladder_config import LadderConfig, StageConfig
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMResponse
from course_supporter.llm.stage_router import StageResult, StageRouter
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import CommentAuthor, CommentKind, CommentTopic
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    RemarkComment,
    Student,
    SubmissionCriterionVerdict,
    Tenant,
)
from course_supporter.storage.student_repository import StudentRepository
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
    VerdictRecord,
)
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LIST_ID = uuid.UUID("01999999-0000-7000-8000-0000000000a1")
_OTHER_LIST_ID = uuid.UUID("01999999-0000-7000-8000-0000000000a2")

_WORK = (
    "def fibonacci(n):\n"  # 1
    "    if n < 2:\n"  # 2
    "        return n\n"  # 3
    "    return fibonacci(n - 1) + fibonacci(n - 2)\n"  # 4
)
_FILES = (WorkFile("solution.py", _WORK, True),)
_C1_QUOTE = "def fibonacci(n):"
_P1_QUOTE = "return fibonacci(n - 1) + fibonacci(n - 2)"
_P2_MISSING = "Немає жодного тесту."


def _criterion(cid: str, weight: str, points: int = 0) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}",
            "evidence": f"What shows {cid}",
            "weight": weight,
            "check_method": "mandatory_points" if points else "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [
                {"id": f"{cid}.p{n}", "text": f"Point {n} of {cid}"}
                for n in range(1, points + 1)
            ],
        }
    )


_CRITERIA = (_criterion("c1", "must"), _criterion("c2", "should", points=2))


def _in_force(source_id: uuid.UUID = _LIST_ID) -> CriteriaInForce:
    return CriteriaInForce(
        criteria=_CRITERIA, layer=CriteriaLayer.MODEL, source_id=source_id
    )


def _met(item: str, quote: str | None) -> dict[str, Any]:
    return {"id": item, "verdict": "met", "quote": quote, "missing": None}


def _not_met(item: str, missing: str | None = _P2_MISSING) -> dict[str, Any]:
    return {"id": item, "verdict": "not_met", "quote": None, "missing": missing}


def _answer(*verdicts: dict[str, Any]) -> str:
    return json.dumps({"verdicts": list(verdicts)}, ensure_ascii=False)


_ALL_STAND = _answer(_met("c1", _C1_QUOTE), _met("c2.p1", _P1_QUOTE), _not_met("c2.p2"))


class _Source:
    """The criteria source double: answers what the test says, counts asks."""

    def __init__(self, answer: CriteriaInForce | CriteriaUnavailable) -> None:
        self._answer = answer
        self.asked: list[uuid.UUID] = []

    async def get_or_compose(
        self, authored_document_id: uuid.UUID
    ) -> CriteriaInForce | CriteriaUnavailable:
        self.asked.append(authored_document_id)
        return self._answer


class _Router:
    """Router double: records each request, runs the validator, answers.

    ``by`` names the rung that answered each request — the first of the ladder
    it was handed, unless the test says another. ``call_ids`` are the register
    rows the router names as the answering calls, one per request; none — no
    row, as a router without a register.
    """

    def __init__(
        self,
        *contents: str | Exception,
        by: tuple[str, str] | None = None,
        call_ids: tuple[uuid.UUID, ...] = (),
    ) -> None:
        self._contents = list(contents)
        self._by = by
        self._call_ids = list(call_ids)
        self.requests: list[dict[str, Any]] = []

    async def execute_stage(
        self,
        stage: StageConfig,
        stage_name: str,
        /,
        *,
        response_validator: Callable[[str], None] | None = None,
        contents: Any = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        stop_on_output_ceiling: bool = False,
        money_ceiling_usd: float | None = None,
        repeat_on_rung: int | None = None,
        **render: Any,
    ) -> StageResult:
        self.requests.append(
            {
                "stage_name": stage_name,
                "ladder": [(r.provider, r.model) for r in stage.ladder],
                "money_ceiling_usd": money_ceiling_usd,
                "stop_on_output_ceiling": stop_on_output_ceiling,
                "repeat_on_rung": repeat_on_rung,
                "render": render,
            }
        )
        content = self._contents.pop(0)
        if isinstance(content, Exception):
            raise content
        if response_validator is not None:
            response_validator(content)
        provider, model = self._by or (stage.ladder[0].provider, stage.ladder[0].model)
        self._by = None
        return StageResult(
            content=content,
            provider_used=provider,
            model_used=model,
            attempt_count=1,
            call_id=self._call_ids.pop(0) if self._call_ids else None,
        )


async def _task(
    session: AsyncSession, root: CourseNode, *, language: str | None = None
) -> AuthoredDocument:
    doc = AuthoredDocument(
        course_node_id=root.id,
        course_root_id=root.id,
        source_type="text",
        source_url="https://example.com/task",
        task_type="task",
        language=language,
    )
    session.add(doc)
    await session.flush()
    return doc


async def _submission(
    session: AsyncSession,
    *,
    tenant: Tenant,
    student: Student,
    root: CourseNode,
    doc: AuthoredDocument,
) -> HomeworkSubmission:
    return await HomeworkRepository(session).create(
        tenant_id=tenant.id,
        student_id=student.id,
        course_node_id=root.id,
        node_id=root.id,
        authored_document_id=doc.id,
        file_url="s3://bucket/solution.py",
        file_type="text/plain",
        original_filename="solution.py",
    )


@pytest.fixture()
async def root(db_session: AsyncSession, seed_tenant: Tenant) -> CourseNode:
    node = make_root_course_node(tenant_id=seed_tenant.id, title="Course", order=0)
    db_session.add(node)
    await db_session.flush()
    return node


@pytest.fixture()
async def student(db_session: AsyncSession, seed_tenant: Tenant) -> Student:
    return await StudentRepository(db_session).create(
        tenant_id=seed_tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )


@pytest.fixture()
async def doc(db_session: AsyncSession, root: CourseNode) -> AuthoredDocument:
    return await _task(db_session, root)


@pytest.fixture()
async def submission(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    student: Student,
    root: CourseNode,
    doc: AuthoredDocument,
) -> HomeworkSubmission:
    return await _submission(
        db_session, tenant=seed_tenant, student=student, root=root, doc=doc
    )


class _EarlierWorks:
    """The earlier works as the doors would read them, by submission id
    (``earlier_review.EarlierWorkSource``); the ids it was asked for kept."""

    def __init__(self, works: dict[uuid.UUID, tuple[WorkFile, ...]]) -> None:
        self._works = works
        self.asked: list[uuid.UUID] = []

    async def read(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> DoorReading:
        del session
        self.asked.append(submission.id)
        files = self._works[submission.id]
        return DoorReading(
            text="\n".join(f"--- {f.name} ---\n{f.text}" for f in files),
            files=files,
        )


def _context(
    session: AsyncSession,
    router: Any,
    submission: HomeworkSubmission,
    *,
    work: tuple[WorkFile, ...] = _FILES,
    submission_text: str = _WORK,
    door: DoorReading | None = None,
    earlier_work: _EarlierWorks | None = None,
) -> StageContext:
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    return StageContext(
        session=session,
        router=router,
        submission=submission,
        submission_text=submission_text,
        language="ukr",
        path_key=PathKey(AssignmentType.TASK, SubmissionState.FIRST),
        stage_name=CRITERIA_EVALUATION,
        stage=config.stages[CRITERIA_EVALUATION],
        session_factory=AsyncMock(),
        door=door,
        work=work,
        earlier_work=earlier_work,
    )


async def _evaluate(
    session: AsyncSession,
    router: Any,
    submission: HomeworkSubmission,
    *,
    source: _Source | None = None,
    work: tuple[WorkFile, ...] = _FILES,
    submission_text: str = _WORK,
    door: DoorReading | None = None,
    earlier_work: _EarlierWorks | None = None,
) -> StageOutcome:
    context = _context(
        session,
        router,
        submission,
        work=work,
        submission_text=submission_text,
        door=door,
        earlier_work=earlier_work,
    )
    return await evaluate_criteria(
        context,
        execution=_execution(context),
        criteria_source=source or _Source(_in_force()),
    )


async def _rows(
    session: AsyncSession, submission: HomeworkSubmission
) -> dict[str, SubmissionCriterionVerdict]:
    rows = await SubmissionVerdictRepository(session).list_for_submission(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    return {row.item_id: row for row in rows}


class TestOneRequestWhenEveryVerdictStands:
    async def test_the_rows_are_written_with_their_places(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(_ALL_STAND)

        outcome = await _evaluate(db_session, router, submission)

        assert outcome == StageOutcome.ok()
        (request,) = router.requests
        assert request["stage_name"] == CRITERIA_EVALUATION
        assert request["ladder"] == [
            ("dashscope", "qwen3.7-max"),
            ("deepseek_thinking", "deepseek-v4-pro"),
        ]
        assert request["render"]["items"] == ["c1", "c2.p1", "c2.p2"]
        rows = await _rows(db_session, submission)
        assert list(rows) == ["c1", "c2", "c2.p1", "c2.p2"]
        assert rows["c1"].verdict == VerdictValue.MET
        assert (rows["c1"].quote, rows["c1"].quote_file) == (_C1_QUOTE, "solution.py")
        assert (rows["c1"].quote_line_start, rows["c1"].quote_line_end) == (1, 1)
        assert rows["c2.p1"].verdict == VerdictValue.MET
        assert (rows["c2.p1"].quote_line_start, rows["c2.p1"].quote_line_end) == (4, 4)
        assert rows["c2.p2"].verdict == VerdictValue.NOT_MET
        assert rows["c2.p2"].missing == _P2_MISSING
        # c2 is the code's: every point or nothing (decision 3).
        assert rows["c2"].verdict == VerdictValue.NOT_MET
        assert rows["c2"].model_verdict is None
        assert rows["c2"].item_kind == VerdictItemKind.CRITERION
        assert rows["c2"].weight == WeightCategory.SHOULD
        assert {row.criteria_source_id for row in rows.values()} == {_LIST_ID}
        assert not any(row.retried for row in rows.values())


class TestTheRepeat:
    """Lock 4: only what cannot stand is asked again; a second miss is flagged."""

    async def test_only_the_unfound_quote_is_asked_again_of_the_rung_that_answered(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            ),
            _answer(_met("c1", _C1_QUOTE)),
        )

        await _evaluate(db_session, router, submission)

        first, again = router.requests
        assert again["render"]["items"] == ["c1"]
        assert [note["id"] for note in again["render"]["repeat"]] == ["c1"]
        assert again["ladder"] == [("dashscope", "qwen3.7-max")]
        # The repeat keeps the stage's own limits.
        assert again["money_ceiling_usd"] == first["money_ceiling_usd"] == 0.55
        assert again["stop_on_output_ceiling"] is True
        rows = await _rows(db_session, submission)
        assert rows["c1"].verdict == VerdictValue.MET
        assert rows["c1"].quote == _C1_QUOTE
        assert rows["c1"].retried is True
        assert rows["c1"].quote_not_found is False
        assert rows["c2.p1"].retried is False

    async def test_a_quote_not_found_twice_reads_not_met_flagged_for_the_author(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            ),
            _answer(_met("c1", "def fib(n): return n")),
        )

        await _evaluate(db_session, router, submission)

        rows = await _rows(db_session, submission)
        assert rows["c1"].verdict == VerdictValue.NOT_MET
        assert rows["c1"].model_verdict == VerdictValue.MET
        assert rows["c1"].quote_not_found is True
        assert rows["c1"].retried is True
        assert rows["c1"].quote_file is None

    @pytest.mark.parametrize(
        ("said", "reason"),
        [
            pytest.param(_met("c1", None), RepeatReason.NO_QUOTE, id="no-quote"),
            pytest.param(
                _met("c1", "def fibonacci(n):\n    if n < 2:"),
                RepeatReason.QUOTE_NOT_ONE_LINE,
                id="two-lines",
            ),
            pytest.param(
                _met("c1", _C1_QUOTE + "#" * MAX_QUOTE_CHARS),
                RepeatReason.QUOTE_TOO_LONG,
                id="too-long",
            ),
            pytest.param(
                _met("c1", "n < 2:"), RepeatReason.QUOTE_TOO_SHORT, id="too-short"
            ),
            pytest.param(
                _met("c1", "def fib(n): pass"),
                RepeatReason.QUOTE_NOT_FOUND,
                id="not-found",
            ),
            pytest.param(
                _not_met("c1", None), RepeatReason.NO_SENTENCE, id="no-sentence"
            ),
        ],
    )
    async def test_each_defect_of_one_verdict_is_asked_again_with_its_reason(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        said: dict[str, Any],
        reason: RepeatReason,
    ) -> None:
        router = _Router(
            _answer(said, _met("c2.p1", _P1_QUOTE), _not_met("c2.p2")),
            _answer(_met("c1", _C1_QUOTE)),
        )

        await _evaluate(db_session, router, submission)

        _, again = router.requests
        (note,) = again["render"]["repeat"]
        assert note["id"] == "c1"
        assert note["problem"] == RepeatItem("c1", reason).feedback

    async def test_the_row_keeps_the_reason_the_repeat_named(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        """The trace of a repeat: each asked item's row says why it was asked."""
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2", None),
            ),
            # The repeat mends both: the rows still name the first answer's
            # defects, as the request did.
            _answer(_met("c1", _C1_QUOTE), _not_met("c2.p2")),
        )

        await _evaluate(db_session, router, submission)

        rows = await _rows(db_session, submission)
        assert (rows["c1"].verdict, rows["c1"].retried) == (VerdictValue.MET, True)
        assert rows["c1"].repeat_reason == RepeatReason.QUOTE_NOT_FOUND
        assert rows["c2.p2"].retried is True
        assert rows["c2.p2"].repeat_reason == RepeatReason.NO_SENTENCE
        assert (rows["c2.p1"].retried, rows["c2.p1"].repeat_reason) == (False, None)
        assert (rows["c2"].retried, rows["c2"].repeat_reason) == (False, None)
        # The reason on the row is the one the repeated request gave the model.
        _, again = router.requests
        assert {note["id"]: note["problem"] for note in again["render"]["repeat"]} == {
            row.item_id: RepeatItem(
                row.item_id, RepeatReason(row.repeat_reason)
            ).feedback
            for row in rows.values()
            if row.repeat_reason is not None
        }

    async def test_when_the_fallback_answered_the_repeat_goes_to_it_alone(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            ),
            _answer(_met("c1", _C1_QUOTE)),
            by=("deepseek_thinking", "deepseek-v4-pro"),
        )

        await _evaluate(db_session, router, submission)

        _, again = router.requests
        assert again["ladder"] == [("deepseek_thinking", "deepseek-v4-pro")]


class TestTheTracesOfTheCalls:
    """2026-11-16: the repeat is told from the first request, each verdict
    names its call, and a retried item keeps the model's first word."""

    @staticmethod
    async def _calls(
        session: AsyncSession, submission: HomeworkSubmission, count: int
    ) -> tuple[uuid.UUID, ...]:
        job = Job(
            tenant_id=submission.tenant_id,
            job_type="homework_processing",
            subject_type="homework_submission",
            subject_id=submission.id,
        )
        session.add(job)
        await session.flush()
        calls = [
            ExternalServiceCall(
                job_id=job.id,
                action=CRITERIA_EVALUATION,
                provider="dashscope",
                model_id="qwen3.7-max",
                success=True,
            )
            for _ in range(count)
        ]
        session.add_all(calls)
        await session.flush()
        return tuple(call.id for call in calls)

    async def test_each_verdict_names_the_call_it_stands_on(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        first_call, repeat_call = await self._calls(db_session, submission, 2)
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            ),
            _answer(_not_met("c1")),
            call_ids=(first_call, repeat_call),
        )

        await _evaluate(db_session, router, submission)

        rows = await _rows(db_session, submission)
        assert rows["c1"].answered_by_call_id == repeat_call
        # The repeat took back the first "met": the change is in the row.
        assert (rows["c1"].first_model_verdict, rows["c1"].model_verdict) == (
            VerdictValue.MET,
            VerdictValue.NOT_MET,
        )
        for item in ("c2.p1", "c2.p2"):
            assert rows[item].answered_by_call_id == first_call
            assert rows[item].first_model_verdict is None
        assert rows["c2"].answered_by_call_id is None

    @pytest.mark.parametrize(
        ("by", "position"),
        [
            (None, 1),
            (("deepseek_thinking", "deepseek-v4-pro"), 2),
        ],
        ids=["first-rung", "fallback"],
    )
    async def test_the_repeat_is_marked_with_the_rung_it_goes_to(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        by: tuple[str, str] | None,
        position: int,
    ) -> None:
        router = _Router(
            _answer(
                _met("c1", "def fib(n): pass"),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            ),
            _answer(_met("c1", _C1_QUOTE)),
            by=by,
        )

        await _evaluate(db_session, router, submission)

        first, again = router.requests
        assert first["repeat_on_rung"] is None
        assert again["repeat_on_rung"] == position
        # Without a register row nothing is named, and the verdicts stand.
        rows = await _rows(db_session, submission)
        assert {row.answered_by_call_id for row in rows.values()} == {None}
        assert rows["c1"].verdict == VerdictValue.MET


class TestTheSafeguard:
    """Lock 5: within one list, an earlier "met" still in the work stands."""

    async def _earlier(
        self,
        session: AsyncSession,
        *,
        tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
        source_id: uuid.UUID,
    ) -> HomeworkSubmission:
        earlier = await _submission(
            session, tenant=tenant, student=student, root=root, doc=doc
        )
        await SubmissionVerdictRepository(session).replace_for_submission(
            tenant_id=tenant.id,
            submission_id=earlier.id,
            criteria_layer=CriteriaLayer.MODEL,
            criteria_source_id=source_id,
            records=[
                VerdictRecord(
                    item_id="c1",
                    item_kind=VerdictItemKind.CRITERION,
                    weight=WeightCategory.MUST,
                    verdict=VerdictValue.MET,
                    model_verdict=VerdictValue.MET,
                    quote=_C1_QUOTE,
                    quote_file="solution.py",
                    quote_lines=(1, 1),
                )
            ],
        )
        return earlier

    @staticmethod
    def _says_c1_is_not_met() -> _Router:
        return _Router(
            _answer(
                _not_met("c1", "Функцію не визначено."),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            )
        )

    async def test_an_earlier_met_of_the_same_list_is_kept_and_logged(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        """Its origin's work is this one: no block changed (task 13b)."""
        earlier = await self._earlier(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=root,
            doc=doc,
            source_id=_LIST_ID,
        )
        current = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        works = _EarlierWorks({earlier.id: _FILES})

        with capture_logs() as logs:
            await _evaluate(
                db_session, self._says_c1_is_not_met(), current, earlier_work=works
            )

        rows = await _rows(db_session, current)
        assert rows["c1"].verdict == VerdictValue.MET
        assert rows["c1"].model_verdict == VerdictValue.NOT_MET
        assert rows["c1"].safeguard_submission_id == earlier.id
        assert rows["c1"].quote == _C1_QUOTE
        kept = [e for e in logs if e["event"] == "criteria_evaluation_safeguard_kept"]
        assert [
            (e["item_id"], e["earlier_submission_id"], e["scope"]) for e in kept
        ] == [("c1", str(earlier.id), None)]
        assert works.asked == [earlier.id], "the origin's work read once"

    async def test_the_origin_is_where_the_model_said_met_not_the_kept_row(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        """The chain: the first submission's "met" is the model's own; the
        second's was kept by the safeguard; the third keeps it from the
        first, whose work it reads — never from the second."""
        origin = await self._earlier(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=root,
            doc=doc,
            source_id=_LIST_ID,
        )
        works = _EarlierWorks({origin.id: _FILES})
        second = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        await _evaluate(
            db_session, self._says_c1_is_not_met(), second, earlier_work=works
        )
        assert (await _rows(db_session, second))["c1"].safeguard_fired is True
        third = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )

        await _evaluate(
            db_session, self._says_c1_is_not_met(), third, earlier_work=works
        )

        c1 = (await _rows(db_session, third))["c1"]
        assert (c1.verdict, c1.safeguard_submission_id) == (
            VerdictValue.MET,
            origin.id,
        )
        assert works.asked == [origin.id, origin.id]

    async def test_a_changed_work_keeps_nothing_and_the_reason_is_logged(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        """c1 has no mark: of the whole work, and the origin's work had one
        more function."""
        earlier = await self._earlier(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=root,
            doc=doc,
            source_id=_LIST_ID,
        )
        current = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        then = (WorkFile("solution.py", _WORK + "\n\ndef extra():\n    pass\n", True),)

        with capture_logs() as logs:
            await _evaluate(
                db_session,
                self._says_c1_is_not_met(),
                current,
                earlier_work=_EarlierWorks({earlier.id: then}),
            )

        c1 = (await _rows(db_session, current))["c1"]
        assert (c1.verdict, c1.model_verdict, c1.safeguard_submission_id) == (
            VerdictValue.NOT_MET,
            VerdictValue.NOT_MET,
            None,
        )
        declined = [
            e for e in logs if e["event"] == "criteria_evaluation_safeguard_declined"
        ]
        assert [
            (e["item_id"], e["reason"], e["unscoped"], e["origin_submission_id"])
            for e in declined
        ] == [("c1", "work_changed", True, str(earlier.id))]

    async def test_an_origin_work_not_read_keeps_nothing(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        await self._earlier(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=root,
            doc=doc,
            source_id=_LIST_ID,
        )
        current = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )

        with capture_logs() as logs:
            await _evaluate(
                db_session,
                self._says_c1_is_not_met(),
                current,
                earlier_work=_EarlierWorks({}),
            )

        c1 = (await _rows(db_session, current))["c1"]
        assert (c1.verdict, c1.safeguard_submission_id) == (VerdictValue.NOT_MET, None)
        reasons = [
            e["reason"]
            for e in logs
            if e["event"] == "criteria_evaluation_safeguard_declined"
        ]
        assert reasons == ["origin_unreadable"]
        assert any(e["event"] == "criteria_evaluation_origin_unreadable" for e in logs)

    async def test_another_lists_met_is_not_kept(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        await self._earlier(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=root,
            doc=doc,
            source_id=_OTHER_LIST_ID,
        )
        current = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        router = _Router(
            _answer(
                _not_met("c1", "Функцію не визначено."),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
            )
        )

        await _evaluate(db_session, router, current)

        rows = await _rows(db_session, current)
        assert rows["c1"].verdict == VerdictValue.NOT_MET
        assert rows["c1"].safeguard_submission_id is None


# Task 12a, K2: an earlier attempt judged against the model's list, and an
# author's edit of it — the same ids, and c4 added — that the next is judged by.
_BEFORE = (*_CRITERIA, _criterion("c3", "may"))
# The list of the table below: a "should" (it can be open) and two "may"
# (they never are: Z-5, an optional item gives no state), one list for both
# attempts — the states compare an attempt with the one before ON THE SAME LIST.
_STATED = (
    *_CRITERIA,
    _criterion("c3", "should"),
    _criterion("c4", "may"),
    _criterion("c5", "may"),
)
_REWORKED = (
    "def fib(n):\n"  # 1
    "    if n < 2:\n"  # 2
    "        return n\n"  # 3
    "    return fib(n - 1) + fib(n - 2)\n"  # 4
    "\n"  # 5
    "def test_fib():\n"  # 6
    "    assert fib(10) == 55\n"  # 7
)


class TestTheStateOfEachRemark:
    """Task 12a, K2: the stage writes each row's state with the rows.

    Against the student's earlier attempt at the same version of the task,
    on the same list — the same layer and the same row; an item id names an
    item of one list, and another list's ``c1`` is not this one (Z-5; the
    lists apart: ``TestAListComposedAnewIsAnotherList``). A "may" the work
    does not have gets no state (Z-5). A run of the stage again writes the
    same states.
    """

    @staticmethod
    async def _attempts(
        session: AsyncSession,
        *,
        tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> tuple[HomeworkSubmission, HomeworkSubmission]:
        """The first attempt, reviewed and judged; the second, to be judged."""
        first, second = [
            await _submission(
                session, tenant=tenant, student=student, root=root, doc=doc
            )
            for _ in range(2)
        ]
        await _evaluate(
            session,
            _Router(
                _answer(
                    _met("c1", _C1_QUOTE),
                    _met("c2.p1", _P1_QUOTE),
                    _not_met("c2.p2"),
                    _not_met("c3"),
                    _not_met("c4"),
                    _not_met("c5"),
                )
            ),
            first,
            source=_Source(
                CriteriaInForce(
                    criteria=_STATED, layer=CriteriaLayer.MODEL, source_id=_LIST_ID
                )
            ),
        )
        first.status = "delivered"
        first.task_version = second.task_version = "v1"
        await session.flush()
        return first, second

    @staticmethod
    async def _judge_the_second(
        session: AsyncSession, second: HomeworkSubmission, call: uuid.UUID
    ) -> dict[str, SubmissionCriterionVerdict]:
        await _evaluate(
            session,
            _Router(
                _answer(
                    _not_met("c1", "Функції fibonacci немає."),
                    _met("c2.p1", "return fib(n - 1) + fib(n - 2)"),
                    _met("c2.p2", "assert fib(10) == 55"),
                    _not_met("c3"),
                    _met("c4", "def test_fib():"),
                    _not_met("c5"),
                ),
                call_ids=(call,),
            ),
            second,
            source=_Source(
                CriteriaInForce(
                    criteria=_STATED, layer=CriteriaLayer.MODEL, source_id=_LIST_ID
                )
            ),
            work=(WorkFile("solution.py", _REWORKED, True),),
            submission_text=_REWORKED,
        )
        return await _rows(session, second)

    async def test_every_row_has_its_state_beside_the_calls_traces(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        first, second = await self._attempts(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        (call,) = await TestTheTracesOfTheCalls._calls(db_session, second, 1)

        rows = await self._judge_the_second(db_session, second, call)

        # The first attempt had nothing to compare with: what it did not
        # credit is new.
        assert {
            item: row.remark_state
            for item, row in (await _rows(db_session, first)).items()
        } == {
            "c1": None,
            "c2": "new",
            "c2.p1": None,
            "c2.p2": "new",
            "c3": "new",
            "c4": None,  # a "may" the work lacks: no remark, no state
            "c5": None,
        }
        # The second, row by row, by the table.
        assert {item: row.remark_state for item, row in rows.items()} == {
            "c1": "broken",  # credited then, not now
            "c2": "fixed",  # its points all met now
            "c2.p1": None,  # credited then and now
            "c2.p2": "fixed",  # not credited then, credited now
            "c3": "open",  # not credited then or now
            "c4": None,  # a "may" not met then, met now: nothing said, not fixed
            "c5": None,  # a "may" not met then or now: no remark, never open
        }
        # The traces of the calls (#682) stand beside the state.
        assert {item: row.answered_by_call_id for item, row in rows.items()} == {
            item: None if item == "c2" else call for item in rows
        }

    async def test_the_stage_run_again_writes_the_same_states(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> None:
        """The rows are deleted and written anew — the states with them."""
        _, second = await self._attempts(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        (call,) = await TestTheTracesOfTheCalls._calls(db_session, second, 1)

        once = await self._judge_the_second(db_session, second, call)
        states = {item: row.remark_state for item, row in once.items()}
        assert set(states.values()) == {"broken", "fixed", "open", None}
        again = await self._judge_the_second(db_session, second, call)

        assert {item: row.remark_state for item, row in again.items()} == states
        assert len(again) == len(once) == 7


_C1_MISSING = "Функції fibonacci немає."
_ALL_OPEN = _answer(
    _not_met("c1", _C1_MISSING),
    _met("c2.p1", _P1_QUOTE),
    _not_met("c2.p2"),
    _not_met("c3"),
)
"""c1, c2 (by its point p2) and c3 not met."""
_C1_CREDITED = _answer(
    _met("c1", _C1_QUOTE),
    _met("c2.p1", _P1_QUOTE),
    _not_met("c2.p2"),
    _not_met("c3"),
)
"""The same, but c1 met."""
_C1_GONE = _answer(
    _not_met("c1", _C1_MISSING),
    _met("c2.p1", "return fib(n - 1) + fib(n - 2)"),
    _not_met("c2.p2"),
    _not_met("c3"),
)
"""c1 not met on ``_REWORKED``, whose lines no longer hold c1's quote — so no
earlier "met" of c1 stands by the safeguard: its remark breaks."""

_People = tuple[Tenant, Student, CourseNode, AuthoredDocument]


async def _reply(
    session: AsyncSession,
    review: HomeworkSubmission,
    item_id: str,
    topic: CommentTopic,
    kind: CommentKind = CommentKind.QUESTION,
) -> None:
    """A student's reply under the remark ``item_id`` of ``review``, screened."""
    session.add(
        RemarkComment(
            tenant_id=review.tenant_id,
            student_id=review.student_id,
            authored_document_id=review.authored_document_id,
            task_version=review.task_version,
            submission_id=review.id,
            item_id=item_id,
            author=CommentAuthor.STUDENT.value,
            kind=kind.value,
            body="Чому цей пункт не зараховано?",
            topic=topic.value,
            topic_confidence=0.9,
        )
    )
    await session.flush()


class TestTheRungOfEachHint:
    """Task 12b: the stage writes each criterion's hint rung with its state.

    Read against the earlier attempt's rows (an open remark climbs from its
    rung), the highest rung of the earlier attempts at the same version
    against the same list (a broken one comes back on it), and the student's
    replies under the earlier attempt's review — on the topic only. A point,
    a credited criterion and c3 — a "may" the work lacks, which gets no remark
    — get none.
    """

    @pytest.fixture()
    def people(
        self,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> _People:
        return seed_tenant, student, root, doc

    @staticmethod
    async def _attempt(
        session: AsyncSession,
        people: _People,
        answer: str,
        *,
        version: str = "v1",
        layer: CriteriaLayer = CriteriaLayer.MODEL,
        source_id: uuid.UUID = _LIST_ID,
        work: str = _WORK,
    ) -> tuple[HomeworkSubmission, dict[str, int | None]]:
        """An attempt at ``version`` of ``work``, judged by ``answer`` and
        delivered; its rows' rungs by item."""
        tenant, student, root, doc = people
        attempt = await _submission(
            session, tenant=tenant, student=student, root=root, doc=doc
        )
        attempt.task_version = version
        await session.flush()
        outcome = await _evaluate(
            session,
            _Router(answer),
            attempt,
            source=_Source(
                CriteriaInForce(criteria=_BEFORE, layer=layer, source_id=source_id)
            ),
            work=(WorkFile("solution.py", work, True),),
            submission_text=work,
        )
        assert outcome == StageOutcome.ok()
        attempt.status = "delivered"
        await session.flush()
        return attempt, await TestTheRungOfEachHint._rungs(session, attempt)

    @staticmethod
    async def _rungs(
        session: AsyncSession, attempt: HomeworkSubmission
    ) -> dict[str, int | None]:
        return {
            item: row.hint_rung for item, row in (await _rows(session, attempt)).items()
        }

    async def test_a_first_attempt_puts_each_criterion_not_met_on_the_first_rung(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        _, rungs = await self._attempt(db_session, people, _C1_CREDITED)

        assert rungs == {"c1": None, "c2": 1, "c2.p1": None, "c2.p2": None, "c3": None}

    async def test_open_climbs_one_rung_and_two_with_a_reply_on_the_topic(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        first, _ = await self._attempt(db_session, people, _ALL_OPEN)
        # c1: a hostile reply and one off the topic — no R; c2: a reply on the
        # topic under its point p2 — R for c2; c3, a "may" the work lacks: a
        # reply on the topic, and still no rung — it has no remark.
        await _reply(db_session, first, "c1", CommentTopic.HOSTILE)
        await _reply(db_session, first, "c1", CommentTopic.OFF_TOPIC)
        await _reply(
            db_session, first, "c2.p2", CommentTopic.ON_TOPIC, CommentKind.OBJECTION
        )
        await _reply(db_session, first, "c3", CommentTopic.ON_TOPIC)

        second, rungs = await self._attempt(db_session, people, _ALL_OPEN)

        assert rungs == {"c1": 2, "c2": 3, "c2.p1": None, "c2.p2": None, "c3": None}
        assert {
            item: row.remark_state
            for item, row in (await _rows(db_session, second)).items()
        } == {"c1": "open", "c2": "open", "c2.p1": None, "c2.p2": "open", "c3": None}
        # Run again, the stage writes the same rungs.
        await _evaluate(
            db_session,
            _Router(_ALL_OPEN),
            second,
            source=_Source(
                CriteriaInForce(
                    criteria=_BEFORE, layer=CriteriaLayer.MODEL, source_id=_LIST_ID
                )
            ),
        )
        assert await self._rungs(db_session, second) == rungs

    async def test_the_third_rung_is_the_top(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        c1: list[int | None] = []
        for n in range(4):
            attempt, rungs = await self._attempt(db_session, people, _ALL_OPEN)
            c1.append(rungs["c1"])
            if n == 2:
                await _reply(db_session, attempt, "c1", CommentTopic.ON_TOPIC)

        assert c1 == [1, 2, 3, 3]

    async def test_open_after_a_row_without_a_rung_climbs_from_the_first(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        first, _ = await self._attempt(db_session, people, _ALL_OPEN)
        # As a row written before task 12b: no rung.
        await db_session.execute(
            update(SubmissionCriterionVerdict)
            .where(SubmissionCriterionVerdict.submission_id == first.id)
            .values(hint_rung=None)
        )
        await _reply(db_session, first, "c1", CommentTopic.ON_TOPIC)

        _, rungs = await self._attempt(db_session, people, _ALL_OPEN)

        assert (rungs["c1"], rungs["c2"]) == (3, 2)

    async def test_a_reply_under_a_copy_of_the_earlier_review_counts(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        """A copy (a revision the same as the attempt, without rows of its
        own) shows the earlier attempt's review: a reply under it is a reply
        under that review."""
        tenant, student, root, doc = people
        await self._attempt(db_session, people, _ALL_OPEN)
        copy = await _submission(
            db_session, tenant=tenant, student=student, root=root, doc=doc
        )
        copy.task_version, copy.status = "v1", "delivered"
        await db_session.flush()
        await _reply(db_session, copy, "c1", CommentTopic.ON_TOPIC)

        _, rungs = await self._attempt(db_session, people, _ALL_OPEN)

        assert (rungs["c1"], rungs["c2"]) == (3, 2)

    @pytest.mark.parametrize("open_attempts", [1, 2, 3])
    async def test_broken_comes_back_on_the_highest_rung_it_reached(
        self, db_session: AsyncSession, people: _People, open_attempts: int
    ) -> None:
        for _ in range(open_attempts):
            await self._attempt(db_session, people, _ALL_OPEN)
        _, credited = await self._attempt(db_session, people, _C1_CREDITED)
        broken, rungs = await self._attempt(
            db_session, people, _C1_GONE, work=_REWORKED
        )

        assert credited["c1"] is None
        assert rungs["c1"] == open_attempts
        assert (await _rows(db_session, broken))["c1"].remark_state == "broken"

    @pytest.mark.parametrize("other", ["list", "version"])
    async def test_broken_reads_the_rungs_of_the_same_list_and_version(
        self, db_session: AsyncSession, people: _People, other: str
    ) -> None:
        """c1 reached the second rung on list A at v1; it was credited, then
        broken, against list B — or at v2: no rung of its there, so the first."""
        for _ in range(2):
            _, reached = await self._attempt(db_session, people, _ALL_OPEN)
        assert reached["c1"] == 2
        elsewhere: dict[str, Any] = (
            {"layer": CriteriaLayer.AUTHOR, "source_id": _OTHER_LIST_ID}
            if other == "list"
            else {"version": "v2"}
        )
        await self._attempt(db_session, people, _C1_CREDITED, **elsewhere)
        broken, rungs = await self._attempt(
            db_session, people, _C1_GONE, work=_REWORKED, **elsewhere
        )

        assert (await _rows(db_session, broken))["c1"].remark_state == "broken"
        assert rungs["c1"] == 1


class TestAListComposedAnewIsAnotherList:
    """Z-5, finding 5 of the fourth pass: the model's list can be composed
    again under the same version of the task, and it starts again at ``c1``.
    An item of it is not the item of the earlier attempt with the same id —
    its remark is new, never "still open", and its hint starts on the first
    rung rather than climbing from the other item's."""

    @pytest.fixture()
    def people(
        self,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> _People:
        return seed_tenant, student, root, doc

    async def test_the_same_ids_on_another_list_are_new_not_open(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        await TestTheRungOfEachHint._attempt(
            db_session, people, _ALL_OPEN, source_id=_LIST_ID
        )

        second, rungs = await TestTheRungOfEachHint._attempt(
            db_session, people, _ALL_OPEN, source_id=_OTHER_LIST_ID
        )

        rows = await _rows(db_session, second)
        assert {item: rows[item].remark_state for item in ("c1", "c2", "c2.p2")} == {
            "c1": "new",
            "c2": "new",
            "c2.p2": "new",
        }
        assert (rungs["c1"], rungs["c2"]) == (1, 1)

    async def test_the_same_list_keeps_its_states_as_before(
        self, db_session: AsyncSession, people: _People
    ) -> None:
        await TestTheRungOfEachHint._attempt(
            db_session, people, _ALL_OPEN, source_id=_LIST_ID
        )

        second, rungs = await TestTheRungOfEachHint._attempt(
            db_session, people, _ALL_OPEN, source_id=_LIST_ID
        )

        rows = await _rows(db_session, second)
        assert {item: rows[item].remark_state for item in ("c1", "c2", "c2.p2")} == {
            "c1": "open",
            "c2": "open",
            "c2.p2": "open",
        }
        assert (rungs["c1"], rungs["c2"]) == (2, 2)


class TestWithoutAList:
    """Lock 6: no list — the revision is held, and nothing is asked."""

    @pytest.mark.parametrize("reason", list(UnavailableReason))
    async def test_the_stage_freezes_without_a_call(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reason: UnavailableReason,
    ) -> None:
        router = _Router()
        source = _Source(CriteriaUnavailable(reason))

        outcome = await _evaluate(db_session, router, submission, source=source)

        assert outcome == StageOutcome.freezes(FreezeReason.CRITERIA_UNAVAILABLE)
        assert outcome.carry_on is False
        assert outcome.terminal_status is None
        assert source.asked == [submission.authored_document_id]
        assert router.requests == []
        assert await _rows(db_session, submission) == {}


class TestTheWaitingRevisionsAreContinued:
    """Entry 1 of the continuation (task 09b, K4; ``PRE-FLIGHT.md`` 9.2)."""

    _RESUME = "course_supporter.homework.criteria_evaluation.resume_awaiting_criteria"

    @staticmethod
    def _with_a_queue(context: StageContext, session: AsyncSession) -> StageContext:
        @asynccontextmanager
        async def own_session() -> AsyncIterator[AsyncSession]:
            yield session

        # Stands in for a session factory: opened and closed, nothing else.
        factory = cast("async_sessionmaker[AsyncSession]", own_session)
        return replace(context, arq=MagicMock(), session_factory=factory)

    async def _evaluate_with_a_queue(
        self,
        session: AsyncSession,
        submission: HomeworkSubmission,
        source: _Source,
    ) -> StageOutcome:
        context = self._with_a_queue(
            _context(session, _Router(_ALL_STAND), submission), session
        )
        return await evaluate_criteria(
            context, execution=_execution(context), criteria_source=source
        )

    async def test_the_list_the_stage_got_continues_its_tasks_revisions(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        with patch(self._RESUME, new=AsyncMock(return_value=2)) as resume:
            outcome = await self._evaluate_with_a_queue(
                db_session, submission, _Source(_in_force())
            )

        assert outcome == StageOutcome.ok()
        resume.assert_awaited_once()
        assert resume.await_args is not None
        assert resume.await_args.kwargs == {
            "tenant_id": submission.tenant_id,
            "authored_document_id": submission.authored_document_id,
        }

    async def test_no_list_continues_nothing(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        source = _Source(CriteriaUnavailable(UnavailableReason.COMPOSITION_FAILED))
        with patch(self._RESUME, new=AsyncMock()) as resume:
            outcome = await self._evaluate_with_a_queue(db_session, submission, source)

        assert outcome == StageOutcome.freezes(FreezeReason.CRITERIA_UNAVAILABLE)
        resume.assert_not_awaited()

    async def test_a_queue_that_refuses_costs_this_submission_nothing(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        failing = AsyncMock(side_effect=ConnectionError("the queue is away"))
        with (
            patch(self._RESUME, new=failing),
            capture_logs() as logs,
        ):
            outcome = await self._evaluate_with_a_queue(
                db_session, submission, _Source(_in_force())
            )

        assert outcome == StageOutcome.ok()
        assert set(await _rows(db_session, submission)) == {
            "c1",
            "c2",
            "c2.p1",
            "c2.p2",
        }
        assert [
            e for e in logs if e["event"] == "criteria_evaluation_continuation_failed"
        ]

    async def test_without_a_queue_nothing_is_tried(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        with patch(self._RESUME, new=AsyncMock()) as resume:
            outcome = await _evaluate(db_session, _Router(_ALL_STAND), submission)

        assert outcome == StageOutcome.ok()
        resume.assert_not_awaited()


def _provider(*responses: LLMResponse) -> Any:
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(side_effect=list(responses))
    provider.classify_error = lambda _exc: ErrorCategory.SEMANTIC
    return provider


class TestACutAnswer:
    async def test_it_stops_the_stage_after_one_call_and_writes_nothing(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        qwen = _provider(
            LLMResponse(
                content=_ALL_STAND[:60],
                provider="dashscope",
                model_id="qwen3.7-max",
                finish_reason=FinishReason.OUTPUT_CEILING,
            )
        )
        deepseek = _provider()
        router = StageRouter(
            LadderConfig(),
            {"dashscope": qwen, "deepseek_thinking": deepseek},
            registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
            prompt_base_path=_REPO_ROOT,
        )

        with pytest.raises(LadderExhaustedError) as caught:
            await _evaluate(db_session, router, submission)

        assert caught.value.stop is LadderStop.OUTPUT_CEILING
        assert qwen.complete.await_count == 1
        deepseek.complete.assert_not_awaited()
        assert await _rows(db_session, submission) == {}


class TestTheLanguageOfTheSentences:
    """PRE-FLIGHT 9.9: the course's language — the task's, else the root's."""

    async def test_a_task_without_a_language_takes_the_roots(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(_ALL_STAND)

        await _evaluate(db_session, router, submission)

        assert router.requests[0]["render"]["language"] == "Ukrainian"

    async def test_the_tasks_own_language_comes_first(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        root: CourseNode,
    ) -> None:
        doc = await _task(db_session, root, language="eng")
        submission = await _submission(
            db_session, tenant=seed_tenant, student=student, root=root, doc=doc
        )
        router = _Router(_ALL_STAND)

        await _evaluate(db_session, router, submission)

        assert router.requests[0]["render"]["language"] == "English"


class TestWithoutFiles:
    async def test_a_work_without_files_is_a_defect_not_a_verdict(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        """Every "met" would read "not met" with nothing to find quotes in."""
        router = _Router(_ALL_STAND)

        with pytest.raises(ValueError, match="file by file"):
            await _evaluate(db_session, router, submission, work=())

        assert router.requests == []


# The student's problem 2 (2026-11-07), through the stage: a mandatory point
# asks for the line ".venv/" in .gitignore — six characters, under the
# minimum of a quote, and the whole line. c1 "must" by one point, c2 "should":
# weights 3 + 2 = 5.
_GITIGNORE_CRITERIA = (_criterion("c1", "must", points=1), _criterion("c2", "should"))
_MAIN_PY = "print('hello, world')\n"
_VENV = ".venv/"
_C2_QUOTE = "print('hello, world')"
_LENGTH_SENTENCE = (
    "Рядок .venv/ є, але цитата має менше 8 символів, тож її не прийнято."
)


def _project(gitignore: str) -> tuple[WorkFile, ...]:
    return (
        WorkFile("main.py", _MAIN_PY, True),
        WorkFile(".gitignore", gitignore, True),
    )


def _framed(gitignore: str) -> str:
    """The work as the doors frame it for the model."""
    return f"--- main.py ---\n{_MAIN_PY}--- .gitignore ---\n{gitignore}"


def _gitignore_source() -> _Source:
    return _Source(
        CriteriaInForce(
            criteria=_GITIGNORE_CRITERIA, layer=CriteriaLayer.MODEL, source_id=_LIST_ID
        )
    )


async def _evaluate_project(
    session: AsyncSession,
    router: _Router,
    submission: HomeworkSubmission,
    gitignore: str,
) -> dict[str, SubmissionCriterionVerdict]:
    outcome = await _evaluate(
        session,
        router,
        submission,
        source=_gitignore_source(),
        work=_project(gitignore),
        submission_text=_framed(gitignore),
    )
    assert outcome == StageOutcome.ok()
    return await _rows(session, submission)


class TestAShortWholeLineIsAQuote:
    """The whole-line lock, end to end through the stage.

    The recorded answer, the rows written, the score and the pass recounted
    from the stored rows as the review's builder does.
    """

    async def _assert_met_on_line_3_without_a_repeat(
        self,
        session: AsyncSession,
        submission: HomeworkSubmission,
        gitignore: str,
    ) -> None:
        router = _Router(_answer(_met("c1.p1", _VENV), _met("c2", _C2_QUOTE)))

        rows = await _evaluate_project(session, router, submission, gitignore)

        assert len(router.requests) == 1
        point = rows["c1.p1"]
        assert point.verdict == VerdictValue.MET
        assert (point.quote, point.quote_file) == (_VENV, ".gitignore")
        assert (point.quote_line_start, point.quote_line_end) == (3, 3)
        assert (point.retried, point.quote_not_found) == (False, False)
        assert rows["c1"].verdict == VerdictValue.MET
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is True
        assert score_percent(stored) == 100

    async def test_the_venv_line_of_a_gitignore_is_met_without_a_repeat(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        await self._assert_met_on_line_3_without_a_repeat(
            db_session, submission, "__pycache__/\n*.pyc\n.venv/\n"
        )

    async def test_the_venv_line_with_spaces_around_is_met_without_a_repeat(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        await self._assert_met_on_line_3_without_a_repeat(
            db_session, submission, "__pycache__/\n*.pyc\n   .venv/  \t\n"
        )


_PIECE = "__pycache__/\n*.pyc\ncache/.venv/old\n"  # ".venv/" is a piece of line 3


class TestAShortPieceOfALongerLine:
    """A short quote inside a longer line is too short, as before 2026-11-07."""

    async def test_it_is_asked_again_as_too_short(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(_met("c1.p1", _VENV), _met("c2", _C2_QUOTE)),
            _answer(_met("c1.p1", "cache/.venv/old")),
        )

        rows = await _evaluate_project(db_session, router, submission, _PIECE)

        _, again = router.requests
        (note,) = again["render"]["repeat"]
        assert note["id"] == "c1.p1"
        assert (
            note["problem"]
            == RepeatItem("c1.p1", RepeatReason.QUOTE_TOO_SHORT).feedback
        )
        assert rows["c1.p1"].verdict == VerdictValue.MET
        assert rows["c1.p1"].retried is True
        assert (rows["c1.p1"].quote_line_start, rows["c1.p1"].quote_line_end) == (3, 3)


class TestAMetTakenBackAfterItsQuoteFell:
    """Unconfirmed: it does not fail the work, and the explanation is told
    the state, never the check's mechanics."""

    async def _settled(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> dict[str, SubmissionCriterionVerdict]:
        router = _Router(
            _answer(_met("c1.p1", _VENV), _met("c2", _C2_QUOTE)),
            _answer(_not_met("c1.p1", _LENGTH_SENTENCE)),
        )
        rows = await _evaluate_project(session, router, submission, _PIECE)
        assert len(router.requests) == 2
        return rows

    async def test_it_reads_unconfirmed_and_does_not_fail_the_work(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        rows = await self._settled(db_session, submission)

        point = rows["c1.p1"]
        assert point.verdict == VerdictValue.NOT_MET
        assert point.model_verdict == VerdictValue.MET
        assert (point.quote, point.quote_file) == (_VENV, None)
        assert point.missing is None
        assert (point.retried, point.quote_not_found) == (True, True)
        criterion = rows["c1"]
        assert (criterion.verdict, criterion.quote_not_found) == (
            VerdictValue.NOT_MET,
            True,
        )
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is True
        # 3 (c1, unconfirmed, counted as met) + 2 (c2) of 5 -> 100.
        assert score_percent(stored) == 100

    async def test_the_explanation_is_shown_its_state_and_no_mechanics(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        rows = await self._settled(db_session, submission)

        stored = list(rows.values())
        facts = explanation_facts(
            _GITIGNORE_CRITERIA, stored, layer=judged_layer(stored)
        )
        shown = render_context(
            ExplanationInput(
                task_title="Project setup",
                task_description="Set the project up.",
                task_text="Add a .gitignore that keeps the virtual environment out.",
                facts=facts,
                submission_text=_framed(_PIECE),
                language="Ukrainian",
                course_links={},
            )
        )

        c1, _ = shown["criteria"]
        assert c1["points"] == [
            {
                "id": "c1.p1",
                "text": "Point 1 of c1",
                "verdict": "not_met",
                "missing": None,
                "quote_not_found": True,
            }
        ]
        assert shown["result"] == {"passed": True, "score": 100}
        rendered = json.dumps(shown, ensure_ascii=False)
        assert _LENGTH_SENTENCE not in rendered
        for word in ("символ", "цитат", "не прийнято", "не знайдено", "too short"):
            assert word not in rendered, word


class TestARealNotMetStays:
    """A "not met" of the first answer fails a "must", as before 2026-11-07;
    so does a "met" on a quote the work lacks — of any length — taken back on
    the repeat."""

    async def test_a_not_met_in_the_first_answer_fails_the_work(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        missing = "У .gitignore немає рядка .venv/."
        router = _Router(_answer(_not_met("c1.p1", missing), _met("c2", _C2_QUOTE)))

        rows = await _evaluate_project(
            db_session, router, submission, "__pycache__/\n*.pyc\n"
        )

        assert len(router.requests) == 1
        point = rows["c1.p1"]
        assert (point.verdict, point.quote_not_found, point.missing) == (
            VerdictValue.NOT_MET,
            False,
            missing,
        )
        assert (rows["c1"].verdict, rows["c1"].quote_not_found) == (
            VerdictValue.NOT_MET,
            False,
        )
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is False
        # 2 (c2) of 5 -> 40.
        assert score_percent(stored) == 40

    async def test_a_met_on_a_quote_the_work_lacks_taken_back_fails_the_work(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        missing = "У .gitignore немає рядка venv/."
        router = _Router(
            _answer(_met("c1.p1", "venv/  # local env"), _met("c2", _C2_QUOTE)),
            _answer(_not_met("c1.p1", missing)),
        )

        rows = await _evaluate_project(
            db_session, router, submission, "__pycache__/\n*.pyc\n"
        )

        _, again = router.requests
        (note,) = again["render"]["repeat"]
        assert (
            note["problem"]
            == RepeatItem("c1.p1", RepeatReason.QUOTE_NOT_FOUND).feedback
        )
        point = rows["c1.p1"]
        assert (point.verdict, point.model_verdict) == (
            VerdictValue.NOT_MET,
            VerdictValue.NOT_MET,
        )
        assert (point.quote_not_found, point.missing, point.retried) == (
            False,
            missing,
            True,
        )
        assert (rows["c1"].verdict, rows["c1"].quote_not_found) == (
            VerdictValue.NOT_MET,
            False,
        )
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is False
        # 2 (c2) of 5 -> 40.
        assert score_percent(stored) == 40

    async def test_a_too_short_met_the_work_lacks_taken_back_fails_the_work(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        missing = "У .gitignore немає рядка .venv/."
        router = _Router(
            _answer(_met("c1.p1", _VENV), _met("c2", _C2_QUOTE)),
            _answer(_not_met("c1.p1", missing)),
        )

        rows = await _evaluate_project(
            db_session, router, submission, "__pycache__/\n*.pyc\n"
        )

        _, again = router.requests
        (note,) = again["render"]["repeat"]
        assert (
            note["problem"]
            == RepeatItem("c1.p1", RepeatReason.QUOTE_TOO_SHORT).feedback
        )
        point = rows["c1.p1"]
        assert (point.verdict, point.model_verdict) == (
            VerdictValue.NOT_MET,
            VerdictValue.NOT_MET,
        )
        assert (point.quote_not_found, point.missing) == (False, missing)
        assert (rows["c1"].verdict, rows["c1"].quote_not_found) == (
            VerdictValue.NOT_MET,
            False,
        )
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is False
        # 2 (c2) of 5 -> 40.
        assert score_percent(stored) == 40


# Project chain K3: the author's base the student built on. The work is
# solution.py as above; the author gave its first line -- the signature -- and
# the student wrote the body.
_BASE_FILES = (
    WorkFile("README.md", "# Fib\n", True),
    WorkFile("solution.py", "def fibonacci(n):\n    pass\n", True),
)
_PROJECT_DOOR = DoorReading(text=_WORK, files=_FILES, base_files=_BASE_FILES)


class TestAQuoteOfTheProjectsBase:
    """Lock b on a real database: the row the author reads."""

    async def _evaluate_with_base(
        self, session: AsyncSession, router: _Router, submission: HomeworkSubmission
    ) -> dict[str, SubmissionCriterionVerdict]:
        outcome = await _evaluate(session, router, submission, door=_PROJECT_DOOR)
        assert outcome == StageOutcome.ok()
        return await _rows(session, submission)

    async def test_it_is_asked_again_and_a_quote_of_the_students_stands(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(_met("c1", _C1_QUOTE), _met("c2.p1", _P1_QUOTE), _not_met("c2.p2")),
            _answer(_met("c1", "return fibonacci(n - 1)")),
        )

        rows = await self._evaluate_with_base(db_session, router, submission)

        _, again = router.requests
        assert again["render"]["items"] == ["c1"]
        (note,) = again["render"]["repeat"]
        assert (
            note["problem"] == RepeatItem("c1", RepeatReason.QUOTE_FROM_BASE).feedback
        )
        assert (rows["c1"].verdict, rows["c1"].quote_line_start) == (
            VerdictValue.MET,
            4,
        )
        assert (rows["c1"].retried, rows["c1"].quote_from_base) == (True, False)
        assert not any(row.quote_from_base for row in rows.values())

    async def test_a_second_quote_of_the_base_is_not_met_with_the_flag(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(
            _answer(_met("c1", _C1_QUOTE), _met("c2.p1", _P1_QUOTE), _not_met("c2.p2")),
            _answer(_met("c1", _C1_QUOTE)),
        )

        with capture_logs() as logs:
            rows = await self._evaluate_with_base(db_session, router, submission)

        row = rows["c1"]
        assert (row.verdict, row.model_verdict) == (
            VerdictValue.NOT_MET,
            VerdictValue.MET,
        )
        assert (row.quote, row.quote_file) == (_C1_QUOTE, None)
        assert (row.quote_from_base, row.quote_not_found, row.retried) == (
            True,
            False,
            True,
        )
        assert [
            log["item_id"]
            for log in logs
            if log["event"] == ("criteria_evaluation_quote_from_base")
        ] == ["c1"]
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is False
        # c1 "must" (3) not met, c2 (2) not met: 0 of 5.
        assert score_percent(stored) == 0

    async def test_a_met_taken_back_is_not_met_with_the_flag(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        missing = "Сигнатуру дав автор; власного коду немає."
        router = _Router(
            _answer(_met("c1", _C1_QUOTE), _met("c2.p1", _P1_QUOTE), _not_met("c2.p2")),
            _answer(_not_met("c1", missing)),
        )

        rows = await self._evaluate_with_base(db_session, router, submission)

        row = rows["c1"]
        assert (row.verdict, row.model_verdict, row.missing) == (
            VerdictValue.NOT_MET,
            VerdictValue.NOT_MET,
            missing,
        )
        assert (row.quote_from_base, row.quote_not_found) == (True, False)

    async def test_a_made_up_second_quote_is_not_met_with_the_flag(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        """Answer 1 (#649): the model never showed the student's code."""
        router = _Router(
            _answer(_met("c1", _C1_QUOTE), _met("c2.p1", _P1_QUOTE), _not_met("c2.p2")),
            _answer(_met("c1", "def fib(n): pass")),
        )

        rows = await self._evaluate_with_base(db_session, router, submission)

        row = rows["c1"]
        assert (row.verdict, row.model_verdict, row.quote) == (
            VerdictValue.NOT_MET,
            VerdictValue.MET,
            "def fib(n): pass",
        )
        assert (row.quote_from_base, row.quote_not_found) == (True, False)
        stored = list(rows.values())
        assert is_passed(stored, layer=judged_layer(stored), author_musts=()) is False

    async def test_a_criterion_carries_its_points_flag(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        """Answer 2 (#649): c2 is checked by points; c2.p1 fell for the base."""
        router = _Router(
            _answer(
                _met("c1", _P1_QUOTE),
                _met("c2.p1", _C1_QUOTE),
                _met("c2.p2", _P1_QUOTE),
            ),
            _answer(_met("c2.p1", _C1_QUOTE)),
        )

        rows = await self._evaluate_with_base(db_session, router, submission)

        assert (rows["c2.p1"].verdict, rows["c2.p1"].quote_from_base) == (
            VerdictValue.NOT_MET,
            True,
        )
        assert (rows["c2"].verdict, rows["c2"].quote_from_base) == (
            VerdictValue.NOT_MET,
            True,
        )
        assert (rows["c1"].quote_from_base, rows["c2.p2"].quote_from_base) == (
            False,
            False,
        )


class TestATaskWithoutABase:
    """Lock d: a task's door carries no base, and the model is asked as before."""

    async def test_one_request_rendered_as_without_the_rule(
        self,
        db_session: AsyncSession,
        doc: AuthoredDocument,
        submission: HomeworkSubmission,
    ) -> None:
        router = _Router(_ALL_STAND)
        door = DoorReading(text=_WORK, files=_FILES)

        await _evaluate(db_session, router, submission, door=door)

        (request,) = router.requests
        title, description, text = await load_task_context(db_session, doc.id)
        shown = EvaluationInput(
            task_title=title,
            task_description=description,
            task_text=text,
            criteria=_CRITERIA,
            submission_text=_WORK,
            language=await course_language(db_session, submission),
        )
        expected = evaluation_render_context(
            shown, expected=["c1", "c2.p1", "c2.p2"], repeat=[]
        )
        assert json.dumps(request["render"], ensure_ascii=False, sort_keys=True) == (
            json.dumps(expected, ensure_ascii=False, sort_keys=True)
        )
        rows = await _rows(db_session, submission)
        assert not any(row.quote_from_base or row.retried for row in rows.values())


# ── The first answer, kept while the task is retried (DD-SP-DG) ─────────────

_RESUME_PATH = "course_supporter.homework.criteria_evaluation.resume_awaiting_criteria"
_KEY_PATTERN = "cs:first_answer:*"
_MARKER = "SECRET-MARKER-2e7f"
# c1's quote is not in the work: the first answer has one item to ask again.
_FIRST_WITH_A_BAD_QUOTE = _answer(
    _met("c1", "def fib(n): pass"),
    _met("c2.p1", _P1_QUOTE),
    _not_met("c2.p2"),
)
_REPEAT_MENDED = _answer(_met("c1", _C1_QUOTE))


def _exhausted() -> LadderExhaustedError:
    return LadderExhaustedError(
        CRITERIA_EVALUATION,
        [("dashscope", "qwen3.7-max", "a bad minute")],
        stop=LadderStop.EXHAUSTED,
    )


class _FlakyRedis:
    """A queue that holds values in a dict and fails the operations it is told to."""

    def __init__(self, *, failing: frozenset[str] = frozenset()) -> None:
        self.values: dict[str, str] = {}
        self._failing = failing

    def _maybe_fail(self, operation: str) -> None:
        if operation in self._failing:
            raise ConnectionError(f"{_MARKER}: the queue is away")

    async def get(self, key: str) -> str | None:
        self._maybe_fail("get")
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._maybe_fail("set")
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self._maybe_fail("delete")
        self.values.pop(key, None)


def _first_answer_events(logs: list[Any]) -> list[dict[str, Any]]:
    return [
        e for e in logs if e["event"].startswith("criteria_evaluation_first_answer")
    ]


class TestTheFirstAnswerIsKeptForARetry:
    """DD-SP-DG: a pass that fails the repeat leaves the paid answer to the next."""

    @staticmethod
    async def _pass(
        session: AsyncSession,
        submission: HomeworkSubmission,
        router: _Router,
        arq: Any,
        *,
        source: _Source | None = None,
        submission_text: str = _WORK,
        work: tuple[WorkFile, ...] = _FILES,
    ) -> StageOutcome:
        @asynccontextmanager
        async def own_session() -> AsyncIterator[AsyncSession]:
            yield session

        context = replace(
            _context(
                session, router, submission, work=work, submission_text=submission_text
            ),
            arq=arq,
            session_factory=cast("async_sessionmaker[AsyncSession]", own_session),
        )
        with patch(_RESUME_PATH, new=AsyncMock(return_value=0)):
            return await evaluate_criteria(
                context,
                execution=_execution(context),
                criteria_source=source or _Source(_in_force()),
            )

    @staticmethod
    async def _calls(
        session: AsyncSession, submission: HomeworkSubmission, count: int
    ) -> tuple[uuid.UUID, ...]:
        return await TestTheTracesOfTheCalls._calls(session, submission, count)

    @staticmethod
    async def _the_key(arq: ArqRedis) -> str:
        (key,) = [k.decode() for k in await arq.keys(_KEY_PATTERN)]
        return str(key)

    @pytest.mark.requires_redis
    async def test_pass_one_keeps_the_answer_and_the_exhausted_repeat_goes_on(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        arq_redis: ArqRedis,
    ) -> None:
        (first_call,) = await self._calls(db_session, submission, 1)
        router = _Router(_FIRST_WITH_A_BAD_QUOTE, _exhausted(), call_ids=(first_call,))

        with capture_logs() as logs, pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, router, arq_redis)

        key = await self._the_key(arq_redis)
        assert key.startswith(f"cs:first_answer:{submission.id}:{CRITERIA_EVALUATION}:")
        ttl = await arq_redis.ttl(key)
        assert 0 < ttl <= first_answer_ttl_s()
        stored = json.loads(await arq_redis.get(key) or "")
        assert stored["call_id"] == str(first_call)
        assert (stored["provider"], stored["model"]) == ("dashscope", "qwen3.7-max")
        assert [v["id"] for v in stored["answer"]["verdicts"]] == [
            "c1",
            "c2.p1",
            "c2.p2",
        ]
        assert await _rows(db_session, submission) == {}
        (kept,) = _first_answer_events(logs)
        assert kept["event"] == "criteria_evaluation_first_answer_kept"
        assert kept["call_id"] == str(first_call)

    @pytest.mark.requires_redis
    async def test_pass_two_begins_at_the_repeat_and_clears_the_key(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        arq_redis: ArqRedis,
    ) -> None:
        first_call, repeat_call = await self._calls(db_session, submission, 2)
        first_pass = _Router(
            _FIRST_WITH_A_BAD_QUOTE, _exhausted(), call_ids=(first_call,)
        )
        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, arq_redis)
        # The second pass is not given a first answer: it would fail the test.
        second_pass = _Router(_REPEAT_MENDED, call_ids=(repeat_call,))

        with capture_logs() as logs:
            outcome = await self._pass(db_session, submission, second_pass, arq_redis)

        assert outcome == StageOutcome.ok()
        (again,) = second_pass.requests
        assert again["render"]["items"] == ["c1"]
        # The repeat was shown the answer of pass one, quote and all.
        (note,) = again["render"]["repeat"]
        assert note["your_answer"]["quote"] == "def fib(n): pass"
        assert again["ladder"] == [("dashscope", "qwen3.7-max")]
        rows = await _rows(db_session, submission)
        assert rows["c1"].answered_by_call_id == repeat_call
        assert rows["c1"].retried is True
        for item in ("c2.p1", "c2.p2"):
            assert rows[item].answered_by_call_id == first_call
        assert await arq_redis.keys(_KEY_PATTERN) == []
        (reused,) = _first_answer_events(logs)
        assert reused["event"] == "criteria_evaluation_first_answer_reused"
        assert reused["call_id"] == str(first_call)
        assert isinstance(reused["age_s"], int)
        assert reused["age_s"] >= 0

    @pytest.mark.requires_redis
    async def test_a_retry_that_fails_again_leaves_the_key_to_its_lifetime(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        arq_redis: ArqRedis,
    ) -> None:
        (first_call,) = await self._calls(db_session, submission, 1)
        first_pass = _Router(
            _FIRST_WITH_A_BAD_QUOTE, _exhausted(), call_ids=(first_call,)
        )
        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, arq_redis)
        key = await self._the_key(arq_redis)
        second_pass = _Router(_exhausted())

        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, second_pass, arq_redis)

        # Pass two asked only the repeat, and left the key as it found it.
        assert len(second_pass.requests) == 1
        assert await self._the_key(arq_redis) == key
        assert await arq_redis.ttl(key) > 0

    @pytest.mark.requires_redis
    @pytest.mark.parametrize("what", ["criteria", "work"])
    async def test_a_changed_input_asks_the_first_request_again(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        arq_redis: ArqRedis,
        what: str,
    ) -> None:
        (first_call,) = await self._calls(db_session, submission, 1)
        first_pass = _Router(
            _FIRST_WITH_A_BAD_QUOTE, _exhausted(), call_ids=(first_call,)
        )
        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, arq_redis)
        old_key = await self._the_key(arq_redis)
        changed: dict[str, Any] = {}
        if what == "criteria":
            more = CriteriaInForce(
                criteria=(*_CRITERIA, _criterion("c3", "may")),
                layer=CriteriaLayer.MODEL,
                source_id=_LIST_ID,
            )
            changed["source"] = _Source(more)
            first_again = _answer(
                _met("c1", _C1_QUOTE),
                _met("c2.p1", _P1_QUOTE),
                _not_met("c2.p2"),
                _not_met("c3"),
            )
        else:
            text = _WORK + "# a new line\n"
            changed["submission_text"] = text
            changed["work"] = (WorkFile("solution.py", text, True),)
            first_again = _ALL_STAND
        second_pass = _Router(first_again)

        with capture_logs() as logs:
            outcome = await self._pass(
                db_session, submission, second_pass, arq_redis, **changed
            )

        assert outcome == StageOutcome.ok()
        (request,) = second_pass.requests
        assert request["render"]["items"][:3] == ["c1", "c2.p1", "c2.p2"]
        assert _first_answer_events(logs) == []
        # The old answer is not touched: its lifetime takes it.
        assert await self._the_key(arq_redis) == old_key

    @pytest.mark.requires_redis
    async def test_nothing_to_ask_again_puts_nothing_in_redis(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        arq_redis: ArqRedis,
    ) -> None:
        router = _Router(_ALL_STAND)

        with capture_logs() as logs:
            outcome = await self._pass(db_session, submission, router, arq_redis)

        assert outcome == StageOutcome.ok()
        assert await arq_redis.keys("*") == []
        assert _first_answer_events(logs) == []

    async def test_without_a_queue_the_stage_goes_as_it_went(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        first_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _exhausted())
        with capture_logs() as logs, pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, None)
        second_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _REPEAT_MENDED)

        outcome = await self._pass(db_session, submission, second_pass, None)

        assert outcome == StageOutcome.ok()
        # Both requests were asked: nothing was kept, nothing said about it.
        assert len(second_pass.requests) == 2
        assert _first_answer_events(logs) == []

    @pytest.mark.parametrize("failing", ["get", "set", "delete"])
    async def test_a_queue_that_fails_costs_the_stage_nothing(
        self, db_session: AsyncSession, submission: HomeworkSubmission, failing: str
    ) -> None:
        queue = _FlakyRedis(failing=frozenset({failing}))
        router = _Router(_FIRST_WITH_A_BAD_QUOTE, _REPEAT_MENDED)

        with capture_logs() as logs:
            outcome = await self._pass(db_session, submission, router, queue)

        assert outcome == StageOutcome.ok()
        assert len(router.requests) == 2
        assert set(await _rows(db_session, submission)) == {
            "c1",
            "c2",
            "c2.p1",
            "c2.p2",
        }
        discarded = [
            e
            for e in _first_answer_events(logs)
            if e["event"] == "criteria_evaluation_first_answer_discarded"
        ]
        assert [(e["reason"], e["operation"]) for e in discarded] == [
            ("redis_error", failing)
        ]
        assert all(e["log_level"] == "warning" for e in discarded)
        assert _MARKER not in repr(logs)

    @pytest.mark.parametrize(
        "junk",
        [
            pytest.param(f"not json {_MARKER}", id="not-json"),
            pytest.param(json.dumps({"answer": 5, "note": _MARKER}), id="wrong-shape"),
            pytest.param(json.dumps([_MARKER]), id="not-a-mapping"),
            pytest.param(json.dumps(_MARKER), id="a-string"),
        ],
    )
    async def test_an_unreadable_value_is_discarded_and_never_logged(
        self, db_session: AsyncSession, submission: HomeworkSubmission, junk: str
    ) -> None:
        queue = _FlakyRedis()
        first_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _exhausted())
        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, queue)
        (key,) = queue.values
        queue.values[key] = junk
        second_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _REPEAT_MENDED)

        with capture_logs() as logs:
            outcome = await self._pass(db_session, submission, second_pass, queue)

        assert outcome == StageOutcome.ok()
        assert len(second_pass.requests) == 2
        # The answer is refused, asked for anew, and kept anew for the repeat.
        event, kept = _first_answer_events(logs)
        assert event["event"] == "criteria_evaluation_first_answer_discarded"
        assert event["reason"] == "unreadable"
        assert kept["event"] == "criteria_evaluation_first_answer_kept"
        assert _MARKER not in repr(logs)
        # What stood under the key is taken away with the rows written.
        assert queue.values == {}

    async def test_a_rung_gone_from_the_ladder_discards_the_answer(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        queue = _FlakyRedis()
        first_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _exhausted())
        with pytest.raises(LadderExhaustedError):
            await self._pass(db_session, submission, first_pass, queue)
        (key,) = queue.values
        stored = json.loads(queue.values[key])
        stored["provider"] = "a_provider_the_ladder_dropped"
        queue.values[key] = json.dumps(stored)
        second_pass = _Router(_FIRST_WITH_A_BAD_QUOTE, _REPEAT_MENDED)

        with capture_logs() as logs:
            outcome = await self._pass(db_session, submission, second_pass, queue)

        assert outcome == StageOutcome.ok()
        assert len(second_pass.requests) == 2
        event, kept = _first_answer_events(logs)
        assert event["event"] == "criteria_evaluation_first_answer_discarded"
        assert event["reason"] == "rung_gone"
        assert kept["event"] == "criteria_evaluation_first_answer_kept"
