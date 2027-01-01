"""The same work: the doors decide it, the run carries it out, on a database.

The price of the same work sent again is 0 because its earlier review is given
again. The run used to decide that anew, by the state of its own minute — a
reply come meanwhile, another language, another list of criteria — and a work
taken at 0 was then reviewed in full for nothing. The doors now write whose
review the work is given (``homework_submissions.copy_of_submission_id``), and
the run gives that review: nothing searched, nothing compared, no model.

* between the price and the start: a reply, a language, the author's edits,
  another evaluator — the copy, with nothing charged;
* the replies the copy did not read wait for the next submission, priced with
  them;
* no attempt named — the author pays, the partner's API — and the run searches,
  as it did;
* a promise that cannot be kept ends the submission, and C = 0 without one is a
  defect: neither is a free review.

The doors are the real routes, the journal is the real one, the run is the ARQ
task with the router doubled. A project: ``test_billing_same_project_db.py``.

Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_student
from course_supporter.api.tasks import arq_process_homework
from course_supporter.auth.context import StudentContext
from course_supporter.billing import funds
from course_supporter.billing.held import price_of_held
from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.call_outcome import FundsDecision
from course_supporter.funds_port import SubmissionOutcome
from course_supporter.homework import attempt_dedup, attempt_ledger
from course_supporter.homework.criteria_form import criteria_to_document
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    DocumentSummary,
    HomeworkSubmission,
    Job,
    RemarkComment,
    Student,
    StudentEnrollment,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests.integration.test_attempt_dedup_db import _NoModelRouter
from tests.integration.test_billing_charging_db import (
    balance,
    call,
    reservations,
    sums,
)
from tests.integration.test_billing_quotes_routes_db import (
    World,
    _charging_on,  # noqa: F401 - the fixture: charging on, test mode off
    _client,
    buy,
    course_rule,
    signed_in,  # noqa: F401 - the fixture: the student's and the author's session
    world,  # noqa: F401 - the fixture: a course, its tasks and a student
)
from tests.integration.test_billing_shown_price_cap_db import (
    WORK,
    _a_submission,
    _context,
    _first_attempt,
    _job_of,
    _list_in_force,
    _run_out_of_test_mode,  # noqa: F401 - the fixture: the run is charged
    _shown,
    _spend,
    _stored,
    _taken,
    _walk,
    dear,  # noqa: F401 - the fixture: the fact is above any price
    storage,  # noqa: F401 - the fixture: the storage and the queue of the doors
)
from tests.integration.test_reply_screen_e2e_db import (
    _BENIGN,
    _answer_for,
    _ScreeningRouter,
)
from tests.integration.test_student_note_doors_db import _ANSWERS, _published_test
from tests.integration.test_text_review_e2e_db import (
    _CRITERIA,
    _ctx,
    _shipped,
    _webhook,
)

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]

FREE_REACHED_FUNDS = "billing_free_review_reached_funds"


@dataclass(frozen=True)
class Reviewed:
    """``WORK`` sent once, paid for and reviewed; ready to be sent again."""

    world: World
    sessions: Sessions
    in_force: CriteriaInForce
    first: uuid.UUID
    tmp_path: Path

    async def walk(self, submission_id: uuid.UUID, router: Any = None) -> Any:
        """The submission's run; without ``router`` — it may ask no model."""
        return await _walk(
            self.sessions,
            self.in_force,
            self.tmp_path,
            submission_id,
            router=_NoModelRouter() if router is None else router,  # type: ignore[arg-type]
        )

    async def is_the_free_copy(self, submission_id: uuid.UUID, stored: Any) -> None:
        """The first attempt's review, nothing reserved and nothing charged."""
        source = await _stored(self.sessions, self.first)
        assert stored.status == "completed"
        assert stored.price_cap_units == 0
        assert stored.review_result == {
            **source.review_result,
            "unchanged_from_attempt": source.attempt_no,
            "replies": [],
        }
        assert stored.score == source.score
        assert stored.attempt_receipt["dedup_of"] == source.attempt_no
        key = str(submission_id)
        assert not await reservations(self.sessions, ActionKind.REVIEW, key)
        assert not await sums(self.sessions, ActionKind.REVIEW, key)


