"""A project's earlier work, read as its door read it (task 13b, step 2).

The safeguard's origin on a project is read by
``project_submission.read_project_work`` — the door's own reading steps
without anything the door writes — so the blocks of the origin are cut from
the very files the door handed the evaluation then. The lock: over the same
archive and the same base, it reads what ``process_project_submission`` reads
— the student's files, what was not opened, the screen's flags, the changes
not read — touching no S3 and writing nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from course_supporter.homework import project_submission as mod
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.project_submission import read_project_work
from course_supporter.normalizer import manifest_to_jsonb, normalize_archive
from tests.unit.test_project_door_files import _LANGUAGES, BASE, PROJECT, _door
from tests.unit.test_project_submission import (
    _FakeBase,
    _FakeRepo,
    _FakeSubmission,
    _zip_bytes,
)


class _ReadOnlySession:
    """A session with nothing to write with: a commit would fail here."""


def _the_doors_part(reading: DoorReading) -> tuple[Any, ...]:
    return (reading.files, reading.not_opened, reading.flags, reading.unread_changes)


async def _earlier(
    monkeypatch: pytest.MonkeyPatch,
    project: dict[str, bytes],
    base: dict[str, bytes] | None,
    *,
    filename: str = "proj.zip",
) -> DoorReading:
    base_id = None
    if base is not None:
        snapshot = normalize_archive(_zip_bytes(base), archive_kind="zip")
        stored = _FakeBase(
            version=1,
            snapshot_key="base/k",
            manifest=manifest_to_jsonb(snapshot.manifest),
        )
        monkeypatch.setattr(
            mod, "ProjectBaseRepository", lambda _session: _FakeRepo(stored, None)
        )
        base_id = uuid.uuid4()
    submission = _FakeSubmission(base_id=base_id, authored_document_id=uuid.uuid4())
    submission.original_filename = filename
    return await read_project_work(
        _ReadOnlySession(),  # type: ignore[arg-type]
        submission,  # type: ignore[arg-type]
        file_bytes=_zip_bytes(project),
        languages=_LANGUAGES,
    )


class TestTheDoorsReading:
    @pytest.mark.parametrize("base", [BASE, None], ids=["against_a_base", "no_base"])
    async def test_it_reads_what_the_door_reads(
        self, monkeypatch: pytest.MonkeyPatch, base: dict[str, bytes] | None
    ) -> None:
        door, _ = await _door(monkeypatch, PROJECT, base)

        earlier = await _earlier(monkeypatch, PROJECT, base)

        assert _the_doors_part(earlier) == _the_doors_part(door)
        assert earlier.files, "the fixture has files of the student's"

    async def test_the_base_is_subtracted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``util.py`` is the base's, unchanged: never the student's file."""
        earlier = await _earlier(monkeypatch, PROJECT, BASE)
        assert [file.name for file in earlier.files] == ["app.py", "lib/extra.py"]

    async def test_no_context_is_built(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The context reads the base's snapshot from S3: no reader needs it."""
        earlier = await _earlier(monkeypatch, PROJECT, BASE)
        assert earlier.text == ""
        assert earlier.base_files == ()

    async def test_a_name_of_no_archive_is_unreadable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(ValueError, match="names no archive"):
            await _earlier(monkeypatch, PROJECT, None, filename="proj.txt")
