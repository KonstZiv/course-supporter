"""The migration of the hint's rung on a verdict row (task 12b).

``task12b_hint_rung`` adds ``submission_criterion_verdicts.hint_rung`` — a
nullable ``SMALLINT`` with ``CHECK (hint_rung BETWEEN 1 AND 3)``. What is locked
here, against the real schema:

* one head, with the revision in its history over the revision it was
  written on (a later revision may sit above it);
* down below the revision and up again: the column and its CHECK go and come
  back, the column's comment is the ORM's;
* the database refuses 0 and 4 by that CHECK alone, and admits 1, 2, 3 and
  NULL.

The up-down-up test runs first in the file, so the CHECK the refusals meet is
the one the migration just created. Requires ``docker compose up -d``; run with
``--run-db``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.config import get_settings
from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.remark_kinds import RemarkState
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    SubmissionCriterionVerdict,
    Tenant,
)
from course_supporter.storage.student_repository import StudentRepository

pytestmark = pytest.mark.requires_db

REVISION = "task12b_hint_rung"
BELOW = "criteria_composition_jobtype"
_VERDICTS = "submission_criterion_verdicts"
_CHECK = "ck_submission_criterion_verdicts_hint_rung"

_CONSTRAINT = text(
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE conrelid = CAST(:t AS regclass) AND conname = :name"
)
_COMMENT = text(
    "SELECT col_description(a.attrelid, a.attnum) FROM pg_attribute a "
    "WHERE a.attrelid = CAST(:t AS regclass) AND a.attname = :column "
    "AND NOT a.attisdropped"
)


def test_one_head_with_the_revision_over_the_composition_job_type() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    heads = script.get_heads()
    revision = script.get_revision(REVISION)

    assert len(heads) == 1
    assert REVISION in {rev.revision for rev in script.walk_revisions("base", heads[0])}
    assert revision is not None
    assert revision.down_revision == BELOW


def test_up_down_up_takes_the_column_and_its_check_and_brings_them_back() -> None:
    cfg = Config("alembic.ini")
    head = ScriptDirectory.from_config(cfg).get_current_head()
    engine = create_engine(get_settings().database_url)
    where = {"t": _VERDICTS, "name": _CHECK}
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, BELOW)
        with engine.connect() as conn:
            columns = {c["name"] for c in inspect(conn).get_columns(_VERDICTS)}
            assert "hint_rung" not in columns
            assert conn.execute(_CONSTRAINT, where).all() == []
    finally:
        command.upgrade(cfg, "head")
    try:
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == head
            [column] = [
                c
                for c in inspect(conn).get_columns(_VERDICTS)
                if c["name"] == "hint_rung"
            ]
            assert column["nullable"] is True
            assert str(column["type"]) == "SMALLINT"
            assert conn.scalar(_CONSTRAINT, where) == (
                "CHECK (((hint_rung >= 1) AND (hint_rung <= 3)))"
            )
            orm_comment = SubmissionCriterionVerdict.__table__.c.hint_rung.comment
            assert (
                conn.scalar(_COMMENT, {"t": _VERDICTS, "column": "hint_rung"})
                == orm_comment
            )
    finally:
        engine.dispose()


@pytest.fixture()
async def submission(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_root_node: CourseNode,
    seed_material_entry: AuthoredDocument,
) -> HomeworkSubmission:
    student = await StudentRepository(db_session).create(
        tenant_id=seed_tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )
    return await HomeworkRepository(db_session).create(
        tenant_id=seed_tenant.id,
        student_id=student.id,
        course_node_id=seed_root_node.id,
        node_id=seed_root_node.id,
        authored_document_id=seed_material_entry.id,
        file_url="s3://bucket/solution.py",
        file_type="text/plain",
        original_filename="solution.py",
    )


def _open_criterion(submission: HomeworkSubmission, **overrides: Any) -> dict[str, Any]:
    """A row every other CHECK admits: a criterion not met, its remark open."""
    row: dict[str, Any] = {
        "tenant_id": submission.tenant_id,
        "submission_id": submission.id,
        "criteria_layer": CriteriaLayer.MODEL.value,
        "criteria_source_id": uuid.uuid4(),
        "item_id": "c1",
        "item_kind": VerdictItemKind.CRITERION.value,
        "weight": WeightCategory.MUST.value,
        "verdict": VerdictValue.NOT_MET.value,
        "model_verdict": VerdictValue.NOT_MET.value,
        "missing": "No function computes the total.",
        "remark_state": RemarkState.OPEN.value,
    }
    row.update(overrides)
    return row


async def _write(session: AsyncSession, row: dict[str, Any]) -> None:
    session.add(SubmissionCriterionVerdict(**row))
    await session.flush()


class TestTheDatabaseHoldsTheThreeRungs:
    @pytest.mark.parametrize("rung", [1, 2, 3, None])
    async def test_a_rung_of_the_three_or_none_is_admitted(
        self, db_session: AsyncSession, submission: HomeworkSubmission, rung: int | None
    ) -> None:
        await _write(db_session, _open_criterion(submission, hint_rung=rung))

    @pytest.mark.parametrize("rung", [0, 4])
    async def test_a_rung_outside_the_three_is_refused_by_its_check(
        self, db_session: AsyncSession, submission: HomeworkSubmission, rung: int
    ) -> None:
        with pytest.raises(IntegrityError, match=_CHECK):
            await _write(db_session, _open_criterion(submission, hint_rung=rung))