@pytest.fixture()
async def reviewed(
    session_factory: Sessions,
    world: World,  # noqa: F811
    storage: AsyncMock,  # noqa: F811
    dear: None,  # noqa: F811
    tmp_path: Path,
) -> Reviewed:
    in_force = await _list_in_force(session_factory, world)
    first = await _first_attempt(session_factory, world, in_force, tmp_path)
    return Reviewed(world, session_factory, in_force, first, tmp_path)


# ── Between the price and the start ───────────────────────────────────


async def test_a_reply_sent_while_the_file_is_stored_waits_for_the_next_work(
    reviewed: Reviewed,
    storage: AsyncMock,  # noqa: F811
) -> None:
    """The doors counted 0; the reply came while the file was on its way to the
    storage. The run gives the copy and asks no model, the screen of the replies
    included; the reply waits, and the next submission is priced with it."""
    store = storage.upload_smart.side_effect

    async def stored_while_the_student_replies(**kwargs: Any) -> tuple[str, int]:
        async with _client() as client:
            replied = await client.post(
                f"/api/v1/portal/submissions/{reviewed.first}/comments",
                json={"item_id": "c1", "body": _BENIGN},
            )
        assert replied.status_code == 201, replied.text
        kept: tuple[str, int] = await store(**kwargs)
        return kept

    before = await balance(reviewed.sessions, reviewed.world.student)
    storage.upload_smart.side_effect = stored_while_the_student_replies
    again = await _taken(reviewed.world, shown=0)
    storage.upload_smart.side_effect = store

    await reviewed.is_the_free_copy(again, await reviewed.walk(again))
    assert await balance(reviewed.sessions, reviewed.world.student) == before
    reply = await _the_reply(reviewed)
    assert (reply.answered_in_submission_id, reply.topic) == (None, None)

    # The next submission of the same work is a review with the reply, paid.
    shown = await _shown(reviewed.world)
    assert shown > 0
    third = await _taken(reviewed.world, shown=shown)
    taken = await _stored(reviewed.sessions, third)
    assert (taken.price_cap_units, taken.copy_of_submission_id) == (shown, None)
    answered = await reviewed.walk(
        third, _ScreeningRouter(reviewed.sessions, _answer_for)
    )
    assert answered.review_result.get("unchanged_from_attempt") is None
    assert [reply["said"] for reply in answered.review_result["replies"]] == [_BENIGN]
    moved = await sums(reviewed.sessions, ActionKind.REVIEW, str(third))
    assert moved[MovementKind.DEBIT.value] == shown
    assert (await _the_reply(reviewed)).answered_in_submission_id == third


async def test_a_language_changed_by_a_free_test_leaves_the_copy_in_its_own(
    reviewed: Reviewed,
) -> None:
    """The work names no language; while it waits in the queue, a test sent in
    another one makes that the student's."""
    async with reviewed.sessions() as session:
        course = await session.get(CourseNode, reviewed.world.course_id)
        assert course is not None
        test = await _published_test(session, course)
        session.add(
            DocumentSummary(
                authored_document_id=test.id,
                course_root_id=course.id,
                title="Тест",
                status="ready",
            )
        )
        await session.commit()
    again = await _taken(reviewed.world, shown=0)
    async with _client() as client:
        sent = await client.post(
            f"/api/v1/portal/tasks/{test.id}/test-submissions",
            json={"answers": _ANSWERS, "response_language": "eng"},
        )
    assert sent.status_code == 202, sent.text
    async with reviewed.sessions() as session:
        student = await session.get(Student, reviewed.world.student_id)
        assert student is not None
        assert student.preferred_language == "eng"

    copy = await reviewed.walk(again)

    await reviewed.is_the_free_copy(again, copy)
    assert copy.review_result["language"] == "ukr"


