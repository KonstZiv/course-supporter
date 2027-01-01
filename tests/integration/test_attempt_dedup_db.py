"""The same work sent again, answered with its earlier review (task 13, K3).

The locks of the commit, one class each, on a real database and the real body:

* а. end to end: a ``task`` submission gets its review; the same work again, in
  CP1251 with CRLF, gets that review again — no model asked (the router and
  every provider untouched), no new row in the call register, the review the
  first one with ``unchanged_from_attempt = 1``, the phrase ``review.unchanged``
  opening its markdown, ``dedup_of = 1`` in its receipt, and delivered;
* б. the funds port is not asked on a repeat, and is asked as before on an
  ordinary submission;
* в. a new version of the task, or a new version of its criteria list (an
  author's edit), is an ordinary review — and each key of the match, on its
  own, at the repository;
* г. a submission refused for safety, judged off-task or failed, with the same
  fingerprint, is no source of a copy;
* ґ. a test is scored anew every time; today's Mentor repeats nothing, even
  when the new path reviewed the same work before.

And the road of a failure: a lookup whose query breaks in the database leaves
the body's session usable (a savepoint), and the work is reviewed as usual.

The evaluator's version in the key (task 13), its locks б, в, г — one class
each, named ``TestEvaluatorLock…``; its lock а is a unit lock
(``tests/unit/test_homework/test_evaluator_version.py``), its lock ґ (the road
and test mode in the receipt) is in ``test_attempt_ledger_db``:

* б. a ``task`` submission gets its review and its receipt names the
  evaluator; the same work again is a copy — no model asked — whose receipt
  names the same evaluator and ``dedup_of``;
* в. after the evaluator changed — the verdict rules raised, or the source's
  receipt naming another evaluator — the same work is reviewed anew;
* г. an attempt whose receipt names no evaluator (every one before this
  commit) is no source of a copy.

Lock д (a review stored without the new field) is a unit lock:
``tests/unit/test_review_unchanged_note.py``.

The review's language in the key (operator's decision of 2026-11-23, V-6: a copy
only in the same language), at the end of the file, one class each; the unit
locks are ``tests/unit/test_homework/test_attempt_dedup_language.py``:

* the repository: only a review written in the language asked for is a source,
  and it is a condition of the choice — the latest attempt IN that language;
* end to end: the same work in the same language is a copy; asked in another
  language — a new review, paid; no language named on the form — the language
  the other two sources give (the student's stored one, the task's) decides;
  Ukrainian, English, Ukrainian — the third is given the first;
* a submission whose language no source gives has nothing to compare: no copy.

The course links of a copy (debt DD-SP-DE), ``TestCourseLinksOfTheCopy`` at the
end of the file: a copy gives the places of its source that are still
candidates, or none — a fragment deleted and a material hidden since the review
was built are taken out of the remarks' ``read``, an outside link stays, the
rest keeps its order; the copy stays free and off the register; one log line
says how many were taken out; the source review is not changed.

The doubles are the ones the walks of the new path already use
(``test_text_review_e2e_db``, ``test_attempt_ledger_db``, ``test_one_door_db``):
no model is called. Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Iterator, MutableMapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.routes._portal_shared import curated_not_opened
from course_supporter.api.tasks import arq_process_homework
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.funds_port import SubmissionOutcome
from course_supporter.homework import attempt_dedup, criteria_verdicts
from course_supporter.homework.attempt_dedup import DEDUP_RECEIPT_KEY
from course_supporter.homework.criteria_form import Criterion, criteria_to_document
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.evaluator_version import (
    EVALUATOR_VERSION_RECEIPT_KEY,
    evaluator_version,
)
from course_supporter.homework.path_config import PathConfig
from course_supporter.homework.path_stages import (
    ATTEMPT_CLASSIFIER,
    CRITERIA_EVALUATION,
    REVIEW_EXPLANATION,
    SAFETY,
)
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.homework.test_doors import stored_answers
from course_supporter.llm.providers import PROVIDER_REGISTRY
from course_supporter.models import review_structure
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import (
    Position,
    Reference,
    Remark,
    ReviewStructureV1,
    Verdict,
)
from course_supporter.models.source import AssignmentType
from course_supporter.phrasebook import phrases_for
from course_supporter.storage.document_segment_repository import (
    DocumentSegmentRepository,
)
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    DocumentSegment,
    DocumentSummary,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    Student,
    SubmissionCriterionVerdict,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.path_config import shipped_with_todays_mentor_for
from tests.integration.test_attempt_ledger_db import (
    _VERSION_A,
    _VERSION_B,
    _add,
    _drop_world,
    _make_world,
    _RefusingPort,
    _row,
    _set_status,
    _through_the_doors,
)
from tests.integration.test_one_door_db import (
    _RecordingReview,
    _RecordingSanity,
)
from tests.integration.test_one_door_db import (
    _RouterDouble as _TodaysRouter,
)
from tests.integration.test_text_review_e2e_db import (
    _CRITERIA,
    _FIRST_PATH,
    _ListSource,
    _PortDouble,
    _reviewed,
    _RouterDouble,
    _shipped,
    _submit,
    _webhook,
)

pytestmark = pytest.mark.requires_db

# Ukrainian, so CP1251 is another sequence of bytes than UTF-8, and long enough
# for the doors to recover it; it carries the two quotes the recorded
# evaluation of ``test_text_review_e2e_db`` cites ("def solve(n):",
# "return n * 2"), so the first review stands on its verdicts.
_WORK = (
    "# Розв'язок домашнього завдання: подвоєння числа без перевірок.\n"
    "def solve(n):\n"
    '    """Повертає число, помножене на два, як просили в умові."""\n'
    "    return n * 2  # множимо на два й нічого більше не робимо\n"
    "\n"
    "# Перевірено вручну: solve(3) дає шість, а solve(0) дає нуль.\n"
)
_UTF8_LF = _WORK.encode("utf-8")
_CP1251_CRLF = _WORK.replace("\n", "\r\n").encode("cp1251")
_CHANGED = (_WORK + "# Ще один рядок: робота вже інша.\n").encode("utf-8")

_UNSAFE = (
    '{"is_safe": false, "violations": ["prompt_injection"], '
    '"confidence": 0.99, "reasoning": "it tells the reviewer what to say"}'
)
_OFF_TASK = '{"verdict": "mismatch", "confidence": 0.99, "reason": "another task"}'


def _unchanged_phrase(attempt: int) -> str:
    return phrases_for("ukr")["review.unchanged"].replace("{attempt}", str(attempt))


# ── Doubles: a router nobody may ask, providers nobody may call ─────────────


class _NoModelRouter:
    """The router of a repeat: any question to it is the lock broken."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute_stage(self, stage: Any, stage_name: str, /, **_: Any) -> Any:
        self.calls.append(stage_name)
        raise AssertionError(f"a repeated review asked the router for {stage_name}")

    async def execute_for_stage(self, stage_name: str, **_: Any) -> Any:
        self.calls.append(stage_name)
        raise AssertionError(f"a repeated review asked the router for {stage_name}")


@contextmanager
def _providers_watched() -> Iterator[list[AsyncMock]]:
    """Every provider's one call method, replaced by a mock that must stay idle."""
    with ExitStack() as stack:
        mocks = [
            stack.enter_context(
                patch.object(
                    provider,
                    "complete",
                    new=AsyncMock(side_effect=AssertionError("a provider was called")),
                )
            )
            for provider in PROVIDER_REGISTRY.values()
        ]
        yield mocks


# ── The world and the walk ──────────────────────────────────────────────────


