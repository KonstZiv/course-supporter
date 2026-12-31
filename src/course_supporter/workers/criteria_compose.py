"""The work that composes a task's criteria list at the author's request (DD-SP-DR).

The author asks for a list by a button — ``POST /documents/{id}/criteria/compose``,
or a section's — and this is the work that request queues; since M-71 nothing
else composes a list. It decides nothing about composing and nothing about money:
both belong to
:class:`~course_supporter.homework.criteria_list_service.CriteriaListService`.
What this body adds is only the road around it:

1. **Compose** — ``get_or_compose``. A list already in force is returned as it
   is, without a model call. When the author asked for a new list in the place
   of the one in force (``again`` in the job's ``input_params``, M-67) —
   ``compose_again``: the old list stays in force until the new one is stored,
   and stays if none is. Either way the price of the moment the author asked
   (``price_units`` there) is the most the author is charged: the work may start
   hours later, at another price. The work has ``COMPOSITION_TIME_LIMIT`` from
   the first start of its job; run again after that, or closed by a new request
   meanwhile, it composes nothing.
2. **Continue the waiting** — the same rule the author's edit follows
   (:func:`~course_supporter.homework.path_continuation.resume_awaiting_criteria`):
   students' works held for this list are put back in the queue. Usually there
   are none. Best-effort: the list is stored, and the worker's start and the
   author's edit are the other entries.

A model's refusal — funds or a ceiling — is not an error of this work: the
service records it on the list row, the author reads it (``not_composed`` and
its ``reason_code``), and the job ends ``complete`` with the outcome in its
result. A list composed again has no row to record a refusal on — the live one
is the old list's — so its ``stop`` in the job's result is the record, and the
author's reading takes ``again_reason_code`` from it. A defect raises, and the
seam fails the job.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.homework.criteria_list_service import (
    COMPOSITION_TIME_LIMIT,
    CriteriaInForce,
    build_criteria_list_service,
)
from course_supporter.homework.path_continuation import resume_awaiting_criteria
from course_supporter.jobs.execution_seam import through_seam
from course_supporter.storage.job_repository import JobRepository

logger = structlog.get_logger(__name__)


@through_seam()
async def arq_compose_criteria(
    ctx: dict[str, Any],
    job_id: str,  # UUID as string (ARQ JSON serialization)
    authored_document_id: str,  # UUID as string
) -> dict[str, Any]:
    """Compose the criteria list of one task's current version, or record why not.

    Wrapped by the L2 execution seam: the seam owns the ``Job.status``
    lifecycle and sets the register's job and tenant, so every model call this
    body makes leaves its row and is charged to this job (KD5, BIL-E).

    Returns the dict the seam persists to ``Job.result_data``.
    """
    log = logger.bind(job_id=job_id, authored_document_id=authored_document_id)
    session_factory = ctx["session_factory"]
    document_id = uuid.UUID(authored_document_id)

    service = build_criteria_list_service(
        session_factory, ctx["stage_router"], shadow_estimate=True
    )
    asked, started_at = await _what_was_asked(session_factory, uuid.UUID(job_id))
    price_cap_units: int | None = asked.get("price_units")
    deadline = started_at + COMPOSITION_TIME_LIMIT if started_at is not None else None
    if asked.get("again"):
        outcome = await service.compose_again(
            document_id,
            job_id=uuid.UUID(job_id),
            price_cap_units=price_cap_units,
            deadline=deadline,
        )
    else:
        outcome = await service.get_or_compose(
            document_id,
            job_id=uuid.UUID(job_id),
            price_cap_units=price_cap_units,
            deadline=deadline,
        )
    if not isinstance(outcome, CriteriaInForce):
        stop = outcome.stop.value if outcome.stop is not None else None
        log.info(
            "criteria_composition.unavailable", reason=outcome.reason.value, stop=stop
        )
        return {"state": "unavailable", "reason": outcome.reason.value, "stop": stop}

    await _continue_the_waiting(ctx, job_id=uuid.UUID(job_id), document_id=document_id)
    log.info("criteria_composition.ready", layer=outcome.layer.value)
    return {
        "state": "ready",
        "layer": outcome.layer.value,
        "criteria": len(outcome.criteria),
    }


async def _what_was_asked(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> tuple[dict[str, Any], datetime | None]:
    """The author's request, as ``enqueue_criteria_composition`` recorded it, and
    when its job started — first, if it runs again."""
    async with session_factory() as session:
        job = await JobRepository(session).get_by_id(job_id)
    if job is None:
        return {}, None
    return job.input_params or {}, job.started_at


async def _continue_the_waiting(
    ctx: dict[str, Any], *, job_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    """Put back the works that wait for the list now in force; never raises.

    The same rule as the author's edit: one entry among three
    (``PRE-FLIGHT.md`` 9.2). A queue that refuses must not cost the author a
    list that is already stored.
    """
    arq = ctx.get("redis")
    if arq is None:
        return
    try:
        async with ctx["session_factory"]() as session:
            job = await JobRepository(session).get_by_id(job_id)
            if job is None or job.tenant_id is None:
                return
            await resume_awaiting_criteria(
                session,
                arq,
                tenant_id=job.tenant_id,
                authored_document_id=document_id,
            )
    except Exception:
        logger.warning(
            "criteria_composition_continuation_failed",
            authored_document_id=str(document_id),
            exc_info=True,
        )
