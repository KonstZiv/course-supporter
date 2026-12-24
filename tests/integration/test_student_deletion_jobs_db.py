"""Б-2: a reviewed submission leaves neither comment nor reply in its job.

The deletion replaces only the old file name in ``jobs``
(``student_deletion/service.py``). That is enough for ``input_params``,
``result_data`` and ``stage_progress``: the comment and the replies reach
``homework_submissions`` and ``remark_comments``, not those columns. This walks
the successful path — the portal over HTTP, the body of the queue task with the
replies on, the deletion. A failed, held or retried run is not walked.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.storage.orm import Job
from course_supporter.storage.s3 import S3Client
from course_supporter.student_deletion import delete_student
from tests.integration.test_attempt_dedup_db import _UTF8_LF
from tests.integration.test_replies_student_path_e2e_db import (
    _FILENAME,
    _item_ids,
    _login,
    _read_review,
    _reply,
    _run_queue_task,
    portal,
    replies_on,
    s3,
    world,
)
from tests.integration.test_reply_answers_e2e_db import _RepliesRouter
from tests.integration.test_student_deletion_db import _db_hits

__all__ = ["portal", "replies_on", "s3", "world"]  # the road's fixtures

pytestmark = pytest.mark.requires_db

_SURNAME = "Petrenko"
_REPLY = f"I am Ivan {_SURNAME}"
_NOTE = f"Ivan {_SURNAME} here, please look at the second function."


async def test_the_jobs_never_hold_the_students_words(
    portal: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    world: dict[str, Any],
    s3: S3Client,
) -> None:
    auth = await _login(portal, world)

    async def _submit_and_review() -> uuid.UUID:
        response = await portal.post(
            f"/api/v1/portal/tasks/{world['doc_id']}/submissions",
            files={"file": (_FILENAME, _UTF8_LF, "text/plain")},
            data={"student_note": _NOTE},
            headers=auth,
        )
        assert response.status_code == 202, response.text
        submission_id = uuid.UUID(response.json()["submission_id"])
        router = _RepliesRouter(session_factory)
        await _run_queue_task(session_factory, world, s3, submission_id, router)
        return submission_id

    first_id = await _submit_and_review()
    item_id = _item_ids(await _read_review(portal, auth, first_id))[0]
    await _reply(portal, auth, first_id, item_id=item_id, kind="comment", body=_REPLY)
    second_id = await _submit_and_review()
    # The reply was answered: its copy is in the later review.
    second = await _read_review(portal, auth, second_id)
    assert [reply.said for reply in second.replies] == [_REPLY]

    async def _job_hits() -> dict[str, int]:
        hits = await _db_hits(session_factory, (_SURNAME,))
        return {place: n for place, n in hits.items() if place.startswith("jobs.")}

    async def _jobs() -> list[tuple[dict[str, Any] | None, dict[str, Any] | None]]:
        async with session_factory() as session:
            rows = await session.execute(
                select(Job.input_params, Job.result_data)
                .where(Job.subject_id.in_([first_id, second_id]))
                .order_by(Job.queued_at)
            )
            return list(rows.tuples())

    # The probe sees the words where they are; no column of a job is one.
    assert "remark_comments.body" in await _db_hits(session_factory, (_SURNAME,))
    assert await _job_hits() == {}
    expected = [({"submission_id": str(s)}, None) for s in (first_id, second_id)]
    assert await _jobs() == expected

    await delete_student(
        session_factory,
        s3,
        None,
        tenant=str(world["tenant_id"]),
        student_id=world["student_id"],
        actor="test",
        reason="ticket 1",
        dry_run=False,
    )

    assert await _db_hits(session_factory, (_SURNAME,)) == {}
    assert await _jobs() == expected
