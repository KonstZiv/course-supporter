"""A text task reviewed end to end on the new path (mentor-rebuild task 09b, K6).

``vision-rules#25``: the criteria of ``TASK.md`` that read end to end are
proved by one walk, not by the sum of the stages' own suites. Here the type is
``task`` — on the new path in test mode as the shipped file serves it since
task 10 (K5) — and everything below the model layer is the real thing — the
ARQ task, the seam, the body, the five shipped stages with their descriptions
from ``config/submission_paths.yaml`` (the search for course links among
them, task 10), the verdict repository, the explanation's check, the builder,
the assembler, the webhook payload.

The doubles, and why each:

* the ROUTER — the alternative is a paid call. It answers each stage with a
  recorded answer, runs the stage's own check on it, and leaves the register
  row a real call would, so each stage's price is summed from real rows;
* the CRITERIA SOURCE — the production service composes a list on a miss
  (another paid call) and needs an ingested task. The list itself is seeded
  for real: the explanation stage reads it back by the address the verdict
  rows carry;
* the FUNDS PORT and the webhook's transport — nothing to spend, nowhere to
  send.

The walks: a first submission (rows, score, pass, structure, markdown,
webhook — locks 1 and 2 through the body); the same machine input once more
(lock 9); a second submission with the same quote (the safeguard, lock 5); a
submission with no list (held, then exactly one continuation and one review
once a list appears — lock 6); the language of a review the doors gave none;
the builder's refusal when either part is missing; the shipped file, which
since task 10 (K5) serves a text task on the new path, out of test mode since
BIL-TESTMODE (lock 8, rewritten); and a failed criterion whose topic the
course teaches, linked in the review to the place that teaches it (task 10,
K6, lock a — the course is the real one, its search the real finder); and,
since the owner's decision of
2026-11-13, a failed criterion whose only places score below the threshold —
production's two places of 0.14 — which the review does not link, beside one
whose place scores 0.6, which it does (task 10, lock g); and, since task
12a, a second attempt at a versioned task whose review says what was fixed,
what is still open and what broke since the first.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import traceback
import uuid
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from scripts import record_evaluation_input
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.routes._portal_shared import (
    curated_presentation,
    curated_verdict,
)
from course_supporter.api.schemas import PortalPassRule, PortalVerdict
from course_supporter.api.tasks import arq_process_homework
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.funds_port import (
    FUNDS_PORT_ACTION,
    FundsAnswer,
    SubmissionContext,
    SubmissionOutcome,
    VersionWorkContext,
)
from course_supporter.homework.course_links import FoundCourseLinks
from course_supporter.homework.criteria_form import Criterion, criteria_to_document
from course_supporter.homework.criteria_list_service import (
    CriteriaInForce,
    StoredCriteria,
)
from course_supporter.homework.path_config import (
    ModelStage,
    PathConfig,
    ServedBy,
    in_test_mode,
    load_path_config,
)
from course_supporter.homework.path_continuation import resume_awaiting_criteria
from course_supporter.homework.path_stages import (
    ATTEMPT_CLASSIFIER,
    COURSE_LINK_LOOKUP,
    CRITERIA_EVALUATION,
    CRITERIA_EVALUATION_WITH_REPLIES,
    REVIEW_EXPLANATION,
    REVIEW_EXPLANATION_WITH_REPLIES,
    SAFETY,
)
from course_supporter.homework.result_builders import (
    PATH_FAILED,
    BuildContext,
    ResultNotBuiltError,
)
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.homework.text_result import (
    REVIEW_PARTS_MISSING,
    TextResultBuilder,
)
from course_supporter.llm.input_hash import hash_attempt_input
from course_supporter.llm.ladder_config import StageConfig
from course_supporter.llm.registry import load_registry
from course_supporter.llm.stage_router import StageResult
from course_supporter.models.review_structure import (
    PassRule,
    Position,
    Reference,
    Remark,
    ReviewStructureV1,
)
from course_supporter.models.source import AssignmentType
from course_supporter.models.webhook import WebhookFailedPayload, WebhookReviewedPayload
from course_supporter.review_metrics import REVIEW_METRICS_ACTION
from course_supporter.service_logging import _persist
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    Student,
    SubmissionCriterionVerdict,
    SubmissionExplanation,
    Tenant,
)
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests._helpers.priced import priced_exact
from tests._helpers.stored_review import MARKER
from tests.integration.test_document_segment_repository import (
    _seed_child,
    _seed_material,
    _seed_root,
    _seed_segment,
    _seed_summary,
)

pytestmark = pytest.mark.requires_db

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEBHOOK_URL = "https://example.com/hook"
_WORK = "def solve(n):\n    return n * 2\n"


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


# Weights 3 / 2 / 2; c2 is checked by two mandatory points. Every criterion can
# have a remark: c3 was a "may" until DD-SP-DQ (2026-11-27), when a "may" the
# work lacks stopped having one — its walk is ``_MAY_CRITERIA`` below.
_CRITERIA = (
    _criterion("c1", "must"),
    _criterion("c2", "should", 2),
    _criterion("c3", "should"),
)

# The same list with c3 a "may" the work lacks (DD-SP-DQ, 2026-11-27): "not
# met" in the rows, outside the score, without a remark or a place of the
# course.
_MAY_CRITERIA = (*_CRITERIA[:2], _criterion("c3", "may"))


def _verdict(
    item: str, verdict: str, *, quote: str | None = None, missing: str | None = None
) -> dict[str, Any]:
    return {"id": item, "verdict": verdict, "quote": quote, "missing": missing}


def _evaluation(*verdicts: dict[str, Any]) -> str:
    return json.dumps({"verdicts": list(verdicts)}, ensure_ascii=False)


# c1 met; c2's first point met, its second not; c3 not met.
_FIRST_EVALUATION = _evaluation(
    _verdict("c1", "met", quote="def solve(n):"),
    _verdict("c2.p1", "met", quote="return n * 2"),
    _verdict("c2.p2", "not_met", missing="Немає перевірки від'ємного n."),
    _verdict("c3", "not_met", missing="Немає докстрінга."),
)

# The same work again, and the model now calls c1 not met: its earlier quote
# is still in the work, so the safeguard keeps the earlier "met".
_SECOND_EVALUATION = _evaluation(
    _verdict("c1", "not_met", missing="Функцію не знайдено."),
    _verdict("c2.p1", "met", quote="return n * 2"),
    _verdict("c2.p2", "not_met", missing="Немає перевірки від'ємного n."),
    _verdict("c3", "not_met", missing="Немає докстрінга."),
)

# 42 on the model's list (3 of 3 + 2 + 2): below the threshold of 80 (the pass
# rule of 2026-11-12), so the code's pass — which the explanation repeats — is
# false.
_WHY = "Робота не зарахована: функція solve є, але бракує перевірок і докстрінга."
_VOICE = "Назва функції говорить сама за себе."


def _remark(cid: str) -> dict[str, Any]:
    return {
        "id": cid,
        "what": f"Зараз у роботі {cid} не виконано.",
        "why": f"Через це {cid} не працює.",
        "todo": f"Зробіть {cid}.",
        # The criteria name no concepts, so the search keeps no places.
        "links": [],
    }


# The remarks in the order the model gave them — the lightest first — which
# the builder puts heaviest first.
_EXPLANATION = json.dumps(
    {
        "passed": False,
        "why": _WHY,
        "remarks": [_remark("c3"), _remark("c2")],
        "mentor_voice": _VOICE,
    },
    ensure_ascii=False,
)

# The one remark of ``_MAY_CRITERIA``'s walk: c2's — c3, a "may" the work lacks,
# gets none.
_MAY_EXPLANATION = json.dumps(
    {
        "passed": False,
        "why": _WHY,
        "remarks": [_remark("c2")],
        "mentor_voice": _VOICE,
    },
    ensure_ascii=False,
)

_SAFETY = (
    '{"source": "stage2", "is_safe": true, "violations": [], '
    '"confidence": 0.99, "reasoning": "nothing of the sort"}'
)
_ATTEMPT = '{"verdict": "match", "confidence": 0.9, "reason": "an honest attempt"}'

_PRICE = {
    SAFETY: 0.004,
    ATTEMPT_CLASSIFIER: 0.006,
    CRITERIA_EVALUATION: 0.02,
    REVIEW_EXPLANATION: 0.008,
    # The path with the student's replies (task 12a, K4): its two stages.
    CRITERIA_EVALUATION_WITH_REPLIES: 0.02,
    REVIEW_EXPLANATION_WITH_REPLIES: 0.008,
}


def _with_answers(explanation: str, to_answer: list[dict[str, Any]]) -> str:
    """The explanation, and one answer to each reply the request asks about.

    The stage with replies (task 12a, K4) asks its model for both; a joke
    carries the sentence the request gives it, so its check lets it stand.
    """
    answer = json.loads(explanation)
    answer["replies"] = [
        {
            "comment_id": ask["id"],
            "answer": (
                "Гарна спроба! " + ask["work_only"]
                if ask["how"] == "joke"
                else f"Відповідь на {ask['id']}."
            ),
        }
        for ask in to_answer
    ]
    return json.dumps(answer, ensure_ascii=False)


# The first-submission path of ``task``: the router is asked by every stage but
# the search for course links, which is code and costs nothing.
_FIRST_PATH = (
    SAFETY,
    ATTEMPT_CLASSIFIER,
    CRITERIA_EVALUATION,
    COURSE_LINK_LOOKUP,
    REVIEW_EXPLANATION,
)


class _RouterDouble:
    """Answers each stage with a recorded answer and leaves its register row.

    The stage's own check runs on every answer, as the real router runs it;
    the answer is credited to the stage's first rung, as if it answered.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.calls: list[str] = []
        # What each stage's last request was rendered from (its prompt variables).
        self.rendered: dict[str, dict[str, Any]] = {}
        self.content: dict[str, str] = {
            SAFETY: _SAFETY,
            ATTEMPT_CLASSIFIER: _ATTEMPT,
            CRITERIA_EVALUATION: _FIRST_EVALUATION,
            REVIEW_EXPLANATION: _EXPLANATION,
        }
        self._session_factory = session_factory

    def count(self, stage_name: str) -> int:
        return self.calls.count(stage_name)

    async def execute_stage(
        self,
        stage: StageConfig,
        stage_name: str,
        /,
        *,
        response_validator: Callable[[str], None] | None = None,
        contents: list[bytes] | None = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        stop_on_output_ceiling: bool = False,
        money_ceiling_usd: float | None = None,
        repeat_on_rung: int | None = None,
        **render_context: Any,
    ) -> StageResult:
        self.calls.append(stage_name)
        self.rendered[stage_name] = render_context
        rung = stage.ladder[0]
        await _persist(
            self._session_factory,
            action=stage_name,
            strategy="default",
            provider=rung.provider,
            model_id=rung.model,
            unit_type="tokens",
            priced=priced_exact(_PRICE[stage_name]),
        )
        if stage_name == CRITERIA_EVALUATION_WITH_REPLIES:
            content = self.content[CRITERIA_EVALUATION]
        elif stage_name == REVIEW_EXPLANATION_WITH_REPLIES:
            content = _with_answers(
                self.content[REVIEW_EXPLANATION],
                render_context["replies"]["to_answer"],
            )
        else:
            content = self.content[stage_name]
        if response_validator is not None:
            response_validator(content)
        return StageResult(
            content=content,
            provider_used=rung.provider,
            model_used=rung.model,
            attempt_count=1,
        )


