"""Shadow estimate against fact — the arithmetic of the calibration report (BIL-D).

Pure: the CLI (``scripts/cost_estimate_report.py``) reads the rows — only those
the payer pays for (``billing.charging.PAID_BY_PAYER``) — and this module
compares them. For one action with a shadow estimate:

* the real cost is the sum of its register rows — ``exact`` and ``estimated``
  as written, ``unknown`` by ``core.expected_call_cost`` (the row's model and
  moment, its own token counts where it has them, the step's expected sizes
  from the estimate where it has not);
* the fact is the same rows at the platform's tariff, each model's highest
  price (``platform_tariff``, the owner 2026-12-31) — the payer's fact. The
  estimate beside it is at that tariff too: one made since is as written, one
  priced by the hour is brought to it by its steps. So the deviation is of
  sizes and calls, never of the hour;
* the deviation per step is fact minus estimate for each stage name;
* the share of unknown calls is unknown rows over priced rows.

Which rows belong to which action (``rows_of``):

* review — every row of every job whose subject is the submission, except the
  rows of the preparation stages: those are the author's, whoever's job ran
  them (operator, BIL-D);
* processing — the rows of the job;
* task preparation — the rows of its stage in the job the estimate was made in.

Rows without a provider (funds-port and metrics rows) are not calls.

Which reviews are in the sample (``select_reviews``, BIL-5, DD-BIL-CAL): the
review of a service student (``students.is_test_student``) is left out unless
asked (``--include-test-students``) — our control archives are much larger
than a typical student's work. The estimates of the other actions are not
touched. The report says how many reviews were left out and how many distinct
non-test students the review sample has (the measure of the "20 reviews from
different students" condition).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from course_supporter.cost_estimate.core import ActionKind, expected_call_cost
from course_supporter.cost_estimate.platform_tariff import (
    platform_costs,
    platform_estimate,
)
from course_supporter.llm.pricing import window_at
from course_supporter.llm.registry import ModelConfig

PREPARATION_STAGES: Final = frozenset({"criteria_decomposition", "key_explanation"})
"""Stages whose calls are the author's preparation, never a review's fact."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CallRow:
    """The columns of one register row the report reads."""

    job_id: uuid.UUID
    action: str
    provider: str | None
    model_id: str | None
    cost_usd: Decimal | None
    cost_kind: str | None
    unit_in: int | None
    unit_in_estimate: int | None
    unit_out: int | None
    unit_out_estimate: int | None
    call_started_at: datetime | None
    tariff_window: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class EstimateRow:
    """The columns of one ``action_cost_estimates`` row the report reads."""

    action_kind: str
    action_key: str
    job_id: uuid.UUID | None
    e_usd: Decimal
    breakdown: Sequence[Mapping[str, Any]]
    created_at: datetime
    job_type: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ReportRow:
    """One action: estimate, fact, and where they part — all at the platform's
    tariff; ``real_cost_usd`` is what the providers billed for it."""

    action_kind: str
    action_key: str
    e_usd: Decimal
    fact_usd: Decimal
    deviation_usd: Decimal
    real_cost_usd: Decimal
    calls: int
    unknown_calls: int
    unknown_share: Decimal
    step_deviation: dict[str, Decimal]
    job_type: str | None = None

    def as_csv(self) -> dict[str, str]:
        """The row as the CSV writes it."""
        return {
            "action_kind": self.action_kind,
            "job_type": self.job_type or "",
            "action_key": self.action_key,
            "e_usd": str(self.e_usd),
            "fact_usd": str(self.fact_usd),
            "deviation_usd": str(self.deviation_usd),
            "real_cost_usd": str(self.real_cost_usd),
            "calls": str(self.calls),
            "unknown_calls": str(self.unknown_calls),
            "unknown_share": str(self.unknown_share),
            "step_deviation": "; ".join(
                f"{k}={v}" for k, v in sorted(self.step_deviation.items())
            ),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewSample:
    """The review estimates of test students, and the non-test students."""

    test_reviews: int
    excluded: bool
    non_test_students: int

    def line(self) -> str:
        """The report's line about the sample."""
        fate = "excluded" if self.excluded else "included (--include-test-students)"
        return (
            f"review: {self.test_reviews} estimate(s) of test students {fate}; "
            f"{self.non_test_students} distinct non-test student(s) in the sample"
        )


def select_reviews(
    estimates: Iterable[EstimateRow],
    students: Mapping[str, tuple[uuid.UUID, bool]],
    *,
    include_test_students: bool,
) -> tuple[list[EstimateRow], ReviewSample]:
    """The estimates the report compares (the module's rule).

    ``students`` maps a reviewed submission's id (a review's ``action_key``)
    to its student's id and mark. A review of a submission missing from it is
    kept and counts no student.
    """
    kept: list[EstimateRow] = []
    test_reviews = 0
    non_test: set[uuid.UUID] = set()
    for estimate in estimates:
        student = (
            students.get(estimate.action_key)
            if estimate.action_kind == ActionKind.REVIEW
            else None
        )
        if student is not None:
            student_id, is_test = student
            if is_test:
                test_reviews += 1
                if not include_test_students:
                    continue
            else:
                non_test.add(student_id)
        kept.append(estimate)
    return kept, ReviewSample(
        test_reviews=test_reviews,
        excluded=not include_test_students,
        non_test_students=len(non_test),
    )


def rows_of(
    estimate: EstimateRow,
    *,
    by_job: Mapping[uuid.UUID, Sequence[CallRow]],
    submission_jobs: Mapping[str, Sequence[uuid.UUID]],
) -> list[CallRow]:
    """The register rows of one action (the module's rule)."""
    kind = ActionKind(estimate.action_kind)
    if kind is ActionKind.REVIEW:
        jobs = submission_jobs.get(estimate.action_key, ())
        return [
            r
            for job in jobs
            for r in by_job.get(job, ())
            if r.action not in PREPARATION_STAGES
        ]
    if estimate.job_id is None:
        return []
    rows = list(by_job.get(estimate.job_id, ()))
    if kind is ActionKind.TASK_PREPARATION:
        stage = estimate.action_key.rsplit(":", 1)[-1]
        rows = [r for r in rows if r.action == stage]
    return rows


def _expected(
    row: CallRow,
    step: Mapping[str, Any] | None,
    models: Mapping[str, ModelConfig],
    at: datetime,
) -> Decimal | None:
    model = models.get(row.model_id or "")
    if step is not None and step.get("billed_seconds") is not None:
        return expected_call_cost(
            model,
            at=at,
            duration_sec=float(step["billed_seconds"]),
        )
    tokens_in = row.unit_in or row.unit_in_estimate
    tokens_out = row.unit_out or row.unit_out_estimate
    if step is not None:
        tokens_in = tokens_in or step.get("tokens_in")
        tokens_out = tokens_out or step.get("tokens_out")
    return expected_call_cost(
        model,
        at=at,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )


def compare(
    estimate: EstimateRow,
    rows: Iterable[CallRow],
    *,
    models: Mapping[str, ModelConfig],
) -> ReportRow:
    """Estimate against the fact of one action.

    An unknown row is priced at the moment it was sent: the window it fell in
    is known, and brings it to the platform's tariff as a written sum's does.
    """
    steps: dict[str, Mapping[str, Any]] = {}
    for s in estimate.breakdown:
        steps.setdefault(str(s["step"]), s)
    estimated_by_step = platform_costs(
        (
            (
                str(s["step"]),
                s.get("model"),
                s.get("window"),
                Decimal(str(s["cost_usd"])),
            )
            for s in estimate.breakdown
        ),
        models,
    )
    costs: list[tuple[str, str | None, str | None, Decimal]] = []
    calls = unknown = 0
    for row in rows:
        if row.provider is None:
            continue
        calls += 1
        if row.cost_kind == "unknown" or row.cost_usd is None:
            unknown += 1
            at = row.call_started_at or estimate.created_at
            value = _expected(row, steps.get(row.action), models, at) or Decimal(0)
            window: str | None = window_at(models.get(row.model_id or ""), at)
        else:
            value, window = row.cost_usd, row.tariff_window
        costs.append((row.action, row.model_id, window, value))
    fact_by_step = platform_costs(costs, models)
    fact = sum(fact_by_step.values(), Decimal(0))
    e_usd = platform_estimate(estimate.e_usd, estimate.breakdown, models)
    names = set(fact_by_step) | set(estimated_by_step)
    return ReportRow(
        action_kind=estimate.action_kind,
        job_type=estimate.job_type,
        action_key=estimate.action_key,
        e_usd=e_usd,
        fact_usd=fact,
        deviation_usd=fact - e_usd,
        real_cost_usd=sum((usd for *_, usd in costs), Decimal(0)),
        calls=calls,
        unknown_calls=unknown,
        unknown_share=(Decimal(unknown) / calls) if calls else Decimal(0),
        step_deviation={
            n: fact_by_step.get(n, Decimal(0)) - estimated_by_step.get(n, Decimal(0))
            for n in names
        },
    )
