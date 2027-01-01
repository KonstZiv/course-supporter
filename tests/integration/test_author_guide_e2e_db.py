"""The author's guide through the real body of a review (M-66), on a real database.

The ARQ task runs whole — the doors, the path, every stage — with the router
doubled and a guide in the task's section:

* what each stage's model would read: the guide is in the text of the
  explanation and in no other request — the evaluation above all — nor in any
  line of the log, for ``task``, ``short_task`` and the path with the
  student's replies (a project's walk: ``test_project_review_e2e_db.py``);
* what it costs: the price shown before the submission is the price of the
  run, by a file and by the typical size, with a guide, without one and when
  the guide could not be read; the size of the guide stands in the estimate
  row under its own name; and what refuses, holds and caps the review follows.

Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.billing import charging, quotes
from course_supporter.billing.held import price_of_held
from course_supporter.billing.kinds import ActionKind
from course_supporter.funds_port import FundsAnswer, SubmissionContext
from course_supporter.homework import author_guide
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    CRITERIA_EVALUATION_WITH_REPLIES,
    REVIEW_EXPLANATION,
    REVIEW_EXPLANATION_WITH_REPLIES,
)
from course_supporter.llm.ladder_config import StageConfig
from course_supporter.llm.stage_router import StageResult
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    HomeworkSubmission,
)
from tests._helpers.author_guide import GUIDE_MARK, GUIDE_TEXT, add_material
from tests.integration.test_attempt_dedup_db import _first_review
from tests.integration.test_attempt_ledger_db import _drop_world, _make_world
from tests.integration.test_reply_answers_e2e_db import (
    _ON_THE_WORK,
    _rendered,
    _RepliesRouter,
    _reply,
    _screen,
    _walk_with_replies,
)
from tests.integration.test_text_review_e2e_db import (
    _CRITERIA,
    _WORK,
    _another_student,
    _ListSource,
    _PortDouble,
    _RouterDouble,
    _run,
    _seeded_world,
    _submission,
    _submit,
    _webhook,
)

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]


class _Reading:
    """Keeps every request of the walk as its model would read it."""

    requests: dict[str, str]

    async def execute_stage(
        self, stage: StageConfig, stage_name: str, /, **kwargs: Any
    ) -> StageResult:
        result: StageResult = await super().execute_stage(  # type: ignore[misc]
            stage, stage_name, **kwargs
        )
        if stage_name in self.rendered:  # type: ignore[attr-defined]
            self.requests[stage_name] = _rendered(
                stage,
                self.rendered[stage_name],  # type: ignore[attr-defined]
            )
        return result


class _ReadingRouter(_Reading, _RouterDouble):
    def __init__(self, session_factory: Sessions) -> None:
        super().__init__(session_factory)
        self.requests = {}


class _ReadingRepliesRouter(_Reading, _RepliesRouter):
    def __init__(self, session_factory: Sessions) -> None:
        super().__init__(session_factory, screen=_screen)
        self.requests = {}


class _PricedPort(_PortDouble):
    """The port's double that keeps the E the run handed it."""

    def __init__(self) -> None:
        super().__init__()
        self.expected: list[Decimal | None] = []

    async def check_and_reserve(
        self, context: SubmissionContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        self.expected.append(context.expected_usd)
        return await super().check_and_reserve(context, ceiling_estimate_usd)


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncGenerator[dict[str, Any]]:
    """A ``task`` with a ready list and a student; no submission, no guide."""
    async for ids in _seeded_world(session_factory, _CRITERIA):
        yield ids


@pytest.fixture()
async def task_world(session_factory: Sessions) -> AsyncGenerator[dict[str, Any]]:
    """The world the walks with replies run in."""
    ids = await _make_world(session_factory, task_type="task")
    yield ids
    await _drop_world(session_factory, ids)


async def _add_guide(
    session_factory: Sessions, world: dict[str, Any], text: str = GUIDE_TEXT
) -> None:
    async with session_factory() as session:
        await add_material(
            session, node_id=world["node_id"], root_id=world["node_id"], text=text
        )
        await session.commit()


async def _drop_guides(session_factory: Sessions, world: dict[str, Any]) -> None:
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(
                AuthoredDocument.course_node_id == world["node_id"],
                AuthoredDocument.material_role == "methodological",
            )
            .values(deleted_at=datetime.now(UTC))
        )
        await session.commit()


