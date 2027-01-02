"""One charge for the same work, by whichever road it came (Z-46, addendum 3).

The rule of the same work (``homework/attempt_dedup.py``) is asked on the first
run. A revision that is continued — held for units, or left by a worker that
died — may find that the same work was reviewed for pay while it waited:

* with no stage behind it, it is given the copy, before the funds question, and
  what it had reserved goes back;
* with stages behind it, its review is finished, and its reserve goes back
  instead of being charged — also when the run dies again on the way.

A reply waiting for its answer makes the work a paid review, as ever.

Real database, the real body and the real journal of units; no model is called.
Run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import update

from course_supporter.api.tasks import arq_process_homework
from course_supporter.billing import charging, funds, ledger
from course_supporter.billing.kinds import ActionKind
from course_supporter.cost_estimate.shadow import review_key
from course_supporter.homework.attempt_dedup import (
    DEDUP_RECEIPT_KEY,
    PAID_ELSEWHERE_RECEIPT_KEY,
)
from course_supporter.storage.orm import HomeworkSubmission, Job
from tests._helpers.remark_comments import a_stored_comment
from tests.integration import test_funds_reentry_db as reentry
from tests.integration.test_attempt_dedup_db import _CHANGED, _UTF8_LF, _s3
from tests.integration.test_attempt_ledger_db import _row
from tests.integration.test_parallel_reviews_db import (
    Factory,
    _wired,
    world,  # noqa: F401 - the fixture
)
from tests.integration.test_reply_screen_e2e_db import (
    _BENIGN,
    _answer_for,
    _ScreeningRouter,
)
from tests.integration.test_text_review_e2e_db import _RouterDouble, _submit

pytestmark = pytest.mark.requires_db

Sent = tuple[uuid.UUID, uuid.UUID]
_RUNNER = "course_supporter.homework.path_runner."


class _Model(_RouterDouble):
    """A model in whose ``dies_at`` stage the worker dies, once."""

    def __init__(self, session_factory: Factory, dies_at: str | None = None) -> None:
        super().__init__(session_factory)
        self.dies_at = dies_at

    async def execute_stage(self, stage: Any, stage_name: str, /, **kw: Any) -> Any:
        if stage_name == self.dies_at:
            self.dies_at = None
            raise reentry._WorkerDied
        return await super().execute_stage(stage, stage_name, **kw)


class _Student:
    """Sends works and runs them, one call each, and reads what became of them."""

    def __init__(self, factory: Factory, ids: dict[str, Any], tmp: Path) -> None:
        self.factory, self.world, self._tmp = factory, ids, tmp

    async def sends(self) -> Sent:
        return await _submit(self.factory, self.world)

    async def run(
        self,
        sent: Sent,
        router: _RouterDouble,
        *,
        raw: bytes = _UTF8_LF,
        job_try: int = 1,
    ) -> None:
        submission_id, job_id = sent
        ctx = {
            "session_factory": self.factory,
            "stage_router": router,
            "s3_client": _s3(raw, self._tmp / f"{submission_id}.py"),
            "job_try": job_try,
        }
        with _wired(self.factory, self.world):
            await arq_process_homework(ctx, str(job_id), str(submission_id))

    async def dies_in(self, sent: Sent, stage: str) -> None:
        with pytest.raises(reentry._WorkerDied):
            await self.run(sent, _Model(self.factory, dies_at=stage))

    async def continued(self, sent: Sent) -> Sent:
        """The job of a continuation, as the top-up's pass makes it."""
        async with self.factory() as session:
            job = Job(
                tenant_id=self.world["tenant_id"],
                course_node_id=self.world["node_id"],
                job_type="homework_processing",
                subject_type="homework_submission",
                subject_id=sent[0],
                input_params={"submission_id": str(sent[0])},
                status="queued",
            )
            session.add(job)
            await session.commit()
            return sent[0], job.id

    async def row(self, sent: Sent) -> HomeworkSubmission:
        return await _row(self.factory, sent[0])

    async def reserve(self, sent: Sent) -> str | None:
        async with self.factory() as session:
            held = await charging.reservation_of(
                session, ActionKind.REVIEW, review_key(sent[0])
            )
            return None if held is None else str(held.state)

    async def nothing_is_held(self) -> None:
        await reentry._consistent(self.factory, self.world["tenant_id"])
        async with self.factory() as session:
            account = await ledger.balance(session, self.world["account"])
        assert account.balance == account.available


