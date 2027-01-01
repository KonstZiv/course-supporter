"""The price of a project follows its size, on the way a student goes.

What a project's review will read is told from its zip's table of contents
(``tests/unit/test_project_price_size.py`` holds that size to the real door's).
Here: the number the form shows, the one kept with the submission and the one
its run starts at are the same number; and whatever cannot be listed has the
price of the largest review (the owner, 2026-12-31: a price is made of the worst
that may be) and breaks no request.
"""

from __future__ import annotations

import asyncio
import gc
import io
import sys
import tarfile
import threading
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import UploadFile
from sqlalchemy import AsyncAdaptedQueuePool, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile as StarletteUploadFile
from structlog.testing import capture_logs

from course_supporter.billing.kinds import ActionKind, MovementKind
from course_supporter.billing.quotes import SentArchive
from course_supporter.homework import project_submission
from course_supporter.homework.text_budget import project_context_budget_chars
from course_supporter.normalizer import manifest_to_jsonb, normalize_archive
from course_supporter.storage.orm import ActionCostEstimate, HomeworkSubmission
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from tests._helpers.recorded_project import PROJECT
from tests.integration import test_project_review_e2e_db as project_walk
from tests.integration.test_billing_charging_db import balance, reservations, sums
from tests.integration.test_billing_quotes_routes_db import (
    World,
    _charging_on,  # noqa: F401 - the fixture: charging on, test mode off
    _client,
    buy,
    course_rule,
    signed_in,  # noqa: F401 - the fixture: the student's and the author's session
    world,  # noqa: F401 - the fixture: a course, its tasks and a student
)
from tests.integration.test_billing_same_project_db import (
    Sender,
    course,  # noqa: F401 - the fixture: the recorded project behind the portal
    sender,  # noqa: F401 - the fixture: its student, the real doors and the run
)
from tests.integration.test_billing_shown_price_cap_db import (
    _make_it_a_project,
    _run_out_of_test_mode,  # noqa: F401 - the fixture: the run is charged
    _send,
    _stored,
    _taken,
    _zip,
    storage,  # noqa: F401 - the fixture: the storage and the queue of the doors
)
from tests.integration.test_project_review_e2e_db import (
    s3_client,  # noqa: F401 - the fixture: the real storage
)
from tests.integration.test_project_review_e2e_db import (
    world as project_world,  # noqa: F401 - the fixture ``course`` stands on
)

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]


def _code(lines: int) -> bytes:
    """Code no two lines of which are the same, so it packs as code does."""
    return "".join(f"print({line})\n" for line in range(lines)).encode()


FILES = {"main.py": _code(400), "util.py": _code(400)}
NOT_LISTED = "billing_quote_project_not_listed"


@pytest.fixture()
async def project(
    session_factory: Sessions,
    world: World,  # noqa: F811
    storage: AsyncMock,  # noqa: F811
) -> AsyncGenerator[World]:
    """The world's task as a project without a base."""
    await _make_it_a_project(session_factory, world)
    yield world


async def _estimate(
    world: World,  # noqa: F811
    data: bytes | None,
    name: str = "project.zip",
) -> dict[str, Any]:
    async with _client() as client:
        response = await client.post(
            f"/api/v1/portal/tasks/{world.task_id}/estimate",
            files=None if data is None else {"file": (name, data, "application/zip")},
        )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buf.getvalue()


# ── The price is the project's own ────────────────────────────────────


async def test_a_larger_project_costs_more_up_to_what_a_review_can_read(
    project: World,
) -> None:
    budget = project_context_budget_chars()
    assert len(_code(12_000)) > budget
    small, middle, full, far_over = [
        await _estimate(project, _zip({"main.py": _code(lines)}))
        for lines in (20, 2_000, 12_000, 100_000)
    ]

    assert {body["basis"] for body in (small, middle, full, far_over)} == {"file"}
    assert small["price_units"] < middle["price_units"] < full["price_units"]
    assert far_over["price_units"] == full["price_units"]


