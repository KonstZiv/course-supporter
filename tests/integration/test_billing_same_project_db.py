"""The same project sent again is free before it is sent, on a real database.

The run gives the same work its earlier review for nothing (task 13, K3); the
price asked before the submission did not know it of a project, whose archive it
does not read: the student was shown the usual price, and one without units was
refused a copy that costs nothing. The archive is now known by its bytes —
``homework_submissions.file_hash`` of an earlier attempt — and never opened.

* free: the same bytes, everything the copy asks for unchanged — in the price
  and at the doors, for a student without units;
* the usual price: any one of the conditions broken, on its own — the kind of
  archive the bytes are read as among them;
* the whole way: a first project through the doors and the real run, the same
  archive again through both — the run makes the copy, and nothing is charged.

Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
import uuid
import zipfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import Response
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_student, get_s3_client
from course_supporter.auth.context import StudentContext
from course_supporter.billing import funds, quotes
from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework.criteria_form import criteria_to_document
from course_supporter.homework.evaluator_version import (
    EVALUATOR_VERSION_RECEIPT_KEY,
    evaluator_version,
)
from course_supporter.homework.path_config import get_path_config
from course_supporter.homework.project_submission import _submission_snapshot_key
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import ReviewStructureV1, Verdict
from course_supporter.models.source import AssignmentType
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSummary,
    HomeworkSubmission,
    Job,
    Student,
    StudentEnrollment,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.s3 import S3Client
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.path_config import shipped_with_replies_for
from tests._helpers.recorded_project import PROJECT
from tests._helpers.remark_comments import a_stored_comment
from tests._helpers.work_cleanup import drop_work_of_tenant
from tests.integration import test_project_review_e2e_db as project_walk
from tests.integration.test_billing_charging_db import balance, reservations, sums
from tests.integration.test_billing_quotes_routes_db import (
    World,
    _charging_on,  # noqa: F401 - the fixture: charging on, test mode off
    _client,
    buy,
    signed_in,  # noqa: F401 - the fixture: the student's and the author's session
    world,  # noqa: F401 - the fixture: a course, its tasks and a student
)
from tests.integration.test_billing_shown_price_cap_db import (
    _run_out_of_test_mode,  # noqa: F401 - the fixture: the run is charged
    storage,  # noqa: F401 - the fixture: the storage and the queue of the doors
)
from tests.integration.test_project_review_e2e_db import (
    _CRITERIA,
    _Submitted,
    s3_client,  # noqa: F401 - the fixture: the real storage
)
from tests.integration.test_project_review_e2e_db import (
    world as project_world,  # noqa: F401 - the fixture: the recorded project
)

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]

FINGERPRINT = "a" * 64
BASE_1, BASE_2 = "1" * 64, "2" * 64


def _zip(content: bytes, *, level: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", level) as archive:
        archive.writestr(zipfile.ZipInfo("main.py"), content, level)
    return buf.getvalue()


ARCHIVE = _zip(b"print('hi')\n" * 50)
PACKED_ANOTHER_WAY = _zip(b"print('hi')\n" * 50, level=zipfile.ZIP_STORED)


# ── The world: a project with a base, its list and one reviewed attempt ─


@dataclass(frozen=True)
class Project:
    """The student's reviewed attempt at a project, ready to be sent again."""

    world: World
    sessions: Sessions
    attempt_id: uuid.UUID

    async def price(
        self, data: bytes = ARCHIVE, *, name: str = "project.zip", **form: str
    ) -> dict[str, Any]:
        """What the form shows for the archive."""
        async with _client() as client:
            response = await client.post(
                f"/api/v1/portal/tasks/{self.world.task_id}/estimate",
                files={"file": (name, data, "application/zip")},
                data=form,
            )
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    async def send(
        self,
        data: bytes = ARCHIVE,
        *,
        name: str = "project.zip",
        base: str = BASE_1,
        **form: str,
    ) -> Response:
        async with _client() as client:
            return await client.post(
                f"/api/v1/portal/tasks/{self.world.task_id}/submissions",
                files={"file": (name, data, "application/zip")},
                data={"base_snapshot_hash": base, **form},
            )

    async def attempt(self, **values: Any) -> None:
        """Rewrite the earlier attempt's row."""
        async with self.sessions() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == self.attempt_id)
                .values(**values)
            )
            await session.commit()

    async def add_base(self, snapshot_hash: str) -> uuid.UUID:
        return await _a_base(self.sessions, self.world.task_id, snapshot_hash)


