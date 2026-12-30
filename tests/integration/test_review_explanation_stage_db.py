"""The explanation stage against a live database (mentor-rebuild task 09b, K5).

The stage with its real description from ``config/submission_paths.yaml``,
the real facts and check, the real verdict repository and the real lists of
task 08 — and the router as a double, or as the real router over two fake
providers (the alternative is a paid call):

* the explanation is written for the builder, in the student's language and
  else in the course root's (``PRE-FLIGHT.md`` 9.9);
* the facts come from the list the verdicts were judged against, read by the
  rows' address — not from the list in force now — and rows of another
  task's list, or none at all, are a defect, never an explanation;
* an explanation that disagrees with the facts is retried on the same rung
  and never kept (``TASK.md`` lock 7); a ladder that gives none keeps nothing;
* the places of the course the search step kept are shown under local
  identifiers, and an identifier the answer names that was not shown for its
  criterion is cut from what is kept and leaves a ``course_link_fabricated``
  row in the call register — no retry, no model call (task 10, K5, lock h).

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import dataclasses
import json
import tempfile
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.agents import review_explainer
from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework.composition_measure import composition_of
from course_supporter.homework.course_links import (
    CriterionLinks,
    FoundCourseLinks,
    LinkCandidate,
)
from course_supporter.homework.criteria_form import Criterion, criteria_to_document
from course_supporter.homework.criteria_verdicts import WorkFile, with_remark_states
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.earlier_review import (
    read_attempt_memory,
    read_work_changes,
)
from course_supporter.homework.explanation_input_rebuild import (
    rebuild_input,
    verify_against_register,
)
from course_supporter.homework.explanation_measure import input_of, record_of
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    load_path_config,
)
from course_supporter.homework.path_runner import _open_the_doors
from course_supporter.homework.path_stages import (
    REVIEW_EXPLANATION,
    REVIEW_EXPLANATION_WITH_REPLIES,
    StageContext,
    StageOutcome,
    _execution,
)
from course_supporter.homework.reply_source import RepliesRead, default_reply_source
from course_supporter.homework.review_explanation import (
    explain_verdicts,
    explanation_input,
)
from course_supporter.homework.student_replies import ThreadEntry
from course_supporter.homework.verdict_explanation import (
    CriterionRemark,
    ExplanationAnswer,
)
from course_supporter.llm.error_categories import ErrorCategory, LadderExhaustedError
from course_supporter.llm.ladder_config import LadderConfig, StageConfig
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMResponse
from course_supporter.llm.stage_router import StageResult, StageRouter
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import (
    CommentAuthor,
    CommentKind,
    CommentTopic,
    RemarkState,
)
from course_supporter.service_logging import CourseLinkTrace, job_scope
from course_supporter.storage.document_segment_repository import SegmentAnchor
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    RemarkComment,
    Student,
    Tenant,
)
from course_supporter.storage.student_repository import StudentRepository
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
    VerdictRecord,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.author_guide import GUIDE_MARK, GUIDE_TEXT, add_material
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROMPT_V7 = "prompts/review_explanation/v7.md"
_WORK = "--- solution.py ---\ndef fibonacci(n):\n    return n\n"


def _criterion(cid: str, weight: str, points: int = 0, *, text: str = "") -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": text or f"Criterion {cid}",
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

# c1 met; c2 not — its second point is not: (3) of (3 + 2) -> 60. Not passed
# on either list (the pass rule of 2026-11-12): below 70 on the author's,
# below 80 on the model's.
_RECORDS = (
    VerdictRecord(
        "c1",
        VerdictItemKind.CRITERION,
        WeightCategory.MUST,
        VerdictValue.MET,
        VerdictValue.MET,
        quote="def fibonacci(n):",
        quote_file="solution.py",
        quote_lines=(1, 1),
    ),
    VerdictRecord(
        "c2",
        VerdictItemKind.CRITERION,
        WeightCategory.SHOULD,
        VerdictValue.NOT_MET,
        None,
    ),
    VerdictRecord(
        "c2.p1",
        VerdictItemKind.POINT,
        None,
        VerdictValue.MET,
        VerdictValue.MET,
        quote="return n",
        quote_file="solution.py",
        quote_lines=(2, 2),
    ),
    VerdictRecord(
        "c2.p2",
        VerdictItemKind.POINT,
        None,
        VerdictValue.NOT_MET,
        VerdictValue.NOT_MET,
        missing="Немає жодного тесту.",
    ),
)


def _answer(
    *,
    passed: bool = False,
    remarks: tuple[str, ...] = ("c2",),
    links: tuple[str, ...] = (),
) -> str:
    return json.dumps(
        {
            "passed": passed,
            "why": "Робота не зарахована: функція є й рекурсивна, але тестів немає.",
            "remarks": [
                {
                    "id": cid,
                    "what": "Тестів у роботі немає.",
                    "why": "Без них не видно, що базовий випадок працює.",
                    "todo": "Додайте тест для n = 0 і n = 1.",
                    "links": list(links),
                }
                for cid in remarks
            ],
            "mentor_voice": "Гарна назва функції.",
        },
        ensure_ascii=False,
    )


class _Router:
    """Router double: records each request, runs the validator, answers."""

    def __init__(self, *contents: str) -> None:
        self._contents = list(contents)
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
                "render": render,
            }
        )
        content = self._contents.pop(0)
        if response_validator is not None:
            response_validator(content)
        rung = stage.ladder[0]
        return StageResult(
            content=content,
            provider_used=rung.provider,
            model_used=rung.model,
            attempt_count=1,
        )


@pytest.fixture()
async def root(db_session: AsyncSession, seed_tenant: Tenant) -> CourseNode:
    node = make_root_course_node(
        tenant_id=seed_tenant.id, title="Course", order=0, default_language="eng"
    )
    db_session.add(node)
    await db_session.flush()
    return node


@pytest.fixture()
async def doc(db_session: AsyncSession, root: CourseNode) -> AuthoredDocument:
    return await _task(db_session, root)


async def _task(session: AsyncSession, root: CourseNode) -> AuthoredDocument:
    doc = AuthoredDocument(
        course_node_id=root.id,
        course_root_id=root.id,
        source_type="text",
        source_url=f"https://example.com/{uuid.uuid4().hex}",
        task_type="task",
    )
    session.add(doc)
    await session.flush()
    return doc


@pytest.fixture()
async def submission(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    root: CourseNode,
    doc: AuthoredDocument,
) -> HomeworkSubmission:
    student: Student = await StudentRepository(db_session).create(
        tenant_id=seed_tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )
    return await HomeworkRepository(db_session).create(
        tenant_id=seed_tenant.id,
        student_id=student.id,
        course_node_id=root.id,
        node_id=root.id,
        authored_document_id=doc.id,
        file_url="s3://bucket/solution.py",
        file_type="text/plain",
        original_filename="solution.py",
    )


async def _authors_list(
    session: AsyncSession,
    doc: AuthoredDocument,
    criteria: tuple[Criterion, ...] = _CRITERIA,
) -> uuid.UUID:
    edit = await TaskCriteriaOverrideRepository(session).replace(
        authored_document_id=doc.id,
        source_content_hash="h" * 64,
        source_task_type="task",
        criteria=criteria_to_document(criteria),
    )
    return edit.id


async def _models_list(session: AsyncSession, doc: AuthoredDocument) -> uuid.UUID:
    repo = TaskCriteriaListRepository(session)
    row = await repo.claim(
        authored_document_id=doc.id,
        source_content_hash="h" * 64,
        source_task_type="task",
        form_version=2,
    )
    assert row is not None
    assert await repo.mark_ready(
        row.id,
        claimed_at=row.claimed_at,
        criteria=criteria_to_document(_CRITERIA),
        contradictions=[],
        concepts_in_input=False,
        dropped_concept_count=0,
        input_fingerprint="f" * 64,
    )
    return row.id


async def _verdicts(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    layer: CriteriaLayer,
    source_id: uuid.UUID,
) -> None:
    await SubmissionVerdictRepository(session).replace_for_submission(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        criteria_layer=layer,
        criteria_source_id=source_id,
        records=_RECORDS,
    )


def _context(
    session: AsyncSession,
    router: Any,
    submission: HomeworkSubmission,
    *,
    language: str | None = "ukr",
    session_factory: Any = None,
) -> StageContext:
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    return StageContext(
        session=session,
        router=router,
        submission=submission,
        submission_text=_WORK,
        language=language,
        path_key=PathKey(AssignmentType.TASK, SubmissionState.FIRST),
        stage_name=REVIEW_EXPLANATION,
        stage=config.stages[REVIEW_EXPLANATION],
        session_factory=session_factory or AsyncMock(),
    )


async def _explain(
    session: AsyncSession,
    router: Any,
    submission: HomeworkSubmission,
    *,
    language: str | None = "ukr",
    session_factory: Any = None,
) -> StageOutcome:
    context = _context(
        session, router, submission, language=language, session_factory=session_factory
    )
    return await explain_verdicts(context, execution=_execution(context))


async def _kept(
    session: AsyncSession, submission: HomeworkSubmission
) -> tuple[str, dict[str, Any]] | None:
    row = await SubmissionVerdictRepository(session).get_explanation(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    return None if row is None else (row.language, row.body)


class TestTheExplanationIsKept:
    async def test_the_answer_is_kept_in_the_students_language(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())

        outcome = await _explain(db_session, router, submission)

        assert outcome == StageOutcome.ok()
        (request,) = router.requests
        assert request["stage_name"] == REVIEW_EXPLANATION
        assert request["ladder"] == [
            ("dashscope", "qwen3.7-max"),
            ("deepseek", "deepseek-flash"),
        ]
        assert request["money_ceiling_usd"] == 0.26
        assert request["stop_on_output_ceiling"] is True
        render = request["render"]
        # Two criteria: 2 // 2 — one may be covered by an example (task 13).
        assert render["result"] == {"passed": False, "score": 60, "example_limit": 1}
        assert [c["id"] for c in render["criteria"]] == ["c1", "c2"]
        # A first attempt: no remark made before, anywhere.
        assert "previous_remark" not in json.dumps(render["criteria"])
        assert render["criteria"][0]["place"] == {
            "file": "solution.py",
            "lines": [1, 1],
        }
        assert render["submission_text"] == _WORK
        assert render["language"] == "Ukrainian"
        # No search kept anything for this submission: nothing is shown.
        assert render["course_links"] == [{"criterion": "c2", "links": []}]
        expected = ExplanationAnswer.model_validate_json(_answer())
        assert await _kept(db_session, submission) == (
            "ukr",
            expected.model_dump(mode="json"),
        )


class TestTheLanguage:
    """``PRE-FLIGHT.md`` 9.9: the student's, else the course root's."""

    async def test_without_the_students_the_roots_is_taken(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())

        await _explain(db_session, router, submission, language=None)

        assert router.requests[0]["render"]["language"] == "English"
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert kept[0] == "eng"

    async def test_the_students_comes_before_the_roots(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())

        await _explain(db_session, router, submission, language="pol")

        assert router.requests[0]["render"]["language"] == "Polish"
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert kept[0] == "pol"


class TestTheListTheVerdictsWereJudgedAgainst:
    async def test_an_edit_replaced_since_still_gives_its_own_texts(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        judged = await _authors_list(
            db_session,
            doc,
            (_criterion("c1", "must", text="Judged c1"), _CRITERIA[1]),
        )
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=judged
        )
        # The author edits the list after the evaluation: the judged edit is
        # now a soft-deleted snapshot, and another edit is in force.
        await _authors_list(
            db_session, doc, (_criterion("c1", "must", text="Newer c1"), _CRITERIA[1])
        )
        router = _Router(_answer())

        await _explain(db_session, router, submission)

        assert router.requests[0]["render"]["criteria"][0]["text"] == "Judged c1"

    async def test_the_models_list_is_read_as_well(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _models_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.MODEL, source_id=source_id
        )
        router = _Router(_answer())

        assert await _explain(db_session, router, submission) == StageOutcome.ok()
        assert [c["id"] for c in router.requests[0]["render"]["criteria"]] == [
            "c1",
            "c2",
        ]

    async def test_another_tasks_list_is_a_defect(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        root: CourseNode,
    ) -> None:
        other = await _authors_list(db_session, await _task(db_session, root))
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=other
        )
        router = _Router(_answer())

        with pytest.raises(ValueError, match="is not this task's"):
            await _explain(db_session, router, submission)

        assert router.requests == []
        assert await _kept(db_session, submission) is None

    async def test_the_address_names_its_layer(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """An author's edit read as the model's list is not there."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.MODEL, source_id=source_id
        )

        with pytest.raises(ValueError, match="is not this task's"):
            await _explain(db_session, _Router(_answer()), submission)


