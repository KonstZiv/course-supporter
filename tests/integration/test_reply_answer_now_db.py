"""The Mentor's answer to a reply at once, end to end (M-74).

The button over HTTP, the job by its real queue body, the checks before and
after it by the walks of the submission path — on a real database. No model is
called: the router and the topic port are doubles. What is pinned:

* the whole road: a question, its answer in the same thread, and the next
  submission, whose check answers it no second time; the same work again is the
  free copy, unless the Mentor owned that a remark was wrong — then it is a new
  check and the evaluation reads the objection;
* one answer to a reply whatever happens at once: two presses, a new submission
  sent meanwhile, a worker killed at any point, a run repeated by the queue;
* who may press, and what the answering model is never shown.

The money is ``test_reply_answer_now_money_db.py``. Run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.config import get_settings
from course_supporter.homework import reply_answering
from course_supporter.homework.path_config import (
    REPLY_ANSWER_SAFETY_ACTION,
    REPLY_ANSWER_STAGE,
    REPLY_SAFETY_ACTION,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION_WITH_REPLIES,
    REVIEW_EXPLANATION_WITH_REPLIES,
)
from course_supporter.jobs import JobType
from course_supporter.remark_kinds import WORK_ITEM_ID, CommentTopic
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import (
    HomeworkSubmission,
    Job,
    RemarkComment,
    SubmissionCriterionVerdict,
    Tenant,
)
from course_supporter.storage.reply_answer_jobs import (
    LOST_ACTIVE_AFTER,
    LOST_QUEUED_AFTER,
    LOST_UNSENT_AFTER,
)
from tests._helpers.answer_now import (
    AnswerWorld,
    AtOnceRouter,
    Killed,
    answer_text,
    comments_of,
    door,
    make_answer_world,
    signed_in_as,
)
from tests.integration.test_attempt_dedup_db import (
    _CHANGED,
    _UTF8_LF,
    _NoModelRouter,
)
from tests.integration.test_reply_answers_e2e_db import (
    _BESIDE,
    _HOSTILE,
    _RepliesRouter,
)

pytestmark = pytest.mark.requires_db

_QUESTION = "Чому c3 не виконано? Докстрінг у рядку 1 є."
_OBJECTION = "Це помилка: перевірка від'ємного n стоїть у рядку 7."


@pytest.fixture()
def answers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "reply_answers_enabled", True)


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> Any:
    async with make_answer_world(session_factory, tmp_path) as made:
        yield made


@pytest.fixture()
async def client(world: AnswerWorld) -> Any:
    async with door(world) as http:
        yield http


async def _answers_of(world: AnswerWorld, reply_id: uuid.UUID) -> list[RemarkComment]:
    async with world.sessions() as session:
        return list(
            await session.scalars(
                select(RemarkComment).where(RemarkComment.parent_id == reply_id)
            )
        )


async def _verdicts_count(world: AnswerWorld, submission_id: uuid.UUID) -> int:
    async with world.sessions() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(SubmissionCriterionVerdict)
                .where(SubmissionCriterionVerdict.submission_id == submission_id)
            )
            or 0
        )


async def _row(world: AnswerWorld, submission_id: uuid.UUID) -> HomeworkSubmission:
    async with world.sessions() as session:
        row = await session.get(HomeworkSubmission, submission_id)
    assert row is not None
    return row


def _asked(checks: _RepliesRouter) -> list[str]:
    """The words of the replies the explanation of a check was to answer."""
    told = checks.rendered[REVIEW_EXPLANATION_WITH_REPLIES]["replies"]
    said = {
        entry["id"]: entry["text"]
        for thread in told["threads"]
        for entry in thread["entries"]
    }
    return [said[reply["id"]] for reply in told["to_answer"]]


async def _age(world: AnswerWorld, job_id: uuid.UUID, by: timedelta) -> None:
    """The job as it looks ``by`` later: nobody has touched it since."""
    async with world.sessions() as session:
        await session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(queued_at=Job.queued_at - by, started_at=Job.started_at - by)
        )
        await session.commit()


# ── The whole road ──────────────────────────────────────────────────────────


@pytest.mark.usefixtures("answers_on")
class TestTheWholeRoad:
    async def test_a_question_is_answered_in_its_thread_and_not_again(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        before = await _row(world, first)
        reply = await world.reply(client, first, "c3", _QUESTION)
        assert await world.state(client, first, reply) == "none"

        pressed = await world.press(client, first, reply)
        assert (pressed.status_code, pressed.json()) == (
            202,
            {"answer_state": "answering"},
        )
        assert await world.state(client, first, reply) == "answering"

        router = AtOnceRouter(world.sessions)
        await world.run(world.sent[-1], router)

        read = await world.threads(client, first)
        question, answer = comments_of(read)
        assert question["answer_state"] == "answered"
        assert question["answered_in_submission_id"] == str(first)
        assert (answer["author"], answer["kind"], answer["answer_state"]) == (
            "mentor",
            "answer",
            None,
        )
        assert answer["parent_id"] == str(reply)
        assert answer["submission_id"] == str(first)
        # Opened by the code with how the reply was understood, as in a check.
        assert answer["body"] == f"Я зрозумів це як питання. {answer_text()}"
        assert router.calls == [REPLY_ANSWER_SAFETY_ACTION, REPLY_ANSWER_STAGE]
        # The work, the remark and the question are what the model read.
        assert "def solve(n):" in router.read[REPLY_ANSWER_STAGE]
        assert _QUESTION in router.read[REPLY_ANSWER_STAGE]

        again = await world.press(client, first, reply)
        assert (again.status_code, again.json()) == (
            200,
            {"answer_state": "answered"},
        )
        assert len(world.sent) == 1

        # Score, verdicts and the review itself are as they were.
        after = await _row(world, first)
        assert (after.score, after.status, after.review_result) == (
            before.score,
            before.status,
            before.review_result,
        )

        checks = _RepliesRouter(world.sessions)
        second = await world.review(_CHANGED, router=checks)
        assert (await _row(world, second)).status == "delivered"
        assert REVIEW_EXPLANATION_WITH_REPLIES not in checks.calls
        assert len(await _answers_of(world, reply)) == 1

    async def test_the_next_check_reads_it_in_the_conversation(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        await world.reply(client, first, "c3", _OBJECTION, kind="objection")

        checks = _RepliesRouter(world.sessions)
        await world.review(_CHANGED, router=checks)

        told = checks.read[REVIEW_EXPLANATION_WITH_REPLIES]
        assert _QUESTION in told and answer_text() in told
        assert _asked(checks) == [_OBJECTION]
        assert len(await _answers_of(world, reply)) == 1

    async def test_the_same_work_again_is_the_free_copy(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))

        nobody = _NoModelRouter()
        second = await world.review(_UTF8_LF, router=nobody)

        assert nobody.calls == []
        assert (await _row(world, second)).status == "delivered"
        assert await _verdicts_count(world, second) == 0

        # The copy is a review as well: a question to it is answered at once,
        # from the verdicts of the attempt it repeats.
        more = await world.reply(client, second, "c3", _QUESTION)
        assert (await world.press(client, second, more)).status_code == 202
        router = AtOnceRouter(world.sessions)
        await world.run(world.sent[-1], router)
        assert await world.state(client, second, more) == "answered"
        assert router.rendered[REPLY_ANSWER_STAGE]["remark"] is not None

    async def test_a_wrong_remark_owned_makes_the_same_work_a_new_check(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c2", _OBJECTION, kind="objection")
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions, wrong=True))
        [answer] = await _answers_of(world, reply)
        assert answer.remark_was_wrong is True

        checks = _RepliesRouter(world.sessions)
        second = await world.review(_UTF8_LF, router=checks)

        assert CRITERIA_EVALUATION_WITH_REPLIES in checks.calls
        assert _OBJECTION in checks.read[CRITERIA_EVALUATION_WITH_REPLIES]
        assert await _verdicts_count(world, second) > 0
        # Answered already: read by the evaluation, not answered again.
        assert REPLY_SAFETY_ACTION not in checks.calls
        assert len(await _answers_of(world, reply)) == 1

        # That check settled the objection: the same work again is a copy.
        nobody = _NoModelRouter()
        await world.review(_UTF8_LF, router=nobody)
        assert nobody.calls == []

    async def test_a_question_about_the_work_as_a_whole(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, WORK_ITEM_ID, "Що покращити далі?")
        waiting = await world.reply(client, first, WORK_ITEM_ID, "А що з тестами?")
        await world.press(client, first, reply)
        router = AtOnceRouter(world.sessions, wrong=True)
        await world.run(world.sent[-1], router)

        rendered = router.rendered[REPLY_ANSWER_STAGE]
        assert rendered["remark"] is None and rendered["review"] is not None
        [answer] = await _answers_of(world, reply)
        assert answer.remark_was_wrong is False, "no remark can be wrong here"
        read = await world.threads(client, first)
        assert [t["item_id"] for t in read["threads"]] == [WORK_ITEM_ID]

        # A full check neither reads nor answers a question about the work.
        nobody = _NoModelRouter()
        await world.review(_UTF8_LF, router=nobody)
        assert nobody.calls == []
        checks = _RepliesRouter(world.sessions)
        await world.review(_CHANGED, router=checks)
        assert REVIEW_EXPLANATION_WITH_REPLIES not in checks.calls
        assert all("А що з тестами?" not in text for text in checks.read.values())
        assert await _answers_of(world, waiting) == []

    async def test_a_review_of_full_marks_takes_a_question_about_the_work(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF, router=world.all_met_router())
        assert (await _row(world, first)).score == 100
        button = (await world.threads(client, first))["answer_now"]
        assert button["available"] is True

        reply = await world.reply(client, first, WORK_ITEM_ID, "Що вчити далі?")
        assert (await world.press(client, first, reply)).status_code == 202
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        assert await world.state(client, first, reply) == "answered"


# ── At the same time ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("answers_on")
class TestOneAnswerToAReply:
    async def test_two_presses_start_one_answer(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)

        pressed = await asyncio.gather(
            *(world.press(client, first, reply) for _ in range(4))
        )

        assert [p.status_code for p in pressed] == [202] * 4
        assert len(world.sent) == 1
        assert len(await world.jobs(reply)) == 1

    async def test_a_submission_sent_while_the_answer_is_made(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        other = await world.reply(client, first, "c2", _OBJECTION, kind="objection")
        await world.press(client, first, reply)
        checks = _RepliesRouter(world.sessions)

        async def _a_whole_check() -> None:
            await world.review(_CHANGED, router=checks)

        await world.run(
            world.sent[-1], AtOnceRouter(world.sessions, meanwhile=_a_whole_check)
        )

        assert _asked(checks) == [_OBJECTION]
        [answer] = await _answers_of(world, reply)
        assert answer.submission_id == first
        assert len(await _answers_of(world, other)) == 1

    async def test_a_check_begun_before_the_press_is_committed(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The check waits for the press at the lock of the review's replies."""
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.reply(client, first, "c2", _OBJECTION, kind="objection")
        in_the_middle, go_on = asyncio.Event(), asyncio.Event()
        create = JobRepository.create

        async def _slow(self: JobRepository, **kwargs: Any) -> Job:
            if kwargs["job_type"] is JobType.REPLY_ANSWER:
                in_the_middle.set()
                await go_on.wait()
            return await create(self, **kwargs)

        checks = _RepliesRouter(world.sessions)
        with patch.object(JobRepository, "create", _slow):
            press = asyncio.create_task(world.press(client, first, reply))
            await asyncio.wait_for(in_the_middle.wait(), 10)
            check = asyncio.create_task(world.review(_CHANGED, router=checks))
            await asyncio.sleep(1)
            waited = not checks.screened and not check.done()
            go_on.set()
            pressed, _ = await asyncio.gather(press, check)

        assert waited, "the check went on beside the press"
        assert pressed.status_code == 202
        assert _asked(checks) == [_OBJECTION]
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        [answer] = await _answers_of(world, reply)
        assert answer.submission_id == first

    async def test_a_press_after_the_new_submission_is_refused(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.submit()

        pressed = await world.press(client, first, reply)

        assert pressed.status_code == 422
        assert pressed.json()["detail"]["code"] == "not_latest_review"
        assert world.sent == []
        button = (await world.threads(client, first))["answer_now"]
        assert button["available"] is False

    async def test_a_check_takes_the_reply_of_a_lost_job(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The job hung past its limit, the check answered, the job came back."""
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        job_id, _ = world.sent[-1]

        async def _long_after() -> None:
            await _age(world, job_id, LOST_ACTIVE_AFTER)
            await world.review(_CHANGED, router=_RepliesRouter(world.sessions))

        await world.run(
            world.sent[-1], AtOnceRouter(world.sessions, meanwhile=_long_after)
        )

        [answer] = await _answers_of(world, reply)
        assert answer.submission_id != first
        assert (await world.job(job_id)).status == "failed"


# ── A worker killed ─────────────────────────────────────────────────────────


@pytest.mark.usefixtures("answers_on")
class TestAKilledWorker:
    """Wherever it was killed: ``failed``, and the button works again."""

    async def _asked_again(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        first: uuid.UUID,
        reply: uuid.UUID,
    ) -> None:
        assert await world.state(client, first, reply) == "failed"
        assert (await world.press(client, first, reply)).status_code == 202
        [old, new] = await world.jobs(reply)
        assert (old.status, new.status) == ("failed", "queued")
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        assert await world.state(client, first, reply) == "answered"
        assert len(await _answers_of(world, reply)) == 1

    @pytest.mark.parametrize("at", [REPLY_ANSWER_SAFETY_ACTION, REPLY_ANSWER_STAGE])
    async def test_while_a_model_answers(
        self, world: AnswerWorld, client: AsyncClient, at: str
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        with pytest.raises(Killed):
            await world.run(world.sent[-1], AtOnceRouter(world.sessions, killed_at=at))
        # Nobody knows yet: the job may be at work.
        assert await world.state(client, first, reply) == "answering"
        await _age(world, world.sent[-1][0], LOST_ACTIVE_AFTER)
        await self._asked_again(world, client, first, reply)

    async def test_before_the_answer_is_committed(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        keep = reply_answering._keep

        async def _killed(*args: Any, **kwargs: Any) -> None:
            await keep(*args, **kwargs)
            raise Killed

        with (
            patch.object(reply_answering, "_keep", _killed),
            pytest.raises(Killed),
        ):
            await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        assert await _answers_of(world, reply) == []
        await _age(world, world.sent[-1][0], LOST_ACTIVE_AFTER)
        await self._asked_again(world, client, first, reply)

    async def test_after_the_answer_is_committed(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        with (
            patch.object(reply_answering.logger, "info", side_effect=Killed),
            pytest.raises(Killed),
        ):
            await world.run(world.sent[-1], AtOnceRouter(world.sessions))

        assert await world.state(client, first, reply) == "answered"
        assert (await world.press(client, first, reply)).status_code == 200
        # The queue runs it again: nothing is asked, nothing is written.
        nobody = _NoModelRouter()
        await world.run(world.sent[-1], nobody)
        assert nobody.calls == []
        assert len(await _answers_of(world, reply)) == 1

    async def test_before_the_job_reached_the_queue(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The API was killed between its commit and the queue."""
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        world.queue_fails_with = Killed()
        # The web framework hands it on in a group.
        with pytest.raises((Killed, BaseExceptionGroup)):
            await world.press(client, first, reply)
        world.queue_fails_with = None
        [job] = await world.jobs(reply)
        assert (job.status, job.arq_job_id) == ("queued", None)
        await _age(world, job.id, LOST_UNSENT_AFTER)
        await self._asked_again(world, client, first, reply)

    async def test_a_place_in_the_queue_that_was_lost(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        lost = world.sent[-1]
        await _age(world, lost[0], LOST_QUEUED_AFTER)
        await self._asked_again(world, client, first, reply)
        # The queue finds the old place after all: it runs nothing.
        nobody = _NoModelRouter()
        await world.run(lost, nobody)
        assert nobody.calls == []
        assert len(await _answers_of(world, reply)) == 1

    async def test_the_queue_took_no_job(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        world.queue_fails_with = ConnectionError("redis is away")
        pressed = await world.press(client, first, reply)
        world.queue_fails_with = None
        assert pressed.status_code == 503
        assert pressed.json()["detail"]["code"] == "answer_not_started"
        await self._asked_again(world, client, first, reply)

    async def test_the_queue_runs_a_restarted_job_once_more(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        """The worker was restarted at the model: the reply is judged once."""
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        with pytest.raises(Killed):
            await world.run(
                world.sent[-1],
                AtOnceRouter(world.sessions, killed_at=REPLY_ANSWER_STAGE),
            )
        router = AtOnceRouter(world.sessions)
        await world.run(world.sent[-1], router)
        assert router.calls == [REPLY_ANSWER_STAGE]
        assert await world.state(client, first, reply) == "answered"


# ── Who may ask ─────────────────────────────────────────────────────────────


class TestTheSwitchOff:
    async def test_there_is_no_route_no_button_and_no_question_about_the_work(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)

        pressed = await world.press(client, first, reply, shown=100)
        assert (pressed.status_code, pressed.json()) == (404, {"detail": "Not Found"})
        assert world.sent == [] and await world.jobs(reply) == []
        read = await world.threads(client, first)
        assert read["answer_now"] == {
            "available": False,
            "price_units": None,
            "available_units": None,
            "charging_enabled": False,
            "free_left": 0,
        }
        about_the_work = await client.post(
            f"/api/v1/portal/submissions/{first}/comments",
            json={"item_id": WORK_ITEM_ID, "kind": "question", "body": "Що далі?"},
        )
        assert about_the_work.status_code == 422
        assert about_the_work.json()["detail"]["code"] == "unknown_item"

        # The next check answers the reply, as before the button.
        checks = _RepliesRouter(world.sessions)
        await world.review(_CHANGED, router=checks)
        assert REVIEW_EXPLANATION_WITH_REPLIES in checks.calls
        assert len(await _answers_of(world, reply)) == 1


@pytest.mark.usefixtures("answers_on")
class TestOnlyTheirOwn:
    async def test_every_strangers_door_is_the_same_404(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        classmate = await world.another_student()
        async with world.sessions() as session:
            stranger_tenant = Tenant(name=f"stranger-{uuid.uuid4().hex[:8]}")
            session.add(stranger_tenant)
            await session.commit()
        world.tenants.append(stranger_tenant.id)
        stranger = await world.another_student(tenant_id=stranger_tenant.id)

        refused = []
        with signed_in_as(world.tenant_id, classmate):
            refused.append(await world.press(client, first, reply, shown=100))
        with signed_in_as(stranger_tenant.id, stranger):
            refused.append(await world.press(client, first, reply, shown=100))
        refused.append(await world.press(client, first, uuid.uuid4(), shown=100))
        refused.append(await world.press(client, uuid.uuid4(), reply, shown=100))

        assert {r.status_code for r in refused} == {404}
        assert len({r.text for r in refused}) == 1
        assert world.sent == [] and await world.jobs(reply) == []

    async def test_a_reply_to_another_review_and_the_mentors_comment(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        [answer] = await _answers_of(world, reply)
        second = await world.review(_CHANGED)

        elsewhere = await world.press(client, second, reply, shown=100)
        mentors = await world.press(client, first, answer.id, shown=100)

        assert (elsewhere.status_code, mentors.status_code) == (404, 404)

    async def test_a_deleted_submission(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        async with world.sessions() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == first)
                .values(deleted_at=func.now())
            )
            await session.commit()

        assert (await world.press(client, first, reply, shown=100)).status_code == 404
        # The job queued before the deletion asks no model.
        nobody = _NoModelRouter()
        await world.run(world.sent[-1], nobody)
        assert nobody.calls == []
        assert await _answers_of(world, reply) == []

    async def test_a_review_gives_so_many_answers_and_no_more(
        self,
        world: AnswerWorld,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(get_settings(), "reply_answers_max_per_review", 1)
        first = await world.review(_UTF8_LF)
        one = await world.reply(client, first, "c3", _QUESTION)
        two = await world.reply(client, first, "c2", _OBJECTION)
        await world.press(client, first, one)

        for _ in range(2):  # while it is made, and after
            refused = await world.press(client, first, two)
            assert refused.status_code == 422
            assert refused.json()["detail"] == {
                "code": "answer_limit_reached",
                "details": {"max": 1},
            }
            await world.run(world.sent[-1], AtOnceRouter(world.sessions))
        assert (await world.threads(client, first))["answer_now"]["available"] is False


# ── What the answering model never reads ────────────────────────────────────


@pytest.mark.usefixtures("answers_on")
class TestAHostileReply:
    async def test_its_words_reach_no_answering_model(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _HOSTILE)
        await world.press(client, first, reply)
        router = AtOnceRouter(world.sessions, wrong=True)
        await world.run(world.sent[-1], router)

        assert router.screened == [_HOSTILE]
        assert router.calls == [REPLY_ANSWER_SAFETY_ACTION, REPLY_ANSWER_STAGE]
        assert _HOSTILE not in router.read[REPLY_ANSWER_STAGE]
        assert _HOSTILE not in json.dumps(
            router.rendered[REPLY_ANSWER_STAGE], default=str, ensure_ascii=False
        )
        [answer] = await _answers_of(world, reply)
        assert answer.remark_was_wrong is False, "an attack bears no objection out"
        async with world.sessions() as session:
            row = await session.get(RemarkComment, reply)
        assert row is not None and row.topic == CommentTopic.HOSTILE.value

        # Nor in the thread beside the next question.
        more = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, more)
        router = AtOnceRouter(world.sessions)
        await world.run(world.sent[-1], router)
        assert _HOSTILE not in router.read[REPLY_ANSWER_STAGE]

    async def test_the_fourth_round_off_the_topic_asks_no_model(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        asked: list[str] = []
        for _ in range(4):
            reply = await world.reply(client, first, "c3", _BESIDE)
            await world.press(client, first, reply)
            router = AtOnceRouter(world.sessions)
            await world.run(world.sent[-1], router)
            assert await world.state(client, first, reply) == "answered"
            asked.append(",".join(router.calls))
        assert asked == [f"{REPLY_ANSWER_SAFETY_ACTION},{REPLY_ANSWER_STAGE}"] * 3 + [
            REPLY_ANSWER_SAFETY_ACTION
        ]

    async def test_a_reply_the_screen_could_not_judge(
        self, world: AnswerWorld, client: AsyncClient
    ) -> None:
        first = await world.review(_UTF8_LF)
        reply = await world.reply(client, first, "c3", _QUESTION)
        await world.press(client, first, reply)
        router = AtOnceRouter(world.sessions, screen=lambda _text: "")
        await world.run(world.sent[-1], router)

        assert router.calls == [REPLY_ANSWER_SAFETY_ACTION]
        assert await world.state(client, first, reply) == "failed"
        assert await _answers_of(world, reply) == []