@pytest.fixture()
def student(
    session_factory: Factory,
    world: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> _Student:
    return _Student(session_factory, world, tmp_path)


async def _tops_up(student: _Student, units: int = 10_000) -> None:
    await reentry._buy(student.factory, student.world["account"], units)


class TestNoStageBehindIt:
    async def test_two_held_for_units_then_continued_are_one_charge(
        self, student: _Student
    ) -> None:
        router = _Model(student.factory)
        first, second = await student.sends(), await student.sends()
        for sent in (first, second):
            await student.run(sent, router)
            assert (await student.row(sent)).status == "awaiting_funds"

        await _tops_up(student)
        for sent in (first, second):
            await student.run(await student.continued(sent), router)

        assert [(await student.row(s)).status for s in (first, second)] == [
            "delivered",
            "delivered",
        ]
        assert await student.reserve(first) == "settled"
        assert await student.reserve(second) is None, "the copy asked for no units"
        assert router.count("criteria_evaluation") == 1
        copy = await student.row(second)
        assert DEDUP_RECEIPT_KEY in (copy.attempt_receipt or {})
        await student.nothing_is_held()

    async def test_a_work_that_died_before_its_first_stage_returns_its_reserve(
        self, student: _Student
    ) -> None:
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "safety")
        assert await student.reserve(first) == "active"
        await student.run(second, _Model(student.factory))

        router = _Model(student.factory)
        await student.run(first, router, job_try=2)

        assert router.calls == []
        row = await student.row(first)
        assert row.status == "delivered"
        assert DEDUP_RECEIPT_KEY in (row.attempt_receipt or {})
        assert await student.reserve(first) == "released"
        assert await student.reserve(second) == "settled"
        await student.nothing_is_held()

    async def test_a_reserve_with_no_checkpoint_yet_goes_back_too(
        self, student: _Student
    ) -> None:
        """The worker died between the reserve and the first checkpoint."""
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        with (
            patch(_RUNNER + "save_checkpoint", side_effect=reentry._WorkerDied),
            pytest.raises(reentry._WorkerDied),
        ):
            await student.run(first, _Model(student.factory))
        assert await student.reserve(first) == "active"
        await student.run(second, _Model(student.factory))

        await student.run(first, _Model(student.factory), job_try=2)

        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_a_copy_that_died_before_the_release_still_returns_it(
        self, student: _Student
    ) -> None:
        """The copy is delivered, the reserve is not back: the re-entry's turn."""
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "safety")
        await student.run(second, _Model(student.factory))
        with (
            patch.object(
                funds.LedgerFundsPort,
                "release_remainder",
                side_effect=reentry._WorkerDied,
            ),
            pytest.raises(reentry._WorkerDied),
        ):
            await student.run(first, _Model(student.factory), job_try=2)
        assert (await student.row(first)).status == "delivered"
        assert await student.reserve(first) == "active"

        await student.run(first, _Model(student.factory), job_try=3)

        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_another_work_held_for_units_is_reviewed_for_pay(
        self, student: _Student
    ) -> None:
        router = _Model(student.factory)
        first, second = await student.sends(), await student.sends()
        for sent, raw in ((first, _UTF8_LF), (second, _CHANGED)):
            await student.run(sent, router, raw=raw)
        await _tops_up(student)
        for sent, raw in ((first, _UTF8_LF), (second, _CHANGED)):
            await student.run(await student.continued(sent), router, raw=raw)

        assert await student.reserve(first) == "settled"
        assert await student.reserve(second) == "settled"
        await student.nothing_is_held()


