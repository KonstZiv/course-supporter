"""The work that answers one reply of the student at once (M-74).

The button of the portal queues it (``homework/answer_now.py``) on the
``homework`` queue; what it does is ``homework/reply_answering.py``. This body
adds the road around it: the time the answer may take, and the units back when
none was given.

The limit is what makes a killed worker visible: a job at work for longer has
nobody behind it (``storage/reply_answer_jobs.py``).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import structlog

from course_supporter.billing import reply_answers
from course_supporter.homework.reply_answering import answer_reply
from course_supporter.jobs.execution_seam import SeamTerminal, through_seam
from course_supporter.storage.reply_answer_jobs import ANSWER_TIME_LIMIT

logger = structlog.get_logger(__name__)


async def _units_back(
    ctx: dict[str, Any], job_id: str, reply_id: str, *, outcome: SeamTerminal
) -> None:
    """No answer, no charge: release the reserve of a job that gave none.

    Best-effort: should it fail, the next press or the scheduler releases it.
    """
    if outcome.status == "complete":
        return
    try:
        async with ctx["session_factory"]() as session:
            await reply_answers.release(session, uuid.UUID(job_id))
            await session.commit()
    except Exception:
        logger.warning("reply_answer_release_failed", job_id=job_id, exc_info=True)


@through_seam(on_terminal=_units_back)
async def arq_answer_reply(
    ctx: dict[str, Any],
    job_id: str,  # UUID as string (ARQ JSON serialization)
    reply_id: str,  # UUID as string
) -> dict[str, Any]:
    """Answer the reply, within :data:`ANSWER_TIME_LIMIT`; the seam owns the job."""
    async with asyncio.timeout(ANSWER_TIME_LIMIT.total_seconds()):
        return await answer_reply(
            ctx["session_factory"],
            router=ctx["stage_router"],
            s3=ctx["s3_client"],
            job_id=uuid.UUID(job_id),
            reply_id=uuid.UUID(reply_id),
        )