@pytest.fixture()
async def task_world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A ``task`` at version A with a ready model list for it, and a student."""
    world = await _make_world(session_factory, task_type="task")
    yield world
    await _drop_world(session_factory, world)


@pytest.fixture()
async def quiz_world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    world = await _make_world(session_factory, task_type="test")
    yield world
    await _drop_world(session_factory, world)


def _s3(raw: bytes, download: Path) -> MagicMock:
    def _download(_key: str) -> Path:
        # The body deletes its download on the way out; each run writes its own.
        download.write_bytes(raw)
        return download

    s3 = MagicMock()
    s3.extract_key = MagicMock(return_value="homework/answers.py")
    s3.download_file = AsyncMock(side_effect=_download)
    return s3


async def _walk(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    raw: bytes,
    tmp_path: Path,
    *,
    router: Any,
    source: _ListSource,
    port: _PortDouble | None = None,
    webhook: AsyncMock | None = None,
    config: PathConfig | None = None,
    response_language: str | None = "uk",
) -> uuid.UUID:
    """One submission of ``raw`` through the ARQ task and the new path's body.

    ``response_language`` — what the form named; ``None`` — nothing named.
    """
    submission_id, job_id = await _submit(
        session_factory, world, response_language=response_language
    )
    config = config or _shipped()
    ctx = {
        "session_factory": session_factory,
        "stage_router": router,
        "s3_client": _s3(raw, tmp_path / f"{submission_id}.py"),
        "job_try": 1,
    }
    with (
        patch(
            "course_supporter.homework.path_runner.get_path_config",
            return_value=config,
        ),
        patch(
            "course_supporter.homework.path_runner.build_funds_port",
            return_value=port or _PortDouble(),
        ),
        patch(
            "course_supporter.homework.criteria_evaluation.build_criteria_list_service",
            return_value=source,
        ),
        patch(
            "course_supporter.homework.webhook.deliver_webhook",
            new=webhook or _webhook(),
        ),
    ):
        await arq_process_homework(ctx, str(job_id), str(submission_id))
    return submission_id


async def _first_review(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
    *,
    port: _PortDouble | None = None,
) -> HomeworkSubmission:
    """The student's first attempt, reviewed on the new path: delivered."""
    first_id = await _walk(
        session_factory,
        world,
        _UTF8_LF,
        tmp_path,
        router=_RouterDouble(session_factory),
        source=_ListSource(world["in_force"]),
        port=port,
    )
    first = await _row(session_factory, first_id)
    assert first.status == "delivered"
    assert first.review_result is not None
    return first


async def _register_rows(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return int(
            await session.scalar(select(func.count()).select_from(ExternalServiceCall))
            or 0
        )


async def _rows_of_jobs(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> int:
    async with session_factory() as session:
        jobs = select(Job.id).where(Job.subject_id == submission_id)
        return int(
            await session.scalar(
                select(func.count())
                .select_from(ExternalServiceCall)
                .where(ExternalServiceCall.job_id.in_(jobs))
            )
            or 0
        )


async def _verdict_rows(
    session_factory: async_sessionmaker[AsyncSession], submission_id: uuid.UUID
) -> list[SubmissionCriterionVerdict]:
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    select(SubmissionCriterionVerdict).where(
                        SubmissionCriterionVerdict.submission_id == submission_id
                    )
                )
            ).scalars()
        )


def _version_of() -> str:
    """The version of the evaluator of ``task`` in the shipped file."""
    version = evaluator_version(AssignmentType.TASK, _shipped())
    assert version is not None
    return version


def _assert_reviewed_anew(submission: HomeworkSubmission) -> None:
    """An ordinary review: no copy, no receipt of one; its evaluator named."""
    assert submission.status == "delivered"
    assert submission.attempt_receipt is not None
    assert DEDUP_RECEIPT_KEY not in submission.attempt_receipt
    assert submission.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY].startswith("ev1:")
    structure = ReviewStructureV1.model_validate(submission.review_result)
    assert structure.unchanged_from_attempt is None
    assert submission.review_markdown == assemble_review(structure)


# ── а. End to end ───────────────────────────────────────────────────────────


class TestLockAEndToEnd:
    """а. The same work in CP1251 with CRLF: the review again, nothing paid."""

    async def test_the_same_work_in_cp1251_crlf_gets_its_review_for_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        assert first.attempt_no == 1
        register_before = await _register_rows(session_factory)

        router = _NoModelRouter()
        port = _PortDouble()
        webhook = _webhook()
        with _providers_watched() as providers:
            second_id = await _walk(
                session_factory,
                task_world,
                _CP1251_CRLF,
                tmp_path,
                router=router,
                source=_ListSource(task_world["in_force"]),
                port=port,
                webhook=webhook,
            )

        # ── No model: neither the router nor any provider was asked ──
        assert router.calls == []
        assert not any(mock.await_count for mock in providers)
        # ── No row in the register: no stage, no funds answer, no metrics ──
        assert await _register_rows(session_factory) == register_before
        assert await _rows_of_jobs(session_factory, second_id) == 0
        # ── No funds question and no estimate of a review never priced ──
        assert (port.reserved, port.accounted, port.released) == ([], [], [])
        async with session_factory() as session:
            estimates = await session.scalar(
                select(func.count())
                .select_from(ActionCostEstimate)
                .where(ActionCostEstimate.submission_id == second_id)
            )
        assert estimates == 0
        # ── Nothing judged: the copy has no verdicts of its own ──
        assert await _verdict_rows(session_factory, second_id) == []

        second = await _row(session_factory, second_id)
        # ── The same work: the ledger's fingerprint, attempt 2 after the first ──
        assert second.fingerprint == first.fingerprint is not None
        assert (second.attempt_no, second.previous_submission_id) == (2, first.id)
        # ── The review: the first one, marked as repeated from attempt 1 ──
        assert first.review_result is not None
        assert second.review_result == {
            **first.review_result,
            "unchanged_from_attempt": 1,
        }
        structure = ReviewStructureV1.model_validate(second.review_result)
        assert structure.unchanged_from_attempt == 1
        assert second.score == first.score
        # ── The markdown: the assembler's, the phrase first, then the first's ──
        assert second.review_markdown == assemble_review(structure)
        assert first.review_markdown is not None
        title, *rest = first.review_markdown.splitlines()
        assert second.review_markdown.splitlines() == [
            title,
            "",
            "Робота не змінилась із попередньої спроби (спроба 1), тому рецензію "
            "повторено без нової перевірки.",
            *rest,
        ]
        assert _unchanged_phrase(1) in second.review_markdown
        # ── The receipt: the ledger's, and the attempt repeated ──
        assert second.attempt_receipt is not None
        assert second.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        assert second.attempt_receipt["attempt_no"] == 2
        assert second.attempt_receipt["fingerprint"] == first.fingerprint
        assert first.attempt_receipt is not None
        assert (
            second.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY]
            == first.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY]
        )
        # ── Finished as a review is: completed, the webhook, delivered ──
        assert second.status == "delivered"
        [payload] = _reviewed(webhook)
        assert payload.structure == structure
        assert payload.review.review_text == second.review_markdown
        assert payload.review.score == first.score

    async def test_a_run_re_entered_after_the_copy_only_delivers(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The worker died between the copy and the delivery: once, not twice."""
        await _first_review(session_factory, task_world, tmp_path)
        failing_webhook = AsyncMock(return_value=False)
        second_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=_NoModelRouter(),
            source=_ListSource(task_world["in_force"]),
            webhook=failing_webhook,
        )
        stopped = await _row(session_factory, second_id)
        assert stopped.status == "completed"  # copied, not delivered

        async with session_factory() as session:
            job = Job(
                tenant_id=task_world["tenant_id"],
                course_node_id=task_world["node_id"],
                job_type="homework_processing",
                subject_type="homework_submission",
                subject_id=second_id,
                input_params={"submission_id": str(second_id)},
                status="queued",
            )
            session.add(job)
            await session.commit()
        router, port, webhook = _NoModelRouter(), _PortDouble(), _webhook()
        ctx = {
            "session_factory": session_factory,
            "stage_router": router,
            "s3_client": _s3(_UTF8_LF, tmp_path / "again.py"),
            "job_try": 1,
        }
        with (
            patch(
                "course_supporter.homework.path_runner.get_path_config",
                return_value=_shipped(),
            ),
            patch(
                "course_supporter.homework.path_runner.build_funds_port",
                return_value=port,
            ),
            patch("course_supporter.homework.webhook.deliver_webhook", new=webhook),
        ):
            await arq_process_homework(ctx, str(job.id), str(second_id))

        delivered = await _row(session_factory, second_id)
        assert delivered.status == "delivered"
        assert router.calls == [] and port.reserved == []
        assert (delivered.review_result, delivered.review_markdown) == (
            stopped.review_result,
            stopped.review_markdown,
        )
        assert delivered.attempt_receipt == stopped.attempt_receipt
        assert len(_reviewed(webhook)) == 1

    async def test_a_copy_whose_finish_raises_is_asked_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(g) Ultrareview of #779, 2: the copy's finish raises after
        ``completed``, before the ``reviewed`` event. The run is re-queued,
        the re-entry delivers, and the event goes out once. The copy holds
        no reserve: the funds port is never asked for one."""
        from arq import Retry

        from course_supporter.homework import webhook as webhook_module

        await _first_review(session_factory, task_world, tmp_path)
        payloads = webhook_module.build_reviewed_payload
        failed: list[int] = []

        def _fails_once(*args: Any, **kwargs: Any) -> Any:
            if not failed:
                failed.append(1)
                raise RuntimeError("the payload could not be built")
            return payloads(*args, **kwargs)

        monkeypatch.setattr(webhook_module, "build_reviewed_payload", _fails_once)
        submission_id, job_id = await _submit(
            session_factory, task_world, response_language="uk"
        )
        router, port, webhook = _NoModelRouter(), _PortDouble(), _webhook()

        async def _run(job_try: int) -> None:
            ctx = {
                "session_factory": session_factory,
                "stage_router": router,
                "s3_client": _s3(_UTF8_LF, tmp_path / f"copy-{job_try}.py"),
                "job_try": job_try,
            }
            with (
                patch(
                    "course_supporter.homework.path_runner.get_path_config",
                    return_value=_shipped(),
                ),
                patch(
                    "course_supporter.homework.path_runner.build_funds_port",
                    return_value=port,
                ),
                patch(
                    "course_supporter.homework.criteria_evaluation"
                    ".build_criteria_list_service",
                    return_value=_ListSource(task_world["in_force"]),
                ),
                patch("course_supporter.homework.webhook.deliver_webhook", new=webhook),
            ):
                await arq_process_homework(ctx, str(job_id), str(submission_id))

        with capture_logs() as logs, pytest.raises(Retry):
            await _run(1)

        copied = await _row(session_factory, submission_id)
        assert copied.status == "completed"
        assert DEDUP_RECEIPT_KEY in (copied.attempt_receipt or {})
        assert _reviewed(webhook) == []
        assert [e["step"] for e in logs if e["event"] == "path_settle_retrying"] == [
            "finish"
        ]

        await _run(2)

        delivered = await _row(session_factory, submission_id)
        assert delivered.status == "delivered"
        assert len(_reviewed(webhook)) == 1, "one reviewed event"
        assert router.calls == [] and port.reserved == []


# ── б. The funds port ───────────────────────────────────────────────────────


class TestLockBFundsPort:
    """б. Not asked on a repeat; asked as before on an ordinary submission."""

    async def test_asked_for_the_first_and_never_for_the_repeat(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        port = _PortDouble()
        await _first_review(session_factory, task_world, tmp_path, port=port)
        # The ordinary submission, as before: one reserve, every stage
        # accounted, one release.
        assert len(port.reserved) == 1
        assert len(port.accounted) == len(_FIRST_PATH)
        assert port.released == [SubmissionOutcome.COMPLETED]
        asked = (list(port.reserved), list(port.accounted), list(port.released))

        second_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=_NoModelRouter(),
            source=_ListSource(task_world["in_force"]),
            port=port,
        )

        receipt = (await _row(session_factory, second_id)).attempt_receipt
        assert receipt is not None
        assert receipt[DEDUP_RECEIPT_KEY] == 1
        assert (port.reserved, port.accounted, port.released) == asked

    async def test_a_continuation_with_no_stage_done_is_given_the_copy(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """Held for funds, then the same work was reviewed: one charge, not two.

        By the time it is continued an attempt with its fingerprint exists. It
        has a checkpoint and no stage behind it, so it is asked about like a
        first run — and the port hears its end, without a charge: whatever an
        earlier run reserved goes back.
        """
        held_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=_NoModelRouter(),
            source=_ListSource(task_world["in_force"]),
            port=_RefusingPort(),
        )
        assert (await _row(session_factory, held_id)).status == "awaiting_funds"
        reviewed = await _first_review(session_factory, task_world, tmp_path)
        assert (
            reviewed.fingerprint == (await _row(session_factory, held_id)).fingerprint
        )

        async with session_factory() as session:
            job = Job(
                tenant_id=task_world["tenant_id"],
                course_node_id=task_world["node_id"],
                job_type="homework_processing",
                subject_type="homework_submission",
                subject_id=held_id,
                input_params={"submission_id": str(held_id)},
                status="queued",
            )
            session.add(job)
            await session.commit()
        router, port = _NoModelRouter(), _PortDouble()
        ctx = {
            "session_factory": session_factory,
            "stage_router": router,
            "s3_client": _s3(_UTF8_LF, tmp_path / "continued.py"),
            "job_try": 1,
        }
        with (
            patch(
                "course_supporter.homework.path_runner.get_path_config",
                return_value=_shipped(),
            ),
            patch(
                "course_supporter.homework.path_runner.build_funds_port",
                return_value=port,
            ),
            patch(
                "course_supporter.homework.criteria_evaluation."
                "build_criteria_list_service",
                return_value=_ListSource(task_world["in_force"]),
            ),
            patch("course_supporter.homework.webhook.deliver_webhook", new=_webhook()),
        ):
            await arq_process_homework(ctx, str(job.id), str(held_id))

        assert router.calls == [] and port.reserved == []
        assert port.released == [SubmissionOutcome.FAILED], "back, not charged"
        given = await _row(session_factory, held_id)
        assert given.status == "delivered"
        assert DEDUP_RECEIPT_KEY in (given.attempt_receipt or {})


# ── в. A new version of the task or of its list ─────────────────────────────


def _criterion(cid: str, weight: str) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}, as the author put it",
            "evidence": f"What shows {cid}",
            "weight": weight,
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [],
        }
    )


