"""Tests for ARQ worker configuration."""

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
import yaml
from arq.connections import RedisSettings
from arq.jobs import JobStatus
from structlog.testing import capture_logs

from course_supporter.api.tasks import arq_ingest_material
from course_supporter.config import get_settings
from course_supporter.worker import (
    HomeworkWorkerSettings,
    WorkerSettings,
    _reconcile_orphaned_in_flight_jobs,
    shutdown,
    startup,
)

# An in-flight age comfortably past the reconcile grace window (default seed);
# individual tests override with a fresh queued_at to exercise the grace.
_OLD_QUEUED_AT = datetime.now(UTC) - timedelta(hours=1)


def _fake_active_job(
    arq_job_id: str | None,
    status: str = "active",
    queued_at: datetime | None = None,
) -> MagicMock:
    """Build a stand-in for an in-flight Job row (``active``, old, by default)."""
    job = MagicMock()
    job.id = uuid.uuid4()
    job.arq_job_id = arq_job_id
    job.status = status
    job.queued_at = queued_at if queued_at is not None else _OLD_QUEUED_AT
    return job


def _reconcile_harness(
    jobs: list[MagicMock],
    # Mapping (not dict) — covariant in the value type, so a call site can pass
    # a homogeneous ``{id: JobStatus}`` (same status on every queue) OR a
    # ``{id: {queue: JobStatus}}`` (per-queue) literal without an invariance clash.
    status_by_arq_id: Mapping[str, JobStatus | dict[str, JobStatus]],
) -> tuple[AsyncMock, MagicMock, MagicMock, object]:
    """Wire a mock session_factory + JobRepository + ArqJob.status factory.

    A ``status_by_arq_id`` value may be a single status (same on every queue) or
    a ``{queue_name: status}`` dict (per-queue — mirrors arq's per-queue zscore).
    """
    session = AsyncMock()
    session.commit = AsyncMock()
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)

    repo = MagicMock()
    repo.get_in_flight_jobs = AsyncMock(return_value=jobs)
    repo.update_status = AsyncMock()

    def _arq_job(
        arq_job_id: str, _redis: object, _queue_name: str = "arq:queue"
    ) -> MagicMock:
        entry = status_by_arq_id[arq_job_id]
        status = entry[_queue_name] if isinstance(entry, dict) else entry
        handle = MagicMock()
        handle.status = AsyncMock(return_value=status)
        return handle

    return session, factory, repo, _arq_job


class TestWorkerSettings:
    """WorkerSettings class attributes."""

    def test_redis_settings_type(self) -> None:
        assert isinstance(WorkerSettings.redis_settings, RedisSettings)

    def test_redis_settings_from_config(self) -> None:
        rs = WorkerSettings.redis_settings
        assert rs.host == "localhost"
        assert rs.port == 6379
        assert rs.database == 0

    def test_max_jobs_default(self) -> None:
        assert WorkerSettings.max_jobs == 1

    def test_job_timeout_default(self) -> None:
        assert WorkerSettings.job_timeout == 21600

    def test_max_tries_default(self) -> None:
        assert WorkerSettings.max_tries == 3

    def test_functions_list_contains_arq_ingest(self) -> None:
        assert arq_ingest_material in WorkerSettings.functions

    def test_functions_list_not_empty(self) -> None:
        assert len(WorkerSettings.functions) >= 1

    def test_lifecycle_hooks_assigned(self) -> None:
        assert WorkerSettings.on_startup is startup
        assert WorkerSettings.on_shutdown is shutdown

    def test_keep_result(self) -> None:
        assert WorkerSettings.keep_result == 3600

    def test_poll_delay(self) -> None:
        assert WorkerSettings.poll_delay == 0.5

    def test_expires_extra_ms_overrides_arq_default(self) -> None:
        """expires_extra_ms binds the worker-side pool TTL to settings (ms)."""
        assert WorkerSettings.expires_extra_ms == get_settings().intake_job_expires_ms
        assert WorkerSettings.expires_extra_ms == 345_600_000

    def test_homework_worker_expires_extra_ms_matches(self) -> None:
        """The homework worker pool gets the same override (symmetry)."""
        expected = get_settings().intake_job_expires_ms
        assert HomeworkWorkerSettings.expires_extra_ms == expected
        assert (
            HomeworkWorkerSettings.expires_extra_ms == WorkerSettings.expires_extra_ms
        )


