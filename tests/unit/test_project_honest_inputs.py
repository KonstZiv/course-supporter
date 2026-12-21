"""Honest projects pass the project door: the lock against refusing too much.

Every project of ``tests/_helpers/honest_projects.py`` is one a person packs
without trying to break anything. Through ``process_project_submission``,
with the author's base attached and without one, flat and in its folder, zip
and tar.gz: none is refused, nothing of it is left unread, and the student's
change is what the evaluation receives.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import Callable

import pytest

from course_supporter.homework import project_submission as mod
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.project_submission import process_project_submission
from course_supporter.normalizer import manifest_to_jsonb, normalize_archive
from course_supporter.security.exceptions import ErrorCategory
from course_supporter.security.policies import HOMEWORK_POLICY
from course_supporter.security.schemas import NotOpenedEntry
from tests._helpers.honest_projects import (
    DEEP_FILE,
    NOTES_MD,
    REPORT_DOCX,
    as_finder_names,
    base_files,
    docx_with_screenshots,
    junk,
    student_files,
    tar_gz_bytes,
    wrapped,
    zip_bytes,
)
from tests.unit.test_project_submission import (
    _FakeBase,
    _FakeHwRepo,
    _FakeRepo,
    _FakeS3,
    _FakeSession,
    _FakeSubmission,
)

_LANGUAGES = ("ukr",)
_TOP = "Лабораторна 3 Петренко"


async def _door(
    monkeypatch: pytest.MonkeyPatch,
    project: bytes,
    *,
    filename: str,
    base: dict[str, bytes] | None,
) -> tuple[DoorReading | None, _FakeHwRepo]:
    monkeypatch.setattr(mod, "project_context_budget_chars", lambda: 1_000_000)
    s3, base_id = _FakeS3(), None
    if base is not None:
        snapshot = normalize_archive(zip_bytes(base), archive_kind="zip")
        stored = _FakeBase(
            version=1,
            snapshot_key="base/k",
            manifest=manifest_to_jsonb(snapshot.manifest),
        )
        monkeypatch.setattr(
            mod, "ProjectBaseRepository", lambda session: _FakeRepo(stored, stored)
        )
        s3 = _FakeS3(base_snapshot_zip=snapshot.canonical_zip)
        base_id = uuid.uuid4()
    submission = _FakeSubmission(base_id=base_id, authored_document_id=uuid.uuid4())
    submission.original_filename = filename
    hw_repo = _FakeHwRepo()
    reading = await process_project_submission(
        session=_FakeSession(),  # type: ignore[arg-type]
        s3=s3,  # type: ignore[arg-type]
        hw_repo=hw_repo,  # type: ignore[arg-type]
        submission=submission,  # type: ignore[arg-type]
        sid=uuid.uuid4(),
        jid=uuid.uuid4(),
        file_bytes=project,
        raw_key=f"homework/t/s/{filename}",
        languages=_LANGUAGES,
        base_corpus=True,
    )
    return reading, hw_repo


def _flat() -> dict[str, bytes]:
    return {**student_files(), **junk()}


def _in_folder() -> dict[str, bytes]:
    return {**wrapped(student_files(), _TOP), **junk(f"{_TOP}/")}


_SHAPES: dict[str, tuple[Callable[[], dict[str, bytes]], str]] = {
    "flat_zip": (_flat, "lab3.zip"),
    "in_folder_zip": (_in_folder, "lab3.zip"),
    "finder_names_in_folder_zip": (lambda: as_finder_names(_in_folder()), "lab3.zip"),
    "flat_tar_gz": (_flat, "lab3.tar.gz"),
    "in_folder_tar_gz": (_in_folder, "lab3.tar.gz"),
}


class TestHonestProjectsPass:
    @pytest.mark.parametrize("with_base", [True, False], ids=["base", "no_base"])
    @pytest.mark.parametrize("shape", list(_SHAPES))
    async def test_the_door_reads_it(
        self, monkeypatch: pytest.MonkeyPatch, shape: str, with_base: bool
    ) -> None:
        build, filename = _SHAPES[shape]
        files = build()
        packed = (
            tar_gz_bytes(files) if filename.endswith("tar.gz") else zip_bytes(files)
        )

        reading, hw_repo = await _door(
            monkeypatch,
            packed,
            filename=filename,
            base=base_files() if with_base else None,
        )

        assert hw_repo.status is None, hw_repo.safety
        assert reading is not None
        assert reading.not_opened == ()
        assert reading.unread_changes == ()
        read = {file.name.rsplit("/", 1)[-1] for file in reading.files}
        # The student's own work is what the evaluation receives -- the
        # change, the new test, the notes and the report's text.
        assert {"main.py", "test_util.py"} <= read
        assert any(
            file.name.endswith(NOTES_MD.split("/")[-1]) for file in reading.files
        )
        report = [f for f in reading.files if f.name.endswith(".docx")]
        assert [f.text for f in report] and "переписав" in report[0].text
        if not with_base:
            # Without a base every file is the student's, the deep one too.
            assert any(file.name.endswith(DEEP_FILE) for file in reading.files)

    def test_the_fixture_is_what_it_claims(self) -> None:
        files = _in_folder()
        assert sum(1 for p in files if "/node_modules/" in p) >= 3000
        assert any("/.venv/" in p for p in files)
        assert any(p.startswith("__MACOSX/") for p in files)
        assert any(len(p) > 100 and p.count("/") >= 8 for p in files)
        assert any(" " in p and "Звіт" in p for p in files)
        assert REPORT_DOCX.endswith(".docx")


_SCREENSHOTS_DOCX = "docs/Звіт зі скріншотами.docx"


class TestAReportWithScreenshots:
    """A real report past the docx guard's bound: set aside, the work goes on.

    The docx guard (homework policy, 10 MB unfolded) refuses a report whose
    screenshots compress poorly as surely as it refuses a bomb. On main such a
    project passed; it still does -- the report is named as not opened and
    never handed to python-docx, and every other file is read.
    """

    @pytest.mark.parametrize("with_base", [True, False], ids=["base", "no_base"])
    async def test_the_work_passes_and_the_report_is_not_opened(
        self, monkeypatch: pytest.MonkeyPatch, with_base: bool
    ) -> None:
        report = docx_with_screenshots("Скріншоти роботи програми нижче.")
        files = {**student_files(), **junk(), _SCREENSHOTS_DOCX: report}
        packed = zip_bytes(files)

        reading, hw_repo = await _door(
            monkeypatch,
            packed,
            filename="lab3.zip",
            base=base_files() if with_base else None,
        )

        assert hw_repo.status is None, hw_repo.safety
        assert reading is not None
        assert (
            NotOpenedEntry(
                arcname=_SCREENSHOTS_DOCX,
                reason=ErrorCategory.ARCHIVE_VIOLATION,
                size=len(report),
            )
            in reading.not_opened
        )
        read = {file.name.rsplit("/", 1)[-1] for file in reading.files}
        assert {"main.py", "test_util.py", REPORT_DOCX.rsplit("/", 1)[-1]} <= read
        assert _SCREENSHOTS_DOCX not in {file.name for file in reading.files}

    def test_the_fixture_is_what_it_claims(self) -> None:
        """Under the door's 10 MB, past the guard's 10 MB unfolded."""
        report = docx_with_screenshots("x")
        with zipfile.ZipFile(io.BytesIO(report)) as zf:
            unfolded = sum(info.file_size for info in zf.infolist())
        files = {**student_files(), **junk(), _SCREENSHOTS_DOCX: report}
        limit = HOMEWORK_POLICY.max_archive_unzipped_bytes
        assert limit is not None and unfolded > limit
        assert len(zip_bytes(files)) < 10 * 1024 * 1024