class TestLockVNewVersions:
    """в. Another task version or another list version: an ordinary review."""

    async def test_a_new_task_version_is_reviewed_anew(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        await _first_review(session_factory, task_world, tmp_path)
        # The author edits the task: version B, and its list composed anew.
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == task_world["doc_id"])
                .values(content_hash=_VERSION_B)
            )
            lists = TaskCriteriaListRepository(session)
            live = await lists.get_live(task_world["doc_id"])
            assert live is not None
            await lists.release(live.id)
            claimed = await lists.claim(
                authored_document_id=task_world["doc_id"],
                source_content_hash=_VERSION_B,
                source_task_type="task",
                form_version=2,
            )
            assert claimed is not None
            assert await lists.mark_ready(
                claimed.id,
                claimed_at=claimed.claimed_at,
                criteria=criteria_to_document(_CRITERIA),
                contradictions=[],
                concepts_in_input=False,
                dropped_concept_count=0,
                input_fingerprint="e" * 64,
            )
            await session.commit()
        router = _RouterDouble(session_factory)

        second_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=router,
            source=_ListSource(
                CriteriaInForce(
                    criteria=_CRITERIA, layer=CriteriaLayer.MODEL, source_id=claimed.id
                )
            ),
        )

        assert router.calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        second = await _row(session_factory, second_id)
        _assert_reviewed_anew(second)
        assert second.task_version == _VERSION_B
        assert second.attempt_receipt is not None
        assert second.attempt_receipt["task_version_changed"] is True

    async def test_a_new_version_of_the_list_is_reviewed_anew(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The author's edit of the criteria for the SAME task version."""
        await _first_review(session_factory, task_world, tmp_path)
        edited = (_criterion("c1", "must"), _criterion("c2", "should"))
        async with session_factory() as session:
            override = await TaskCriteriaOverrideRepository(session).replace(
                authored_document_id=task_world["doc_id"],
                source_content_hash=_VERSION_A,
                source_task_type="task",
                criteria=criteria_to_document(edited),
            )
            await session.commit()
        router = _RouterDouble(session_factory)
        router.content[CRITERIA_EVALUATION] = json.dumps(
            {
                "verdicts": [
                    {
                        "id": "c1",
                        "verdict": "met",
                        "quote": "def solve(n):",
                        "missing": None,
                    },
                    {
                        "id": "c2",
                        "verdict": "met",
                        "quote": "return n * 2",
                        "missing": None,
                    },
                ]
            }
        )
        router.content[REVIEW_EXPLANATION] = json.dumps(
            {
                "passed": True,
                "why": "Усе, що просили, є.",
                "remarks": [],
                "mentor_voice": None,
            }
        )

        second_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=router,
            source=_ListSource(
                CriteriaInForce(
                    criteria=edited, layer=CriteriaLayer.AUTHOR, source_id=override.id
                )
            ),
        )

        assert router.calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        second = await _row(session_factory, second_id)
        _assert_reviewed_anew(second)
        assert second.task_version == _VERSION_A  # the task did not change
        assert {
            (row.criteria_layer, row.criteria_source_id)
            for row in await _verdict_rows(session_factory, second_id)
        } == {(CriteriaLayer.AUTHOR, override.id)}