async def test_five_of_the_same_work_at_once_are_five_copies(
    reviewed: Reviewed,
) -> None:
    taken = await asyncio.gather(*(_taken(reviewed.world, shown=0) for _ in range(5)))
    before = await balance(reviewed.sessions, reviewed.world.student)

    # One set of doubles over the five: patches entered by five tasks would be
    # taken off out of order.
    router = _NoModelRouter()
    port = funds.LedgerFundsPort(reviewed.sessions)
    runner = "course_supporter.homework.path_runner"
    jobs = [await _job_of(reviewed.sessions, submission) for submission in taken]
    with (
        patch(f"{runner}.get_path_config", return_value=_shipped()),
        patch(f"{runner}.build_funds_port", return_value=port),
        patch("course_supporter.homework.webhook.deliver_webhook", new=_webhook()),
    ):
        folders = [reviewed.tmp_path / str(n) for n in range(5)]
        for folder in folders:
            folder.mkdir()
        await asyncio.gather(
            *(
                arq_process_homework(
                    _ctx(reviewed.sessions, router, folder),  # type: ignore[arg-type]
                    str(job),
                    str(submission),
                )
                for job, submission, folder in zip(jobs, taken, folders, strict=True)
            )
        )

    assert len(set(taken)) == 5
    for submission in taken:
        stored = await _stored(reviewed.sessions, submission)
        await reviewed.is_the_free_copy(submission, stored)
    assert await balance(reviewed.sessions, reviewed.world.student) == before


async def _another_list(reviewed: Reviewed, _: pytest.MonkeyPatch) -> None:
    async with reviewed.sessions() as session:
        task = await session.get(AuthoredDocument, reviewed.world.task_id)
        assert task is not None
        assert task.content_hash is not None
        await TaskCriteriaOverrideRepository(session).replace(
            authored_document_id=task.id,
            source_content_hash=task.content_hash,
            source_task_type="task",
            criteria=criteria_to_document(_CRITERIA[:2]),
        )
        await session.commit()


async def _another_text(reviewed: Reviewed, _: pytest.MonkeyPatch) -> None:
    async with reviewed.sessions() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == reviewed.world.task_id)
            .values(content_hash="e" * 64)
        )
        await session.commit()


async def _another_evaluator(_: Reviewed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attempt_dedup, "evaluator_version", lambda *a: "ev1:newer")


async def _a_change_of_everything(
    reviewed: Reviewed, monkeypatch: pytest.MonkeyPatch
) -> None:
    for change in (_another_list, _another_text, _another_evaluator):
        await change(reviewed, monkeypatch)


@pytest.mark.parametrize(
    "change",
    [_another_list, _another_text, _another_evaluator, _a_change_of_everything],
    ids=lambda change: change.__name__.removeprefix("_"),
)
async def test_what_changes_before_the_start_does_not_change_the_promise(
    reviewed: Reviewed,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Reviewed, pytest.MonkeyPatch], Awaitable[None]],
) -> None:
    again = await _taken(reviewed.world, shown=0)
    await change(reviewed, monkeypatch)

    await reviewed.is_the_free_copy(again, await reviewed.walk(again))