async def _a_base(
    sessions: Sessions, task_id: uuid.UUID, snapshot_hash: str
) -> uuid.UUID:
    async with sessions() as session:
        bases = ProjectBaseRepository(session)
        base = await bases.create_version(
            authored_document_id=task_id, archive_key=f"k/{uuid.uuid4()}/base.zip"
        )
        await bases.mark_ready(
            base.id,
            snapshot_key="k/snapshot.zip",
            snapshot_hash=snapshot_hash,
            manifest={"schema": 1},
        )
        await session.commit()
        return base.id


async def _a_list(sessions: Sessions, task_id: uuid.UUID) -> uuid.UUID:
    """The author's list of the project; the one in force from now on."""
    async with sessions() as session:
        task = await session.get(AuthoredDocument, task_id)
        assert task is not None
        assert task.content_hash is not None
        edit = await TaskCriteriaOverrideRepository(session).replace(
            authored_document_id=task_id,
            source_content_hash=task.content_hash,
            source_task_type="project",
            criteria=criteria_to_document(_CRITERIA),
        )
        await session.commit()
        return edit.id


@pytest.fixture()
async def project(
    session_factory: Sessions,
    world: World,  # noqa: F811
    storage: AsyncMock,  # noqa: F811
) -> Project:
    """The world's task as a project; ``ARCHIVE`` sent once and reviewed, with
    everything the copy rule asks for in place."""
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == world.task_id)
            .values(task_type="project")
        )
        await session.commit()
    base_id = await _a_base(session_factory, world.task_id, BASE_1)
    list_id = await _a_list(session_factory, world.task_id)
    review = ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language="ukr",
        verdict=Verdict(passed=True, why="Усе на місці."),
    )
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world.task_id)
        assert task is not None
        attempt = HomeworkSubmission(
            tenant_id=world.tenant_id,
            student_id=world.student_id,
            course_node_id=world.course_id,
            node_id=world.course_id,
            authored_document_id=world.task_id,
            file_url="s3://bucket/homework/project.zip",
            file_type="application/zip",
            original_filename="project.zip",
            file_hash=hashlib.sha256(ARCHIVE).hexdigest(),
            base_id=base_id,
            status="completed",
            attempt_no=1,
            fingerprint=FINGERPRINT,
            task_version=task.content_hash,
            attempt_receipt={
                EVALUATOR_VERSION_RECEIPT_KEY: evaluator_version(
                    AssignmentType.PROJECT, get_path_config()
                )
            },
            review_result=review.model_dump(mode="json"),
            review_markdown=assemble_review(review),
            score=100,
            created_at=datetime.now(UTC) - timedelta(hours=1),
        )
        session.add(attempt)
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO submission_criterion_verdicts (id, tenant_id,"
                " submission_id, criteria_layer, criteria_source_id, item_id,"
                " item_kind, weight, verdict, model_verdict, quote) VALUES"
                " (:id, :tenant, :submission, :layer, :source, 'c1',"
                " 'criterion', 'must', 'met', 'met', 'print')"
            ),
            {
                "id": uuid.uuid4(),
                "tenant": world.tenant_id,
                "submission": attempt.id,
                "layer": CriteriaLayer.AUTHOR.value,
                "source": list_id,
            },
        )
        await session.commit()
        return Project(world, session_factory, attempt.id)


# ── Free, and every condition of it ───────────────────────────────────