async def _review(
    session_factory: Sessions,
    world: dict[str, Any],
    tmp_path: Path,
    *,
    student_id: uuid.UUID | None = None,
) -> tuple[HomeworkSubmission, _ReadingRouter, _PricedPort]:
    """One submission of ``_WORK`` run to its delivery."""
    submission_id, job_id = await _submit(session_factory, world, student_id=student_id)
    router, port = _ReadingRouter(session_factory), _PricedPort()
    await _run(
        session_factory,
        router,
        _ListSource(world["in_force"]),
        _webhook(),
        tmp_path,
        submission_id=submission_id,
        job_id=job_id,
        port=port,
    )
    submission = await _submission(session_factory, submission_id)
    assert submission.status == "delivered"
    return submission, router, port


async def _shown(
    session_factory: Sessions,
    world: dict[str, Any],
    *,
    work: str | None = _WORK,
    student_id: uuid.UUID | None = None,
) -> int:
    """P the student is shown: by the file, or by the typical size (``None``)."""
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world["doc_id"])
        assert task is not None
        price = await quotes.review_price(
            session,
            task=task,
            student_id=student_id or world["student_id"],
            tenant_id=world["tenant_id"],
            reading=None if work is None else DoorReading(text=work),
        )
    assert price.basis == ("typical" if work is None else "file")
    return price.units


async def _row(session_factory: Sessions, submission_id: uuid.UUID) -> Any:
    async with session_factory() as session:
        return await session.scalar(
            select(ActionCostEstimate).where(
                ActionCostEstimate.action_key == str(submission_id)
            )
        )


class TestWhatEachModelReads:
    @pytest.mark.parametrize("task_type", ["task", "short_task"])
    async def test_the_guide_is_in_the_explanation_alone(
        self,
        session_factory: Sessions,
        world: dict[str, Any],
        tmp_path: Path,
        task_type: str,
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(AuthoredDocument.id == world["doc_id"])
                .values(task_type=task_type)
            )
            await session.commit()
        await _add_guide(session_factory, world)

        with capture_logs() as logs:
            submission, router, _ = await _review(session_factory, world, tmp_path)

        assert CRITERIA_EVALUATION in router.requests
        assert [
            stage for stage, text in router.requests.items() if GUIDE_MARK in text
        ] == [REVIEW_EXPLANATION]
        assert GUIDE_MARK not in repr(logs)
        assert GUIDE_MARK not in repr(submission.review_result)

    async def test_nor_in_the_evaluation_with_replies(
        self, session_factory: Sessions, task_world: dict[str, Any], tmp_path: Path
    ) -> None:
        first = await _first_review(session_factory, task_world, tmp_path)
        await _reply(session_factory, first, item_id="c3", body=_ON_THE_WORK, minute=0)
        await _add_guide(session_factory, task_world)
        router = _ReadingRepliesRouter(session_factory)

        with capture_logs() as logs:
            await _walk_with_replies(session_factory, task_world, tmp_path, router)

        assert CRITERIA_EVALUATION_WITH_REPLIES in router.requests
        assert [
            stage for stage, text in router.requests.items() if GUIDE_MARK in text
        ] == [REVIEW_EXPLANATION_WITH_REPLIES]
        assert GUIDE_MARK not in repr(logs)