async def test_the_remarks_of_such_a_copy_take_replies(
    reviewed: Reviewed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remarks of a copy are the rows of the attempt it repeats — the one
    the doors named, though the work is now read against another version."""
    again = await _taken(reviewed.world, shown=0)
    await _another_text(reviewed, monkeypatch)
    copy = await reviewed.walk(again)
    source = await _stored(reviewed.sessions, reviewed.first)
    assert copy.task_version != source.task_version

    async with _client() as client:
        replied = await client.post(
            f"/api/v1/portal/submissions/{again}/comments",
            json={"item_id": "c1", "body": _BENIGN},
        )

    assert replied.status_code == 201, replied.text


# ── Whose review, and for whom ────────────────────────────────────────


async def test_the_copy_is_of_the_attempt_the_doors_named(
    reviewed: Reviewed,
) -> None:
    """Two works in flight together get the same number (the ledger's known
    limit), so the number alone could give the review of another work."""
    other_work = b"def solve(n):\n    return n * 2  # another work\n"
    other = await _taken(reviewed.world, data=other_work)
    async with reviewed.sessions() as session:
        source = await session.get(HomeworkSubmission, reviewed.first)
        assert source is not None
        assert source.review_result is not None
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == other)
            .values(
                status="completed",
                attempt_no=source.attempt_no,
                task_version=source.task_version,
                fingerprint="b" * 64,
                attempt_receipt=source.attempt_receipt,
                review_result={**source.review_result, "greeting": "Чужа робота."},
                score=1,
                created_at=datetime.now(UTC) - timedelta(minutes=30),
            )
        )
        await session.commit()

    again = await _taken(reviewed.world, shown=0)

    stored = await _stored(reviewed.sessions, again)
    assert stored.copy_of_submission_id == reviewed.first
    await reviewed.is_the_free_copy(again, await reviewed.walk(again))


async def test_a_student_without_units_is_given_the_copy(reviewed: Reviewed) -> None:
    left = await balance(reviewed.sessions, reviewed.world.student)
    await _spend(reviewed.sessions, reviewed.world.student, left.available)

    again = await _taken(reviewed.world, shown=0)

    await reviewed.is_the_free_copy(again, await reviewed.walk(again))
    assert (await balance(reviewed.sessions, reviewed.world.student)).available == 0


async def test_a_ledger_that_wrote_nothing_does_not_take_the_copy_back(
    reviewed: Reviewed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of an attempt may fail and never stops a review: the search
    then has no fingerprint, and the promise needs none."""
    again = await _taken(reviewed.world, shown=0)
    monkeypatch.setattr(
        attempt_ledger, "_record", AsyncMock(side_effect=RuntimeError("no record"))
    )

    copy = await reviewed.walk(again)

    assert (copy.attempt_no, copy.fingerprint) == (None, None)
    await reviewed.is_the_free_copy(again, copy)


async def test_another_student_and_another_work_have_the_usual_price(
    reviewed: Reviewed,
) -> None:
    assert await _shown(reviewed.world, WORK + b"\nprint(solve(2))\n") > 0
    async with reviewed.sessions() as session:
        other = Student(
            tenant_id=reviewed.world.tenant_id, external_id=f"o-{uuid.uuid4().hex[:8]}"
        )
        session.add(other)
        await session.flush()
        session.add(
            StudentEnrollment(
                student_id=other.id, course_node_id=reviewed.world.course_id
            )
        )
        await session.commit()
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=other.id,
        tenant_id=reviewed.world.tenant_id,
        login="o",
        display_name=None,
    )

    assert await _shown(reviewed.world) > 0


async def test_a_run_again_after_the_copy_makes_no_second_one(
    reviewed: Reviewed,
) -> None:
    """The worker died between the commit of the copy and the delivery."""
    again = await _taken(reviewed.world, shown=0)
    finish = "course_supporter.homework.path_runner._deliver_and_settle"
    with (
        patch(finish, side_effect=asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        await reviewed.walk(again)
    died = await _stored(reviewed.sessions, again)
    assert died.status == "reviewing"
    async with reviewed.sessions() as session:
        # What the second run would copy, if it copied: another text.
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == reviewed.first)
            .values(score=1)
        )
        await session.execute(
            update(Job).where(Job.subject_id == again).values(status="queued")
        )
        await session.commit()

    finished = await reviewed.walk(again)

    assert finished.status == "completed"
    assert finished.review_markdown == died.review_markdown
    assert finished.score == died.score != 1
    assert finished.attempt_receipt == died.attempt_receipt


# ── No attempt named: the run searches, as it did ─────────────────────


async def test_the_author_pays_and_the_run_finds_the_copy_itself(
    reviewed: Reviewed,
) -> None:
    await course_rule(reviewed.sessions, reviewed.world)

    again = await _taken(reviewed.world)
    copy = await reviewed.walk(again)

    assert (copy.price_cap_units, copy.copy_of_submission_id) == (None, None)
    assert copy.attempt_receipt["dedup_of"] == 1