class TestStagesBehindIt:
    @pytest.mark.parametrize("stage", ["attempt_classifier", "review_explanation"])
    async def test_the_same_work_reviewed_meanwhile_returns_the_reserve(
        self, student: _Student, stage: str
    ) -> None:
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, stage)
        await student.run(second, _Model(student.factory))
        assert await student.reserve(second) == "settled"

        await student.run(first, _Model(student.factory), job_try=2)

        row = await student.row(first)
        assert row.status == "delivered"
        assert DEDUP_RECEIPT_KEY not in (row.attempt_receipt or {}), "its own review"
        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_nothing_reviewed_meanwhile_is_charged(
        self, student: _Student
    ) -> None:
        await _tops_up(student)
        first = await student.sends()
        await student.dies_in(first, "attempt_classifier")

        await student.run(first, _Model(student.factory), job_try=2)

        assert await student.reserve(first) == "settled"

    async def test_the_result_was_stored_before_the_worker_died(
        self, student: _Student
    ) -> None:
        """Not an attempt yet (``reviewing``), so the second work paid."""
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        with (
            patch(_RUNNER + "_deliver_and_settle", side_effect=reentry._WorkerDied),
            pytest.raises(reentry._WorkerDied),
        ):
            await student.run(first, _Model(student.factory))
        assert (await student.row(first)).status == "reviewing"
        await student.run(second, _Model(student.factory))
        assert await student.reserve(second) == "settled"

        await student.run(first, _Model(student.factory), job_try=2)

        assert (await student.row(first)).status == "delivered"
        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_it_died_again_before_the_reserve_went_back(
        self, student: _Student
    ) -> None:
        """What was decided is kept with the review: the re-entry does not charge."""
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "attempt_classifier")
        await student.run(second, _Model(student.factory))
        with (
            patch.object(
                funds.LedgerFundsPort,
                "release_remainder",
                side_effect=reentry._WorkerDied,
            ),
            pytest.raises(reentry._WorkerDied),
        ):
            await student.run(first, _Model(student.factory), job_try=2)
        row = await student.row(first)
        assert row.status == "delivered"
        assert (row.attempt_receipt or {})[PAID_ELSEWHERE_RECEIPT_KEY] == str(second[0])

        await student.run(first, _Model(student.factory), job_try=3)

        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_ended_by_a_stage_it_is_not_charged_either(
        self, student: _Student
    ) -> None:
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "attempt_classifier")
        await student.run(second, _Model(student.factory))
        off_task = _Model(student.factory)
        off_task.content["attempt_classifier"] = (
            '{"verdict": "mismatch", "confidence": 0.99, "reason": "Another task."}'
        )

        await student.run(first, off_task, job_try=2)

        assert (await student.row(first)).status == "mismatch"
        assert await student.reserve(first) == "released"
        await student.nothing_is_held()

    async def test_a_reply_that_waits_is_a_paid_review(self, student: _Student) -> None:
        """The student answered the other review: this one is to answer them."""
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "attempt_classifier")
        await student.run(second, _Model(student.factory))
        async with student.factory() as session:
            await a_stored_comment(
                session, await student.row(second), item_id="c1", body=_BENIGN, minute=0
            )
            await session.commit()

        router = _ScreeningRouter(student.factory, _answer_for)
        await student.run(first, router, job_try=2)

        assert (await student.row(first)).status == "delivered"
        assert await student.reserve(first) == "settled"
        await student.nothing_is_held()

    async def test_a_new_version_of_the_task_is_a_paid_review(
        self, student: _Student
    ) -> None:
        await _tops_up(student)
        first, second = await student.sends(), await student.sends()
        await student.dies_in(first, "attempt_classifier")
        await student.run(second, _Model(student.factory))
        async with student.factory() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == second[0])
                .values(task_version="another version")
            )
            await session.commit()

        await student.run(first, _Model(student.factory), job_try=2)

        assert await student.reserve(first) == "settled"
        await student.nothing_is_held()