class TestTheHomeworkWorkersOwnNumbers:
    def test_are_not_the_materials_workers(self) -> None:
        settings = get_settings()
        assert HomeworkWorkerSettings.max_jobs == settings.homework_worker_max_jobs == 8
        assert (
            HomeworkWorkerSettings.job_timeout
            == settings.homework_worker_job_timeout
            == 3600
        )
        assert (WorkerSettings.max_jobs, WorkerSettings.job_timeout) == (1, 21600)
        assert HomeworkWorkerSettings.max_tries == WorkerSettings.max_tries

    @pytest.mark.parametrize(
        ("worker", "max_jobs"), [(WorkerSettings, 1), (HomeworkWorkerSettings, 8)]
    )
    async def test_each_start_logs_its_own(
        self, worker: type[WorkerSettings] | type[HomeworkWorkerSettings], max_jobs: int
    ) -> None:
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            capture_logs() as logs,
        ):
            await worker.on_startup({})
        [started] = [line for line in logs if line["event"] == "worker_started"]
        assert started["max_jobs"] == max_jobs


class TestWorkerLifecycle:
    """Startup and shutdown hooks."""

    async def test_startup_configures_logging(self) -> None:
        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging") as mock_logging,
            patch(
                "sqlalchemy.ext.asyncio.create_async_engine",
                return_value=MagicMock(),
            ),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
        ):
            await startup(ctx)
            mock_logging.assert_called_once()

    async def test_startup_stores_engine_in_ctx(self) -> None:
        ctx: dict[str, object] = {}
        mock_engine = MagicMock()
        with (
            patch("course_supporter.worker.configure_logging"),
            patch(
                "sqlalchemy.ext.asyncio.create_async_engine",
                return_value=mock_engine,
            ),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
        ):
            await startup(ctx)
        assert ctx["engine"] is mock_engine

    async def test_startup_stores_session_factory_in_ctx(self) -> None:
        ctx: dict[str, object] = {}
        mock_factory = MagicMock()
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch(
                "sqlalchemy.ext.asyncio.async_sessionmaker",
                return_value=mock_factory,
            ),
        ):
            await startup(ctx)
        assert ctx["session_factory"] is mock_factory

    async def test_startup_refuses_a_rung_without_a_named_price(self) -> None:
        """A ladder rung whose model names no price stops the worker booting.

        The real registry with the Methodist primary's price removed — the
        startup ladder check must raise before the router is built, so the
        worker never reaches the point of accepting jobs.
        """
        from course_supporter.llm.registry import load_registry

        registry = load_registry(get_settings().external_services_path)
        registry.models["deepseek-v4-pro"].cost_per_1k = None

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch("course_supporter.boot.load_registry", return_value=registry),
            pytest.raises(ValueError, match="'deepseek-v4-pro' has no named price"),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    @pytest.mark.parametrize(
        "field_path",
        [
            ("ladder",),
            ("ceilings", "money_usd"),
            ("deterministic",),
            # The four the router needs to execute the stage (task 03). None of
            # them has a default, so a stage that forgets one stops the boot
            # instead of borrowing a value nobody chose.
            ("prompt_ref",),
            ("requires",),
            ("input_budget_ratio",),
            ("record_output",),
        ],
        ids=[
            "no-ladder",
            "no-ceiling",
            "no-deterministic-flag",
            "no-prompt-ref",
            "no-requires",
            "no-input-budget-ratio",
            "no-record-output",
        ],
    )
    async def test_startup_refuses_a_submission_path_with_a_hole(
        self, tmp_path: Path, field_path: tuple[str, ...]
    ) -> None:
        """A stage with a hole in the submission-path file stops the worker booting.

        A copy of the real file with one field of the ``safety`` stage removed:
        the startup check must raise before the router is built.
        """
        raw = yaml.safe_load(
            get_settings().submission_paths_config_path.read_text(encoding="utf-8")
        )
        holder: dict[str, Any] = raw["stages"]["safety"]
        for key in field_path[:-1]:
            holder = holder[key]
        del holder[field_path[-1]]
        location = ".".join(("stages", "safety", *field_path))
        broken = tmp_path / "submission_paths.yaml"
        broken.write_text(yaml.safe_dump(raw), encoding="utf-8")

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch.object(get_settings(), "submission_paths_config_path", broken),
            pytest.raises(ValueError, match=re.escape(location)),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    @pytest.fixture
    def _phrasebook_copy(self, tmp_path: Path) -> Path:
        """A working copy of the real phrasebook, for tests that break one thing."""
        copy = tmp_path / "phrasebook"
        copy.mkdir()
        for path in sorted(get_settings().phrasebook_dir.glob("*.yaml")):
            (copy / path.name).write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
        return copy

    @pytest.fixture
    def _restore_language_caches(self) -> Any:
        """Put the module caches back after a test swaps a config path.

        ``language.py`` caches per the module convention: an explicit path
        re-reads AND replaces the cache, so a test that points at a broken
        fixture would leave the broken read behind for everyone after it.
        """
        yield
        from course_supporter import language

        language.load_native_names(get_settings().language_names_path)
        language.get_language_registry(get_settings().language_registry_path)

    async def test_startup_refuses_a_phrasebook_missing_a_key(
        self, _phrasebook_copy: Path
    ) -> None:
        """A phrase dropped from one language stops the worker booting.

        Not a warning and not a fallback: a missing key would surface as a
        section heading in the wrong language inside a student's review, long
        after the deploy that caused it.
        """
        english = _phrasebook_copy / "eng.yaml"
        lines = english.read_text(encoding="utf-8").splitlines(keepends=True)
        english.write_text(
            "".join(line for line in lines if not line.startswith("remark.why:")),
            encoding="utf-8",
        )

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch.object(get_settings(), "phrasebook_dir", _phrasebook_copy),
            pytest.raises(ValueError, match=re.escape("remark.why")),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    async def test_startup_refuses_a_language_file_nobody_can_reach(
        self, _phrasebook_copy: Path
    ) -> None:
        """A file for a language off the allowed list stops the worker booting.

        The other direction of the same set check: phrases translated, paid for
        and unreachable are a quiet waste, and the pair of checks is what keeps
        the phrasebook a copy WITH a comparison rather than a copy.
        """
        (_phrasebook_copy / "epo.yaml").write_text(
            (_phrasebook_copy / "eng.yaml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch.object(get_settings(), "phrasebook_dir", _phrasebook_copy),
            pytest.raises(ValueError, match="epo"),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    async def test_startup_refuses_a_language_with_no_native_name(
        self, tmp_path: Path, _restore_language_caches: Any
    ) -> None:
        """A code on the list with no entry in the names file stops the boot."""
        raw = yaml.safe_load(
            get_settings().language_names_path.read_text(encoding="utf-8")
        )
        del raw["heb"]
        broken = tmp_path / "language_names.yaml"
        broken.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch.object(get_settings(), "language_names_path", broken),
            pytest.raises(ValueError, match="heb"),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    async def test_startup_refuses_an_unreadable_ladder_prompt(
        self, tmp_path: Path
    ) -> None:
        """A renamed ladder prompt stops the worker booting (DD-SP-AP, half 2).

        A copy of the real ladders with one stage pointed at a file that is not
        there. Before this check the same typo surfaced on the first call
        through that stage — for an ingest ladder, possibly days later.
        """
        ladders = tmp_path / "ladders"
        ladders.mkdir()
        for path in sorted(get_settings().ladders_dir.glob("ladders_*.yaml")):
            (ladders / path.name).write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
        target = ladders / "ladders_mentor.yaml"
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                "prompts/mentor_synthesis/v1.md", "prompts/mentor_synthesis/v9.md"
            ),
            encoding="utf-8",
        )

        ctx: dict[str, object] = {}
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch.object(get_settings(), "ladders_dir", ladders),
            pytest.raises(ValueError, match=re.escape("v9.md")),
        ):
            await startup(ctx)
        assert "stage_router" not in ctx

    async def test_shutdown_disposes_engine(self) -> None:
        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()
        ctx: dict[str, object] = {"engine": mock_engine}
        with patch("course_supporter.worker.structlog"):
            await shutdown(ctx)
        mock_engine.dispose.assert_awaited_once()

    async def test_shutdown_handles_missing_engine(self) -> None:
        ctx: dict[str, object] = {}
        with patch("course_supporter.worker.structlog") as mock_structlog:
            mock_logger = MagicMock()
            mock_structlog.get_logger.return_value = mock_logger
            await shutdown(ctx)
            mock_logger.info.assert_called_once_with("worker_stopped")

    async def test_shutdown_logs(self) -> None:
        ctx: dict[str, object] = {}
        with patch("course_supporter.worker.structlog") as mock_structlog:
            mock_logger = MagicMock()
            mock_structlog.get_logger.return_value = mock_logger
            await shutdown(ctx)
            mock_logger.info.assert_called_once_with("worker_stopped")

    async def test_startup_creates_s3_client(self) -> None:
        """startup() stores an S3Client in ctx['s3_client']."""
        ctx: dict[str, object] = {}
        mock_s3 = MagicMock()
        mock_s3.open = AsyncMock()
        with (
            patch("course_supporter.worker.configure_logging"),
            patch("sqlalchemy.ext.asyncio.create_async_engine"),
            patch("sqlalchemy.ext.asyncio.async_sessionmaker"),
            patch(
                "course_supporter.storage.s3.S3Client",
                return_value=mock_s3,
            ),
        ):
            await startup(ctx)
        assert ctx["s3_client"] is mock_s3
        mock_s3.open.assert_awaited_once()

    async def test_shutdown_closes_s3_client(self) -> None:
        """shutdown() calls close() on s3_client."""
        mock_s3 = MagicMock()
        mock_s3.close = AsyncMock()
        ctx: dict[str, object] = {"s3_client": mock_s3}
        with patch("course_supporter.worker.structlog"):
            await shutdown(ctx)
        mock_s3.close.assert_awaited_once()