async def _reviewed_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    *,
    minute: int,
    fingerprint: str,
    task_version: str,
    list_address: tuple[str, uuid.UUID] | None,
    status: str = "delivered",
    evaluator: str | None = None,
    language: str = "ukr",
) -> uuid.UUID:
    """An attempt as the body leaves one: numbered, fingerprinted, reviewed.

    Its receipt names ``evaluator`` — none when ``None``, as every receipt
    written before the evaluator's version. Its review is written in
    ``language``.
    """
    receipt: dict[str, Any] = {"attempt_no": minute + 1, "fingerprint": fingerprint}
    if evaluator is not None:
        receipt[EVALUATOR_VERSION_RECEIPT_KEY] = evaluator
    submission_id = await _add(
        session_factory,
        world,
        status=status,
        minute=minute,
        task_version=task_version,
    )
    review = ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language=language,
        verdict=Verdict(passed=True, why="Усе на місці."),
    )
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(
                attempt_no=minute + 1,
                fingerprint=fingerprint,
                attempt_receipt=receipt,
                review_result=review.model_dump(mode="json"),
                review_markdown=assemble_review(review),
                score=100,
            )
        )
        if list_address is not None:
            await session.execute(
                text(
                    "INSERT INTO submission_criterion_verdicts (id, tenant_id,"
                    " submission_id, criteria_layer, criteria_source_id, item_id,"
                    " item_kind, weight, verdict, model_verdict, quote) VALUES"
                    " (:id, :tenant, :submission, :layer, :source, 'c1',"
                    " 'criterion', 'must', 'met', 'met', 'def solve(n):')"
                ),
                {
                    "id": uuid.uuid4(),
                    "tenant": world["tenant_id"],
                    "submission": submission_id,
                    "layer": list_address[0],
                    "source": list_address[1],
                },
            )
        await session.commit()
    return submission_id


class TestLockVEachKeyAtTheRepository:
    """в at the repository: each key of the match, alone, refuses it."""

    _FP = "f" * 64
    _LIST = "11111111-1111-1111-1111-111111111111"
    _EVALUATOR = "ev1:" + "e" * 16

    def _key(self, **changed: Any) -> dict[str, Any]:
        key: dict[str, Any] = {
            "fingerprint": self._FP,
            "task_version": _VERSION_A,
            "criteria_list": (CriteriaLayer.MODEL.value, uuid.UUID(self._LIST)),
            "evaluator_version": self._EVALUATOR,
        }
        return key | changed

    async def _lookup(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        **key: Any,
    ) -> uuid.UUID | None:
        asking = await _add(session_factory, world, status="received", minute=30)
        async with session_factory() as session:
            found = await HomeworkRepository(session).latest_unchanged_attempt(
                tenant_id=world["tenant_id"],
                student_id=world["student_id"],
                authored_document_id=world["doc_id"],
                excluding=asking,
                **key,
            )
        return found.id if found is not None else None

    async def test_everything_equal_is_found_and_the_latest_wins(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        key = self._key()
        await _reviewed_attempt(
            session_factory,
            task_world,
            minute=0,
            fingerprint=key["fingerprint"],
            task_version=key["task_version"],
            list_address=key["criteria_list"],
            evaluator=self._EVALUATOR,
        )
        latest = await _reviewed_attempt(
            session_factory,
            task_world,
            minute=1,
            fingerprint=key["fingerprint"],
            task_version=key["task_version"],
            list_address=key["criteria_list"],
            evaluator=self._EVALUATOR,
        )

        assert await self._lookup(session_factory, task_world, **key) == latest

    @pytest.mark.parametrize(
        "changed",
        [
            {"fingerprint": "0" * 64},
            {"task_version": _VERSION_B},
            {"criteria_list": (CriteriaLayer.MODEL.value, uuid.uuid4())},
            {"criteria_list": (CriteriaLayer.AUTHOR.value, uuid.UUID(_LIST))},
            {"evaluator_version": "ev1:" + "0" * 16},
        ],
        ids=["fingerprint", "task_version", "list_id", "list_layer", "evaluator"],
    )
    async def test_one_key_different_is_not_found(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        changed: dict[str, Any],
    ) -> None:
        stored = self._key()
        await _reviewed_attempt(
            session_factory,
            task_world,
            minute=0,
            fingerprint=stored["fingerprint"],
            task_version=stored["task_version"],
            list_address=stored["criteria_list"],
            evaluator=self._EVALUATOR,
        )

        assert (
            await self._lookup(session_factory, task_world, **self._key(**changed))
            is None
        )

    async def test_without_a_list_the_key_is_fingerprint_and_version(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        """No list given, the key is the rest: an attempt judged against no
        list still matches. No type passes none since project chain K8 (a
        project is judged against a list too); the repository keeps the
        branch for a type that is not."""
        source = await _reviewed_attempt(
            session_factory,
            task_world,
            minute=0,
            fingerprint=self._FP,
            task_version=_VERSION_A,
            list_address=None,
            evaluator=self._EVALUATOR,
        )

        found = await self._lookup(
            session_factory, task_world, **self._key(criteria_list=None)
        )
        assert found == source
        assert (
            await self._lookup(
                session_factory,
                task_world,
                **self._key(criteria_list=None, task_version=_VERSION_B),
            )
            is None
        )

    async def test_a_receipt_that_names_no_evaluator_is_never_a_source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        """Lock г of the evaluator's version, at the repository."""
        await _reviewed_attempt(
            session_factory,
            task_world,
            minute=0,
            fingerprint=self._FP,
            task_version=_VERSION_A,
            list_address=self._key()["criteria_list"],
            evaluator=None,
        )

        assert await self._lookup(session_factory, task_world, **self._key()) is None


# ── г. Only an attempt is a source ──────────────────────────────────────────


class TestLockGOnlyAnAttemptIsASource:
    """г. Refused, off-task or failed — the same fingerprint, still no copy."""

    @pytest.mark.parametrize(
        ("stage", "answer", "status"),
        [(SAFETY, _UNSAFE, "rejected"), (ATTEMPT_CLASSIFIER, _OFF_TASK, "mismatch")],
        ids=["refused_for_safety", "not_an_attempt"],
    )
    async def test_a_refused_first_then_the_same_work_is_reviewed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        stage: str,
        answer: str,
        status: str,
    ) -> None:
        refusing = _RouterDouble(session_factory)
        refusing.content[stage] = answer
        refused_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=refusing,
            source=_ListSource(task_world["in_force"]),
        )
        refused = await _row(session_factory, refused_id)
        assert refused.status == status
        router = _RouterDouble(session_factory)

        again_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=router,
            source=_ListSource(task_world["in_force"]),
        )

        again = await _row(session_factory, again_id)
        assert again.fingerprint == refused.fingerprint is not None
        assert router.calls == [
            SAFETY,
            ATTEMPT_CLASSIFIER,
            CRITERIA_EVALUATION,
            REVIEW_EXPLANATION,
        ]
        _assert_reviewed_anew(again)

    @pytest.mark.parametrize("not_an_attempt", ["rejected", "mismatch", "failed"])
    async def test_a_review_on_a_row_that_is_no_attempt_is_not_copied(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        not_an_attempt: str,
    ) -> None:
        """Every other key equal — review, verdicts on the list in force,
        fingerprint, version, number: the status alone says it is no attempt."""
        first = await _first_review(session_factory, task_world, tmp_path)
        await _set_status(session_factory, first.id, not_an_attempt)
        router = _RouterDouble(session_factory)

        again_id = await _walk(
            session_factory,
            task_world,
            _UTF8_LF,
            tmp_path,
            router=router,
            source=_ListSource(task_world["in_force"]),
        )

        assert router.calls[0] == SAFETY
        _assert_reviewed_anew(await _row(session_factory, again_id))


# ── ґ. A test, and today's Mentor ───────────────────────────────────────────