async def test_the_author_pays_and_a_reply_makes_it_a_full_review(
    reviewed: Reviewed,
) -> None:
    """What the run finds decides, as before: no number is written, so a reply
    come before the start is read and the author pays for its answer."""
    await course_rule(reviewed.sessions, reviewed.world)
    await buy(reviewed.sessions, reviewed.world.author, 2_000)
    again = await _taken(reviewed.world)
    async with reviewed.sessions() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == again)
            .values(status="failed")
        )
        await session.commit()
    async with _client() as client:
        replied = await client.post(
            f"/api/v1/portal/submissions/{reviewed.first}/comments",
            json={"item_id": "c1", "body": _BENIGN},
        )
    assert replied.status_code == 201, replied.text
    async with reviewed.sessions() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == again)
            .values(status="received")
        )
        await session.commit()

    answered = await reviewed.walk(
        again, _ScreeningRouter(reviewed.sessions, _answer_for)
    )

    assert answered.review_result.get("unchanged_from_attempt") is None
    moved = await sums(reviewed.sessions, ActionKind.REVIEW, str(again))
    assert moved[MovementKind.DEBIT.value] > 0


# ── A promise that cannot be kept, and a 0 without one ────────────────


async def test_a_promised_review_that_is_gone_ends_the_submission(
    reviewed: Reviewed,
) -> None:
    """Not a free review and not a charge above the 0 shown: the submission
    fails, and the student may send the work again at the price of that hour."""
    again = await _taken(reviewed.world, shown=0)
    async with reviewed.sessions() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == reviewed.first)
            .values(review_result={"language": "ukr", "schema_version": 99})
        )
        await session.commit()
    before = await balance(reviewed.sessions, reviewed.world.student)

    router = _NoModelRouter()
    await reviewed.walk(again, router)

    assert router.calls == []
    assert (await _stored(reviewed.sessions, again)).status == "failed"
    assert not await reservations(reviewed.sessions, ActionKind.REVIEW, str(again))
    assert await balance(reviewed.sessions, reviewed.world.student) == before
    assert await _shown(reviewed.world) > 0


async def test_a_zero_without_an_attempt_is_no_free_review(
    session_factory: Sessions,
    world: World,  # noqa: F811
) -> None:
    """Such a row is a defect: an ERROR, the usual threshold, the usual reserve
    and the usual charge; held, it waits for the usual price."""
    submission_id = await _a_submission(session_factory, world, price_cap_units=0)
    context = _context(world, submission_id, AssignmentType.TASK, Decimal("0.05"))
    port = funds.LedgerFundsPort(session_factory)
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world.task_id)
        held = await session.get(HomeworkSubmission, submission_id)
        assert task is not None
        assert held is not None
        assert await price_of_held(session, held, task) > 0

    with capture_logs() as logs:
        without_units = await port.check_and_reserve(context, 1.0)
        await buy(session_factory, world.student, 500)
        with_units = await port.check_and_reserve(context, 1.0)
    await call(session_factory, await _job_of(session_factory, submission_id), "0.04")
    await port.release_remainder(context, SubmissionOutcome.COMPLETED)

    assert without_units.decision is FundsDecision.REFUSED
    assert with_units.decision is FundsDecision.ALLOWED
    said = [entry for entry in logs if entry["event"] == FREE_REACHED_FUNDS]
    assert [(e["log_level"], e["submission_id"]) for e in said] == [
        ("error", str(submission_id))
    ] * 2
    moved = await sums(session_factory, ActionKind.REVIEW, str(submission_id))
    assert moved[MovementKind.RESERVE.value] == 90
    assert moved[MovementKind.DEBIT.value] == 36
    assert MovementKind.PLATFORM_COVERED.value not in moved


async def _the_reply(reviewed: Reviewed) -> RemarkComment:
    """The student's one reply to the first review."""
    async with reviewed.sessions() as session:
        return (
            await session.scalars(
                select(RemarkComment).where(
                    RemarkComment.submission_id == reviewed.first,
                    RemarkComment.author == "student",
                )
            )
        ).one()