class _ListSource:
    """The criteria source: the seeded list, or none until it "appears"."""

    def __init__(self, in_force: CriteriaInForce | None) -> None:
        self._in_force = in_force
        self.answer = in_force

    def appears(self, in_force: CriteriaInForce) -> None:
        self.answer = in_force

    async def in_force(self, authored_document_id: uuid.UUID) -> CriteriaInForce | None:
        return self.answer


class _PortDouble:
    """Always allows; records what it was told."""

    def __init__(self) -> None:
        self.reserved: list[float] = []
        self.accounted: list[float] = []
        self.released: list[SubmissionOutcome] = []

    async def check_and_reserve(
        self, context: SubmissionContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        self.reserved.append(ceiling_estimate_usd)
        return FundsAnswer.allowed()

    async def account_stage_cost(
        self, context: SubmissionContext, stage_cost_usd: float
    ) -> None:
        self.accounted.append(stage_cost_usd)

    async def release_remainder(
        self, context: SubmissionContext, outcome: SubmissionOutcome
    ) -> None:
        self.released.append(outcome)

    async def check_and_reserve_for_version(
        self, context: VersionWorkContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        raise AssertionError("the submission path must not use the version operations")

    async def account_version_work_cost(
        self,
        context: VersionWorkContext,
        actual_usd: float,
        outcome: SubmissionOutcome = SubmissionOutcome.COMPLETED,
    ) -> None:
        raise AssertionError("the submission path must not use the version operations")


def _shipped() -> PathConfig:
    """The shipped file, read from the repository.

    Since task 10 (K5) it serves ``task`` on the new path itself; the walks
    hand it to the body explicitly, so a cache another test filled cannot
    stand in for it.
    """
    return load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")


# ── The world: a course, a task, its list, a student ────────────────────────


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A ``task`` with a ready model list, and one student; no submission yet."""
    async for ids in _seeded_world(session_factory, _CRITERIA):
        yield ids


@pytest.fixture()
async def may_world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """``world`` with c3 a "may" the work lacks (DD-SP-DQ, ``_MAY_CRITERIA``)."""
    async for ids in _seeded_world(session_factory, _MAY_CRITERIA):
        yield ids


async def _seeded_world(
    session_factory: async_sessionmaker[AsyncSession],
    criteria: tuple[Criterion, ...],
) -> AsyncGenerator[dict[str, Any]]:
    """The world of a ``task`` whose ready model list is ``criteria``."""
    async with session_factory() as session:
        tenant = Tenant(name=f"text-e2e-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        node = CourseNode(
            tenant_id=tenant.id, title="Course", order=0, default_language="ukr"
        )
        session.add(node)
        await session.flush()
        doc = AuthoredDocument(
            course_node_id=node.id,
            course_root_id=node.id,
            source_type="text",
            source_url=f"https://example.com/{uuid.uuid4().hex}",
            task_type="task",
            language="ukr",
        )
        session.add(doc)
        await session.flush()
        lists = TaskCriteriaListRepository(session)
        claimed = await lists.claim(
            authored_document_id=doc.id,
            source_content_hash="h" * 64,
            source_task_type="task",
            form_version=2,
        )
        assert claimed is not None
        assert await lists.mark_ready(
            claimed.id,
            claimed_at=claimed.claimed_at,
            criteria=criteria_to_document(criteria),
            contradictions=[],
            concepts_in_input=False,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        student = Student(
            tenant_id=tenant.id, external_id=f"stu-{uuid.uuid4().hex[:6]}"
        )
        session.add(student)
        await session.commit()
        ids: dict[str, Any] = {
            "tenant_id": tenant.id,
            "node_id": node.id,
            "doc_id": doc.id,
            "student_id": student.id,
            "in_force": CriteriaInForce(
                criteria=criteria, layer=CriteriaLayer.MODEL, source_id=claimed.id
            ),
            "submissions": [],
        }

    yield ids

    async with session_factory() as session:
        for submission_id in ids["submissions"]:
            job_ids = list(
                (
                    await session.execute(
                        select(Job.id).where(Job.subject_id == submission_id)
                    )
                ).scalars()
            )
            await session.execute(
                delete(ExternalServiceCall).where(
                    ExternalServiceCall.job_id.in_(job_ids)
                )
            )
            await session.execute(
                delete(HomeworkSubmission).where(HomeworkSubmission.id == submission_id)
            )
            await session.execute(delete(Job).where(Job.subject_id == submission_id))
        await session.commit()


async def _submit(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    *,
    student_id: uuid.UUID | None = None,
    response_language: str | None = "uk",
) -> tuple[uuid.UUID, uuid.UUID]:
    """A submission of ``_WORK`` with its first job queued: (submission, job)."""
    async with session_factory() as session:
        submission = HomeworkSubmission(
            tenant_id=world["tenant_id"],
            student_id=student_id or world["student_id"],
            course_node_id=world["node_id"],
            node_id=world["node_id"],
            authored_document_id=world["doc_id"],
            file_url="s3://bucket/homework/answers.py",
            file_type="text/plain",
            original_filename="answers.py",
            webhook_url=_WEBHOOK_URL,
            response_language=response_language,
            status="received",
        )
        session.add(submission)
        await session.flush()
        job = Job(
            tenant_id=world["tenant_id"],
            course_node_id=world["node_id"],
            job_type="homework_processing",
            subject_type="homework_submission",
            subject_id=submission.id,
            input_params={"submission_id": str(submission.id)},
            status="queued",
        )
        session.add(job)
        await session.commit()
        world["submissions"].append(submission.id)
        return submission.id, job.id


async def _another_student(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> uuid.UUID:
    async with session_factory() as session:
        student = Student(
            tenant_id=world["tenant_id"], external_id=f"stu-{uuid.uuid4().hex[:6]}"
        )
        session.add(student)
        await session.commit()
        return student.id


def _ctx(
    session_factory: async_sessionmaker[AsyncSession],
    router: _RouterDouble,
    tmp_path: Path,
    *,
    arq: Any = None,
    work: str = _WORK,
) -> dict[str, Any]:
    answers = tmp_path / "answers.py"

    def _download(_key: str) -> Path:
        # The body deletes its download on the way out; each run gets its own.
        answers.write_text(work, encoding="utf-8")
        return answers

    s3 = MagicMock()
    s3.extract_key = MagicMock(return_value="homework/answers.py")
    s3.download_file = AsyncMock(side_effect=_download)
    ctx: dict[str, Any] = {
        "session_factory": session_factory,
        "stage_router": router,
        "s3_client": s3,
        "job_try": 1,
    }
    if arq is not None:
        ctx["redis"] = arq
    return ctx


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    router: _RouterDouble,
    source: _ListSource,
    webhook: AsyncMock,
    tmp_path: Path,
    *,
    submission_id: uuid.UUID,
    job_id: uuid.UUID,
    port: _PortDouble | None = None,
    arq: Any = None,
    config: PathConfig | None = None,
    work: str = _WORK,
) -> None:
    """The ARQ task through the seam, on the shipped file unless told otherwise.

    The doors read ``work`` as the submitted file.
    """
    config = config or _shipped()
    with (
        patch(
            "course_supporter.homework.path_runner.get_path_config",
            return_value=config,
        ),
        patch(
            "course_supporter.homework.path_continuation.get_path_config",
            return_value=config,
        ),
        patch(
            "course_supporter.homework.path_runner.build_funds_port",
            return_value=port or _PortDouble(),
        ),
        patch(
            "course_supporter.homework.criteria_evaluation.StoredCriteria",
            return_value=source,
        ),
        patch("course_supporter.homework.webhook.deliver_webhook", new=webhook),
    ):
        await arq_process_homework(
            _ctx(session_factory, router, tmp_path, arq=arq, work=work),
            str(job_id),
            str(submission_id),
        )


def _webhook() -> AsyncMock:
    return AsyncMock(return_value=True)


def _reviewed(webhook: AsyncMock) -> list[WebhookReviewedPayload]:
    payloads = [call.kwargs["payload"] for call in webhook.await_args_list]
    return [p for p in payloads if isinstance(p, WebhookReviewedPayload)]


async def _submission(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> HomeworkSubmission:
    async with session_factory() as session:
        submission = await session.get(HomeworkSubmission, submission_id)
    assert submission is not None
    return submission


_ROW_FIELDS = (
    "criteria_layer",
    "criteria_source_id",
    "item_id",
    "item_kind",
    "weight",
    "verdict",
    "model_verdict",
    "quote",
    "quote_file",
    "quote_line_start",
    "quote_line_end",
    "missing",
    "retried",
    "quote_not_found",
    "safeguard_fired",
    "remark_state",
)


async def _rows(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> dict[str, dict[str, Any]]:
    """The submission's verdict rows by item, without ids and times."""
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(SubmissionCriterionVerdict).where(
                    SubmissionCriterionVerdict.submission_id == submission_id
                )
            )
        ).scalars()
        return {
            row.item_id: {
                **{field: getattr(row, field) for field in _ROW_FIELDS},
                "safeguard_submission_id": row.safeguard_submission_id,
            }
            for row in rows
        }