class TestTheSameArchive:
    async def test_it_costs_nothing_and_needs_no_units(self, project: Project) -> None:
        """(14) In the price and at the doors, for a student without units."""
        shown = await project.price()
        sent = await project.send(shown_price_units="0")

        assert (shown["price_units"], shown["enough"]) == (0, True)
        assert shown["available_units"] == 0
        assert sent.status_code == 202, sent.text
        async with project.sessions() as session:
            taken = await session.get(
                HomeworkSubmission, uuid.UUID(sent.json()["submission_id"])
            )
        assert taken is not None
        assert taken.price_cap_units == 0
        assert taken.copy_of_submission_id == project.attempt_id

    async def test_another_archive_has_the_usual_price(self, project: Project) -> None:
        await _is_paid(project, data=_zip(b"print('bye')\n" * 50))

    async def test_the_same_files_packed_another_way_have_the_usual_price(
        self, project: Project
    ) -> None:
        """The stated limit: the archive is known by its bytes. Its review is
        still the copy, so it is charged 0 and not the price shown."""
        await _is_paid(project, data=PACKED_ANOTHER_WAY)

    async def test_the_archive_is_never_opened(
        self, project: Project, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Neither unpacked nor read by the doors on the way to the price: bytes
        that are no archive at all are priced the same way."""
        nonsense = b"not an archive"
        await project.attempt(file_hash=hashlib.sha256(nonsense).hexdigest())

        assert (await project.price(nonsense))["price_units"] == 0


async def _task_version(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(task_version="0" * 64)


async def _criteria_list(project: Project, _: pytest.MonkeyPatch) -> None:
    await _a_list(project.sessions, project.world.task_id)


async def _evaluator(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(
        attempt_receipt={EVALUATOR_VERSION_RECEIPT_KEY: "ev1:another"}
    )


async def _language(project: Project, _: pytest.MonkeyPatch) -> None:
    async with project.sessions() as session:
        await session.execute(
            update(Student)
            .where(Student.id == project.world.student_id)
            .values(preferred_language="eng")
        )
        await session.commit()


async def _reply(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """A project takes no replies in the shipped file; the rule asks all the
    same, so the test switches them on."""
    config = shipped_with_replies_for(AssignmentType.PROJECT)
    monkeypatch.setattr(quotes, "get_path_config", lambda: config)
    assert (await project.price())["price_units"] == 0, "the switch alone is no reply"
    async with project.sessions() as session:
        attempt = await session.get(HomeworkSubmission, project.attempt_id)
        assert attempt is not None
        await a_stored_comment(session, attempt)
        await session.commit()


async def _another_student(project: Project, _: pytest.MonkeyPatch) -> None:
    async with project.sessions() as session:
        other = Student(
            tenant_id=project.world.tenant_id, external_id=f"o-{uuid.uuid4().hex[:8]}"
        )
        session.add(other)
        await session.commit()
    await project.attempt(student_id=other.id)


async def _no_review(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(review_result=None)


async def _unreadable_review(project: Project, _: pytest.MonkeyPatch) -> None:
    """The run cannot copy a review it cannot read: it writes a new one."""
    await project.attempt(review_result={"language": "ukr", "schema_version": 99})


async def _not_an_attempt(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(status="failed")


async def _under_way(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(status="reviewing", fingerprint=None)


async def _deleted(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(deleted_at=datetime.now(UTC))


async def _no_base_then(project: Project, _: pytest.MonkeyPatch) -> None:
    await project.attempt(base_id=None)


@pytest.mark.parametrize(
    "broken",
    [
        _task_version,
        _criteria_list,
        _evaluator,
        _language,
        _reply,
        _another_student,
        _no_review,
        _unreadable_review,
        _not_an_attempt,
        _under_way,
        _deleted,
        _no_base_then,
    ],
    ids=lambda condition: condition.__name__.removeprefix("_"),
)
async def test_one_condition_broken_is_the_usual_price(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    broken: Callable[[Project, pytest.MonkeyPatch], Awaitable[None]],
) -> None:
    """(14) Each on its own, in the price and at the doors."""
    assert (await project.price())["price_units"] == 0
    await broken(project, monkeypatch)
    await _is_paid(project)


async def test_another_version_of_the_base_is_the_usual_price(
    project: Project,
) -> None:
    """(14) The form shows the price on the active version; the doors — on the
    version the student built from: from the first, the work is still the same."""
    await project.add_base(BASE_2)

    await _is_paid(project, base=BASE_2)
    assert (await project.send(base=BASE_1)).status_code == 202


@pytest.mark.parametrize(
    ("before", "now"),
    [("project.zip", "project.tar.gz"), ("project.tgz", "project.zip")],
)
async def test_the_same_bytes_as_another_kind_of_archive_are_another_work(
    project: Project, before: str, now: str
) -> None:
    """One file can be a zip of one project and a tar.gz of another: the kind
    the doors read it as is part of the same work."""
    await project.attempt(original_filename=before)

    assert (await project.price(name=before))["price_units"] == 0
    await _is_paid(project, name=now)


async def test_another_name_of_the_same_kind_is_the_same_work(
    project: Project,
) -> None:
    await project.attempt(original_filename="project.tgz")

    assert (await project.price(name="Work 2.TAR.GZ"))["price_units"] == 0


async def test_the_archive_is_looked_up_among_the_students_own_attempts(
    project: Project,
) -> None:
    """The read itself: one student, one tenant, one task, one base."""
    asked: dict[str, Any] = {
        "tenant_id": project.world.tenant_id,
        "student_id": project.world.student_id,
        "authored_document_id": project.world.task_id,
        "file_hash": hashlib.sha256(ARCHIVE).hexdigest(),
        "archive_kind": "zip",
        "base_id": await _base_of(project),
    }
    async with project.sessions() as session:
        read = HomeworkRepository(session).fingerprint_of_file
        assert await read(**asked) == FINGERPRINT
        for key in asked:
            strings = {"file_hash": "0" * 64, "archive_kind": "tar.gz"}
            another = strings.get(key) or uuid.uuid4()
            assert await read(**{**asked, key: another}) is None, key


async def test_a_later_attempt_without_a_fingerprint_does_not_hide_the_work(
    project: Project,
) -> None:
    """The ledger never stops a review, so one may end without its record; the
    run still copies the earlier attempt, and the price says so."""
    async with project.sessions() as session:
        first = await session.get(HomeworkSubmission, project.attempt_id)
        assert first is not None
        session.add(
            HomeworkSubmission(
                **{
                    column: getattr(first, column)
                    for column in (
                        "tenant_id",
                        "student_id",
                        "course_node_id",
                        "node_id",
                        "authored_document_id",
                        "file_url",
                        "file_type",
                        "original_filename",
                        "file_hash",
                        "base_id",
                        "status",
                        "review_result",
                    )
                }
            )
        )
        await session.commit()

    assert (await project.price())["price_units"] == 0


async def _base_of(project: Project) -> uuid.UUID | None:
    async with project.sessions() as session:
        return await session.scalar(
            select(HomeworkSubmission.base_id).where(
                HomeworkSubmission.id == project.attempt_id
            )
        )


async def _is_paid(
    project: Project,
    *,
    data: bytes = ARCHIVE,
    name: str = "project.zip",
    base: str = BASE_1,
) -> None:
    """The usual price is shown, and a student without units is refused."""
    shown = await project.price(data, name=name)
    refused = await project.send(data, name=name, base=base)

    assert shown["price_units"] > 0
    assert shown["enough"] is False
    assert refused.status_code == 402, refused.text
    assert refused.json()["detail"]["details"]["price_units"] == shown["price_units"]


# ── The whole way: the doors, the real run, the copy ──────────────────


@pytest.fixture()
async def course(
    session_factory: Sessions,
    s3_client: S3Client,  # noqa: F811
    project_world: dict[str, Any],  # noqa: F811
    storage: AsyncMock,  # noqa: F811
) -> AsyncGenerator[dict[str, Any]]:
    """The recorded project of the walk, open to its student over the portal."""
    async with session_factory() as session:
        session.add(
            StudentEnrollment(
                student_id=project_world["student_id"],
                course_node_id=project_world["root_id"],
            )
        )
        session.add(
            DocumentSummary(
                authored_document_id=project_world["doc_id"],
                course_root_id=project_world["root_id"],
                title="Проєкт",
                status="ready",
            )
        )
        await session.commit()
    app.dependency_overrides[get_s3_client] = lambda: s3_client
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=project_world["student_id"],
        tenant_id=project_world["tenant_id"],
        login="s",
        display_name=None,
    )
    yield project_world
    await drop_work_of_tenant(session_factory, project_world["tenant_id"])
    await drop_billing_of_tenant(session_factory, project_world["tenant_id"])


@dataclass
class Sender:
    """The student of the recorded project: the real doors, then the real run."""

    sessions: Sessions
    s3: S3Client
    course: dict[str, Any]
    walk: project_walk._Walk
    account: uuid.UUID
    base_hash: str
    archive: bytes = b""
    name: str = "p.zip"

    @property
    def url(self) -> str:
        return f"/api/v1/portal/tasks/{self.course['doc_id']}"

    async def price(self, archive: bytes, name: str = "p.zip") -> int:
        async with _client() as client:
            shown = await client.post(
                f"{self.url}/estimate",
                files={"file": (name, archive, "application/octet-stream")},
            )
        assert shown.status_code == 200, shown.text
        units: int = shown.json()["price_units"]
        return units

    async def send(self, archive: bytes, name: str = "p.zip") -> project_walk._Outcome:
        """Shown its price, taken by the doors at it, and run to the end."""
        self.archive, self.name = archive, name
        return await self.walk.run(PROJECT)

    async def through_the_doors(self, *_: Any) -> _Submitted:
        """In the place of the walk's own insert: the portal's route."""
        shown = await self.price(self.archive, self.name)
        async with _client() as client:
            sent = await client.post(
                f"{self.url}/submissions",
                files={"file": (self.name, self.archive, "application/octet-stream")},
                data={
                    "base_snapshot_hash": self.base_hash,
                    "shown_price_units": str(shown),
                },
            )
        assert sent.status_code == 202, sent.text
        submission_id = uuid.UUID(sent.json()["submission_id"])
        self.course["submissions"].append(submission_id)
        async with self.sessions() as session:
            stored = await session.get(HomeworkSubmission, submission_id)
            assert stored is not None
            key = self.s3.extract_key(stored.file_url)
            job_id = await session.scalar(
                select(Job.id).where(Job.subject_id == submission_id)
            )
        assert key is not None
        assert job_id is not None
        self.course["s3_keys"] += [key, _submission_snapshot_key(key)]
        return _Submitted(submission_id, job_id)

    async def was_given_the_copy(self, given: project_walk._Outcome) -> None:
        """The first attempt's review, no model asked, nothing reserved."""
        assert given.submission.status == "completed"
        assert given.submission.price_cap_units == 0
        assert given.submission.review_result is not None
        assert given.submission.review_result["unchanged_from_attempt"] == 1
        assert not self.walk.router.calls, "the copy calls no model"
        assert not await reservations(
            self.sessions, ActionKind.REVIEW, str(given.submission.id)
        )


@pytest.fixture()
async def sender(
    session_factory: Sessions,
    s3_client: S3Client,  # noqa: F811
    course: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Sender:
    from course_supporter.billing.accounts import get_or_create_student_account

    async with session_factory() as session:
        account = await get_or_create_student_account(
            session, tenant_id=course["tenant_id"], student_id=course["student_id"]
        )
        await session.commit()
        base = await ProjectBaseRepository(session).get_by_id(course["base_id"])
    assert base is not None
    made = Sender(
        session_factory,
        s3_client,
        course,
        project_walk._Walk(session_factory, s3_client, course),
        account.id,
        str(base.snapshot_hash),
    )
    monkeypatch.setattr(project_walk, "_submit", made.through_the_doors)
    monkeypatch.setattr(
        project_walk, "_PortDouble", lambda: funds.LedgerFundsPort(session_factory)
    )
    return made


async def test_the_same_project_through_the_doors_and_the_run(sender: Sender) -> None:
    """(14) A first project is charged; the same archive again is shown 0, taken
    from a student who has no units left, and answered with the copy."""
    archive = project_walk._zip(PROJECT)
    usual = await sender.price(archive)
    await buy(sender.sessions, sender.account, usual)

    first = await sender.send(archive)
    left = await balance(sender.sessions, sender.account)
    assert first.submission.status == "completed"
    assert first.submission.price_cap_units == usual > 0
    assert left.available < usual
    assert sender.walk.router.calls, "the first review calls its models"

    await sender.was_given_the_copy(await sender.send(archive))
    assert await balance(sender.sessions, sender.account) == left


async def test_other_rules_of_the_normalizer_do_not_take_the_copy_back(
    sender: Sender,
) -> None:
    """The first attempt was fingerprinted by earlier rules: the doors know the
    archive by its bytes, and the run gives what they promised."""
    archive = project_walk._zip(PROJECT)
    await buy(sender.sessions, sender.account, 2_000)
    first = await sender.send(archive)
    async with sender.sessions() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == first.submission.id)
            .values(fingerprint=FINGERPRINT)
        )
        await session.commit()

    again = await sender.send(archive)

    assert again.submission.fingerprint not in (None, FINGERPRINT)
    await sender.was_given_the_copy(again)