async def test_only_what_the_student_wrote_is_priced(
    session_factory: Sessions, project: World
) -> None:
    """Neither the packages the normalizer drops nor the author's own files."""
    without_a_base = await _estimate(project, _zip(FILES))
    with_packages = await _estimate(
        project, _zip(FILES | {"node_modules/p/index.js": _code(9_000)})
    )
    base = normalize_archive(_zip(FILES), archive_kind="zip")
    async with session_factory() as session:
        bases = ProjectBaseRepository(session)
        row = await bases.create_version(
            authored_document_id=project.task_id, archive_key="k/base.zip"
        )
        await bases.mark_ready(
            row.id,
            snapshot_key="k/snapshot.zip",
            snapshot_hash=base.snapshot_hash,
            manifest=manifest_to_jsonb(base.manifest),
        )
        await session.commit()
    one_file = {"new.py": _code(400)}
    on_the_base = await _estimate(project, _zip(FILES | one_file))

    assert with_packages["price_units"] == without_a_base["price_units"]
    assert on_the_base["price_units"] < without_a_base["price_units"]


async def test_the_author_pays_and_the_basis_is_still_the_file(
    session_factory: Sessions, project: World
) -> None:
    await course_rule(session_factory, project)

    body = await _estimate(project, _zip(FILES))

    assert (body["paid_by"], body["basis"]) == ("author", "file")
    assert body["price_units"] is None


# ── One number: shown, kept, started at ───────────────────────────────


async def test_the_doors_ask_for_the_price_the_form_shows(
    session_factory: Sessions, project: World
) -> None:
    archive = _zip(FILES)
    shown = (await _estimate(project, archive))["price_units"]
    await buy(session_factory, project.student, shown - 1)

    refused = await _send(project, shown=shown, data=archive, name="project.zip")
    await buy(session_factory, project.student, 1)
    taken = await _taken(project, shown=shown, data=archive, name="project.zip")

    assert refused.status_code == 402, refused.text
    assert refused.json()["detail"]["details"]["price_units"] == shown
    assert (await _stored(session_factory, taken)).price_cap_units == shown


async def test_the_run_starts_at_the_price_the_form_shows(
    sender: Sender,  # noqa: F811
) -> None:
    """The real run of a real project: with exactly the price shown on the
    account it starts, and the price it counts from the text is the same."""
    # Without the file no price can know: an author's file the changed one names.
    files = PROJECT | {"app.py": PROJECT["app.py"].partition(b"\n")[2]}
    del files[".env"]
    archive = project_walk._zip(files)
    shown = await sender.price(archive)
    await buy(sender.sessions, sender.account, shown)

    submission = (await sender.send(archive)).submission

    assert submission.status == "completed"
    assert submission.price_cap_units == shown > 0
    assert await _counted(sender, submission) == shown
    (held,) = await reservations(sender.sessions, ActionKind.REVIEW, str(submission.id))
    assert held.units == shown
    assert (await balance(sender.sessions, sender.account)).available >= 0


async def _counted(
    sender: Sender,  # noqa: F811
    submission: HomeworkSubmission,
) -> int | None:
    """The price the run counted from the text it read: its estimate row."""
    async with sender.sessions() as session:
        units: int | None = await session.scalar(
            select(ActionCostEstimate.p_units).where(
                ActionCostEstimate.action_key == str(submission.id)
            )
        )
    return units


# ── What cannot be listed has the price of the largest review ─────────


LARGE = {"main.py": _code(12_000)}
"""More than a review can read."""


async def _largest(world: World) -> int:  # noqa: F811
    """The price of a project that fills the context, told by its zip."""
    body = await _estimate(world, _zip(LARGE))
    units: int = body["price_units"]
    return units


def _too_many() -> bytes:
    return _zip({f"node_modules/{i}": b"" for i in range(50_001)})


