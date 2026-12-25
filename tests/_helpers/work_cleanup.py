"""Remove the submissions and jobs a test committed for one tenant.

A submission a test leaves behind stays in the database for good: one held in
``awaiting_funds`` is read again by every later run of
``billing/resume_funded.py``. A test that commits submissions removes them.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.storage.orm import (
    ActionCostEstimate,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
)


async def drop_work_of_tenant(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> None:
    """Delete the tenant's submissions and jobs, and what hangs off them.

    Nothing deletes a job's calls or the estimate rows by cascade, and a job
    outlives its tenant (SET NULL), so each is deleted here; the calls before
    their jobs. A submission's verdicts, explanations, link candidates and
    remark comments go with it by cascade.
    """
    async with session_factory() as session:
        jobs = select(Job.id).where(Job.tenant_id == tenant_id)
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id.in_(jobs))
        )
        await session.execute(
            delete(ActionCostEstimate).where(ActionCostEstimate.tenant_id == tenant_id)
        )
        await session.execute(
            delete(HomeworkSubmission).where(HomeworkSubmission.tenant_id == tenant_id)
        )
        await session.execute(delete(Job).where(Job.tenant_id == tenant_id))
        await session.commit()
