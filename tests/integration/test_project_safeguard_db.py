"""The safeguard on a project's own stage (task 13b, step 2, addendum 2).

The operator's rule holds on every path: an earlier "met" stands only while
no block of the work the item depends on has changed since its origin — the
latest earlier submission where the model itself said "met". On a project
the origin's work is read as the project's door read it
(``project_submission.read_project_work``, through the production source
``earlier_review.DoorsEarlierWork``): the student's files against the
submission's own base, screened as the door screens them, so the origin's
blocks carry the keys this work's blocks do.

What is locked, on a live database, the real project stage, the real door
for this work and the real source for the origin's (a fake S3 alone):

* a project of two files — a change in the OTHER file keeps the "met" of one
  place, and the origin's file is downloaded once;
* a change in the block of the quote keeps nothing (``block_changed``), the
  quote still standing in it;
* the origin's work not read keeps nothing (``origin_unreadable``);
* the base's file is in neither work: an item of the whole work, the work
  unchanged, is kept — the origin read against its base, never as a text
  task's archive.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework import project_submission as door_module
from course_supporter.homework.criteria_form import Criterion, criteria_to_document
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.earlier_review import DoorsEarlierWork
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    load_path_config,
)
from course_supporter.homework.path_stages import (
    PROJECT_CRITERIA_EVALUATION,
    StageContext,
    StageOutcome,
    get_stage_executor,
)
from course_supporter.models.source import AssignmentType
from course_supporter.normalizer import manifest_to_jsonb, normalize_archive
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    ProjectBase,
    Student,
    SubmissionCriterionVerdict,
    Tenant,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.student_repository import StudentRepository
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
    VerdictRecord,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.recorded_project import read_project
from tests.integration.test_project_stages_db import _provider, _router
from tests.unit.test_project_submission import _zip_bytes

pytestmark = pytest.mark.requires_db

_REPO_ROOT = Path(__file__).resolve().parents[2]

# The author's base: a README the student leaves as it was — the author's,
# never the student's work, on both sides.
_README = "# Line statistics\n"
_BASE = {"README.md": _README.encode()}

_STATS = (
    "def mean_length(lines):\n"  # 1
    "    if not lines:\n"  # 2
    "        return 0.0\n"  # 3
    "    return sum(len(line) for line in lines) / len(lines)\n"  # 4
    "\n"  # 5
    "\n"  # 6
    "def longest(lines):\n"  # 7
    '    return max(lines, key=len, default="")\n'  # 8
)
# Line 4 of ``stats.py``: the "met" of c1, an item of one place.
_QUOTE = "return sum(len(line) for line in lines) / len(lines)"
# The same function, another line of it changed; the quote still stands.
_STATS_BLOCK_CHANGED = _STATS.replace(
    "    if not lines:\n", "    if len(lines) == 0:\n"
)

_REPORT = (
    "from stats import mean_length\n"  # 1
    "\n"  # 2
    "\n"  # 3
    "def report(lines):\n"  # 4
    "    print(mean_length(lines))\n"  # 5
)
_REPORT_CHANGED = _REPORT + "    print(len(lines))\n"


def _project(*, stats: str, report: str) -> dict[str, bytes]:
    return {
        "README.md": _README.encode(),
        "stats.py": stats.encode(),
        "report.py": report.encode(),
    }


def _criterion(cid: str, weight: str, scope: str | None) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}",
            "evidence": f"What shows {cid}",
            "weight": weight,
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [],
            "scope": scope,
        }
    )


# c1 — of one place (``stats.py``'s function); c2 — of the whole work.
_CRITERIA = (_criterion("c1", "must", "place"), _criterion("c2", "should", "work"))

_C2_QUOTE = "print(mean_length(lines))"


def _answer(*, c1_met: bool, c2_met: bool) -> str:
    def verdict(cid: str, met: bool, quote: str) -> dict[str, Any]:
        if met:
            return {"id": cid, "verdict": "met", "quote": quote, "missing": None}
        return {"id": cid, "verdict": "not_met", "quote": None, "missing": "Немає."}

    return json.dumps(
        {"verdicts": [verdict("c1", c1_met, _QUOTE), verdict("c2", c2_met, _C2_QUOTE)]},
        ensure_ascii=False,
    )


# The model now says c1 is not met: only the safeguard can keep it.
_C1_NOT_MET = _answer(c1_met=False, c2_met=True)


class _S3:
    """The origin's file as S3 holds it: ``download_file`` alone is asked."""

    def __init__(self, tmp_path: Path, files: dict[str, bytes]) -> None:
        self._tmp = tmp_path
        self._files = files
        self.downloaded: list[str] = []

    @staticmethod
    def extract_key(url: str) -> str | None:
        return url.removeprefix("s3://bucket/")

    async def download_file(self, key: str) -> Path:
        self.downloaded.append(key)
        if key not in self._files:
            msg = f"no object {key}"
            raise FileNotFoundError(msg)
        path = self._tmp / f"{uuid.uuid4().hex}.zip"
        path.write_bytes(self._files[key])
        return path