@pytest.mark.parametrize(
    ("name", "archive", "kind", "error"),
    [
        ("p.tar.gz", lambda: _tar_gz(FILES), "tar.gz", "ValueError"),
        ("p.tar.gz", lambda: _tar_gz(LARGE), "tar.gz", "ValueError"),
        # Listed by its tail, it would be the price of nothing for a project of
        # any size: the run opens it by its name.
        (
            "p.tar.gz",
            lambda: _tar_gz(FILES) + _zip({"a.py": b""}),
            "tar.gz",
            "ValueError",
        ),
        ("p.zip", lambda: _zip(FILES)[:-30], "zip", "BadZipFile"),
        ("p.zip", _too_many, "zip", "NormalizerLimitError"),
    ],
    ids=[
        "a_small_tar_gz",
        "a_large_tar_gz",
        "a_zip_behind_a_tar_gz",
        "broken",
        "too_many_entries",
    ],
)
async def test_what_cannot_be_listed_has_the_largest_price(
    session_factory: Sessions,
    project: World,
    name: str,
    archive: Any,
    kind: str,
    error: str,
) -> None:
    data = archive()
    largest = await _largest(project)
    typical = await _estimate(project, None)
    assert (typical["basis"], typical["price_units"] < largest) == ("typical", True)

    with capture_logs() as logs:
        shown = await _estimate(project, data, name)
    await buy(session_factory, project.student, shown["price_units"])
    taken = await _taken(project, shown=shown["price_units"], data=data, name=name)

    assert (shown["price_units"], shown["basis"]) == (largest, "file")
    kept = (await _stored(session_factory, taken)).price_cap_units
    assert kept == shown["price_units"]
    (warning,) = [entry for entry in logs if entry["event"] == NOT_LISTED]
    assert warning == {
        "event": NOT_LISTED,
        "log_level": "warning",
        "kind": kind,
        "error": error,
    }, "no name of a file, no text of an error"


async def test_a_base_without_a_readable_manifest_breaks_no_price(
    session_factory: Sessions, project: World
) -> None:
    """What is the student's own in the zip is not known: the largest price."""
    largest = await _largest(project)
    async with session_factory() as session:
        bases = ProjectBaseRepository(session)
        row = await bases.create_version(
            authored_document_id=project.task_id, archive_key="k/base.zip"
        )
        await bases.mark_ready(
            row.id, snapshot_key="k/s.zip", snapshot_hash="1" * 64, manifest={"x": 1}
        )
        await session.commit()

    shown = await _estimate(project, _zip(FILES))
    assert (shown["price_units"], shown["basis"]) == (largest, "file")


async def test_a_small_tar_gz_pays_for_itself_and_nothing_the_second_time(
    sender: Sender,  # noqa: F811
) -> None:
    """Shown the largest price, charged what its review cost: no more than the
    price of the same project, told from its text. The same archive again — 0."""
    archive = _tar_gz(PROJECT)
    its_own = await sender.price(project_walk._zip(PROJECT))
    shown = await sender.price(archive, "p.tar.gz")
    assert shown > its_own
    await buy(sender.sessions, sender.account, shown)

    first = (await sender.send(archive, "p.tar.gz")).submission
    left = await balance(sender.sessions, sender.account)

    assert (first.status, first.price_cap_units) == ("completed", shown)
    counted = await _counted(sender, first)
    assert counted is not None and counted <= its_own
    moved = await sums(sender.sessions, ActionKind.REVIEW, str(first.id))
    assert 0 < moved[MovementKind.DEBIT.value] <= counted
    assert left.available == shown - moved[MovementKind.DEBIT.value]

    await sender.was_given_the_copy(await sender.send(archive, "p.tar.gz"))
    assert await balance(sender.sessions, sender.account) == left


async def test_a_broken_zip_is_refused_and_costs_nothing(
    sender: Sender,  # noqa: F811
) -> None:
    archive = project_walk._zip(PROJECT)[:-30]
    shown = await sender.price(archive)
    await buy(sender.sessions, sender.account, shown)

    refused = (await sender.send(archive)).submission

    assert refused.status == "rejected"
    assert refused.review_result is None
    assert not sender.walk.router.calls
    assert not await sums(sender.sessions, ActionKind.REVIEW, str(refused.id))
    assert (await balance(sender.sessions, sender.account)).available == shown


# ── How the archive is read ───────────────────────────────────────────


