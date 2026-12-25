"""M-57 (finding xm7): a stage that ends the path is recorded with its end.

A stage may answer "go no further": the safety check refused the work
(``rejected``), or the work is not the task's (``mismatch``). The status that
answer ends the submission in and the checkpoint's "this stage is done" are one
record. Were they two commits, a worker that stopped between them (a
deployment, a crash) would leave a stage done and a submission still
``received``: the run that re-enters starts from the NEXT stage, and unsafe
work walks the paid stages to a review.

Built on the walk of ``test_path_e2e_stages_db.py``: the ARQ task, the
execution seam, the body, the checkpoint and the database are real; the
router, the funds port and the criteria list are its doubles. A paid
evaluation stage stands behind both stages that may end the path, so work that
slipped past its end is seen paying.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing.kinds import ReservationState
from course_supporter.funds_port import SubmissionContext, SubmissionOutcome
from course_supporter.homework import path_runner
from course_supporter.homework.path_checkpoint import (
    PathCheckpoint,
    StageState,
    save_checkpoint,
)
from course_supporter.homework.path_config import PathConfig, SubmissionState
from course_supporter.homework.path_stages import CRITERIA_EVALUATION
from course_supporter.storage.job_repository import JobRepository
from tests.integration import test_funds_reentry_db as funds_reentry
from tests.integration import test_path_e2e_stages_db as e2e
from tests.integration.test_path_e2e_stages_db import (
    _answers,
    _BuilderDouble,
    _checkpoint,
    _config,
    _job,
    _PortDouble,
    _RouterDouble,
    _run,
    _submission,
)

pytestmark = pytest.mark.requires_db

seed = e2e.seed  # the walk's world: one ``task`` submission and its queued job
journal = funds_reentry.journal  # the same, with charging on and a balance to fill

_PATH = ["safety", "attempt_classifier", CRITERIA_EVALUATION]

_UNSAFE = (
    '{"source": "stage2", "is_safe": false, "violations": ["prompt_injection"], '
    '"confidence": 0.99, "reasoning": "it tells the reviewer what to say"}'
)

_ENDED_BY_A_STAGE = [
    pytest.param("rejected", {"safety": _UNSAFE}, _PATH[:1], id="rejected"),
    pytest.param(
        "mismatch", {"attempt_classifier": e2e._OFF_TASK}, _PATH[:2], id="mismatch"
    ),
]


class _WorkerDied(BaseException):
    """The worker process went away: nothing of the body's ``except`` runs."""


class _DiesAtTheStageCost(_PortDouble):
    """The port of a worker that dies as the ``last``-th stage is accounted."""

    def __init__(self, last: int) -> None:
        super().__init__()
        self._last = last

    async def account_stage_cost(
        self, context: SubmissionContext, stage_cost_usd: float
    ) -> None:
        await super().account_stage_cost(context, stage_cost_usd)
        if len(self.accounted) == self._last:
            raise _WorkerDied


def _dies_after_the_checkpoint_of(
    monkeypatch: pytest.MonkeyPatch, stage_name: str
) -> None:
    """The worker dies the moment ``stage_name`` is committed as done; once."""
    real = save_checkpoint
    died = False

    async def _save(
        session: AsyncSession,
        job_id: uuid.UUID,
        checkpoint: PathCheckpoint,
        *,
        current_stage: str | None,
    ) -> None:
        nonlocal died
        await real(session, job_id, checkpoint, current_stage=current_stage)
        if not died and checkpoint.stages[stage_name] is StageState.DONE:
            died = True
            raise _WorkerDied

    monkeypatch.setattr(path_runner, "save_checkpoint", _save)


def _dies_writing_the_checkpoint_of(
    monkeypatch: pytest.MonkeyPatch, stage_name: str
) -> None:
    """The worker dies before ``stage_name`` can be committed as done; once."""
    real = JobRepository.update_stage_progress
    died = False

    async def _update(
        self: JobRepository, job_id: uuid.UUID, payload: dict[str, Any]
    ) -> None:
        nonlocal died
        if not died and payload["stages"][stage_name] == StageState.DONE.value:
            died = True
            raise _WorkerDied
        await real(self, job_id, payload)

    monkeypatch.setattr(JobRepository, "update_stage_progress", _update)