@pytest.fixture()
async def doc(db_session: AsyncSession, seed_tenant: Tenant) -> AuthoredDocument:
    root: CourseNode = make_root_course_node(
        tenant_id=seed_tenant.id, title="Course", order=0
    )
    db_session.add(root)
    await db_session.flush()
    document = AuthoredDocument(
        course_node_id=root.id,
        course_root_id=root.id,
        source_type="text",
        source_url=f"https://example.com/{uuid.uuid4().hex}",
        task_type="project",
    )
    db_session.add(document)
    await db_session.flush()
    return document


@pytest.fixture()
async def base(db_session: AsyncSession, doc: AuthoredDocument) -> ProjectBase:
    snapshot = normalize_archive(_zip_bytes(_BASE), archive_kind="zip")
    row = ProjectBase(
        authored_document_id=doc.id,
        version=1,
        archive_key="k/v1/original.zip",
        snapshot_key="k/v1/snapshot.zip",
        snapshot_hash=snapshot.snapshot_hash,
        manifest=manifest_to_jsonb(snapshot.manifest),
        state="ready",
    )
    db_session.add(row)
    await db_session.flush()
    return row


@pytest.fixture()
async def student(db_session: AsyncSession, seed_tenant: Tenant) -> Student:
    return await StudentRepository(db_session).create(
        tenant_id=seed_tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )


@pytest.fixture()
async def listed(
    db_session: AsyncSession, doc: AuthoredDocument, monkeypatch: pytest.MonkeyPatch
) -> CriteriaInForce:
    edit = await TaskCriteriaOverrideRepository(db_session).replace(
        authored_document_id=doc.id,
        source_content_hash="h" * 64,
        source_task_type="project",
        criteria=criteria_to_document(_CRITERIA),
    )
    in_force = CriteriaInForce(
        criteria=_CRITERIA, layer=CriteriaLayer.AUTHOR, source_id=edit.id
    )

    class _Source:
        async def get_or_compose(self, _document_id: uuid.UUID) -> CriteriaInForce:
            return in_force

    monkeypatch.setattr(
        "course_supporter.homework.criteria_evaluation.build_criteria_list_service",
        lambda *_args, **_kwargs: _Source(),
    )
    return in_force


async def _submission(
    session: AsyncSession,
    doc: AuthoredDocument,
    student: Student,
    base: ProjectBase,
    name: str,
) -> HomeworkSubmission:
    return await HomeworkRepository(session).create(
        tenant_id=student.tenant_id,
        student_id=student.id,
        course_node_id=doc.course_root_id,
        node_id=doc.course_node_id,
        authored_document_id=doc.id,
        file_url=f"s3://bucket/{name}",
        file_type="application/zip",
        original_filename="proj.zip",
        base_id=base.id,
    )


def _met(
    item_id: str, weight: WeightCategory, quote: str, file: str, line: int
) -> VerdictRecord:
    """A "met" the model itself said."""
    return VerdictRecord(
        item_id=item_id,
        item_kind=VerdictItemKind.CRITERION,
        weight=weight,
        verdict=VerdictValue.MET,
        model_verdict=VerdictValue.MET,
        quote=quote,
        quote_file=file,
        quote_lines=(line, line),
    )