async def test_the_archive_is_read_by_pieces_and_off_the_event_loop(
    session_factory: Sessions, project: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the price and in the submission alike: 100 MB is never in memory."""
    asked: list[int] = []
    threads: list[str] = []
    listed = project_submission.listed_project_chars
    hash_of = SentArchive.hash_of

    def listing(*args: Any, **kwargs: Any) -> int:
        threads.append(threading.current_thread().name)
        return listed(*args, **kwargs)

    def hashing(file: BinaryIO) -> str:
        threads.append(threading.current_thread().name)
        return hash_of(file)

    for owner in (UploadFile, StarletteUploadFile):

        async def read(self: Any, size: int = -1, *, _read: Any = owner.read) -> bytes:
            asked.append(size)
            content: bytes = await _read(self, size)
            return content

        monkeypatch.setattr(owner, "read", read)
    monkeypatch.setattr(SentArchive, "hash_of", staticmethod(hashing))
    monkeypatch.setattr(project_submission, "listed_project_chars", listing)
    archive = _zip(FILES)

    shown = (await _estimate(project, archive))["price_units"]
    await buy(session_factory, project.student, shown)
    taken: uuid.UUID = await _taken(
        project, shown=shown, data=archive, name="project.zip"
    )

    assert (await _stored(session_factory, taken)).file_hash is not None
    assert asked, "the submission reads the upload by pieces"
    assert all(size > 0 for size in asked), asked
    assert len(threads) == 4, "hashed and listed for the form and at the doors"
    assert threading.main_thread().name not in threads


async def test_archives_are_listed_one_at_a_time(
    project: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing keeps the interpreter: several at once starve the event loop."""
    listed = project_submission.listed_project_chars
    running: list[int] = []
    together: list[int] = []
    usual = sys.getswitchinterval()

    def listing(*args: Any, **kwargs: Any) -> int:
        running.append(1)
        try:
            time.sleep(0.05)  # another one would come in meanwhile
            together.append(len(running))
            assert sys.getswitchinterval() < usual
            assert not gc.isenabled()
            return listed(*args, **kwargs)
        finally:
            running.pop()

    monkeypatch.setattr(project_submission, "listed_project_chars", listing)
    archive = _zip(FILES)
    with capture_logs() as logs:
        bodies = await asyncio.gather(*(_estimate(project, archive) for _ in range(5)))

    assert together == [1] * 5
    assert len({body["price_units"] for body in bodies}) == 1
    assert not [log for log in logs if log["event"] == NOT_LISTED]
    assert sys.getswitchinterval() == usual
    assert gc.isenabled()


@pytest.mark.parametrize("sent", [False, True], ids=["form", "doors"])
async def test_an_archive_being_read_holds_no_connection(
    async_engine: AsyncEngine,
    session_factory: Sessions,
    project: World,
    monkeypatch: pytest.MonkeyPatch,
    sent: bool,
) -> None:
    """Twenty of them would hold all a process has, and every route would wait."""
    pool = async_engine.pool
    assert isinstance(pool, AsyncAdaptedQueuePool)
    held: dict[str, int] = {}
    listed = project_submission.listed_project_chars
    hash_of = SentArchive.hash_of

    def listing(*args: Any, **kwargs: Any) -> int:
        held["listed"] = pool.checkedout()
        return listed(*args, **kwargs)

    def hashing(file: BinaryIO) -> str:
        held["hashed"] = pool.checkedout()
        return hash_of(file)

    archive = _zip(FILES)
    shown = (await _estimate(project, archive))["price_units"]
    await buy(session_factory, project.student, shown)
    monkeypatch.setattr(project_submission, "listed_project_chars", listing)
    monkeypatch.setattr(SentArchive, "hash_of", staticmethod(hashing))
    if sent:
        await _taken(project, shown=shown, data=archive, name="project.zip")
    else:
        await _estimate(project, archive)

    assert held == {"hashed": 0, "listed": 0}


async def test_a_failure_of_the_database_is_not_a_price(
    project: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the archive's own trouble is: else 402 would hide a broken database."""
    monkeypatch.setattr(
        ProjectBaseRepository,
        "get_by_id",
        AsyncMock(side_effect=ConnectionError("the database is gone")),
    )
    monkeypatch.setattr(
        ProjectBaseRepository,
        "get_latest_ready",
        AsyncMock(return_value=MagicMock(id=uuid.uuid4())),
    )
    with pytest.raises(ConnectionError):
        await _estimate(project, _zip(FILES))