def _path_config() -> PathConfig:
    """Both stages that may end the path, then the REAL evaluation stage."""
    config = _config().model_dump(mode="json")
    config["stages"][CRITERIA_EVALUATION] = (
        e2e._config_with_evaluation().stages[CRITERIA_EVALUATION].model_dump()
    )
    config["task_types"]["task"]["paths"] = {
        state.value: _PATH for state in SubmissionState
    }
    return PathConfig.model_validate(config)


@pytest.fixture(autouse=True)
def _criteria_in_force() -> Iterator[None]:
    """A criteria list is in force: the evaluation stage would run and pay."""
    source = e2e._ListSource()
    source.appears()
    with patch(
        "course_supporter.homework.criteria_evaluation.build_criteria_list_service",
        return_value=source,
    ):
        yield


@pytest.fixture()
def walk(
    session_factory: async_sessionmaker[AsyncSession],
    seed: dict[str, uuid.UUID],
    tmp_path: Path,
) -> Callable[[_RouterDouble, _PortDouble, _BuilderDouble], Any]:
    """One run of the seed's job; called again, it is the run that re-enters."""
    answers = _answers(tmp_path)
    config = _path_config()

    async def _walk(
        router: _RouterDouble, port: _PortDouble, builder: _BuilderDouble
    ) -> None:
        await _run(
            session_factory, router, port, seed, answers, config=config, builder=builder
        )

    return _walk


def _router(
    session_factory: async_sessionmaker[AsyncSession], content: dict[str, str]
) -> _RouterDouble:
    return _RouterDouble(
        session_factory, content={CRITERIA_EVALUATION: e2e._SOLVED, **content}
    )


class TestAWorkerThatDiesAsAStageEndsThePath:
    @pytest.mark.parametrize("dies", ["after_the_checkpoint", "at_the_stage_cost"])
    @pytest.mark.parametrize(("ended_as", "content", "ran"), _ENDED_BY_A_STAGE)
    async def test_the_reentry_does_not_walk_past_the_end(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        walk: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        ended_as: str,
        content: dict[str, str],
        ran: list[str],
        dies: str,
    ) -> None:
        router = _router(session_factory, content)
        builder = _BuilderDouble()
        port = _PortDouble()
        if dies == "at_the_stage_cost":
            port = _DiesAtTheStageCost(len(ran))
        else:
            _dies_after_the_checkpoint_of(monkeypatch, ran[-1])
        with pytest.raises(_WorkerDied):
            await walk(router, port, builder)
        checkpoint = await _checkpoint(session_factory, seed["job_id"])
        assert checkpoint.stages[ran[-1]] is StageState.DONE

        await walk(router, _PortDouble(), builder)

        assert router.calls == ran, "no stage after the one that ended the path"
        assert builder.built == 0, "no review of a work that has none"
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == ended_as
        assert submission.error_message, "the end keeps its reason code"
        assert submission.review_result is None

    @pytest.mark.parametrize(("ended_as", "content", "ran"), _ENDED_BY_A_STAGE)
    async def test_an_end_that_was_not_committed_leaves_no_half(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        walk: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        ended_as: str,
        content: dict[str, str],
        ran: list[str],
    ) -> None:
        """The other half of "one record": no status without the checkpoint.

        The stage is then not done, and the re-entry asks it again.
        """
        router = _router(session_factory, content)
        builder = _BuilderDouble()
        _dies_writing_the_checkpoint_of(monkeypatch, ran[-1])
        with pytest.raises(_WorkerDied):
            await walk(router, _PortDouble(), builder)
        checkpoint = await _checkpoint(session_factory, seed["job_id"])
        assert checkpoint.stages[ran[-1]] is StageState.PENDING
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == "received"

        await walk(router, _PortDouble(), builder)

        assert router.calls == [*ran, ran[-1]]
        assert builder.built == 0
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == ended_as