# The origin said c1 is met on ``stats.py`` line 4…
_C1_MET = _met("c1", WeightCategory.MUST, _QUOTE, "stats.py", 4)
# …and c2 on ``report.py`` line 5.
_C2_MET = _met("c2", WeightCategory.SHOULD, _C2_QUOTE, "report.py", 5)


async def _origin(
    session: AsyncSession,
    listed: CriteriaInForce,
    origin: HomeworkSubmission,
    records: list[VerdictRecord],
) -> None:
    """The origin's rows: what the model itself said was met."""
    await SubmissionVerdictRepository(session).replace_for_submission(
        tenant_id=origin.tenant_id,
        submission_id=origin.id,
        criteria_layer=listed.layer,
        criteria_source_id=listed.source_id,
        records=records,
    )


async def _now(
    monkeypatch: pytest.MonkeyPatch, *, stats: str, report: str
) -> DoorReading:
    """This work as the real project door reads it against the same base.

    The helper stands a fake in for the base's repository while the door
    runs; the real one is put back, so the origin's base is read from its row.
    """
    reading = await read_project(
        monkeypatch, base=_BASE, project=_project(stats=stats, report=report)
    )
    monkeypatch.setattr(door_module, "ProjectBaseRepository", ProjectBaseRepository)
    return reading


async def _evaluate(
    session: AsyncSession,
    current: HomeworkSubmission,
    reading: DoorReading,
    s3: _S3,
    answer: str,
) -> dict[str, SubmissionCriterionVerdict]:
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    context = StageContext(
        session=session,
        router=_router(_provider(answer)),
        submission=current,
        submission_text=reading.text,
        language="ukr",
        path_key=PathKey(AssignmentType.PROJECT, SubmissionState.FIRST),
        stage_name=PROJECT_CRITERIA_EVALUATION,
        stage=config.stages[PROJECT_CRITERIA_EVALUATION],
        session_factory=None,  # type: ignore[arg-type]
        door=reading,
        work=reading.files,
        earlier_work=DoorsEarlierWork(s3),  # type: ignore[arg-type]
    )

    outcome = await get_stage_executor(PROJECT_CRITERIA_EVALUATION)(context)

    assert outcome == StageOutcome.ok()
    rows = await SubmissionVerdictRepository(session).list_for_submission(
        tenant_id=current.tenant_id, submission_id=current.id
    )
    return {row.item_id: row for row in rows}


def _events(logs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == name]