def _two_projects_in_one_file() -> bytes:
    """Bytes that are a zip of the recorded project and a tar.gz of another one.

    The zip is the last member of an uncompressed tar.gz: a zip is read from its
    end, a tar.gz from its start.
    """
    zipped = project_walk._zip(PROJECT)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        members = {**PROJECT, "more.py": b"print('another project')\n", "z.zip": zipped}
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(buf.getvalue(), compresslevel=0)


@pytest.mark.parametrize("names", [("p.zip", "p.tar.gz"), ("p.tar.gz", "p.zip")])
async def test_one_file_as_two_projects_is_paid_for_twice(
    sender: Sender, names: tuple[str, str]
) -> None:
    """The first project was paid for and reviewed; the same bytes under the
    other name are another project, with its own review and its own price."""
    both = _two_projects_in_one_file()
    await buy(sender.sessions, sender.account, 2_000)

    one = await sender.send(both, names[0])
    assert sender.walk.router.calls
    other = await sender.send(both, names[1])

    assert one.submission.file_hash == other.submission.file_hash
    assert one.submission.snapshot_hash != other.submission.snapshot_hash
    for sent in (one.submission, other.submission):
        assert sent.status == "completed"
        assert sent.price_cap_units
        assert sent.copy_of_submission_id is None
        assert sent.review_result is not None
        assert "unchanged_from_attempt" not in sent.review_result
        moved = await sums(sender.sessions, ActionKind.REVIEW, str(sent.id))
        assert moved[MovementKind.DEBIT.value] > 0
    # Each is the same work under its own name.
    await sender.was_given_the_copy(await sender.send(both, names[0]))