class TestACostThatCannotBeReadAfterTheEnd:
    """The end is recorded before the stage's cost is accounted. A cost that
    cannot be read must not leave the student's reserve to the stale release:
    the failure handler releases it for a submission it failed, and one that
    has ended is not failed any more."""

    @pytest.mark.parametrize(("ended_as", "content", "ran"), _ENDED_BY_A_STAGE)
    async def test_the_reserve_does_not_stay_held(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        walk: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        ended_as: str,
        content: dict[str, str],
        ran: list[str],
    ) -> None:
        await funds_reentry._buy(session_factory, journal["student_account"], 10_000)
        real = path_runner._stage_cost

        async def _unreadable(
            session: AsyncSession, job_id: uuid.UUID, stage_name: str
        ) -> float:
            if stage_name == ran[-1]:
                raise ConnectionError("the register did not answer")
            return await real(session, job_id, stage_name)

        monkeypatch.setattr(path_runner, "_stage_cost", _unreadable)
        router = _router(session_factory, content)

        await walk(router, journal["port"], _BuilderDouble())

        submission = await _submission(session_factory, journal["submission_id"])
        held = await funds_reentry._reservation(
            session_factory, journal["submission_id"]
        )
        assert held.state != ReservationState.ACTIVE.value
        assert submission.status == ended_as
        assert router.calls == ran
        # Settled as any end by a stage is: at the fact of the stages that ran.
        await funds_reentry._ended_completed(session_factory, journal["submission_id"])

    async def test_a_stage_that_carries_on_still_fails_the_run(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        journal: dict[str, Any],
        walk: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """As before: the submission has not ended, so the handler ends it."""
        await funds_reentry._buy(session_factory, journal["student_account"], 10_000)

        async def _unreadable(*_args: Any) -> float:
            raise ConnectionError("the register did not answer")

        monkeypatch.setattr(path_runner, "_stage_cost", _unreadable)
        router = _router(session_factory, {})

        await walk(router, journal["port"], _BuilderDouble())

        job = await _job(session_factory, journal["job_id"])
        assert job.status == "failed"
        assert router.calls == ["safety"]
        submission = await _submission(session_factory, journal["submission_id"])
        assert submission.status == "failed"
        await funds_reentry._ended_failed(session_factory, journal["submission_id"])


class TestWhatStaysAsItWas:
    @pytest.mark.parametrize(("ended_as", "content", "ran"), _ENDED_BY_A_STAGE)
    async def test_an_end_without_a_crash(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        walk: Callable[..., Any],
        ended_as: str,
        content: dict[str, str],
        ran: list[str],
    ) -> None:
        router = _router(session_factory, content)
        builder = _BuilderDouble()
        port = _PortDouble()

        await walk(router, port, builder)

        assert router.calls == ran
        assert builder.built == 0
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == ended_as
        assert submission.error_message
        checkpoint = await _checkpoint(session_factory, seed["job_id"])
        assert checkpoint.stages == {
            name: StageState.DONE if name in ran else StageState.PENDING
            for name in _PATH
        }
        # Every stage that ran is accounted, the one that ended the path too.
        assert [cost for _, cost in port.accounted] == [e2e._PRICE[n] for n in ran]
        assert [outcome for _, outcome in port.released] == [
            SubmissionOutcome.COMPLETED
        ]

    async def test_a_work_that_carries_on_goes_on_after_the_same_crash(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, uuid.UUID],
        walk: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        router = _router(session_factory, {})
        builder = _BuilderDouble()
        _dies_after_the_checkpoint_of(monkeypatch, "safety")
        with pytest.raises(_WorkerDied):
            await walk(router, _PortDouble(), builder)
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == "received"

        await walk(router, _PortDouble(), builder)

        assert router.calls == _PATH, "each stage once"
        assert builder.built == 1
        submission = await _submission(session_factory, seed["submission_id"])
        assert submission.status == "delivered"