@pytest.mark.usefixtures("listed")
class TestTheSafeguardOfAProject:
    async def _run(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        doc: AuthoredDocument,
        student: Student,
        base: ProjectBase,
        listed: CriteriaInForce,
        now_stats: str,
        now_report: str,
        origin_held: bool = True,
        origin_said: tuple[VerdictRecord, ...] = (_C1_MET,),
        answer: str = _C1_NOT_MET,
    ) -> tuple[HomeworkSubmission, dict[str, SubmissionCriterionVerdict], _S3, Any]:
        origin = await _submission(session, doc, student, base, "origin/proj.zip")
        await _origin(session, listed, origin, list(origin_said))
        current = await _submission(session, doc, student, base, "now/proj.zip")
        held = (
            {"origin/proj.zip": _zip_bytes(_project(stats=_STATS, report=_REPORT))}
            if origin_held
            else {}
        )
        s3 = _S3(tmp_path, held)
        reading = await _now(monkeypatch, stats=now_stats, report=now_report)
        assert [file.name for file in reading.files] == ["report.py", "stats.py"]

        with capture_logs() as logs:
            rows = await _evaluate(session, current, reading, s3, answer)
        return origin, rows, s3, logs

    async def test_a_change_in_the_other_file_keeps_the_met_of_one_place(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        doc: AuthoredDocument,
        student: Student,
        base: ProjectBase,
        listed: CriteriaInForce,
    ) -> None:
        origin, rows, s3, logs = await self._run(
            db_session,
            monkeypatch,
            tmp_path,
            doc=doc,
            student=student,
            base=base,
            listed=listed,
            now_stats=_STATS,
            now_report=_REPORT_CHANGED,
        )

        c1 = rows["c1"]
        assert (c1.verdict, c1.model_verdict) == (
            VerdictValue.MET,
            VerdictValue.NOT_MET,
        )
        assert (c1.safeguard_fired, c1.safeguard_submission_id) == (True, origin.id)
        assert (c1.quote_file, c1.quote_line_start) == ("stats.py", 4)
        kept = _events(logs, "criteria_evaluation_safeguard_kept")
        assert [
            (e["item_id"], e["earlier_submission_id"], e["scope"]) for e in kept
        ] == [("c1", str(origin.id), "place")]
        assert _events(logs, "criteria_evaluation_safeguard_declined") == []
        assert s3.downloaded == ["origin/proj.zip"], "the origin's file, once"

    async def test_a_change_in_the_block_of_the_quote_keeps_nothing(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        doc: AuthoredDocument,
        student: Student,
        base: ProjectBase,
        listed: CriteriaInForce,
    ) -> None:
        """Another line of the quote's function changed; the quote stands."""
        assert _QUOTE in _STATS_BLOCK_CHANGED
        origin, rows, _, logs = await self._run(
            db_session,
            monkeypatch,
            tmp_path,
            doc=doc,
            student=student,
            base=base,
            listed=listed,
            now_stats=_STATS_BLOCK_CHANGED,
            now_report=_REPORT,
        )

        c1 = rows["c1"]
        assert (c1.verdict, c1.safeguard_submission_id) == (VerdictValue.NOT_MET, None)
        declined = _events(logs, "criteria_evaluation_safeguard_declined")
        assert [
            (e["item_id"], e["reason"], e["scope"], e["origin_submission_id"])
            for e in declined
        ] == [("c1", "block_changed", "place", str(origin.id))]

    async def test_an_origin_work_not_read_keeps_nothing(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        doc: AuthoredDocument,
        student: Student,
        base: ProjectBase,
        listed: CriteriaInForce,
    ) -> None:
        _, rows, s3, logs = await self._run(
            db_session,
            monkeypatch,
            tmp_path,
            doc=doc,
            student=student,
            base=base,
            listed=listed,
            now_stats=_STATS,
            now_report=_REPORT,
            origin_held=False,
        )

        c1 = rows["c1"]
        assert (c1.verdict, c1.safeguard_submission_id) == (VerdictValue.NOT_MET, None)
        reasons = [
            e["reason"] for e in _events(logs, "criteria_evaluation_safeguard_declined")
        ]
        assert reasons == ["origin_unreadable"]
        [unread] = _events(logs, "criteria_evaluation_origin_unreadable")
        assert unread["error"] == "FileNotFoundError"
        assert s3.downloaded == ["origin/proj.zip"]

    async def test_the_bases_file_is_no_part_of_the_whole_work(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        doc: AuthoredDocument,
        student: Student,
        base: ProjectBase,
        listed: CriteriaInForce,
    ) -> None:
        """c2 is of the whole work, and the work did not change: kept. The
        archive holds the base's ``README.md`` both times; read as the door
        reads it, against the base, it is in neither work — read as a text
        task's archive, it would be in the origin's alone, and the work would
        look changed."""
        origin, rows, _, logs = await self._run(
            db_session,
            monkeypatch,
            tmp_path,
            doc=doc,
            student=student,
            base=base,
            listed=listed,
            now_stats=_STATS,
            now_report=_REPORT,
            origin_said=(_C1_MET, _C2_MET),
            answer=_answer(c1_met=True, c2_met=False),
        )

        c2 = rows["c2"]
        assert (c2.verdict, c2.model_verdict) == (
            VerdictValue.MET,
            VerdictValue.NOT_MET,
        )
        assert c2.safeguard_submission_id == origin.id
        kept = _events(logs, "criteria_evaluation_safeguard_kept")
        assert [(e["item_id"], e["scope"]) for e in kept] == [("c2", "work")]
        assert _events(logs, "criteria_evaluation_safeguard_declined") == []