async def _priced(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> list[str]:
    """The stages the register priced for the submission's jobs, in order.

    The rows that record no call — the funds port's answer, the review's
    metrics — are not stages.
    """
    async with session_factory() as session:
        job_ids = select(Job.id).where(Job.subject_id == submission_id)
        rows = (
            await session.execute(
                select(ExternalServiceCall)
                .where(
                    ExternalServiceCall.job_id.in_(job_ids),
                    ExternalServiceCall.action.not_in(
                        (FUNDS_PORT_ACTION, REVIEW_METRICS_ACTION)
                    ),
                )
                .order_by(ExternalServiceCall.created_at.asc())
            )
        ).scalars()
        return [row.action for row in rows]


async def _metrics(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> list[tuple[float | None, float | None]]:
    """The submission's review-metrics rows: (authenticity, completeness)."""
    async with session_factory() as session:
        job_ids = select(Job.id).where(Job.subject_id == submission_id)
        rows = (
            await session.execute(
                select(ExternalServiceCall).where(
                    ExternalServiceCall.job_id.in_(job_ids),
                    ExternalServiceCall.action == REVIEW_METRICS_ACTION,
                )
            )
        ).scalars()
        return [(row.authenticity, row.completeness) for row in rows]


# ── The walks ────────────────────────────────────────────────────────────────


class TestAFirstSubmissionIsReviewedFromItsVerdicts:
    """Locks 1 and 2 through the body: from the work to the delivered review."""

    async def test_rows_score_pass_structure_markdown_and_webhook(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        webhook = _webhook()
        port = _PortDouble()
        submission_id, job_id = await _submit(session_factory, world)

        await _run(
            session_factory,
            router,
            _ListSource(world["in_force"]),
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
            port=port,
        )

        # ── Every stage of the first-submission path, once, priced ──
        assert router.calls == [
            SAFETY,
            ATTEMPT_CLASSIFIER,
            CRITERIA_EVALUATION,
            REVIEW_EXPLANATION,
        ]
        assert await _priced(session_factory, submission_id) == router.calls
        # The search for course links is accounted for too — at nothing.
        assert port.accounted == [
            pytest.approx(_PRICE.get(name, 0.0)) for name in _FIRST_PATH
        ]
        assert port.released == [SubmissionOutcome.COMPLETED]

        # ── The search ran between the verdicts and their explanation ──
        async with session_factory() as session:
            found = await SubmissionVerdictRepository(session).get_candidates(
                tenant_id=world["tenant_id"], submission_id=submission_id
            )
        assert found is not None
        assert found.body == {
            "criteria": [
                {"item_id": "c2", "candidates": []},
                {"item_id": "c3", "candidates": []},
            ],
            # What the review gave, settled by its build (task 10, K6): the
            # remarks in the model's order, no place to link.
            "settled": [
                {"item_id": "c3", "candidates": []},
                {"item_id": "c2", "candidates": []},
            ],
        }

        # ── The rows: one per criterion and per point, against the list ──
        rows = await _rows(session_factory, submission_id)
        assert {item: row["verdict"] for item, row in rows.items()} == {
            "c1": "met",
            "c2": "not_met",
            "c2.p1": "met",
            "c2.p2": "not_met",
            "c3": "not_met",
        }
        assert {row["criteria_source_id"] for row in rows.values()} == {
            world["in_force"].source_id
        }
        assert (rows["c1"]["quote"], rows["c1"]["quote_file"]) == (
            "def solve(n):",
            "answers.py",
        )
        assert (rows["c1"]["quote_line_start"], rows["c1"]["quote_line_end"]) == (1, 1)
        assert rows["c2"]["model_verdict"] is None  # derived from its points
        assert not any(row["safeguard_fired"] for row in rows.values())

        # ── The score by hand: c1 (3) of c1 + c2 + c3 (3 + 2 + 2) = 42 % ──
        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered"
        assert submission.score == 42

        # ── The structure: the code's pass, the model's words, heaviest first ──
        structure = ReviewStructureV1.model_validate(submission.review_result)
        assert structure.language == "ukr"
        assert structure.verdict is not None
        assert structure.verdict.passed is False
        assert structure.verdict.why == _WHY
        assert structure.verdict.rule == PassRule(
            basis="no_author_musts_failed", score=42, threshold=80
        )
        assert structure.new_remarks == [
            Remark(
                what=_remark(cid)["what"],
                why=_remark(cid)["why"],
                todo=_remark(cid)["todo"],
                item_id=cid,
            )
            for cid in ("c2", "c3")
        ]
        assert structure.mentor_voice == _VOICE
        assert submission.review_markdown == assemble_review(structure)

        # ── What leaves the service: the webhook and the portal agree ──
        [payload] = _reviewed(webhook)
        assert payload.structure == structure
        assert payload.review.score == 42
        assert payload.review.passed is False
        assert payload.review.correctness == "partially_correct"
        assert payload.review.review_text == submission.review_markdown
        assert curated_verdict(
            submission.review_result, score=submission.score
        ) == PortalVerdict(
            passed=False,
            correctness="partially_correct",
            pass_rule=PortalPassRule(threshold=80, required_unmet=False),
        )

        # ── After delivery: two criteria not met, neither linked (K6) ──
        assert await _metrics(session_factory, submission_id) == [(0.0, None)]


class TestAMayTheWorkLacksGetsNoRemark:
    """DD-SP-DQ (2026-11-27), through the body: no remark, no place, a new score.

    The list is ``_MAY_CRITERIA``: c3 is a "may" and the work lacks it. Its row
    stays "not met" — the author's screen shows the fact — but the score does
    not count it, the explanation is not told of it, the course is not
    searched for it, and the saved review has no remark on it.
    """

    async def test_rows_score_request_remarks_and_the_search(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        may_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        router.content[REVIEW_EXPLANATION] = _MAY_EXPLANATION
        webhook = _webhook()
        submission_id, job_id = await _submit(session_factory, may_world)

        await _run(
            session_factory,
            router,
            _ListSource(may_world["in_force"]),
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        assert router.calls == [
            SAFETY,
            ATTEMPT_CLASSIFIER,
            CRITERIA_EVALUATION,
            REVIEW_EXPLANATION,
        ]
        # ── The rows are what they were: c3 is "not met" ──
        rows = await _rows(session_factory, submission_id)
        assert {item: row["verdict"] for item, row in rows.items()} == {
            "c1": "met",
            "c2": "not_met",
            "c2.p1": "met",
            "c2.p2": "not_met",
            "c3": "not_met",
        }
        assert rows["c3"]["weight"] == "may"

        # ── The explanation is not told of c3, nor of a place for it ──
        shown = router.rendered[REVIEW_EXPLANATION]
        assert [c["id"] for c in shown["criteria"]] == ["c1", "c2"]
        assert [c["criterion"] for c in shown["course_links"]] == ["c2"]
        async with session_factory() as session:
            found = await SubmissionVerdictRepository(session).get_candidates(
                tenant_id=may_world["tenant_id"], submission_id=submission_id
            )
        assert found is not None
        assert found.body == {
            "criteria": [{"item_id": "c2", "candidates": []}],
            "settled": [{"item_id": "c2", "candidates": []}],
        }

        # ── The score by hand: c1 (3) of c1 + c2 (3 + 2) = 60 %, c3 outside.
        # Counted with it, 3 of 3 + 2 + 1, it was 50 % ──
        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered"
        assert submission.score == 60
        assert shown["result"]["score"] == 60

        # ── The saved review: the one remark is c2's ──
        structure = ReviewStructureV1.model_validate(submission.review_result)
        assert structure.verdict is not None
        assert structure.verdict.rule == PassRule(
            basis="no_author_musts_failed", score=60, threshold=80
        )
        assert structure.new_remarks == [
            Remark(
                what=_remark("c2")["what"],
                why=_remark("c2")["why"],
                todo=_remark("c2")["todo"],
                item_id="c2",
            )
        ]
        assert structure.open == structure.broken == structure.fixed == []
        assert submission.review_markdown == assemble_review(structure)
        [payload] = _reviewed(webhook)
        assert payload.review.score == 60

        # ── After delivery: one criterion not met — c3 is none — not linked ──
        assert await _metrics(session_factory, submission_id) == [(0.0, None)]

    async def test_a_remark_on_it_is_refused_as_any_unexpected_one(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        may_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        router.content[REVIEW_EXPLANATION] = _EXPLANATION  # remarks on c3 and c2
        submission_id, job_id = await _submit(session_factory, may_world)

        await _run(
            session_factory,
            router,
            _ListSource(may_world["in_force"]),
            _webhook(),
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        # The stage's own check ran on the answer, and refused it as
        # unexpected: the double does not retry, as the router would.
        submission = await _submission(session_factory, submission_id)
        assert submission.status == "failed"
        assert submission.review_result is None
        rows = await _rows(session_factory, submission_id)
        assert rows["c3"]["verdict"] == "not_met"


class TestTheSameMachineInputGivesTheSameReview:
    """Lock 9 through the body, on recorded answers of the model."""

    async def test_the_same_score_rows_and_structure(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """Two students, the same work, the same answers: nothing differs.

        Two students, so the second is a first submission too and no
        safeguard stands between the two runs.
        """
        router = _RouterDouble(session_factory)
        source = _ListSource(world["in_force"])
        reviewed = []
        for student_id in (
            world["student_id"],
            await _another_student(session_factory, world),
        ):
            submission_id, job_id = await _submit(
                session_factory, world, student_id=student_id
            )
            await _run(
                session_factory,
                router,
                source,
                _webhook(),
                tmp_path,
                submission_id=submission_id,
                job_id=job_id,
            )
            reviewed.append(
                (
                    await _submission(session_factory, submission_id),
                    await _rows(session_factory, submission_id),
                )
            )

        (first, first_rows), (second, second_rows) = reviewed
        assert first_rows
        assert first_rows == second_rows
        assert (first.score, first.review_result, first.review_markdown) == (
            second.score,
            second.review_result,
            second.review_markdown,
        )
        assert first.score == 42


class TestASecondSubmissionKeepsWhatTheFirstEarned:
    """Lock 5 through the body: the same quote, the same list — "met" stands."""

    async def test_the_safeguard_keeps_the_earlier_met(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        source = _ListSource(world["in_force"])
        first_id, first_job = await _submit(session_factory, world)
        await _run(
            session_factory,
            router,
            source,
            _webhook(),
            tmp_path,
            submission_id=first_id,
            job_id=first_job,
        )
        assert (await _submission(session_factory, first_id)).status == "delivered"

        router.calls.clear()
        router.content[CRITERIA_EVALUATION] = _SECOND_EVALUATION
        webhook = _webhook()
        second_id, second_job = await _submit(session_factory, world)
        await _run(
            session_factory,
            router,
            source,
            webhook,
            tmp_path,
            submission_id=second_id,
            job_id=second_job,
        )

        # A repeat: no classifier, and the review written again.
        assert router.calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        rows = await _rows(session_factory, second_id)
        assert rows["c1"]["verdict"] == "met"
        assert rows["c1"]["model_verdict"] == "not_met"
        assert rows["c1"]["safeguard_fired"] is True
        assert rows["c1"]["safeguard_submission_id"] == first_id
        assert rows["c1"]["quote"] == "def solve(n):"

        second = await _submission(session_factory, second_id)
        assert second.status == "delivered"
        assert second.score == 42
        structure = ReviewStructureV1.model_validate(second.review_result)
        assert structure.verdict is not None
        assert structure.verdict.passed is False
        [payload] = _reviewed(webhook)
        assert payload.review.score == 42


# Task 12a, K2: five criteria, weights 3 / 2 / 2 / 2 / 2 — of 11. Every one
# can have a remark: a "may" the work lacks has none (DD-SP-DQ), and this walk
# follows the states of the remarks.
_FIVE = (
    _criterion("c1", "must"),
    _criterion("c2", "should"),
    _criterion("c3", "should"),
    _criterion("c4", "should"),
    _criterion("c5", "should"),
)

# The second attempt's work: a docstring now (c3), the doubling by addition —
# the line "return n * 2" that c5 stood on is gone, so no safeguard keeps it.
_CHANGED_WORK = '"""Doubles n."""\ndef solve(n):\n    return n + n\n'


def _said(cid: str, attempt: int) -> dict[str, Any]:
    """A remark of the given attempt's explanation, told apart by its words."""
    return {
        "id": cid,
        "what": f"Спроба {attempt}: {cid} у роботі не видно.",
        "why": f"Спроба {attempt}: без {cid} завдання не виконано.",
        "todo": f"Спроба {attempt}: додайте {cid}.",
        "links": [],
    }


def _shown(said: dict[str, Any]) -> Remark:
    """The remark as the review shows it: its words, and its criterion."""
    return Remark(
        what=said["what"], why=said["why"], todo=said["todo"], item_id=said["id"]
    )


async def _versioned_task(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    criteria: tuple[Criterion, ...],
) -> dict[str, Any]:
    """Another task of the world's course: with a version, and its ready list.

    The world's own task has no ``content_hash``, so its attempts carry no
    ``task_version`` and are never compared; this one's are. The submissions
    land in the world's list, which its teardown deletes.
    """
    version = "a" * 64
    async with session_factory() as session:
        doc = AuthoredDocument(
            course_node_id=world["node_id"],
            course_root_id=world["node_id"],
            source_type="text",
            source_url=f"https://example.com/{uuid.uuid4().hex}",
            task_type="task",
            language="ukr",
            content_hash=version,
        )
        session.add(doc)
        await session.flush()
        lists = TaskCriteriaListRepository(session)
        claimed = await lists.claim(
            authored_document_id=doc.id,
            source_content_hash=version,
            source_task_type="task",
            form_version=2,
        )
        assert claimed is not None
        assert await lists.mark_ready(
            claimed.id,
            claimed_at=claimed.claimed_at,
            criteria=criteria_to_document(criteria),
            contradictions=[],
            concepts_in_input=False,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        await session.commit()
    return {
        **world,
        "doc_id": doc.id,
        "in_force": CriteriaInForce(
            criteria=criteria, layer=CriteriaLayer.MODEL, source_id=claimed.id
        ),
    }


class TestASecondAttemptSaysWhatWasFixedAndWhatBroke:
    """Task 12a, K2 through the body: the remarks in the sections of their states.

    Attempt 1: c3 and c4 not met. Attempt 2, the work changed: c3 met, c4
    still not, c5 — met before — not met now. Its review: c3 fixed, worded by
    attempt 1's remark; c4 open and c5 broken, by attempt 2's.
    """

    async def test_c3_is_fixed_c4_open_and_c5_broken(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        task = await _versioned_task(session_factory, world, _FIVE)
        router = _RouterDouble(session_factory)
        source = _ListSource(task["in_force"])

        # ── Attempt 1: c1, c2, c5 met — (3 + 2 + 2) of 11 = 63 % ──
        router.content[CRITERIA_EVALUATION] = _evaluation(
            _verdict("c1", "met", quote="def solve(n):"),
            _verdict("c2", "met", quote="return n * 2"),
            _verdict("c3", "not_met", missing="Немає докстрінга."),
            _verdict("c4", "not_met", missing="Немає тестів."),
            _verdict("c5", "met", quote="return n * 2"),
        )
        router.content[REVIEW_EXPLANATION] = json.dumps(
            {
                "passed": False,
                "why": _WHY,
                "remarks": [_said("c3", 1), _said("c4", 1)],
                "mentor_voice": None,
            },
            ensure_ascii=False,
        )
        first_id, first_job = await _submit(session_factory, task)
        await _run(
            session_factory,
            router,
            source,
            _webhook(),
            tmp_path,
            submission_id=first_id,
            job_id=first_job,
        )

        first = await _submission(session_factory, first_id)
        assert (first.status, first.score, first.attempt_no) == ("delivered", 63, 1)
        # A first attempt: nothing to compare with, every remark new.
        before = ReviewStructureV1.model_validate(first.review_result)
        assert before.new_remarks == [_shown(_said("c3", 1)), _shown(_said("c4", 1))]
        assert before.fixed == before.open == before.broken == []

        # ── Attempt 2: c1, c2, c3 met — (3 + 2 + 2) of 11 = 63 % ──
        router.content[CRITERIA_EVALUATION] = _evaluation(
            _verdict("c1", "met", quote="def solve(n):"),
            _verdict("c2", "met", quote="return n + n"),
            _verdict("c3", "met", quote='"""Doubles n."""'),
            _verdict("c4", "not_met", missing="Немає тестів."),
            _verdict("c5", "not_met", missing="Множення на два зникло."),
        )
        router.content[REVIEW_EXPLANATION] = json.dumps(
            {
                "passed": False,
                "why": _WHY,
                "remarks": [_said("c5", 2), _said("c4", 2)],
                "mentor_voice": None,
            },
            ensure_ascii=False,
        )
        webhook = _webhook()
        second_id, second_job = await _submit(session_factory, task)
        await _run(
            session_factory,
            router,
            source,
            webhook,
            tmp_path,
            submission_id=second_id,
            job_id=second_job,
            work=_CHANGED_WORK,
        )

        second = await _submission(session_factory, second_id)
        assert (second.status, second.score, second.attempt_no) == ("delivered", 63, 2)
        assert second.task_version == first.task_version
        # The safeguard did not keep c5: its line is not in the work. The
        # stage wrote each row's state with it; the review is laid out by them.
        rows = await _rows(session_factory, second_id)
        assert rows["c5"]["verdict"] == "not_met"
        assert {item: row["remark_state"] for item, row in rows.items()} == {
            "c1": None,
            "c2": None,
            "c3": "fixed",
            "c4": "open",
            "c5": "broken",
        }

        after = ReviewStructureV1.model_validate(second.review_result)
        assert after.fixed == [_shown(_said("c3", 1))]
        assert after.new_remarks == []
        assert after.open == [_shown(_said("c4", 2))]
        assert after.broken == [_shown(_said("c5", 2))]
        assert second.review_markdown == assemble_review(after)
        assert [
            line
            for line in (second.review_markdown or "").splitlines()
            if line.startswith("## ")
        ] == [
            "## Не зараховано",
            "## Виправлено",
            "## Лишилося відкритим",
            "## Зламалося",
        ]
        [payload] = _reviewed(webhook)
        assert payload.structure == after


class TestFixedIsWordedByTheAttemptThatRaisedTheRemark:
    """M-64 through the body: not met, still not met, then fixed.

    The second review's remark is written as a continuation ("still
    missing"); under "fixed" it would deny the heading, so the words are the
    first attempt's.
    """

    async def test_the_words_of_the_first_attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        criteria = (_criterion("c1", "must"), _criterion("c3", "should"))
        task = await _versioned_task(session_factory, world, criteria)
        router = _RouterDouble(session_factory)
        source = _ListSource(task["in_force"])

        async def attempt(
            work: str, c3: dict[str, Any], what: str | None
        ) -> ReviewStructureV1:
            router.content[CRITERIA_EVALUATION] = _evaluation(
                _verdict("c1", "met", quote="def solve(n):"), c3
            )
            remarks = [{**_remark("c3"), "what": what}] if what else []
            router.content[REVIEW_EXPLANATION] = json.dumps(
                {
                    "passed": what is None,
                    "why": _WHY,
                    "remarks": remarks,
                    "mentor_voice": None,
                },
                ensure_ascii=False,
            )
            submission_id, job_id = await _submit(session_factory, task)
            await _run(
                session_factory,
                router,
                source,
                _webhook(),
                tmp_path,
                submission_id=submission_id,
                job_id=job_id,
                work=work,
            )
            submission = await _submission(session_factory, submission_id)
            assert submission.status == "delivered"
            return ReviewStructureV1.model_validate(submission.review_result)

        missing = _verdict("c3", "not_met", missing="Немає докстрінга.")
        await attempt(_WORK, missing, "Немає докстрінга.")
        await attempt(
            "def solve(n):\n    return n + n\n",
            missing,
            "Докстрінга все ще немає.",
        )
        third = await attempt(
            _CHANGED_WORK,
            _verdict("c3", "met", quote='"""Doubles n."""'),
            None,
        )

        assert [remark.what for remark in third.fixed] == ["Немає докстрінга."]


class TestASubmissionWithoutAListWaitsForOne:
    """Lock 6 through the body: held without a paid evaluation, then one review."""

    async def test_no_submission_asks_the_model_for_a_list(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """M-71: the production source of criteria, and every model call counted.

        The stored list is of another version, so the first work finds none and
        waits; once the text is back at it, the second is reviewed by it.
        """
        source: Any = StoredCriteria(session_factory)

        async def handed_in() -> tuple[list[str], str]:
            router = _RouterDouble(session_factory)
            submission_id, job_id = await _submit(session_factory, world)
            await _run(
                session_factory,
                router,
                source,
                _webhook(),
                tmp_path,
                submission_id=submission_id,
                job_id=job_id,
            )
            submission = await _submission(session_factory, submission_id)
            return router.calls, submission.status

        assert await handed_in() == ([SAFETY, ATTEMPT_CLASSIFIER], "awaiting_criteria")

        async with session_factory() as session:
            task = await session.get_one(AuthoredDocument, world["doc_id"])
            task.content_hash = "h" * 64
            await session.commit()

        assert await handed_in() == (
            [SAFETY, ATTEMPT_CLASSIFIER, CRITERIA_EVALUATION, REVIEW_EXPLANATION],
            "delivered",
        )

    async def test_held_then_one_continuation_and_one_review(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        source = _ListSource(None)
        webhook = _webhook()
        arq = MagicMock()
        arq.enqueue_job = AsyncMock(return_value=MagicMock(job_id="arq-k6"))
        submission_id, job_id = await _submit(session_factory, world)

        await _run(
            session_factory,
            router,
            source,
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        held = await _submission(session_factory, submission_id)
        assert held.status == "awaiting_criteria"
        assert curated_presentation(held).reason_code == "awaiting_criteria"
        assert router.calls == [SAFETY, ATTEMPT_CLASSIFIER]
        assert await _rows(session_factory, submission_id) == {}
        assert webhook.await_args_list == []

        source.appears(world["in_force"])
        async with session_factory() as session:
            # The world's stored list is of this version: the text is back at it.
            task = await session.get_one(AuthoredDocument, world["doc_id"])
            task.content_hash = "h" * 64
            await session.commit()

        async def entry() -> int:
            async with session_factory() as session:
                return await resume_awaiting_criteria(
                    session,
                    arq,
                    tenant_id=world["tenant_id"],
                    authored_document_id=world["doc_id"],
                    config=_shipped(),
                )

        # Two entries in a row — an author's edit, say, then a worker start.
        assert await entry() == 1
        assert await entry() == 0
        async with session_factory() as session:
            jobs = list(
                (
                    await session.execute(
                        select(Job)
                        .where(Job.subject_id == submission_id)
                        .order_by(Job.queued_at.asc(), Job.id.asc())
                    )
                ).scalars()
            )
        [_, continuation] = jobs

        await _run(
            session_factory,
            router,
            source,
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=continuation.id,
        )
        assert await entry() == 0

        # The stages behind the hold are not run again; the two after it once.
        assert router.calls == [
            SAFETY,
            ATTEMPT_CLASSIFIER,
            CRITERIA_EVALUATION,
            REVIEW_EXPLANATION,
        ]
        reviewed = await _submission(session_factory, submission_id)
        assert reviewed.status == "delivered"
        assert reviewed.score == 42
        [payload] = _reviewed(webhook)
        assert payload.review.score == 42
        async with session_factory() as session:
            explanations = (
                await session.execute(
                    select(SubmissionExplanation).where(
                        SubmissionExplanation.submission_id == submission_id
                    )
                )
            ).all()
        assert len(explanations) == 1


class TestTheReviewIsInTheExplanationsLanguage:
    """The builder's language is the explanation's, not the doors' (9.9)."""

    async def test_with_no_language_at_the_door_the_course_roots(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """No language on the submission, the student or the task: the doors
        resolve none, and the explanation is written in the course root's."""
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == world["doc_id"])
                .values(language=None)
            )
            await session.commit()
        submission_id, job_id = await _submit(
            session_factory, world, response_language=None
        )

        await _run(
            session_factory,
            _RouterDouble(session_factory),
            _ListSource(world["in_force"]),
            _webhook(),
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        reviewed = await _submission(session_factory, submission_id)
        assert reviewed.status == "delivered", reviewed.error_message
        structure = ReviewStructureV1.model_validate(reviewed.review_result)
        assert structure.language == "ukr"


def _path_of(*stages: str) -> PathConfig:
    """The shipped file, with every path of ``task`` cut to ``stages``."""
    raw = _shipped().model_dump(mode="json")
    raw["task_types"]["task"]["paths"] = {
        state: list(stages) for state in raw["task_types"]["task"]["paths"]
    }
    return PathConfig.model_validate(raw)


class TestAReviewWithoutItsPartsFails:
    """The builder's refusal: :data:`REVIEW_PARTS_MISSING`, for either part."""

    @pytest.mark.parametrize(
        "stages",
        [
            (SAFETY,),
            (SAFETY, ATTEMPT_CLASSIFIER, CRITERIA_EVALUATION),
        ],
        ids=["no-verdicts", "verdicts-without-explanation"],
    )
    async def test_failed_through_the_body_with_the_builders_code(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
        stages: tuple[str, ...],
    ) -> None:
        """A path that does not list the stages the builder reads."""
        webhook = _webhook()
        submission_id, job_id = await _submit(session_factory, world)

        await _run(
            session_factory,
            _RouterDouble(session_factory),
            _ListSource(world["in_force"]),
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
            config=_path_of(*stages),
        )

        failed = await _submission(session_factory, submission_id)
        assert failed.status == "failed"
        assert failed.error_message == REVIEW_PARTS_MISSING
        assert failed.review_result is None
        assert _reviewed(webhook) == []
        rows = await _rows(session_factory, submission_id)
        assert bool(rows) is (CRITERIA_EVALUATION in stages)

    async def test_an_explanation_without_verdicts_is_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
    ) -> None:
        """Not a state a path leaves — the explanation stage needs the rows —
        but one the data can hold: the refusal is the builder's own."""
        submission_id, _ = await _submit(session_factory, world)
        async with session_factory() as session:
            submission = await session.get(HomeworkSubmission, submission_id)
            assert submission is not None
            await SubmissionVerdictRepository(session).store_explanation(
                tenant_id=world["tenant_id"],
                submission_id=submission_id,
                language="ukr",
                body=json.loads(_EXPLANATION),
            )
            await session.commit()

            with pytest.raises(ResultNotBuiltError) as refused:
                await TextResultBuilder().build(
                    BuildContext(
                        session=session,
                        session_factory=session_factory,
                        submission=submission,
                        submission_text=_WORK,
                        review_language="ukr",
                        redis=None,
                    )
                )

        assert refused.value.code == REVIEW_PARTS_MISSING


class TestAnExplanationThatDoesNotReadLeavesNoWordsBehind:
    """DD-SP-DM: the stored explanation's values stay out of every record.

    The explanation holds a wrong type in a field whose value is a marker: the
    text pydantic makes of that error would quote it. The submission fails as
    it did — ``failed`` with ``path_failed``, the webhook told the same reason
    — and the marker is in no log line, in no row, and in no trace of the
    exception the body raises.
    """

    async def test_failed_with_path_failed_and_the_marker_nowhere(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from course_supporter.homework import path_runner, text_result
        from course_supporter.models import stored_read

        # Loggers bound by an earlier test keep its processors (cached).
        for module in (path_runner, text_result, stored_read):
            monkeypatch.setattr(module, "logger", structlog.get_logger())
        webhook = _webhook()
        submission_id, job_id = await _submit(session_factory, world)
        unreadable = json.loads(_EXPLANATION)
        unreadable["passed"] = MARKER
        async with session_factory() as session:
            await SubmissionVerdictRepository(session).store_explanation(
                tenant_id=world["tenant_id"],
                submission_id=submission_id,
                language="ukr",
                body=unreadable,
            )
            await session.commit()

        with capture_logs() as logs:
            await _run(
                session_factory,
                _RouterDouble(session_factory),
                _ListSource(world["in_force"]),
                webhook,
                tmp_path,
                submission_id=submission_id,
                job_id=job_id,
                config=_path_of(SAFETY, ATTEMPT_CLASSIFIER, CRITERIA_EVALUATION),
            )

        failed = await _submission(session_factory, submission_id)
        assert failed.status == "failed"
        assert failed.error_message == PATH_FAILED
        assert failed.review_result is None
        assert _reviewed(webhook) == []
        (told,) = [
            call.kwargs["payload"]
            for call in webhook.await_args_list
            if isinstance(call.kwargs["payload"], WebhookFailedPayload)
        ]
        assert told.reason == PATH_FAILED
        (line,) = [entry for entry in logs if entry["event"] == "path_failed"]
        assert line["code"] == PATH_FAILED
        assert [
            entry for entry in logs if entry["event"] == "stored_explanation_unreadable"
        ]
        assert MARKER not in repr(logs)
        assert MARKER not in caplog.text
        async with session_factory() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            assert job.status == "failed"
            assert MARKER not in repr(job.error_message)
            assert MARKER not in repr(job.stage_progress)

    async def test_the_exception_the_body_raises_has_no_marker_in_its_trace(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The seam swallows it, so the body is asked for it directly."""
        from course_supporter.homework.path_runner import run_new_path_if_switched
        from course_supporter.service_logging import (
            set_job_from_arq,
            set_tenant_from_job,
        )

        submission_id, job_id = await _submit(session_factory, world)
        # What the seam sets before it calls the body: the register's rows.
        await set_tenant_from_job(session_factory, job_id)
        set_job_from_arq(job_id)
        unreadable = json.loads(_EXPLANATION)
        unreadable["passed"] = MARKER
        async with session_factory() as session:
            await SubmissionVerdictRepository(session).store_explanation(
                tenant_id=world["tenant_id"],
                submission_id=submission_id,
                language="ukr",
                body=unreadable,
            )
            await session.commit()
        config = _path_of(SAFETY, ATTEMPT_CLASSIFIER, CRITERIA_EVALUATION)

        with (
            patch(
                "course_supporter.homework.path_runner.get_path_config",
                return_value=config,
            ),
            patch(
                "course_supporter.homework.path_runner.build_funds_port",
                return_value=_PortDouble(),
            ),
            patch(
                "course_supporter.homework.criteria_evaluation.StoredCriteria",
                return_value=_ListSource(world["in_force"]),
            ),
            patch("course_supporter.homework.webhook.deliver_webhook", new=_webhook()),
            pytest.raises(ResultNotBuiltError) as raised,
        ):
            await run_new_path_if_switched(
                _ctx(session_factory, _RouterDouble(session_factory), tmp_path),
                job_id,
                submission_id,
            )

        assert raised.value.code == PATH_FAILED
        assert MARKER not in "".join(traceback.format_exception(raised.value))
        assert MARKER not in str(raised.value)


class TestTheShippedFileServesTextTasksOnTheNewPathOutOfTestMode:
    """Lock 8, rewritten in task 10 (K5) — was
    ``TestTheShippedFileLeavesTextTasksWithTodaysMentor`` — and again in
    BIL-TESTMODE (2026-11-17): the text types are on the new path and out of
    test mode, so whether a review is charged for is the billing switches'
    decision (``BILLING_CHARGING_ENABLED`` / ``BILLING_CHARGING_MARKED``), not
    the file's. ``test`` is as it was; ``project`` moved onto the new path in
    test mode in project chain K8 and out of it in M-10 (2026-11-26): served
    by it, charged for like the text types."""

    def test_the_file_serves_text_types_on_the_new_path_out_of_test_mode(
        self,
    ) -> None:
        shipped = _shipped()

        for text_type in (AssignmentType.TASK, AssignmentType.SHORT_TASK):
            assert shipped.task_types[text_type].served_by is ServedBy.NEW_PATH
            assert in_test_mode(text_type, shipped) is False
        assert shipped.task_types[AssignmentType.TEST].served_by is ServedBy.NEW_PATH
        assert in_test_mode(AssignmentType.TEST, shipped) is False
        assert shipped.task_types[AssignmentType.PROJECT].served_by is (
            ServedBy.NEW_PATH
        )
        assert in_test_mode(AssignmentType.PROJECT, shipped) is False

    async def test_the_new_path_takes_a_task(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """Under the shipped file, as it is, the new path reviews a ``task``:
        the ARQ task hands it to the body, and today's Mentor never sees it."""
        router = _RouterDouble(session_factory)
        submission_id, job_id = await _submit(session_factory, world)

        await _run(
            session_factory,
            router,
            _ListSource(world["in_force"]),
            _webhook(),
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
            config=_shipped(),
        )

        # The stages of the new path, and the review its builder lays out.
        assert router.calls == [
            SAFETY,
            ATTEMPT_CLASSIFIER,
            CRITERIA_EVALUATION,
            REVIEW_EXPLANATION,
        ]
        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered"
        assert await _rows(session_factory, submission_id) != {}
        structure = ReviewStructureV1.model_validate(submission.review_result)
        assert structure.verdict is not None


# ── A failed criterion linked to the course (task 10, K6, lock a) ───────────

_TAUGHT = "Рекурсія — це коли функція викликає сама себе, доки не дійде до бази."

# The list of the walks above, with c3 about recursion — which the course
# below teaches. c1 and c2 name no concept.
_LINKED_CRITERIA = (
    _CRITERIA[0],
    _CRITERIA[1],
    _CRITERIA[2].model_copy(update={"concepts": ["recursion"]}),
)

# The model chooses the one place shown for c3; c2 had none to choose from.
_LINKED_EXPLANATION = json.dumps(
    {
        "passed": False,
        "why": _WHY,
        "remarks": [{**_remark("c3"), "links": ["c3.l1"]}, _remark("c2")],
        "mentor_voice": None,
    },
    ensure_ascii=False,
)


@pytest.fixture()
async def linked_world(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
) -> dict[str, Any]:
    """A course of its own under ``world``'s tenant: a lesson whose material
    teaches recursion — paragraph 3 — before its ``task``, and that task's
    ready model list. ``world``'s student submits; ``world`` cleans up."""
    async with session_factory() as session:
        tenant = await session.get(Tenant, world["tenant_id"])
        assert tenant is not None
        root = await _seed_root(session, tenant)
        lesson = await _seed_child(session, tenant, root, title="Рекурсія")
        material = await _seed_material(session, lesson, root, order=0)
        summary = await _seed_summary(session, material, root, title="Рекурсія")
        segment = await _seed_segment(
            session,
            summary,
            root,
            main=["recursion"],
            content=_TAUGHT,
            start_paragraph=3,
            end_paragraph=4,
        )
        task = await _seed_material(
            session, lesson, root, task_type="task", order=5, filename=None
        )
        lists = TaskCriteriaListRepository(session)
        claimed = await lists.claim(
            authored_document_id=task.id,
            source_content_hash="h" * 64,
            source_task_type="task",
            form_version=2,
        )
        assert claimed is not None
        assert await lists.mark_ready(
            claimed.id,
            claimed_at=claimed.claimed_at,
            criteria=criteria_to_document(_LINKED_CRITERIA),
            contradictions=[],
            concepts_in_input=True,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        await session.commit()
        return {
            **world,
            "node_id": root.id,
            "lesson_id": lesson.id,
            "doc_id": task.id,
            "segment_id": segment.id,
            "in_force": CriteriaInForce(
                criteria=_LINKED_CRITERIA,
                layer=CriteriaLayer.MODEL,
                source_id=claimed.id,
            ),
        }


class TestAFailedCriterionIsLinkedToTheCourse:
    """Lock a (task 10, K6): the place the course teaches a failed criterion
    is in the review — structure and markdown — with its title and place."""

    async def test_the_chosen_place_is_in_the_structure_and_the_markdown(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        linked_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        router.content[REVIEW_EXPLANATION] = _LINKED_EXPLANATION
        webhook = _webhook()
        submission_id, job_id = await _submit(session_factory, linked_world)
        async with session_factory() as session:
            # The submission is on the lesson, under the course's root.
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == submission_id)
                .values(node_id=linked_world["lesson_id"])
            )
            await session.commit()

        await _run(
            session_factory,
            router,
            _ListSource(linked_world["in_force"]),
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered"
        structure = ReviewStructureV1.model_validate(submission.review_result)
        # Heaviest first: c2 (should) has nothing to read, c3 (may) its place.
        c2, c3 = structure.new_remarks
        assert c2.read == []
        assert c3.read == [
            Reference(
                title="Рекурсія",
                url=None,
                position=Position(kind="paragraph", value="3"),
                excerpt=_TAUGHT,
                segment_id=str(linked_world["segment_id"]),
                later_in_course=False,
            )
        ]
        assert submission.review_markdown == assemble_review(structure)
        assert (
            "- **Де почитати:** Рекурсія (абзац 3)"
            in (submission.review_markdown or "").splitlines()
        )
        [payload] = _reviewed(webhook)
        assert payload.structure == structure

        # One of the two criteria not met is linked.
        assert await _metrics(session_factory, submission_id) == [(0.5, None)]


# ── A place below the score threshold is not linked (task 10, lock g) ───────

_FINAL_PROJECT = "Фінальний проєкт курсу"
_SUMMING_UP = "Підсумкове заняття"
_RECURSION_IN_PRACTICE = "Рекурсія на практиці"

# c2 has five concepts and the course teaches one of them in each of two
# places far from the task: 0.7 · 1/5 = 0.14 each, as on production 2026-11-12.
# c3 has seven concepts and one place teaches six of them: 0.7 · 6/7 = 0.6.
_C2_CONCEPTS = ("archive", "structure", "naming", "folders", "manifest")
_C3_CONCEPTS = (
    "recursion",
    "basecase",
    "stack",
    "frames",
    "depth",
    "returns",
    "memoization",
)
_WEAK_CRITERIA = (
    _CRITERIA[0],
    _CRITERIA[1].model_copy(update={"concepts": _C2_CONCEPTS}),
    _CRITERIA[2].model_copy(update={"concepts": _C3_CONCEPTS}),
)

# The answer production's model gave when it was shown both weak places: it
# chose them (c2.l1, c2.l2), and the one place of c3 (c3.l1). Recorded, not
# asked: this model is shown no place for c2, so the stage cuts those names.
_WEAK_EXPLANATION = json.dumps(
    {
        "passed": False,
        "why": _WHY,
        "remarks": [
            {**_remark("c3"), "links": ["c3.l1"]},
            {**_remark("c2"), "links": ["c2.l1", "c2.l2"]},
        ],
        "mentor_voice": None,
    },
    ensure_ascii=False,
)


@pytest.fixture()
async def weak_world(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
) -> dict[str, Any]:
    """A course of its own under ``world``'s tenant: lesson 1 with the ``task``
    and its ready model list; far from it, after it, a module whose final
    project and summing-up each teach one concept of c2, and whose practice
    material teaches six of c3's seven. ``world``'s student submits."""
    async with session_factory() as session:
        tenant = await session.get(Tenant, world["tenant_id"])
        assert tenant is not None
        root = await _seed_root(session, tenant)
        lesson = await _seed_child(session, tenant, root, title="Лекція 1", order=0)
        module = await _seed_child(session, tenant, root, title="Модуль 2", order=1)
        project = await _seed_child(session, tenant, module, title="Проєкт", order=0)
        segments = {}
        for order, (title, main, content, paragraph) in enumerate(
            (
                (_FINAL_PROJECT, ["archive"], "Структура архіву проєкту.", 2),
                (_SUMMING_UP, ["structure"], "Підсумок: як влаштовано курс.", 5),
                (_RECURSION_IN_PRACTICE, list(_C3_CONCEPTS[:6]), _TAUGHT, 4),
            )
        ):
            material = await _seed_material(session, project, root, order=order)
            summary = await _seed_summary(session, material, root, title=title)
            segments[title] = await _seed_segment(
                session,
                summary,
                root,
                main=main,
                content=content,
                start_paragraph=paragraph,
                end_paragraph=paragraph + 1,
            )
        task = await _seed_material(
            session, lesson, root, task_type="task", order=5, filename=None
        )
        lists = TaskCriteriaListRepository(session)
        claimed = await lists.claim(
            authored_document_id=task.id,
            source_content_hash="h" * 64,
            source_task_type="task",
            form_version=2,
        )
        assert claimed is not None
        assert await lists.mark_ready(
            claimed.id,
            claimed_at=claimed.claimed_at,
            criteria=criteria_to_document(_WEAK_CRITERIA),
            contradictions=[],
            concepts_in_input=True,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        await session.commit()
        return {
            **world,
            "node_id": root.id,
            "lesson_id": lesson.id,
            "doc_id": task.id,
            "segment_ids": {title: seg.id for title, seg in segments.items()},
            "in_force": CriteriaInForce(
                criteria=_WEAK_CRITERIA,
                layer=CriteriaLayer.MODEL,
                source_id=claimed.id,
            ),
        }


async def _fabricated_traces(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> list[dict[str, Any]]:
    """The ``course_link_fabricated`` rows of the submission's jobs, decoded."""
    async with session_factory() as session:
        job_ids = select(Job.id).where(Job.subject_id == submission_id)
        rows = (
            await session.execute(
                select(ExternalServiceCall).where(
                    ExternalServiceCall.job_id.in_(job_ids),
                    ExternalServiceCall.action == "course_link_fabricated",
                )
            )
        ).scalars()
        return [json.loads(row.output_text or "") for row in rows]


class TestAPlaceBelowTheScoreThresholdIsNotLinked:
    """Lock g (task 10, the owner's decision of 2026-11-13)."""

    async def test_two_places_of_0_14_give_no_where_to_read_and_one_of_0_6_does(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        weak_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """A ``task``, recorded answers, one unmet criterion with places of
        0.14 and 0.14 (as on production 2026-11-12) and another with a place
        of 0.6: the review links the second only."""
        router = _RouterDouble(session_factory)
        router.content[REVIEW_EXPLANATION] = _WEAK_EXPLANATION
        webhook = _webhook()
        submission_id, job_id = await _submit(session_factory, weak_world)
        async with session_factory() as session:
            # The submission is on the lesson, under the course's root.
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == submission_id)
                .values(node_id=weak_world["lesson_id"])
            )
            await session.commit()

        await _run(
            session_factory,
            router,
            _ListSource(weak_world["in_force"]),
            webhook,
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )

        submission = await _submission(session_factory, submission_id)
        assert submission.status == "delivered"
        segment_ids = weak_world["segment_ids"]

        # The search kept everything it found — the weak places too.
        async with session_factory() as session:
            row = await SubmissionVerdictRepository(session).get_candidates(
                tenant_id=weak_world["tenant_id"], submission_id=submission_id
            )
        assert row is not None
        kept = FoundCourseLinks.model_validate(row.body)
        assert [p.material_title for p in kept.candidates_of("c2")] == [
            _FINAL_PROJECT,
            _SUMMING_UP,
        ]
        assert [p.confidence for p in kept.candidates_of("c2")] == [
            pytest.approx(0.14),
            pytest.approx(0.14),
        ]
        assert [p.confidence for p in kept.candidates_of("c3")] == [pytest.approx(0.6)]

        # The model was shown no place for c2 and the one place of c3.
        assert router.rendered[REVIEW_EXPLANATION]["course_links"] == [
            {"criterion": "c2", "links": []},
            {
                "criterion": "c3",
                "links": [
                    {
                        "id": "c3.l1",
                        "material": _RECURSION_IN_PRACTICE,
                        "position": {"kind": "paragraph", "value": "4"},
                        "excerpt": _TAUGHT,
                    }
                ],
            },
        ]
        # It named c2's two places all the same (the recorded answer): cut.
        assert await _fabricated_traces(session_factory, submission_id) == [
            {"criterion_id": "c2", "ids": ["c2.l1", "c2.l2"]}
        ]

        # The review links c3 only.
        structure = ReviewStructureV1.model_validate(submission.review_result)
        c2, c3 = structure.new_remarks
        assert c2.read == []
        assert c3.read == [
            Reference(
                title=_RECURSION_IN_PRACTICE,
                url=None,
                position=Position(kind="paragraph", value="4"),
                excerpt=_TAUGHT,
                segment_id=str(segment_ids[_RECURSION_IN_PRACTICE]),
                later_in_course=True,
            )
        ]
        assert submission.review_markdown == assemble_review(structure)
        markdown = submission.review_markdown or ""
        assert [line for line in markdown.splitlines() if "Де почитати" in line] == [
            next(
                line
                for line in markdown.splitlines()
                if line.startswith("- **Де почитати:** " + _RECURSION_IN_PRACTICE)
            )
        ]
        assert _FINAL_PROJECT not in markdown
        assert _SUMMING_UP not in markdown
        [payload] = _reviewed(webhook)
        assert payload.structure == structure

        # One of the two criteria not met is linked.
        assert await _metrics(session_factory, submission_id) == [(0.5, None)]


class TestTheRecorderReadsWhatTheStageRead:
    """``scripts/record_evaluation_input.py`` on the submission the stage read.

    The stage runs through the body, and the router double keeps the variables
    it was handed; the recorder then reads the same submission from the
    database — in a READ ONLY transaction, so a write would fail — and from
    S3, and must hand over the same variables. Its hash check finds the
    register row whose ``input_hash`` is the first rung's request.
    """

    async def test_the_same_variables_and_the_row_of_the_same_input(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        router = _RouterDouble(session_factory)
        submission_id, job_id = await _submit(session_factory, world)
        await _run(
            session_factory,
            router,
            _ListSource(world["in_force"]),
            _webhook(),
            tmp_path,
            submission_id=submission_id,
            job_id=job_id,
        )
        assert router.count(CRITERIA_EVALUATION) == 1  # the first request only
        # The world's task has no version: give it the one its stored list was
        # composed for, so the list the stage was handed is the one in force.
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == world["doc_id"])
                .values(content_hash="h" * 64)
            )
            await session.commit()
        s3 = _ctx(session_factory, router, tmp_path)["s3_client"]

        async with session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            recorded = await record_evaluation_input.record(session, s3, submission_id)

        stage_read = json.loads(
            json.dumps(router.rendered[CRITERIA_EVALUATION], ensure_ascii=False)
        )
        assert recorded.variables == stage_read
        # The stage wrote its verdicts: the list is read by their address.
        assert recorded.criteria_from == record_evaluation_input.FROM_VERDICT_ROWS

        stage = _shipped().stages[CRITERIA_EVALUATION]
        assert isinstance(stage, ModelStage)
        registry = load_registry(_REPO_ROOT / "config" / "external_services.yaml")
        provider, request = await record_evaluation_input.first_rung_request(
            recorded.variables, stage, registry
        )
        # The row production writes today: the deterministic stage's seed
        # and temperature, in its own columns and in its hash.
        sent = request.model_copy(update={"seed": 20261113, "temperature": 0.0})
        same_input = hash_attempt_input(sent, provider=provider)
        async with session_factory() as session:
            session.add(
                ExternalServiceCall(
                    job_id=job_id,
                    action=CRITERIA_EVALUATION,
                    strategy="default",
                    provider=provider,
                    model_id=request.model,
                    success=True,
                    outcome="success",
                    input_hash=same_input,
                    request_kind="first",
                    seed=sent.seed,
                    temperature=sent.temperature,
                    rung_index=1,
                )
            )
            await session.commit()

        async with session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            rows = await record_evaluation_input.register_rows(
                session, submission_id, provider=provider, model=request.model
            )
        check = record_evaluation_input.compare(
            request,
            provider=provider,
            prompt_hash="p",
            rows=rows,
            recorded=recorded,
            seed_supported=record_evaluation_input.seed_supported(provider, request),
        )

        # The double's row (no hash) and the row of the same input.
        assert [row.matched for row in check.rows] == [False, True]
        assert check.matched is True