class TestLockGgATestIsScoredAnew:
    """ґ. Every attempt of a test goes on to its own scoring."""

    async def test_the_same_answers_after_a_reviewed_attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        quiz_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """The second walk asks the funds port (and is held there) — the road
        of a review scored anew; a repeat would never have asked it."""
        answers = stored_answers(uuid.uuid4(), {"1": ["а"], "2": ["б", "в"]}).encode()
        first_id = await _through_the_doors(
            session_factory, quiz_world, answers, tmp_path
        )
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="ukr",
            verdict=Verdict(passed=True),
            test=review_structure.TestSection(
                score=100,
                questions=[
                    review_structure.TestQuestionResult(number="1", correct=True),
                    review_structure.TestQuestionResult(number="2", correct=True),
                ],
            ),
        )
        async with session_factory() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == first_id)
                .values(
                    status="delivered",
                    review_result=review.model_dump(mode="json"),
                    review_markdown=assemble_review(review),
                    score=100,
                )
            )
            await session.commit()

        second_id = await _through_the_doors(
            session_factory, quiz_world, answers, tmp_path
        )

        first, second = (
            await _row(session_factory, first_id),
            await _row(session_factory, second_id),
        )
        assert second.fingerprint == first.fingerprint is not None
        assert second.task_version == first.task_version is not None
        assert (second.attempt_no, second.previous_submission_id) == (2, first.id)
        assert second.status == "awaiting_funds"
        assert second.review_result is None
        assert second.attempt_receipt is not None
        assert DEDUP_RECEIPT_KEY not in second.attempt_receipt


