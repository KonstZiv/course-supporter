"""Completeness lock: every Job-bearing ARQ task goes through the L2 seam.

job-lifecycle-contract §L2 (Рат.4) + impl-rules#13 (full list, not a subset). The
registry is the UNION of the worker classes — ``WorkerSettings.functions``,
``HomeworkWorkerSettings.functions`` (homework runs on its own queue) and
``MailWorkerSettings.functions`` (letters run on theirs). Every
registered function whose enqueue creates a ``Job`` row MUST be wrapped by
``through_seam`` (carries ``__seam_wrapped__``); the sole fire-and-forget 4th form
(``arq_send_email`` — no Job row) is excluded EXPLICITLY, not by a handwritten
allowlist of the wrapped ones. The one ``JobType`` whose ``Job`` row no ARQ task
opens — ``criteria_scope_marking``, opened by the administrator's command
``scripts/criteria_admin.py mark-scope`` (task 13b, step 1) — is excluded from
the count the same way: by name.
"""

from __future__ import annotations

from course_supporter.jobs.job_type import JobType
from course_supporter.mail_worker import MailWorkerSettings
from course_supporter.worker import HomeworkWorkerSettings, WorkerSettings
from course_supporter.workers.email_send import arq_send_email

# The fire-and-forget 4th form: registered on the worker but creates NO Job row
# (``enqueue_email`` issues a bare ``arq.enqueue_job``), so the seam does not
# apply. Named explicitly so a NEW Job-bearing task cannot hide behind a silent
# subset — it is Job-bearing unless it is on this list.
_FIRE_AND_FORGET = frozenset({arq_send_email})

# Job types whose Job row is opened and closed by an administrator's command,
# not by an ARQ task: the job exists so every model call has its register row
# (KD5), and nothing is enqueued. Named explicitly, like the fire-and-forget form
# above: a new JobType with no registered task is red unless it is on this list.
_RUN_BY_A_COMMAND = frozenset({JobType.CRITERIA_SCOPE_MARKING})

_REGISTERED = (
    frozenset(WorkerSettings.functions)
    | frozenset(HomeworkWorkerSettings.functions)
    | frozenset(MailWorkerSettings.functions)
)


def _is_seam_wrapped(fn: object) -> bool:
    return getattr(fn, "__seam_wrapped__", False) is True


def test_fire_and_forget_set_is_registered_and_unwrapped() -> None:
    """The exclusion set is real (registered) and genuinely not seam-wrapped —
    so it cannot rot into hiding a Job-bearing task."""
    assert _FIRE_AND_FORGET <= _REGISTERED
    for fn in _FIRE_AND_FORGET:
        assert not _is_seam_wrapped(fn)


def test_the_mail_process_runs_nothing_job_bearing() -> None:
    """It has no database: a task with a ``Job`` row could not run there."""
    assert frozenset(MailWorkerSettings.functions) == _FIRE_AND_FORGET


def test_every_job_bearing_registered_task_is_seam_wrapped() -> None:
    """Every registered task except the fire-and-forget form goes through the
    seam (impl-rules#13: the FULL union, not a subset of one settings class)."""
    job_bearing = _REGISTERED - _FIRE_AND_FORGET
    unwrapped = sorted(
        getattr(fn, "__name__", repr(fn))
        for fn in job_bearing
        if not _is_seam_wrapped(fn)
    )
    assert not unwrapped, f"Job-bearing tasks not routed through the seam: {unwrapped}"


def test_job_bearing_count_matches_job_type_universe() -> None:
    """Ties completeness to the single source: there is exactly one Job-bearing
    registered task per ``JobType`` member (every JobType has a JOB_SUBJECT_TYPE
    entry) but those :data:`_RUN_BY_A_COMMAND`. A new JobType + task that forgets
    registration/wrapping — or a stray registered task with no JobType — breaks
    this count."""
    job_bearing = _REGISTERED - _FIRE_AND_FORGET
    assert len(job_bearing) == len(JobType) - len(_RUN_BY_A_COMMAND)


def test_a_job_type_run_by_a_command_has_no_registered_task() -> None:
    """The exclusion above is real: no registered task carries such a type's
    name, so it cannot hide a Job-bearing task that forgot its seam."""
    names = {getattr(fn, "__name__", repr(fn)) for fn in _REGISTERED}
    for job_type in _RUN_BY_A_COMMAND:
        assert not any(job_type.value in name for name in names)