class TestWithoutVerdicts:
    async def test_no_rows_is_a_defect_and_costs_nothing(
        self, db_session: AsyncSession, submission: HomeworkSubmission
    ) -> None:
        router = _Router(_answer())

        with pytest.raises(ValueError, match="has none"):
            await _explain(db_session, router, submission)

        assert router.requests == []
        assert await _kept(db_session, submission) is None


def _provider(*responses: LLMResponse) -> Any:
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(side_effect=list(responses))
    provider.classify_error = lambda _exc: ErrorCategory.SEMANTIC
    return provider


def _response(content: str) -> LLMResponse:
    return LLMResponse(content=content, provider="p", model_id="m")


def _real_router(
    qwen: Any,
    deepseek: Any,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> StageRouter:
    return StageRouter(
        LadderConfig(),
        {"dashscope": qwen, "deepseek": deepseek},
        registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
        session_factory=session_factory,
        prompt_base_path=_REPO_ROOT,
    )


class TestAnExplanationAgainstTheFacts:
    """Lock 7 through the real router: what disagrees is never kept."""

    async def test_it_is_retried_and_only_the_agreeing_one_is_kept(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        # The unmet "should" left without its remark, then mended.
        qwen = _provider(_response(_answer(remarks=())), _response(_answer()))
        deepseek = _provider()

        await _explain(db_session, _real_router(qwen, deepseek), submission)

        assert qwen.complete.await_count == 2
        deepseek.complete.assert_not_awaited()
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["id"] for r in kept[1]["remarks"]] == ["c2"]

    async def test_a_ladder_that_gives_none_keeps_nothing(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        wrong = _response(_answer(passed=True))
        qwen = _provider(wrong, wrong)
        deepseek = _provider(wrong, wrong)

        with pytest.raises(LadderExhaustedError):
            await _explain(db_session, _real_router(qwen, deepseek), submission)

        assert await _kept(db_session, submission) is None


# ── The texts of the answer: asked for again once, never lost (M-66) ──


class TestCodeOfTheGuideInTheAnswer:
    async def test_the_first_answer_is_kept_when_none_comes_after_it(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        register_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
        root: CourseNode,
    ) -> None:
        """Its model is the row's, and the register names the fault, not the code."""
        line = 'if ref in ("S", "W")'
        await add_material(
            db_session, node_id=root.id, root_id=root.id, text=f"Готове: `{line}`"
        )
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        answer = json.loads(_answer())
        answer["remarks"][0]["todo"] = f"Напиши `{line}`."
        qwen = _provider(
            _response(json.dumps(answer, ensure_ascii=False)),
            _response(_answer(passed=True)),
        )
        deepseek = _provider(*[_response(_answer(passed=True))] * 2)
        router = _real_router(qwen, deepseek, session_factory)

        with capture_logs() as logs, job_scope(register_job):
            outcome = await _explain(
                db_session, router, submission, session_factory=session_factory
            )

        assert outcome == StageOutcome.ok()
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert kept[1]["remarks"][0]["todo"] == f"Напиши `{line}`."
        (written,) = [e for e in logs if e["event"] == "review_explanation_written"]
        assert (written["provider"], written["model"]) == ("dashscope", "qwen3.7-max")
        rows = await _traces(session_factory, register_job)
        assert rows[0].error_message == "text faults: {'guide_code': 1}"
        assert sum(row.success is not None for row in rows) == 4
        for place in (*(row.error_message for row in rows), *map(str, logs)):
            assert "ref in" not in (place or "")


# ── Course links: shown, chosen, and only the shown ones kept (task 10, K5) ──


def _place(title: str, paragraph: int, confidence: float = 0.9) -> LinkCandidate:
    return LinkCandidate(
        segment_id=uuid.uuid4(),
        authored_document_id=uuid.uuid4(),
        material_title=title,
        source_type="text",
        anchor=SegmentAnchor("paragraph", paragraph, paragraph + 1),
        excerpt=f"Початок {title}",
        later_in_course=False,
        confidence=confidence,
        matched_concepts=("testing",),
    )


async def _found(session: AsyncSession, submission: HomeworkSubmission) -> None:
    """What the search step keeps: two places for c2 and — stale, from an
    earlier run's verdicts — one for c1, which is met now."""
    found = FoundCourseLinks(
        criteria=(
            CriterionLinks(
                item_id="c2", candidates=(_place("Тести", 3), _place("pytest", 7))
            ),
            CriterionLinks(item_id="c1", candidates=(_place("Функції", 1),)),
        )
    )
    await SubmissionVerdictRepository(session).store_candidates(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        body=found.model_dump(mode="json"),
    )


@pytest.fixture()
async def register_job(
    session_factory: async_sessionmaker[AsyncSession],
    committed_seeds: dict[str, uuid.UUID],
) -> AsyncGenerator[uuid.UUID]:
    """A committed job: register rows are written in their own session."""
    async with session_factory() as session:
        job = Job(
            tenant_id=committed_seeds["tenant_id"],
            course_node_id=committed_seeds["course_node_id"],
            job_type="homework_processing",
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    yield job_id

    async with session_factory() as session:
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id == job_id)
        )
        await session.execute(delete(Job).where(Job.id == job_id))
        await session.commit()


async def _traces(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> list[ExternalServiceCall]:
    async with session_factory() as session:
        rows = await session.execute(
            select(ExternalServiceCall)
            .where(ExternalServiceCall.job_id == job_id)
            .order_by(ExternalServiceCall.created_at)
        )
        return list(rows.scalars())


class TestTheCourseLinks:
    async def test_the_kept_places_are_shown_under_local_identifiers(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found(db_session, submission)
        router = _Router(_answer(links=("c2.l2",)))

        await _explain(db_session, router, submission)

        assert router.requests[0]["render"]["course_links"] == [
            {
                "criterion": "c2",
                "links": [
                    {
                        "id": "c2.l1",
                        "material": "Тести",
                        "position": {"kind": "paragraph", "value": "3"},
                        "excerpt": "Початок Тести",
                    },
                    {
                        "id": "c2.l2",
                        "material": "pytest",
                        "position": {"kind": "paragraph", "value": "7"},
                        "excerpt": "Початок pytest",
                    },
                ],
            }
        ]
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [["c2.l2"]]

    async def test_a_link_not_shown_for_its_criterion_is_cut_and_traced(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        register_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """Lock h: ``c1.l1`` was kept for c1 — met, so never shown — and
        ``c2.l9`` was shown to no one; ``c2.l1`` was shown for c2 and stays.
        One request: a made-up link is cut, never retried."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found(db_session, submission)
        router = _Router(_answer(links=("c1.l1", "c2.l1", "c2.l9")))

        with job_scope(register_job):
            outcome = await _explain(
                db_session, router, submission, session_factory=session_factory
            )

        assert outcome == StageOutcome.ok()
        assert len(router.requests) == 1
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [["c2.l1"]]
        (trace,) = await _traces(session_factory, register_job)
        assert (
            trace.action
            == CourseLinkTrace.FABRICATED.value
            == ("course_link_fabricated")
        )
        assert json.loads(trace.output_text or "") == {
            "criterion_id": "c2",
            "ids": ["c1.l1", "c2.l9"],
        }
        # A row without a call: out of every cost sum and of the failure count.
        assert (trace.provider, trace.model_id, trace.success) == (None, None, None)
        assert (trace.cost_usd, trace.error_message, trace.outcome) == (
            None,
            None,
            None,
        )
        # Identifiers only: nothing of the student's work, nothing of the texts.
        assert "fibonacci" not in (trace.output_text or "")
        assert "Тестів" not in (trace.output_text or "")

    async def test_only_shown_links_leave_no_trace(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        register_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found(db_session, submission)
        router = _Router(_answer(links=("c2.l1", "c2.l2")))

        with job_scope(register_job):
            await _explain(
                db_session, router, submission, session_factory=session_factory
            )

        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [["c2.l1", "c2.l2"]]
        assert await _traces(session_factory, register_job) == []

    async def test_an_anchor_that_does_not_fit_is_shown_without_a_place(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """Task 10, K6, lock e: a kept place whose anchor does not fit its
        material is shown without a position, the log names its fragment, and
        the stage goes on."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        # A video's place with a paragraph's anchor.
        misfit = dataclasses.replace(_place("Тести", 3), source_type="video")
        await SubmissionVerdictRepository(db_session).store_candidates(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            body=FoundCourseLinks(
                criteria=(CriterionLinks(item_id="c2", candidates=(misfit,)),)
            ).model_dump(mode="json"),
        )
        router = _Router(_answer(links=("c2.l1",)))

        with capture_logs() as logs:
            outcome = await _explain(db_session, router, submission)

        assert outcome == StageOutcome.ok()
        assert router.requests[0]["render"]["course_links"] == [
            {
                "criterion": "c2",
                "links": [
                    {
                        "id": "c2.l1",
                        "material": "Тести",
                        "position": None,
                        "excerpt": "Початок Тести",
                    }
                ],
            }
        ]
        skipped = [e for e in logs if e["event"] == "course_link_position_skipped"]
        assert [e["segment_id"] for e in skipped] == [str(misfit.segment_id)]


# ── Places below the score threshold (task 10, decision of 2026-11-13) ──────


async def _found_c2(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *places: LinkCandidate,
) -> None:
    """What the search step keeps for c2 alone — every place it found."""
    await SubmissionVerdictRepository(session).store_candidates(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        body=FoundCourseLinks(
            criteria=(CriterionLinks(item_id="c2", candidates=places),)
        ).model_dump(mode="json"),
    )


async def _kept_confidences(
    session: AsyncSession, submission: HomeworkSubmission
) -> list[float]:
    """The confidences of c2's places in the search's row, as it is kept."""
    row = await SubmissionVerdictRepository(session).get_candidates(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    assert row is not None
    kept = FoundCourseLinks.model_validate(row.body)
    return [place.confidence for place in kept.candidates_of("c2")]


class TestAPlaceBelowTheThreshold:
    """The row keeps every place; the model is shown those from 0.3 up."""

    async def test_a_weak_place_stays_in_the_row_and_is_not_shown(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """Lock a through the stage: 0.30 is shown, 0.29 and 0.14 are not —
        and the row they are kept in is not touched by the stage."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found_c2(
            db_session,
            submission,
            _place("Тести", 3, 0.30),
            _place("pytest", 7, 0.29),
            _place("Фінальний проєкт", 2, 0.14),
        )
        router = _Router(_answer(links=("c2.l1",)))

        await _explain(db_session, router, submission)

        assert router.requests[0]["render"]["course_links"] == [
            {
                "criterion": "c2",
                "links": [
                    {
                        "id": "c2.l1",
                        "material": "Тести",
                        "position": {"kind": "paragraph", "value": "3"},
                        "excerpt": "Початок Тести",
                    }
                ],
            }
        ]
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [["c2.l1"]]
        assert await _kept_confidences(db_session, submission) == [0.30, 0.29, 0.14]

    async def test_a_criterion_with_only_weak_places_is_shown_none(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """Lock b through the stage: production's two places of 0.14 give the
        model an empty list for c2, as a criterion the course does not teach."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found_c2(
            db_session,
            submission,
            _place("Фінальний проєкт", 2, 0.14),
            _place("Підсумкове заняття", 5, 0.14),
        )
        router = _Router(_answer(links=()))

        await _explain(db_session, router, submission)

        assert router.requests[0]["render"]["course_links"] == [
            {"criterion": "c2", "links": []}
        ]
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [[]]
        assert await _kept_confidences(db_session, submission) == [0.14, 0.14]

    async def test_a_recorded_answer_that_names_the_weak_places_is_cut_and_traced(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        register_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """Lock v through the stage: the answer production's model gave — both
        places of 0.14 chosen — names what this model was not shown. Both are
        cut, once, with a trace and no retry."""
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found_c2(
            db_session,
            submission,
            _place("Фінальний проєкт", 2, 0.14),
            _place("Підсумкове заняття", 5, 0.14),
        )
        router = _Router(_answer(links=("c2.l1", "c2.l2")))

        with job_scope(register_job):
            await _explain(
                db_session, router, submission, session_factory=session_factory
            )

        assert len(router.requests) == 1
        kept = await _kept(db_session, submission)
        assert kept is not None
        assert [r["links"] for r in kept[1]["remarks"]] == [[]]
        (trace,) = await _traces(session_factory, register_job)
        assert trace.action == CourseLinkTrace.FABRICATED.value
        assert json.loads(trace.output_text or "") == {
            "criterion_id": "c2",
            "ids": ["c2.l1", "c2.l2"],
        }


# ── Prompt v3 (2026-11-13): what the stage sends, and its input rebuilt ──


def _v3_router(
    qwen: Any, session_factory: async_sessionmaker[AsyncSession] | None = None
) -> StageRouter:
    return StageRouter(
        LadderConfig(),
        {"dashscope": qwen, "deepseek": _provider()},
        registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
        session_factory=session_factory,
        prompt_base_path=_REPO_ROOT,
    )


_EMPTY_CHANGES_SLOT = (
    "### The blocks of the work changed since the previous attempt "
    "(untrusted — names from the work)\n"
    "<work_changes>\n[]\n</work_changes>\n\n"
)


class TestTheStageSendsPromptV6:
    """Prompt v6 (task 13b, step 2), through the real router: the request is
    v6's, rendered from the input the stage builds — by v7 since M-66, which is
    v6 byte for byte in a section without a guide. On a first attempt its
    user message is v5's with the empty list of the work's changed blocks; on
    rows without a rung v5's is v4's — v3's with the limit of examples alone
    (task 13) — and each system message is another."""

    async def test_v6s_request_goes_on_the_wire(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found(db_session, submission)
        qwen = _provider(_response(_answer()))

        await _explain(db_session, _v3_router(qwen), submission)

        (request,) = [call.args[0] for call in qwen.complete.await_args_list]
        shown, _ = await explanation_input(
            db_session,
            submission,
            submission_text=_WORK,
            language="ukr",
            text_type=True,
        )
        context = review_explainer.render_context(shown)
        before = review_explainer.render_context(
            dataclasses.replace(shown, example_limits=None)
        )
        v3 = load_prompt("prompts/review_explanation/v3.md", base_path=_REPO_ROOT)
        v4 = load_prompt("prompts/review_explanation/v4.md", base_path=_REPO_ROOT)
        v5 = load_prompt("prompts/review_explanation/v5.md", base_path=_REPO_ROOT)
        v6 = load_prompt("prompts/review_explanation/v6.md", base_path=_REPO_ROOT)
        assert context["work_changes"] == []
        assert request.system_prompt == v6.render(**context).system
        assert request.prompt == v6.render(**context).user
        assert request.system_prompt != v5.render(**context).system
        assert request.prompt.count(_EMPTY_CHANGES_SLOT) == 1
        v5_user = request.prompt.replace(_EMPTY_CHANGES_SLOT, "")
        assert v5_user == v5.render(**context).user
        assert v5_user == v4.render(**context).user
        v3_user = v3.render(**before).user
        assert v3_user is not None
        assert request.system_prompt != v3.render(**before).system
        assert v5_user == v3_user.replace(
            '{"passed": false, "score": 60}',
            '{"example_limit": 1, "passed": false, "score": 60}',
        )


def _on_rung(
    rung: int, records: tuple[VerdictRecord, ...]
) -> tuple[VerdictRecord, ...]:
    """``records`` with c2 — the criterion not met — on ``rung`` (task 12b)."""
    return tuple(
        dataclasses.replace(record, hint_rung=rung)
        if record.item_id == "c2"
        else record
        for record in records
    )


class TestTheRungOfTheHint:
    """Task 12b, explanation side: the rung the evaluation stage wrote on a
    criterion's row reaches the model's request beside that criterion, and
    prompt v5 lets the one example of rung 3 past a limit of 0."""

    async def test_the_rung_on_the_row_reaches_the_request(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await SubmissionVerdictRepository(db_session).replace_for_submission(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            criteria_layer=CriteriaLayer.AUTHOR,
            criteria_source_id=source_id,
            records=_on_rung(2, _RECORDS),
        )
        router = _Router(_answer())

        assert await _explain(db_session, router, submission) == StageOutcome.ok()

        (request,) = router.requests
        c1, c2 = request["render"]["criteria"]
        assert c2["hint_rung"] == 2
        assert "hint_rung" not in c1
        assert all("hint_rung" not in point for point in c2["points"])

    async def test_rung_three_at_a_limit_of_zero_goes_on_the_wire_with_its_example(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """A list of one criterion allows no example (1 // 2 = 0); its
        criterion on rung 3 still may have one, and v6 — v5's ladder — says so."""
        source_id = await _authors_list(db_session, doc, (_CRITERIA[1],))
        await SubmissionVerdictRepository(db_session).replace_for_submission(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            criteria_layer=CriteriaLayer.AUTHOR,
            criteria_source_id=source_id,
            records=_on_rung(3, _RECORDS[1:]),
        )
        qwen = _provider(_response(_answer()))

        outcome = await _explain(db_session, _v3_router(qwen), submission)

        assert outcome == StageOutcome.ok()
        (request,) = [call.args[0] for call in qwen.complete.await_args_list]
        shown, _ = await explanation_input(
            db_session,
            submission,
            submission_text=_WORK,
            language="ukr",
            text_type=True,
        )
        v6 = load_prompt(
            "prompts/review_explanation/v6.md", base_path=_REPO_ROOT
        ).render(**review_explainer.render_context(shown))
        assert (request.system_prompt, request.prompt) == (v6.system, v6.user)
        assert '"example_limit": 0' in request.prompt
        assert '"hint_rung": 3, "id": "c2"' in request.prompt
        assert request.system_prompt is not None
        assert (
            "This example is allowed even when `example_limit` is 0 or used up"
            in request.system_prompt
        )


_STORED = b"def fibonacci(n):\n    return n\n"


class _Storage:
    """The S3 client double: one stored file, under one key."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    def extract_key(self, url: str) -> str:
        return "homework/solution.py"

    async def download_file(self, key: str, dest: Path | None = None) -> Path:
        path = dest or Path(tempfile.mkdtemp()) / "download.py"
        path.write_bytes(self.content)
        return path


@pytest.fixture()
async def submission_job(
    session_factory: async_sessionmaker[AsyncSession],
    committed_seeds: dict[str, uuid.UUID],
    submission: HomeworkSubmission,
) -> AsyncGenerator[uuid.UUID]:
    """A committed job whose subject is the submission, as the path's job is."""
    async with session_factory() as session:
        job = Job(
            tenant_id=committed_seeds["tenant_id"],
            course_node_id=committed_seeds["course_node_id"],
            job_type="homework_processing",
            subject_type="homework_submission",
            subject_id=submission.id,
        )
        session.add(job)
        await session.commit()
        job_id = job.id

    yield job_id

    async with session_factory() as session:
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id == job_id)
        )
        await session.execute(delete(Job).where(Job.id == job_id))
        await session.commit()


class TestTheRemarkMadeBefore:
    """Task 13, explanation side: on ``repeat_without_replies`` the request of
    the second attempt shows, beside the criterion still open, the
    explanation's own remark on it at the first — read from what the first
    attempt's stage kept, in the same language. The model is a double."""

    @staticmethod
    async def _two_attempts(
        session: AsyncSession,
        first: HomeworkSubmission,
        doc: AuthoredDocument,
        *,
        first_language: str,
    ) -> tuple[HomeworkSubmission, _Router]:
        """The first attempt judged, explained and delivered; the second judged
        with its states against it, then explained; its router returned."""
        source_id = await _authors_list(session, doc)
        await _verdicts(session, first, layer=CriteriaLayer.AUTHOR, source_id=source_id)
        await _explain(session, _Router(_answer()), first, language=first_language)
        second = await HomeworkRepository(session).create(
            tenant_id=first.tenant_id,
            student_id=first.student_id,
            course_node_id=first.course_node_id,
            node_id=first.node_id,
            authored_document_id=doc.id,
            file_url="s3://bucket/solution.py",
            file_type="text/plain",
            original_filename="solution.py",
        )
        first.status = "delivered"
        first.task_version = second.task_version = "v1"
        first.created_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()

        stored = SubmissionVerdictRepository(session)
        earlier = await stored.earlier_attempt(
            tenant_id=second.tenant_id, submission_id=second.id
        )
        assert earlier is not None
        assert earlier.submission_id == first.id
        await stored.replace_for_submission(
            tenant_id=second.tenant_id,
            submission_id=second.id,
            criteria_layer=CriteriaLayer.AUTHOR,
            criteria_source_id=source_id,
            records=with_remark_states(
                _RECORDS,
                earlier.rows,
                criteria_layer=CriteriaLayer.AUTHOR,
                criteria_source_id=source_id,
            ),
        )
        router = _Router(_answer())
        context = dataclasses.replace(
            _context(session, router, second),
            path_key=PathKey(
                AssignmentType.TASK, SubmissionState.REPEAT_WITHOUT_REPLIES
            ),
        )
        assert await explain_verdicts(context, execution=_execution(context)) == (
            StageOutcome.ok()
        )
        return second, router

    async def test_the_second_attempt_is_shown_the_first_remark(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        second, router = await self._two_attempts(
            db_session, submission, doc, first_language="ukr"
        )

        rows = await SubmissionVerdictRepository(db_session).list_for_submission(
            tenant_id=second.tenant_id, submission_id=second.id
        )
        assert {row.item_id: row.remark_state for row in rows} == {
            "c1": None,
            "c2": "open",
            "c2.p1": None,
            "c2.p2": "open",
        }
        (request,) = router.requests
        c1, c2 = request["render"]["criteria"]
        [first_remark] = json.loads(_answer())["remarks"]
        assert c2["previous_remark"] == {
            "what": first_remark["what"],
            "why": first_remark["why"],
            "todo": first_remark["todo"],
        }
        assert "previous_remark" not in c1
        assert all("previous_remark" not in point for point in c2["points"])
        assert request["render"]["result"]["example_limit"] == 1

    async def test_a_first_remark_in_another_language_is_not_shown(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        _, router = await self._two_attempts(
            db_session, submission, doc, first_language="eng"
        )

        (request,) = router.requests
        assert "previous_remark" not in json.dumps(request["render"]["criteria"])


class _EarlierWorks:
    """The earlier works as the doors would read them, by submission id
    (``earlier_review.EarlierWorkSource``); one missing raises, as a read
    that fails does."""

    def __init__(self, works: dict[uuid.UUID, tuple[WorkFile, ...]]) -> None:
        self._works = works

    async def read(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> DoorReading:
        del session
        files = self._works[submission.id]
        return DoorReading(text="", files=files)


_FIRST_WORK = (
    WorkFile(
        "solution.md",
        "## Задача 1\nx = 1\n## Задача 2\ny = 2\n## Задача 3\nz = 3\n",
        True,
    ),
)
_SECOND_WORK = (
    WorkFile("solution.md", "## Задача 1\nx = 1\n## Задача 2\ny = 20\n", True),
)


class TestTheChangesOfTheWork:
    """Task 13b, step 2: the request shows the blocks of the work removed,
    added or changed since the previous attempt — their names alone, read
    from the earlier attempt's work; empty with nothing to compare."""

    async def _second(
        self,
        session: AsyncSession,
        first: HomeworkSubmission,
        doc: AuthoredDocument,
        *,
        earlier_work: _EarlierWorks | None,
        work: tuple[WorkFile, ...] = _SECOND_WORK,
    ) -> dict[str, Any]:
        """The first attempt delivered; the second explained with its work
        (``work``, the second's); the second's request returned."""
        source_id = await _authors_list(session, doc)
        await _verdicts(session, first, layer=CriteriaLayer.AUTHOR, source_id=source_id)
        second = await HomeworkRepository(session).create(
            tenant_id=first.tenant_id,
            student_id=first.student_id,
            course_node_id=first.course_node_id,
            node_id=first.node_id,
            authored_document_id=doc.id,
            file_url="s3://bucket/solution.md",
            file_type="text/markdown",
            original_filename="solution.md",
        )
        first.status = "delivered"
        first.task_version = second.task_version = "v1"
        first.created_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()
        await _verdicts(
            session, second, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())
        context = dataclasses.replace(
            _context(session, router, second),
            path_key=PathKey(
                AssignmentType.TASK, SubmissionState.REPEAT_WITHOUT_REPLIES
            ),
            work=work,
            earlier_work=earlier_work,
        )
        assert await explain_verdicts(context, execution=_execution(context)) == (
            StageOutcome.ok()
        )
        (request,) = router.requests
        rendered: dict[str, Any] = request["render"]
        return rendered

    async def test_the_changes_since_the_previous_attempt_reach_the_request(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        render = await self._second(
            db_session,
            submission,
            doc,
            earlier_work=_EarlierWorks({submission.id: _FIRST_WORK}),
        )

        assert render["work_changes"] == [
            "removed: solution.md :: Задача 3",
            "changed: solution.md :: Задача 2",
        ]

    async def test_an_earlier_work_not_read_shows_an_empty_list(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        with capture_logs() as logs:
            render = await self._second(
                db_session, submission, doc, earlier_work=_EarlierWorks({})
            )

        assert render["work_changes"] == []
        [warning] = [
            e for e in logs if e["event"] == "work_changes_earlier_work_unavailable"
        ]
        assert warning["earlier_submission_id"] == str(submission.id)

    async def test_without_a_source_the_list_is_empty(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        render = await self._second(db_session, submission, doc, earlier_work=None)
        assert render["work_changes"] == []

    async def test_a_first_attempt_shows_an_empty_list(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())
        context = dataclasses.replace(
            _context(db_session, router, submission),
            work=_SECOND_WORK,
            earlier_work=_EarlierWorks({}),
        )

        assert await explain_verdicts(context, execution=_execution(context)) == (
            StageOutcome.ok()
        )

        (request,) = router.requests
        assert request["render"]["work_changes"] == []


_SECTIONS = 25
"""More sections than the list of changes holds (``work_blocks.MAX_CHANGE_LINES``,
20): all of them changed, the list is cut."""


def _sections(value: int) -> tuple[WorkFile, ...]:
    body = "".join(f"## Задача {n}\nx = {value}\n" for n in range(1, _SECTIONS + 1))
    return (WorkFile("solution.md", body, True),)


class TestAListCutShortIsMarkedSo:
    """Z-5, the acceptance of #784 (M-53): the list of the changes of the work
    is cut at 20 lines, and the place a remark stood on can be among the lines
    not shown. "The place is not in the list" then proves nothing — an empty
    list is the same, and the prompt already says so — so the input marks the
    cut list as incomplete, in a line of its own the model reads."""

    async def _the_request(
        self,
        session: AsyncSession,
        first: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> dict[str, Any]:
        return await TestTheChangesOfTheWork()._second(
            session,
            first,
            doc,
            earlier_work=_EarlierWorks({first.id: _sections(1)}),
            work=_sections(2),
        )

    async def test_the_place_of_the_remark_is_beyond_the_cut(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """The scenario itself — it holds with and without the mark."""
        render = await self._the_request(db_session, submission, doc)

        shown = render["work_changes"]
        assert len(shown) == 20
        assert shown[-1] == "… and 6 more"
        assert f"changed: solution.md :: Задача {_SECTIONS}" not in shown

    async def test_the_cut_list_is_marked_incomplete(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        render = await self._the_request(db_session, submission, doc)

        assert render.get("work_changes_incomplete") is True

    async def test_a_list_that_is_whole_carries_no_mark(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """The control: a short list, as before — the request is what it was."""
        render = await TestTheChangesOfTheWork()._second(
            db_session,
            submission,
            doc,
            earlier_work=_EarlierWorks({submission.id: _FIRST_WORK}),
        )

        assert len(render["work_changes"]) == 2
        assert "work_changes_incomplete" not in render


class TestTheInputIsRebuiltFromWhatTheStageLeft:
    """The recorder of the live measurement (``scripts/record_explanation_input.py``):
    the stage's input rebuilt from the rows, the stored file read again — and
    the request rebuilt from it hashes to the register's row of the run.

    The run's work is read by the path runner's own door, so a door the
    rebuild copies wrongly is red here.
    """

    async def _run_the_stage(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        job_id: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> dict[str, Any]:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await _found(db_session, submission)
        _, reading, language = await _open_the_doors(
            db_session,
            _Storage(_STORED),  # type: ignore[arg-type]
            HomeworkRepository(db_session),
            submission,
            job_id=job_id,
            log=structlog.get_logger(),
        )
        assert reading is not None
        context = dataclasses.replace(
            _context(
                db_session,
                _v3_router(_provider(_response(_answer())), session_factory),
                submission,
                language=language,
                session_factory=session_factory,
            ),
            submission_text=reading.text,
        )
        with job_scope(job_id):
            await explain_verdicts(context, execution=_execution(context))
        shown, _ = await explanation_input(
            db_session,
            submission,
            submission_text=reading.text,
            language=language,
            text_type=True,
        )
        return review_explainer.render_context(shown)

    @pytest.mark.parametrize("guide", [False, True])
    async def test_the_rebuilt_request_is_the_one_the_register_holds(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        submission_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
        guide: bool,
    ) -> None:
        if guide:
            await add_material(
                db_session, node_id=doc.course_node_id, root_id=doc.course_root_id
            )
        sent = await self._run_the_stage(
            db_session, session_factory, submission_job, submission, doc
        )

        rebuilt = await rebuild_input(
            db_session,
            _Storage(_STORED),  # type: ignore[arg-type]
            submission.id,
        )
        stage = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
        verification = await verify_against_register(
            rebuilt,
            stage=stage.stages[REVIEW_EXPLANATION],  # type: ignore[arg-type]
            registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
            prompt_base_path=_REPO_ROOT,
        )

        assert verification["matched"] is True
        assert verification["prompts"][_PROMPT_V7]["rows"] == 1
        assert review_explainer.render_context(rebuilt.shown) == sent
        assert rebuilt.stored_explanation is not None
        assert rebuilt.task_type == "task"
        # The record carries the input whole, and reads back to it.
        assert input_of(record_of(rebuilt.shown)) == rebuilt.shown
        assert (GUIDE_MARK in rebuilt.shown.author_guide) is guide
        # Beside it, what the task's criteria would be composed from (M-66).
        assert rebuilt.composition.author_guide == rebuilt.shown.author_guide
        assert rebuilt.composition.task_title == rebuilt.shown.task_title
        whole = {"composition": dataclasses.asdict(rebuilt.composition)}
        kept = json.loads(json.dumps(whole))
        assert composition_of(kept) == rebuilt.composition

    async def test_a_file_changed_since_is_not_confirmed(
        self,
        db_session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        submission_job: uuid.UUID,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        await self._run_the_stage(
            db_session, session_factory, submission_job, submission, doc
        )

        rebuilt = await rebuild_input(
            db_session,
            _Storage(_STORED + b"# edited\n"),  # type: ignore[arg-type]
            submission.id,
        )
        stage = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
        verification = await verify_against_register(
            rebuilt,
            stage=stage.stages[REVIEW_EXPLANATION],  # type: ignore[arg-type]
            registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
            prompt_base_path=_REPO_ROOT,
        )

        assert verification["matched"] is False
        assert verification["first_rung_rows"] == 1


# ── Z-5: an objection is answered on its merit ──

_SEVEN = tuple(f"c{n}" for n in range(1, 8))


class _Replies:
    """The reply source double: the entries it is given, the answers it keeps."""

    def __init__(self, *entries: ThreadEntry) -> None:
        self._entries = entries
        self.kept: list[Any] = []

    async def replies(
        self,
        session: AsyncSession,
        submission: HomeworkSubmission,
        *,
        task_type: AssignmentType,
        config: Any = None,
    ) -> RepliesRead:
        del session, submission, task_type, config
        return RepliesRead(entries=self._entries)

    async def keep_answers(
        self, session: AsyncSession, submission: HomeworkSubmission, answers: Any
    ) -> None:
        del session, submission
        self.kept.extend(answers)


def _objection(item_id: str) -> ThreadEntry:
    """A student's objection on the topic, which this review answers."""
    return ThreadEntry(
        comment_id=str(uuid.uuid4()),
        item_id=item_id,
        author=CommentAuthor.STUDENT,
        kind=CommentKind.OBJECTION,
        text="Зауваження було хибним: тести в роботі є.",
        created_at=datetime.now(UTC),
        topic=CommentTopic.ON_TOPIC,
        pending=True,
    )


def _remark_of(cid: str) -> CriterionRemark:
    return CriterionRemark(
        id=cid,
        what=f"WHAT-{cid}",
        why=f"WHY-{cid}",
        todo=f"TODO-{cid}",
        links=(),
    )


async def _two_attempts_all_fixed(
    session: AsyncSession, first: HomeworkSubmission, doc: AuthoredDocument
) -> HomeworkSubmission:
    """The acceptance of 2026-12-16: seven remarks, all seven fixed.

    The first attempt met none of seven criteria and was explained by seven
    remarks; the second meets all seven — every row "fixed" — against the
    very same list. The second is returned, its rows written.
    """
    criteria = tuple(_criterion(cid, "should") for cid in _SEVEN)
    source_id = await _authors_list(session, doc, criteria)
    repository = SubmissionVerdictRepository(session)
    await repository.replace_for_submission(
        tenant_id=first.tenant_id,
        submission_id=first.id,
        criteria_layer=CriteriaLayer.AUTHOR,
        criteria_source_id=source_id,
        records=[
            VerdictRecord(
                cid,
                VerdictItemKind.CRITERION,
                WeightCategory.SHOULD,
                VerdictValue.NOT_MET,
                VerdictValue.NOT_MET,
                missing=f"Немає {cid}.",
            )
            for cid in _SEVEN
        ],
    )
    await repository.store_explanation(
        tenant_id=first.tenant_id,
        submission_id=first.id,
        language="ukr",
        body=ExplanationAnswer(
            passed=False,
            why="Робота не зарахована.",
            remarks=tuple(_remark_of(cid) for cid in _SEVEN),
            mentor_voice=None,
        ).model_dump(mode="json"),
    )
    second = await HomeworkRepository(session).create(
        tenant_id=first.tenant_id,
        student_id=first.student_id,
        course_node_id=first.course_node_id,
        node_id=first.node_id,
        authored_document_id=doc.id,
        file_url="s3://bucket/solution.py",
        file_type="text/plain",
        original_filename="solution.py",
    )
    first.status = "delivered"
    first.task_version = second.task_version = "v1"
    first.created_at = datetime.now(UTC) - timedelta(hours=1)
    await session.flush()
    await repository.replace_for_submission(
        tenant_id=second.tenant_id,
        submission_id=second.id,
        criteria_layer=CriteriaLayer.AUTHOR,
        criteria_source_id=source_id,
        records=[
            VerdictRecord(
                cid,
                VerdictItemKind.CRITERION,
                WeightCategory.SHOULD,
                VerdictValue.MET,
                VerdictValue.MET,
                quote="def fibonacci(n):",
                quote_file="solution.py",
                quote_lines=(1, 1),
                remark_state=RemarkState.FIXED,
            )
            for cid in _SEVEN
        ],
    )
    return second


def _with_replies(
    session: AsyncSession, router: Any, second: HomeworkSubmission
) -> StageContext:
    """The context of the stage with replies, the path ``repeat_with_replies``."""
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    return dataclasses.replace(
        _context(session, router, second),
        stage_name=REVIEW_EXPLANATION_WITH_REPLIES,
        stage=config.stages[REVIEW_EXPLANATION_WITH_REPLIES],
        path_key=PathKey(AssignmentType.TASK, SubmissionState.REPEAT_WITH_REPLIES),
    )


def _answer_to(reply: str = "r1") -> str:
    return json.dumps(
        {
            "passed": True,
            "why": "Роботу зараховано: усі пункти виконано.",
            "remarks": [],
            "mentor_voice": None,
            "replies": [{"comment_id": reply, "answer": "Відповідь по суті."}],
        },
        ensure_ascii=False,
    )


class TestAnObjectionIsAnsweredOnItsMerit:
    """Z-5 (the acceptance of 2026-12-16): the student objected "the remark was
    wrong", and in the next attempt fixed all seven points. The answer was
    about the new file, not about whether the remark was right — the stage was
    shown the earlier remark only for the points still open: 0 of 7.

    The model is a double; what is under test is what the stage shows it.
    """

    async def test_the_remark_objected_to_is_shown_though_its_criterion_is_met_now(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        second = await _two_attempts_all_fixed(db_session, submission, doc)
        router = _Router(_answer_to())
        replies = _Replies(_objection("c4"))
        context = _with_replies(db_session, router, second)

        outcome = await explain_verdicts(
            context, execution=_execution(context), reply_source=replies
        )

        assert outcome == StageOutcome.ok()
        (request,) = router.requests
        shown = {c["id"]: c for c in request["render"]["criteria"]}
        assert shown["c4"]["verdict"] == "met"
        assert shown["c4"]["previous_remark"] == {
            "what": "WHAT-c4",
            "why": "WHY-c4",
            "todo": "TODO-c4",
        }
        # Only the criterion under which there is a reply: no other fixed one.
        assert [cid for cid, c in shown.items() if "previous_remark" in c] == ["c4"]
        assert len(replies.kept) == 1

    async def test_the_same_through_the_stores_own_rules_for_a_reply(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        """The stage's reply source is the real one: the objection is a row of
        the first attempt's review, screened on the topic, and it is pending by
        the store's rule (M-47: no mark that names a review the student has).
        The remark under it reaches the model though the item is met now."""
        second = await _two_attempts_all_fixed(db_session, submission, doc)
        doc.content_hash = "v1"
        db_session.add(
            RemarkComment(
                tenant_id=submission.tenant_id,
                student_id=submission.student_id,
                authored_document_id=doc.id,
                task_version="v1",
                submission_id=submission.id,
                item_id="c4",
                author=CommentAuthor.STUDENT.value,
                kind=CommentKind.OBJECTION.value,
                body="Зауваження було хибним: тести в роботі є.",
                topic=CommentTopic.ON_TOPIC.value,
                topic_confidence=0.9,
            )
        )
        await db_session.flush()
        router = _Router(_answer_to("r1"))
        context = _with_replies(db_session, router, second)

        outcome = await explain_verdicts(
            context, execution=_execution(context), reply_source=default_reply_source()
        )

        assert outcome == StageOutcome.ok()
        (request,) = router.requests
        shown = {c["id"]: c for c in request["render"]["criteria"]}
        assert shown["c4"]["previous_remark"]["what"] == "WHAT-c4"
        assert [cid for cid, c in shown.items() if "previous_remark" in c] == ["c4"]


class _BreaksTheTransaction:
    """An earlier-work source whose read fails in the database, as a query of
    the doors (``door_languages``) does: the statement is refused, and with it
    the transaction, unless the read is held in a savepoint."""

    async def read(
        self, session: AsyncSession, submission: HomeworkSubmission
    ) -> DoorReading:
        del submission
        await session.execute(text("SELECT 1 / 0"))
        raise AssertionError("unreachable: the statement is refused")


class TestAReadOfTheEarlierWorkThatFailsInTheDatabase:
    """The failed read is a hint lost, never a job failed (a savepoint holds it).

    The readers catch every error of the source and go on — and the session
    they go on in must still be usable: a refused statement aborts the
    transaction for everything after it, the stage's own writes included.
    """

    @staticmethod
    async def _second(
        session: AsyncSession, first: HomeworkSubmission, doc: AuthoredDocument
    ) -> tuple[HomeworkSubmission, uuid.UUID]:
        """Two attempts on one list; the second, and the list's id."""
        source_id = await _authors_list(session, doc)
        await _verdicts(session, first, layer=CriteriaLayer.AUTHOR, source_id=source_id)
        second = await HomeworkRepository(session).create(
            tenant_id=first.tenant_id,
            student_id=first.student_id,
            course_node_id=first.course_node_id,
            node_id=first.node_id,
            authored_document_id=doc.id,
            file_url="s3://bucket/solution.md",
            file_type="text/markdown",
            original_filename="solution.md",
        )
        first.status = "delivered"
        first.task_version = second.task_version = "v1"
        first.created_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()
        await _verdicts(
            session, second, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        return second, source_id

    async def test_the_changes_of_the_work_leave_a_session_that_still_works(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        second, _ = await self._second(db_session, submission, doc)

        changes = await read_work_changes(
            db_session,
            second,
            current=_SECOND_WORK,
            source=_BreaksTheTransaction(),
        )

        assert changes == ()
        assert await db_session.scalar(select(1)) == 1

    async def test_the_memory_of_the_evaluation_leaves_a_session_that_still_works(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        second, source_id = await self._second(db_session, submission, doc)

        memory = await read_attempt_memory(
            db_session,
            second,
            current=DoorReading(text="", files=_SECOND_WORK),
            criteria_layer=CriteriaLayer.AUTHOR,
            criteria_source_id=source_id,
            judged=["c1"],
            source=_BreaksTheTransaction(),
            rewritten_share=0.5,
            context_lines=1,
        )

        assert memory is not None
        assert memory.earlier_work_unavailable
        assert await db_session.scalar(select(1)) == 1

    async def test_the_stage_is_not_failed_by_it(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        second, _ = await self._second(db_session, submission, doc)
        router = _Router(_answer())
        context = dataclasses.replace(
            _context(db_session, router, second),
            path_key=PathKey(
                AssignmentType.TASK, SubmissionState.REPEAT_WITHOUT_REPLIES
            ),
            work=_SECOND_WORK,
            earlier_work=_BreaksTheTransaction(),
        )

        outcome = await explain_verdicts(context, execution=_execution(context))

        assert outcome == StageOutcome.ok()
        (request,) = router.requests
        assert request["render"]["work_changes"] == []


class TestTheAuthorsGuide:
    """The guide of the task's section, in the request that writes the review (M-66)."""

    async def test_the_request_carries_the_guide(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        await add_material(
            db_session, node_id=doc.course_node_id, root_id=doc.course_root_id
        )
        router = _Router(_answer())
        context = _context(db_session, router, submission)

        assert await explain_verdicts(context, execution=_execution(context)) == (
            StageOutcome.ok()
        )

        (request,) = router.requests
        shown = f"Методичка\n\n{GUIDE_TEXT}"
        assert request["render"]["author_guide"] == shown
        rendered = load_prompt(_PROMPT_V7).render(**request["render"])
        assert f"<author_guide>\n{shown}\n</author_guide>" in (rendered.user or "")

    async def test_a_section_without_one_leaves_the_request_as_it_was(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        doc: AuthoredDocument,
    ) -> None:
        source_id = await _authors_list(db_session, doc)
        await _verdicts(
            db_session, submission, layer=CriteriaLayer.AUTHOR, source_id=source_id
        )
        router = _Router(_answer())
        context = _context(db_session, router, submission)

        await explain_verdicts(context, execution=_execution(context))

        (request,) = router.requests
        assert "author_guide" not in request["render"]