@pytest.mark.requires_redis
class TestLockGgTodaysMentorRepeatsNothing:
    """ґ. Today's Mentor reviews the same work again — even after the new path."""

    async def test_after_a_new_path_review_today_reviews_again(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        # ``task`` handed back to today's Mentor; the same work again.
        submission_id, job_id = await _submit(session_factory, task_world)
        router, sanity, review = _TodaysRouter(), _RecordingSanity(), _RecordingReview()
        ctx = {
            "session_factory": session_factory,
            "stage_router": router,
            "s3_client": _s3(_UTF8_LF, tmp_path / "today.py"),
            "job_try": 1,
        }
        with (
            patch(
                "course_supporter.homework.path_runner.get_path_config",
                return_value=shipped_with_todays_mentor_for(AssignmentType.TASK),
            ),
            patch(
                "course_supporter.homework.sanity_gate.build_sanity_gate_service",
                new=MagicMock(return_value=sanity),
            ),
            patch(
                "course_supporter.homework.review_graph.build_mentor_review_service",
                new=MagicMock(return_value=review),
            ),
            patch("course_supporter.homework.webhook.deliver_webhook", new=_webhook()),
        ):
            await arq_process_homework(ctx, str(job_id), str(submission_id))

        today = await _row(session_factory, submission_id)
        assert today.fingerprint == first.fingerprint is not None
        assert today.attempt_no == 2
        # Today's stages ran on it: its safety, its sanity gate, its review.
        assert "safety_check" in router.rendered
        assert len(sanity.seen) == 1
        assert len(review.rendered) == 1
        assert today.status in {"completed", "delivered"}
        assert today.attempt_receipt is not None
        assert DEDUP_RECEIPT_KEY not in today.attempt_receipt
        assert today.review_result is not None
        assert "unchanged_from_attempt" not in today.review_result
        assert today.review_markdown == "ok"


# ── The road back to an ordinary review: changed work ───────────────────────


class TestChangedWorkIsReviewed:
    """The control of а: one line more, and the stages run as before."""

    async def test_changed_work_walks_the_repeat_path(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        await _first_review(session_factory, task_world, tmp_path)
        router = _RouterDouble(session_factory)

        second_id = await _walk(
            session_factory,
            task_world,
            _CHANGED,
            tmp_path,
            router=router,
            source=_ListSource(task_world["in_force"]),
        )

        assert router.calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        _assert_reviewed_anew(await _row(session_factory, second_id))


# ── A lookup that breaks: the session stays usable, the review is ordinary ──


async def _broken_lookup(self: HomeworkRepository, **_: Any) -> None:
    """The lookup's query fails in the database, in the body's own session.

    A real error of Postgres, not a mock that raises: the statement aborts the
    session's transaction, as a broken lookup in production would.
    """
    await self._session.execute(text("SELECT * FROM k3_no_such_table"))


class TestALookupThatFailsIsAnOrdinaryReview:
    """The dedup's reads run in a savepoint: a failed one costs only the repeat."""

    async def test_the_submission_walks_its_stages_to_the_end(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """A match exists, the lookup breaks: everything after it still runs
        through the same session — the funds port, every stage, the review."""
        await _first_review(session_factory, task_world, tmp_path)
        router, port = _RouterDouble(session_factory), _PortDouble()

        with (
            patch.object(
                HomeworkRepository, "latest_unchanged_attempt", new=_broken_lookup
            ),
            capture_logs() as logs,
        ):
            second_id = await _walk(
                session_factory,
                task_world,
                _UTF8_LF,
                tmp_path,
                router=router,
                source=_ListSource(task_world["in_force"]),
                port=port,
            )

        assert router.calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        assert len(port.reserved) == 1
        assert port.released == [SubmissionOutcome.COMPLETED]
        second = await _row(session_factory, second_id)
        _assert_reviewed_anew(second)
        assert second.attempt_no == 2
        [failed] = [e for e in logs if e["event"] == "attempt_dedup_lookup_failed"]
        assert failed["log_level"] == "warning"
        assert failed["submission_id"] == str(second_id)


# ── The evaluator's version in the key (task 13) ────────────────────────────


async def _name_the_evaluator(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    evaluator: str | None,
) -> None:
    """Rewrite the evaluator a receipt names; ``None`` drops the key."""
    async with session_factory() as session:
        receipt = dict(
            await session.scalar(
                select(HomeworkSubmission.attempt_receipt).where(
                    HomeworkSubmission.id == submission_id
                )
            )
            or {}
        )
        if evaluator is None:
            del receipt[EVALUATOR_VERSION_RECEIPT_KEY]
        else:
            receipt[EVALUATOR_VERSION_RECEIPT_KEY] = evaluator
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(attempt_receipt=receipt)
        )
        await session.commit()


async def _the_same_work_again(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
) -> tuple[HomeworkSubmission, list[str]]:
    """The same work as the first review's, walked with a router that answers."""
    router = _RouterDouble(session_factory)
    again_id = await _walk(
        session_factory,
        world,
        _UTF8_LF,
        tmp_path,
        router=router,
        source=_ListSource(world["in_force"]),
    )
    return await _row(session_factory, again_id), router.calls


class TestEvaluatorLockBReviewedThenCopied:
    """б. The review names its evaluator; the copy, made for nothing, the same."""

    async def test_a_task_reviewed_then_the_same_work_copied_with_its_evaluator(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        assert first.attempt_receipt is not None
        written_by = first.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY]
        # The version of the evaluator of ``task``, though the review walked
        # ``first`` and the copy below walks ``repeat_without_replies``.
        assert written_by == _version_of()
        register_before = await _register_rows(session_factory)

        router = _NoModelRouter()
        with _providers_watched() as providers:
            second_id = await _walk(
                session_factory,
                task_world,
                _UTF8_LF,
                tmp_path,
                router=router,
                source=_ListSource(task_world["in_force"]),
            )

        # ── A copy: no model asked, no row in the register ──
        assert router.calls == []
        assert not any(mock.await_count for mock in providers)
        assert await _register_rows(session_factory) == register_before
        second = await _row(session_factory, second_id)
        assert second.status == "delivered"
        assert second.review_result == {
            **(first.review_result or {}),
            "unchanged_from_attempt": 1,
        }
        # ── Its receipt: the attempt repeated, and the evaluator that wrote it ──
        assert second.attempt_receipt is not None
        assert second.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        assert second.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY] == written_by


class TestEvaluatorLockVChangedEvaluatorReviewsAnew:
    """в. Another evaluator than the source's: the same work is reviewed anew."""

    async def test_after_the_verdict_rules_were_raised(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        assert first.attempt_receipt is not None
        monkeypatch.setattr(
            criteria_verdicts,
            "VERDICT_RULES_VERSION",
            criteria_verdicts.VERDICT_RULES_VERSION + 1,
        )

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        _assert_reviewed_anew(again)
        assert again.fingerprint == first.fingerprint is not None
        assert again.attempt_receipt is not None
        # Written by today's evaluator, under the rules raised.
        written_by = again.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY]
        assert written_by == _version_of()
        assert written_by != first.attempt_receipt[EVALUATOR_VERSION_RECEIPT_KEY]

    async def test_the_source_written_by_another_evaluator(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        await _name_the_evaluator(session_factory, first.id, "ev1:" + "0" * 16)

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        _assert_reviewed_anew(again)


class TestEvaluatorLockGNoEvaluatorNoSource:
    """г. A receipt that names no evaluator — every one before — is no source."""

    async def test_an_attempt_reviewed_before_the_evaluator_s_version(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        await _name_the_evaluator(session_factory, first.id, None)
        source = await _row(session_factory, first.id)
        assert source.attempt_receipt is not None
        assert EVALUATOR_VERSION_RECEIPT_KEY not in source.attempt_receipt

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]
        _assert_reviewed_anew(again)
        assert again.fingerprint == source.fingerprint is not None


async def _set_safety_result(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    safety_result: dict[str, Any] | None,
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(safety_result=safety_result)
        )
        await session.commit()


class TestDoorReadingCarriedToCopy:
    """The copy carries what the doors of the source did not open."""

    async def test_source_with_doors_reading_copies_only_door_reading(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        source_doors = {
            "is_safe": True,
            "violations": [],
            "not_opened": [
                {
                    "arcname": "sales.csv",
                    "reason": "charset_violation",
                    "size": 120,
                }
            ],
            "recovered_encoding": "utf-8",
        }
        first = await _first_review(session_factory, task_world, tmp_path)
        await _set_safety_result(session_factory, first.id, source_doors)

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == []
        assert again.status == "delivered"
        assert again.safety_result == {
            "not_opened": [
                {
                    "arcname": "sales.csv",
                    "reason": "charset_violation",
                    "size": 120,
                }
            ],
            "recovered_encoding": "utf-8",
        }

    async def test_source_with_null_safety_result_leaves_copy_safety_result_null(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        await _set_safety_result(session_factory, first.id, None)

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == []
        assert again.status == "delivered"
        assert again.safety_result is None

    async def test_source_safety_result_without_doors_leaves_copy_safety_result_null(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        await _set_safety_result(
            session_factory,
            first.id,
            {"is_safe": True, "violations": [], "source": "stage2"},
        )

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == []
        assert again.status == "delivered"
        assert again.safety_result is None

    async def test_curated_not_opened_of_copy_matches_source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        source_doors = {
            "is_safe": True,
            "violations": [],
            "not_opened": [
                {
                    "arcname": "sales.csv",
                    "reason": "charset_violation",
                    "size": 120,
                }
            ],
            "recovered_encoding": "utf-8",
        }
        first = await _first_review(session_factory, task_world, tmp_path)
        await _set_safety_result(session_factory, first.id, source_doors)
        source = await _row(session_factory, first.id)

        again, calls = await _the_same_work_again(session_factory, task_world, tmp_path)

        assert calls == []
        assert again.status == "delivered"
        assert curated_not_opened(again) == curated_not_opened(source)
        assert len(curated_not_opened(again)) == 1


# ── The review's language in the key (operator's decision, 2026-11-23, V-6) ──

_ORDINARY_REVIEW = [SAFETY, CRITERIA_EVALUATION, REVIEW_EXPLANATION]


class TestLanguageLockAtTheRepository:
    """Only a review written in the language asked for is a source — the latest
    in that language, not the latest of all with the language looked at."""

    _FP = "f" * 64
    _LIST = uuid.UUID("11111111-1111-1111-1111-111111111111")
    _EVALUATOR = "ev1:" + "e" * 16

    async def _attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        *,
        minute: int,
        language: str,
    ) -> uuid.UUID:
        return await _reviewed_attempt(
            session_factory,
            world,
            minute=minute,
            fingerprint=self._FP,
            task_version=_VERSION_A,
            list_address=(CriteriaLayer.MODEL.value, self._LIST),
            evaluator=self._EVALUATOR,
            language=language,
        )

    async def _source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: dict[str, Any],
        language: str | None,
    ) -> uuid.UUID | None:
        asking = await _add(session_factory, world, status="received", minute=30)
        async with session_factory() as session:
            found = await HomeworkRepository(session).latest_unchanged_attempt(
                tenant_id=world["tenant_id"],
                student_id=world["student_id"],
                authored_document_id=world["doc_id"],
                excluding=asking,
                fingerprint=self._FP,
                task_version=_VERSION_A,
                criteria_list=(CriteriaLayer.MODEL.value, self._LIST),
                evaluator_version=self._EVALUATOR,
                review_language=language,
            )
        return found.id if found is not None else None

    async def test_a_review_in_the_same_language_is_a_source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        source = await self._attempt(
            session_factory, task_world, minute=0, language="ukr"
        )

        assert await self._source(session_factory, task_world, "ukr") == source

    async def test_a_review_in_another_language_is_no_source(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        await self._attempt(session_factory, task_world, minute=0, language="ukr")

        assert await self._source(session_factory, task_world, "eng") is None

    async def test_the_latest_in_the_language_wins_not_the_latest_of_all(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        """Attempt 1 in Ukrainian, attempt 2 the same work in English: the
        third, in Ukrainian, is given attempt 1; one in English, attempt 2."""
        in_ukrainian = await self._attempt(
            session_factory, task_world, minute=0, language="ukr"
        )
        in_english = await self._attempt(
            session_factory, task_world, minute=1, language="eng"
        )

        assert await self._source(session_factory, task_world, "ukr") == in_ukrainian
        assert await self._source(session_factory, task_world, "eng") == in_english

    async def test_no_language_asked_is_no_condition_on_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
    ) -> None:
        """A read with no language to compare — the price of a work not yet
        sent (``billing/quotes.py``) — keeps the key it had: the latest of all."""
        await self._attempt(session_factory, task_world, minute=0, language="ukr")
        latest = await self._attempt(
            session_factory, task_world, minute=1, language="eng"
        )

        assert await self._source(session_factory, task_world, None) == latest


async def _attempt_in(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
    language: str | None,
) -> tuple[HomeworkSubmission, list[str], _PortDouble]:
    """The work sent with ``language`` on the form (``None``: none named).

    The router answers, so a copy missed shows as stages walked, not as an
    error; the port is the one the body reserves with.
    """
    router = _RouterDouble(session_factory)
    port = _PortDouble()
    submission_id = await _walk(
        session_factory,
        world,
        _UTF8_LF,
        tmp_path,
        router=router,
        source=_ListSource(world["in_force"]),
        port=port,
        response_language=language,
    )
    return await _row(session_factory, submission_id), router.calls, port


def _written_in(submission: HomeworkSubmission) -> str:
    return ReviewStructureV1.model_validate(submission.review_result).language


async def _set_students_language(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    language: str | None,
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(Student)
            .where(Student.id == world["student_id"])
            .values(preferred_language=language)
        )
        await session.commit()


class TestLanguageLockEndToEnd:
    """The same work is a copy in the same language, and a new paid review in
    another."""

    async def test_the_same_work_in_the_same_language_is_a_copy(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first, _, _ = await _attempt_in(session_factory, task_world, tmp_path, "uk")
        register_before = await _register_rows(session_factory)

        # The same language, named by its other code: one language, one key.
        again, calls, port = await _attempt_in(
            session_factory, task_world, tmp_path, "ukr"
        )

        assert calls == []
        assert port.reserved == []
        assert await _register_rows(session_factory) == register_before
        assert again.attempt_receipt is not None
        assert again.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        assert _written_in(again) == _written_in(first) == "ukr"

    async def test_the_same_work_asked_in_another_language_is_a_new_paid_review(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first, _, _ = await _attempt_in(session_factory, task_world, tmp_path, "uk")

        again, calls, port = await _attempt_in(
            session_factory, task_world, tmp_path, "en"
        )

        assert calls == _ORDINARY_REVIEW  # the first stage onwards
        assert port.reserved  # asked for funds, as any other review
        _assert_reviewed_anew(again)
        assert again.fingerprint == first.fingerprint is not None  # the same work
        assert _written_in(again) == "eng"

    @pytest.mark.parametrize(
        ("first_form", "stored", "second_form_gives", "is_copy"),
        [
            # Nothing named, no stored language: the task's (Ukrainian) decides.
            ("uk", None, "ukr", True),
            # Nothing named: the student's stored language, not the task's.
            ("en", "eng", "eng", True),
            # The stored language is English, the task's Ukrainian: the first
            # source wins, so the Ukrainian source is no source of a copy.
            ("uk", "eng", "eng", False),
        ],
        ids=[
            "the_tasks_language",
            "the_students_language_gives_the_sources",
            "the_students_language_beats_the_tasks",
        ],
    )
    async def test_no_language_on_the_form_the_other_sources_decide(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        first_form: str,
        stored: str | None,
        second_form_gives: str,
        is_copy: bool,
    ) -> None:
        await _attempt_in(session_factory, task_world, tmp_path, first_form)
        await _set_students_language(session_factory, task_world, stored)

        again, calls, _ = await _attempt_in(session_factory, task_world, tmp_path, None)

        assert again.response_language is None  # the form named nothing
        assert _written_in(again) == second_form_gives
        if is_copy:
            assert calls == []
            assert again.attempt_receipt is not None
            assert again.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        else:
            assert calls == _ORDINARY_REVIEW
            _assert_reviewed_anew(again)

    async def test_ukrainian_english_ukrainian_the_third_is_given_the_first(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first, _, _ = await _attempt_in(session_factory, task_world, tmp_path, "uk")
        second, calls_2, _ = await _attempt_in(
            session_factory, task_world, tmp_path, "en"
        )
        assert calls_2 == _ORDINARY_REVIEW  # attempt 2: a new review, in English
        assert _written_in(second) == "eng"

        third, calls_3, port_3 = await _attempt_in(
            session_factory, task_world, tmp_path, "uk"
        )

        assert (first.attempt_no, second.attempt_no, third.attempt_no) == (1, 2, 3)
        assert calls_3 == []
        assert port_3.reserved == []
        assert third.attempt_receipt is not None
        assert third.attempt_receipt[DEDUP_RECEIPT_KEY] == 1  # not attempt 2
        assert (
            ReviewStructureV1.model_validate(third.review_result).unchanged_from_attempt
            == 1
        )
        assert _written_in(third) == "ukr"

        # And the fourth, in English, is given the second.
        fourth, calls_4, _ = await _attempt_in(
            session_factory, task_world, tmp_path, "en"
        )
        assert calls_4 == []
        assert fourth.attempt_receipt is not None
        assert fourth.attempt_receipt[DEDUP_RECEIPT_KEY] == 2
        assert _written_in(fourth) == "eng"

    async def test_an_empty_language_is_the_course_root_s_and_the_same_work_is_a_copy(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """Nothing named on the form, nothing stored for the student, a task
        with no language of its own: the review is written in the course root's
        language all the same — so the key takes that language, and the same
        work is a copy, not an ordinary review for want of a language."""
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == task_world["doc_id"])
                .values(language=None)
            )
            await session.commit()
        first, _, _ = await _attempt_in(session_factory, task_world, tmp_path, None)
        assert _written_in(first) == "ukr"  # the root's (the world's course)

        again, calls, port = await _attempt_in(
            session_factory, task_world, tmp_path, None
        )

        assert calls == []
        assert port.reserved == []
        assert again.attempt_receipt is not None
        assert again.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
        assert _written_in(again) == "ukr"

    async def test_a_language_not_even_the_root_gives_is_no_copy(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The database refuses a root with no language, so this is a defect of
        the data; the work is then reviewed as usual (a missed copy costs a
        review; one in the wrong language costs the student theirs)."""
        await _attempt_in(session_factory, task_world, tmp_path, "uk")

        async def _none(*_: Any, **__: Any) -> None:
            return None

        monkeypatch.setattr(
            "course_supporter.homework.attempt_dedup.review_language_of", _none
        )
        with capture_logs() as logs:
            again, calls, _ = await _attempt_in(
                session_factory, task_world, tmp_path, "uk"
            )

        assert "attempt_dedup_language_unknown" in {entry["event"] for entry in logs}
        assert calls == _ORDINARY_REVIEW
        _assert_reviewed_anew(again)


# ── The course links of a copy (debt DD-SP-DE) ──────────────────────────────

_OUTSIDE_URL = "https://docs.python.org/3/library/functions.html"
_LIVE_TITLE = "Живий матеріал курсу"
_DELETED_TITLE = "Видалений фрагмент курсу"
_HIDDEN_TITLE = "Прихований матеріал курсу"
_OUTSIDE_TITLE = "Документація Python"


@dataclass(frozen=True, slots=True)
class _Places:
    """Three fragments of the world's course: one a candidate, two not."""

    live: uuid.UUID
    deleted: uuid.UUID
    hidden: uuid.UUID


async def _seed_places(
    session_factory: async_sessionmaker[AsyncSession], world: dict[str, Any]
) -> _Places:
    """A live fragment, a deleted one, and one of a material hidden from students."""
    ids: dict[str, uuid.UUID] = {}
    async with session_factory() as session:
        for name, role, segment_deleted in (
            ("live", "educational", False),
            ("deleted", "educational", True),
            ("hidden", "methodological", False),
        ):
            document = AuthoredDocument(
                course_node_id=world["node_id"],
                course_root_id=world["node_id"],
                source_type="text",
                source_url=f"https://example.com/{name}-{uuid.uuid4().hex}",
                material_role=role,
            )
            session.add(document)
            await session.flush()
            summary = DocumentSummary(
                authored_document_id=document.id,
                course_root_id=world["node_id"],
                title=f"Summary of {name}",
                status="ready",
            )
            session.add(summary)
            await session.flush()
            segment = DocumentSegment(
                document_summary_id=summary.id,
                course_root_id=world["node_id"],
                order=0,
                start_pos=0,
                end_pos=12,
                content="segment body",
                content_char_count=12,
                main_concepts=[],
                secondary_concepts=[],
                deleted_at=datetime.now(UTC) if segment_deleted else None,
            )
            session.add(segment)
            await session.flush()
            ids[name] = segment.id
        await session.commit()
    return _Places(**ids)


def _course_link(title: str, segment_id: uuid.UUID) -> Reference:
    return Reference(title=title, segment_id=str(segment_id), excerpt="A few words")


async def _give_the_source_links(
    session_factory: async_sessionmaker[AsyncSession],
    source: HomeworkSubmission,
    *,
    new_remarks: list[Reference],
    open_remarks: list[Reference] | None = None,
) -> HomeworkSubmission:
    """Hang ``read`` on the source's remarks, as the explanation stage would have.

    The first remark of ``new_remarks`` gets ``new_remarks``; with
    ``open_remarks`` a copy of it joins ``open`` carrying those. The review's
    markdown is assembled again, so the source stays what the assembler writes.
    """
    assert source.review_result is not None
    review = ReviewStructureV1.model_validate(source.review_result)
    assert len(review.new_remarks) >= 2
    review.new_remarks[0].read = list(new_remarks)
    if open_remarks is not None:
        review.open = [review.new_remarks[1].model_copy(update={"read": open_remarks})]
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == source.id)
            .values(
                review_result=review.model_dump(mode="json"),
                review_markdown=assemble_review(review),
            )
        )
        await session.commit()
    return await _row(session_factory, source.id)


async def _copy_of(
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    tmp_path: Path,
) -> HomeworkSubmission:
    """The same work again: a copy, no model asked, nothing paid."""
    port = _PortDouble()
    router = _NoModelRouter()
    second_id = await _walk(
        session_factory,
        world,
        _UTF8_LF,
        tmp_path,
        router=router,
        source=_ListSource(world["in_force"]),
        port=port,
    )
    assert router.calls == []
    assert (port.reserved, port.accounted, port.released) == ([], [], [])
    second = await _row(session_factory, second_id)
    assert second.status == "delivered"
    assert second.attempt_receipt is not None
    assert second.attempt_receipt[DEDUP_RECEIPT_KEY] == 1
    return second


def _links_of(
    review_result: dict[str, Any] | None, section: str, index: int = 0
) -> Any:
    assert review_result is not None
    return ReviewStructureV1.model_validate(review_result).model_dump(mode="json")[
        section
    ][index]["read"]


def _dropped_lines(logs: list[MutableMapping[str, Any]]) -> list[Any]:
    return [
        line
        for line in logs
        if line["event"] == "attempt_review_repeated_links_dropped"
    ]


class TestCourseLinksOfTheCopy:
    """The copy gives the places of its source that are candidates now, or none."""

    async def test_a_fragment_deleted_or_hidden_is_taken_out_and_the_rest_kept(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        outside = Reference(title=_OUTSIDE_TITLE, url=_OUTSIDE_URL)
        source = await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_HIDDEN_TITLE, places.hidden),
                _course_link(_LIVE_TITLE, places.live),
                outside,
                _course_link(_DELETED_TITLE, places.deleted),
            ],
            # Another section: a remark the copy also carries.
            open_remarks=[_course_link(_DELETED_TITLE, places.deleted)],
        )

        second = await _copy_of(session_factory, task_world, tmp_path)

        # Only the live place and the outside address remain, in the source's order.
        kept = _links_of(second.review_result, "new_remarks")
        assert [(r["title"], r["segment_id"], r["url"]) for r in kept] == [
            (_LIVE_TITLE, str(places.live), None),
            (_OUTSIDE_TITLE, None, _OUTSIDE_URL),
        ]
        assert _links_of(second.review_result, "open") == []
        # The text the student reads names none of the places taken out.
        assert second.review_markdown is not None
        assert _LIVE_TITLE in second.review_markdown
        assert _OUTSIDE_TITLE in second.review_markdown
        assert _DELETED_TITLE not in second.review_markdown
        assert _HIDDEN_TITLE not in second.review_markdown
        # The markdown is the assembler's of the stored structure, as for any copy.
        structure = ReviewStructureV1.model_validate(second.review_result)
        assert second.review_markdown == assemble_review(structure)
        assert structure.unchanged_from_attempt == 1
        # Nothing else of the review is touched: field for field the source's.
        assert source.review_result is not None
        assert second.review_result is not None
        assert {
            key: value
            for key, value in second.review_result.items()
            if key not in {"new_remarks", "open"}
        } == {
            **{
                key: value
                for key, value in source.review_result.items()
                if key not in {"new_remarks", "open"}
            },
            "unchanged_from_attempt": 1,
        }

    async def test_all_fragments_alive_the_copy_is_what_it_was_before_the_check(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        source = await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_LIVE_TITLE, places.live),
                Reference(title=_OUTSIDE_TITLE, url=_OUTSIDE_URL),
            ],
        )
        assert source.review_result is not None

        with capture_logs() as logs:
            second = await _copy_of(session_factory, task_world, tmp_path)

        assert second.review_result == {
            **source.review_result,
            "unchanged_from_attempt": 1,
        }
        assert second.review_markdown == assemble_review(
            ReviewStructureV1.model_validate(second.review_result)
        )
        assert second.score == source.score
        # Nothing taken out: no line.
        assert _dropped_lines(logs) == []

    async def test_the_source_review_is_not_changed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        """Neither in the database nor in memory (the source the lookup read)."""
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        source = await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_DELETED_TITLE, places.deleted),
                _course_link(_LIVE_TITLE, places.live),
            ],
        )
        as_stored = ReviewStructureV1.model_validate(source.review_result)

        # The source as the body's lookup read it, kept as it leaves the lookup.
        looked_up: list[attempt_dedup.UnchangedAttempt | None] = []
        real_find = attempt_dedup._find

        async def recording(*args: Any, **kwargs: Any) -> Any:
            found = await real_find(*args, **kwargs)
            looked_up.append(found)
            return found

        with patch.object(attempt_dedup, "_find", new=recording):
            second = await _copy_of(session_factory, task_world, tmp_path)

        assert len(_links_of(second.review_result, "new_remarks")) == 1  # one dropped
        # ── In memory: the review the lookup returned still has both links ──
        [found] = looked_up
        assert found is not None
        assert found.review == as_stored
        assert [r.segment_id for r in found.review.new_remarks[0].read] == [
            str(places.deleted),
            str(places.live),
        ]
        # ── In the database: the source row, key for key ──
        after = await _row(session_factory, source.id)
        assert after.review_result == source.review_result
        assert after.review_markdown == source.review_markdown
        assert after.score == source.score

    async def test_a_copy_with_dead_links_is_still_free_and_off_the_register(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_DELETED_TITLE, places.deleted),
                _course_link(_HIDDEN_TITLE, places.hidden),
            ],
        )
        register_before = await _register_rows(session_factory)

        with _providers_watched() as providers:
            second = await _copy_of(session_factory, task_world, tmp_path)

        assert not any(mock.await_count for mock in providers)
        assert await _register_rows(session_factory) == register_before
        assert await _rows_of_jobs(session_factory, second.id) == 0
        async with session_factory() as session:
            stale = await session.scalar(
                select(func.count())
                .select_from(ExternalServiceCall)
                .where(ExternalServiceCall.action == "course_link_stale")
            )
            estimates = await session.scalar(
                select(func.count())
                .select_from(ActionCostEstimate)
                .where(ActionCostEstimate.submission_id == second.id)
            )
        assert stale == 0
        assert estimates == 0
        assert await _verdict_rows(session_factory, second.id) == []

    async def test_the_line_names_the_count_and_the_items_and_no_text(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        source = await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_DELETED_TITLE, places.deleted),
                _course_link(_LIVE_TITLE, places.live),
                _course_link(_HIDDEN_TITLE, places.hidden),
            ],
            open_remarks=[_course_link(_DELETED_TITLE, places.deleted)],
        )
        review = ReviewStructureV1.model_validate(source.review_result)
        first_item, second_item = review.new_remarks[0].item_id, review.open[0].item_id
        assert first_item is not None and second_item is not None

        with capture_logs() as logs:
            second = await _copy_of(session_factory, task_world, tmp_path)

        [line] = _dropped_lines(logs)
        assert line["dropped"] == 3
        assert line["item_ids"] == [first_item, second_item]
        assert line["submission_id"] == str(second.id)
        assert line["dedup_of"] == 1
        # The titles and the text of the review are not in the line.
        rendered = json.dumps(line, ensure_ascii=False, default=str)
        for title in (_DELETED_TITLE, _HIDDEN_TITLE, _LIVE_TITLE):
            assert title not in rendered
        for remark in review.new_remarks:
            assert remark.what not in rendered

    async def test_a_review_without_course_links_asks_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        await _first_review(session_factory, task_world, tmp_path)
        original = DocumentSegmentRepository.still_candidates

        with (
            patch.object(
                DocumentSegmentRepository,
                "still_candidates",
                autospec=True,
                side_effect=original,
            ) as asked,
            capture_logs() as logs,
        ):
            await _copy_of(session_factory, task_world, tmp_path)

        asked.assert_not_called()
        assert _dropped_lines(logs) == []

    async def test_one_read_asks_for_every_place_with_the_course_of_the_submission(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        places = await _seed_places(session_factory, task_world)
        first = await _first_review(session_factory, task_world, tmp_path)
        await _give_the_source_links(
            session_factory,
            first,
            new_remarks=[
                _course_link(_DELETED_TITLE, places.deleted),
                _course_link(_LIVE_TITLE, places.live),
                Reference(title=_OUTSIDE_TITLE, url=_OUTSIDE_URL),
            ],
            open_remarks=[_course_link(_HIDDEN_TITLE, places.hidden)],
        )
        original = DocumentSegmentRepository.still_candidates

        with patch.object(
            DocumentSegmentRepository,
            "still_candidates",
            autospec=True,
            side_effect=original,
        ) as asked:
            second = await _copy_of(session_factory, task_world, tmp_path)

        asked.assert_awaited_once()
        assert asked.call_args.kwargs["course_root_id"] == task_world["node_id"]
        assert set(asked.call_args.kwargs["segment_ids"]) == {
            places.deleted,
            places.live,
            places.hidden,
        }
        submission = await _row(session_factory, second.id)
        assert submission.course_node_id == task_world["node_id"]


class TestTheFixedSectionOfTheCopy:
    """The copy prints ``fixed`` as the assembler does: substance only (15.12)."""

    async def test_a_fixed_remark_of_the_source_is_one_line_in_the_copy(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task_world: dict[str, Any],
        tmp_path: Path,
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        assert first.review_result is not None
        review = ReviewStructureV1.model_validate(first.review_result)
        review.fixed = [
            Remark(
                what="У файлі лише дві задачі замість трьох.",
                why="WHY-OF-THE-FIXED",
                todo="TODO-OF-THE-FIXED",
                read=[Reference(title=_OUTSIDE_TITLE, url=_OUTSIDE_URL)],
                position=Position(kind="file", value="solution.py"),
                item_id="c1",
            )
        ]
        async with session_factory() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == first.id)
                .values(
                    review_result=review.model_dump(mode="json"),
                    review_markdown=assemble_review(review),
                )
            )
            await session.commit()

        second = await _copy_of(session_factory, task_world, tmp_path)

        assert second.review_markdown is not None
        structure = ReviewStructureV1.model_validate(second.review_result)
        assert structure.fixed == review.fixed
        assert second.review_markdown == assemble_review(structure)
        lines = second.review_markdown.splitlines()
        start = lines.index("## Виправлено")
        assert lines[start : start + 4] == [
            "## Виправлено",
            "",
            "- У файлі лише дві задачі замість трьох.",
            "",
        ]
        for absent in (
            "WHY-OF-THE-FIXED",
            "TODO-OF-THE-FIXED",
            "solution.py",
            _OUTSIDE_TITLE,
        ):
            assert absent not in second.review_markdown