class TestThePriceShownIsThePriceOfTheRun:
    @pytest.mark.parametrize("chars", [0, 12_600, 21_600, 40_000])
    async def test_by_the_file(
        self,
        session_factory: Sessions,
        world: dict[str, Any],
        tmp_path: Path,
        chars: int,
    ) -> None:
        """40 000 characters are cut at 30 000 in both."""
        bare = await _shown(session_factory, world)
        if chars:
            await _add_guide(session_factory, world, "х" * chars)

        shown = await _shown(session_factory, world)
        submission, _, port = await _review(session_factory, world, tmp_path)

        [expected] = port.expected
        assert expected is not None
        row = await _row(session_factory, submission.id)
        assert shown == charging.price_of(expected) == row.p_units
        assert (shown > bare) is bool(chars)
        # The work's size stays the work's: the guide has its own field.
        assert row.inputs["submission_chars"] == len(_WORK)
        assert row.inputs.get("author_guide_chars") == (
            min(chars + len("Методичка\n\n"), 30_000) if chars else None
        )

    async def test_by_the_typical_size(
        self, session_factory: Sessions, world: dict[str, Any], tmp_path: Path
    ) -> None:
        """The typical size is the works' alone, so the guide counts once."""
        await _add_guide(session_factory, world, "х" * 21_600)
        await _review(session_factory, world, tmp_path)
        other = await _another_student(session_factory, world)

        typical = await _shown(session_factory, world, work=None, student_id=other)
        submission, _, _ = await _review(
            session_factory, world, tmp_path, student_id=other
        )

        assert typical == (await _row(session_factory, submission.id)).p_units

    async def test_a_guide_that_cannot_be_read_is_in_neither(
        self,
        session_factory: Sessions,
        world: dict[str, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The price, the run and the review go on as without a guide."""
        bare = await _shown(session_factory, world)
        await _add_guide(session_factory, world)

        async def broken(*_args: Any) -> list[str]:
            raise RuntimeError(GUIDE_TEXT)

        monkeypatch.setattr(author_guide, "_materials", broken)
        with capture_logs() as logs:
            shown = await _shown(session_factory, world)
            submission, router, _ = await _review(session_factory, world, tmp_path)

        row = await _row(session_factory, submission.id)
        assert shown == row.p_units == bare
        assert "author_guide_chars" not in row.inputs
        assert GUIDE_MARK not in router.requests[REVIEW_EXPLANATION]
        warnings = [e for e in logs if e["event"] == "author_guide_unreadable"]
        # The price shown, the run's price, the explanation.
        assert [e["log_level"] for e in warnings] == ["warning"] * 3
        assert {e["error"] for e in warnings} == {"RuntimeError"}
        assert GUIDE_MARK not in repr(logs)

    async def test_the_threshold_of_a_review_priced_at_its_ceiling(
        self, session_factory: Sessions, world: dict[str, Any]
    ) -> None:
        """The task's typical price, the guide in it — for the start of the run
        and for a held review that has no estimate row alike."""

        async def thresholds() -> tuple[int, int]:
            async with session_factory() as session:
                task = await session.get(AuthoredDocument, world["doc_id"])
                assert task is not None
                held = HomeworkSubmission(
                    id=uuid.uuid4(),
                    tenant_id=world["tenant_id"],
                    student_id=world["student_id"],
                )
                return (
                    await quotes.ceiling_threshold(
                        session,
                        task=task,
                        tenant_id=world["tenant_id"],
                        student_id=world["student_id"],
                    ),
                    await price_of_held(session, held, task),
                )

        start, held = await thresholds()
        await _add_guide(session_factory, world, "х" * 21_600)
        with_guide = await _shown(session_factory, world, work=None)

        assert start == held < with_guide
        assert await thresholds() == (with_guide, with_guide)

    @pytest.mark.parametrize(
        ("first", "then"), [(0, 21_600), (21_600, 6_000)], ids=["grown", "shrunk"]
    )
    async def test_a_held_review_is_priced_as_its_next_run_will_price_it(
        self,
        session_factory: Sessions,
        world: dict[str, Any],
        tmp_path: Path,
        first: int,
        then: int,
    ) -> None:
        """The estimate row is written once; the run counts today's guide.

        A guide added while the review waited: started at the row's P, the
        review would be refused at the higher one and held again on every sweep.
        A guide made shorter: at the row's P it would wait for units it does
        not need.
        """
        if first:
            await _add_guide(session_factory, world, "х" * first)
        submission, _, _ = await _review(session_factory, world, tmp_path)
        row = await _row(session_factory, submission.id)

        async def needed() -> int:
            async with session_factory() as session:
                task = await session.get(AuthoredDocument, world["doc_id"])
                assert task is not None
                return await price_of_held(session, submission, task)

        assert await needed() == row.p_units

        await _drop_guides(session_factory, world)
        await _add_guide(session_factory, world, "х" * then)
        other = await _another_student(session_factory, world)
        shown = await _shown(session_factory, world, student_id=other)
        _, _, port = await _review(session_factory, world, tmp_path, student_id=other)

        [expected] = port.expected
        assert expected is not None
        assert await needed() == charging.price_of(expected) == shown
        assert shown > row.p_units if then > first else shown < row.p_units
        async with session_factory() as session:
            cap = await charging.shown_price_units(
                session, ActionKind.REVIEW, str(submission.id)
            )
        assert cap == row.p_units, "the charge stays capped at the price first shown"