class TestReconcileOrphanedActiveJobs:
    """Startup reconcile of orphaned active jobs (task 3.3c-B, Vector 3)."""

    _JOB_REPO = "course_supporter.storage.job_repository.JobRepository"
    _ARQ_JOB = "arq.jobs.Job"

    async def test_orphaned_failed_and_live_left(self) -> None:
        """not_found/complete → failed; in_progress/queued/deferred → left."""

        not_found = _fake_active_job("a")
        complete = _fake_active_job("b")
        in_progress = _fake_active_job("c")
        queued = _fake_active_job("d")
        deferred = _fake_active_job("e")
        status = {
            "a": JobStatus.not_found,
            "b": JobStatus.complete,
            "c": JobStatus.in_progress,
            "d": JobStatus.queued,
            "e": JobStatus.deferred,
        }
        session, factory, repo, arq_job = _reconcile_harness(
            [not_found, complete, in_progress, queued, deferred], status
        )

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job),
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        failed_ids = {call.args[0] for call in repo.update_status.call_args_list}
        assert failed_ids == {not_found.id, complete.id}
        assert repo.update_status.await_count == 2
        session.commit.assert_awaited_once()

    async def test_a_path_job_with_a_checkpoint_is_requeued_not_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Criterion 10: an orphan with work behind it is run again from there.

        The branch is wired INTO the sweep, so the sweep is what this asks:
        a homework job carrying a submission-path checkpoint leaves the sweep
        re-dispatched, and never transitions to ``failed``.
        """
        from course_supporter.homework.path_checkpoint import PathCheckpoint
        from course_supporter.homework.path_config import PathKey, SubmissionState
        from course_supporter.models.source import AssignmentType

        orphan = _fake_active_job("a")
        orphan.job_type = "homework_processing"
        orphan.subject_id = uuid.uuid4()
        orphan.stage_progress = PathCheckpoint.started(
            PathKey(AssignmentType.TASK, SubmissionState.FIRST), ["safety"]
        ).to_jsonb()
        _session, factory, repo, arq_job = _reconcile_harness(
            [orphan], {"a": JobStatus.not_found}
        )
        dispatched = AsyncMock()
        monkeypatch.setattr(
            "course_supporter.homework.path_continuation.dispatch_homework",
            dispatched,
        )

        with patch(self._JOB_REPO, return_value=repo), patch(self._ARQ_JOB, arq_job):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        dispatched.assert_awaited_once()
        repo.update_status.assert_not_awaited()

    async def test_an_orphan_without_a_checkpoint_still_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every job of today's Mentor, and of every other pipeline."""
        orphan = _fake_active_job("a")
        orphan.job_type = "homework_processing"
        orphan.subject_id = uuid.uuid4()
        orphan.stage_progress = None
        _session, factory, repo, arq_job = _reconcile_harness(
            [orphan], {"a": JobStatus.not_found}
        )
        dispatched = AsyncMock()
        monkeypatch.setattr(
            "course_supporter.homework.path_continuation.dispatch_homework",
            dispatched,
        )

        with patch(self._JOB_REPO, return_value=repo), patch(self._ARQ_JOB, arq_job):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        dispatched.assert_not_awaited()
        repo.update_status.assert_awaited_once()
        assert repo.update_status.await_args.args[1] == "failed"

    async def test_missing_arq_job_id_is_reconciled_without_arq_call(self) -> None:
        """A None arq_job_id is treated as orphaned (no ARQ lookup)."""
        job = _fake_active_job(None)
        session, factory, repo, arq_job = _reconcile_harness([job], {})

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job) as arq_patch,
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        repo.update_status.assert_awaited_once_with(job.id, "failed", error_message=ANY)
        arq_patch.assert_not_called()
        session.commit.assert_awaited_once()

    async def test_no_active_jobs_is_noop(self) -> None:
        """Empty active set: no status writes, no commit."""
        session, factory, repo, _ = _reconcile_harness([], {})

        with patch(self._JOB_REPO, return_value=repo):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        repo.update_status.assert_not_awaited()
        session.commit.assert_not_awaited()

    async def test_all_live_does_not_commit(self) -> None:
        """When every active job is still live in ARQ, nothing is written."""

        job = _fake_active_job("x")
        session, factory, repo, arq_job = _reconcile_harness(
            [job], {"x": JobStatus.in_progress}
        )

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job),
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        repo.update_status.assert_not_awaited()
        session.commit.assert_not_awaited()

    async def test_transition_error_is_swallowed_and_others_continue(self) -> None:
        """A ValueError on one transition is logged; the sweep continues."""

        bad = _fake_active_job("a")
        good = _fake_active_job("b")
        status = {"a": JobStatus.not_found, "b": JobStatus.not_found}
        session, factory, repo, arq_job = _reconcile_harness([bad, good], status)
        repo.update_status = AsyncMock(side_effect=[ValueError("race"), None])

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job),
            capture_logs() as logs,
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        assert repo.update_status.await_count == 2
        session.commit.assert_awaited_once()  # the second (good) one reconciled
        assert [e for e in logs if e["event"] == "reconcile_status_skipped"]

    async def test_queued_orphan_reconciled_live_queued_untouched(self) -> None:
        """L2 F11 / R7: a `queued` Job with a lost ARQ key → failed; a freshly-
        enqueued `queued` Job (ARQ status queued/deferred) is left untouched."""

        orphan = _fake_active_job("lost", status="queued")
        fresh = _fake_active_job("fresh", status="queued")
        status = {"lost": JobStatus.not_found, "fresh": JobStatus.queued}
        session, factory, repo, arq_job = _reconcile_harness([orphan, fresh], status)

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job),
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        # Only the lost-key queued orphan is failed; the live one is untouched.
        repo.update_status.assert_awaited_once_with(
            orphan.id, "failed", error_message=ANY
        )
        session.commit.assert_awaited_once()

    async def test_homework_queue_live_key_untouched(self) -> None:
        """R7 / Z-1: a queued Job whose ARQ key is live only on the HOMEWORK
        queue (``not_found`` on the default queue) must NOT be reconciled —
        queued/deferred is per-queue (arq zscore), so both worker queues are
        consulted; an orphan is not-live on BOTH."""

        hw_queue = HomeworkWorkerSettings.queue_name
        live_hw = _fake_active_job("hw", status="queued")
        orphan = _fake_active_job("gone", status="queued")
        status = {
            "hw": {"arq:queue": JobStatus.not_found, hw_queue: JobStatus.queued},
            "gone": {"arq:queue": JobStatus.not_found, hw_queue: JobStatus.not_found},
        }
        session, factory, repo, arq_job = _reconcile_harness([live_hw, orphan], status)

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job),
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        # Homework-live job untouched; only the double-not_found orphan fails.
        repo.update_status.assert_awaited_once_with(
            orphan.id, "failed", error_message=ANY
        )
        session.commit.assert_awaited_once()

    async def test_fresh_queued_row_within_grace_is_skipped(self) -> None:
        """Z-2: a just-INSERTed queued Job (fresh queued_at, NULL arq_job_id —
        the mid-enqueue window) is NOT reconciled, and no ARQ lookup runs."""
        fresh = _fake_active_job(None, status="queued", queued_at=datetime.now(UTC))
        session, factory, repo, arq_job = _reconcile_harness([fresh], {})

        with (
            patch(self._JOB_REPO, return_value=repo),
            patch(self._ARQ_JOB, side_effect=arq_job) as arq_patch,
        ):
            await _reconcile_orphaned_in_flight_jobs(factory, MagicMock())

        repo.update_status.assert_not_awaited()
        arq_patch.assert_not_called()  # grace-skipped before any ARQ query
        session.commit.assert_not_awaited()
