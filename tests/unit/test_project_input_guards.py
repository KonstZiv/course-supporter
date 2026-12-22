"""Three holes of the project door (code review of 17.12), and their locks.

A. A docx of the project went straight into python-docx: the structural
   guard every docx submitted on its own meets
   (``security/stage1.py::screen_document_structure``) never saw it, and the
   archive's own bounds see only the docx's compressed size. A few hundred
   kilobytes of docx whose ``word/document.xml`` unfolds into a hundred
   megabytes reached the library -- in the work and in the author's base.
B. The hard refusal for unicode applied to every file of the snapshot,
   the author's files the student never touched included: a base with a
   saved terminal log (a raw ESC) refused every student who handed it back.
C. A project packed with its folder (``proj/main.py`` against the base's
   ``main.py``) read as every file new and every file deleted: ``no_changes``
   never fired and the author's code was reviewed as the student's.

Each test drives ``process_project_submission`` -- the door of today's Mentor
and of the new path -- with no S3 and no database.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import Iterator

import pytest
from structlog.testing import capture_logs

from course_supporter.homework import project_submission as mod
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.project_submission import (
    _EMPTY_MANIFEST,
    process_project_submission,
    read_project_work,
)
from course_supporter.normalizer import (
    align_to_base,
    manifest_from_jsonb,
    manifest_to_jsonb,
    normalize_archive,
)
from course_supporter.normalizer import extract as extract_mod
from course_supporter.security.exceptions import ErrorCategory
from course_supporter.security.schemas import NotOpenedEntry
from tests._helpers.honest_projects import docx, wrapped
from tests.unit.test_project_submission import (
    _FakeBase,
    _FakeHwRepo,
    _FakeRepo,
    _FakeS3,
    _FakeSession,
    _FakeSubmission,
)

_LANGUAGES = ("ukr",)

# ── fixtures ──────────────────────────────────────────────────────────────


def _zip(files: dict[str, bytes], *, stored: frozenset[str] = frozenset()) -> bytes:
    """A zip as a student packs it; ``stored`` members are not recompressed.

    A docx is a deflated zip already, and an archiver that stores it as is
    (as many do for a file that does not compress) keeps its bytes intact.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            kind = zipfile.ZIP_STORED if name in stored else zipfile.ZIP_DEFLATED
            zf.writestr(name, content, compress_type=kind)
    return buf.getvalue()


_BOMB_UNFOLDED = 128 * 1024 * 1024  # far past the 10 MB homework policy


def _docx_bomb() -> bytes:
    """A docx of a few hundred KB whose ``word/document.xml`` is 128 MB."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org'
            '/package/2006/content-types"/>',
        )
        with zf.open("word/document.xml", "w", force_zip64=True) as part:
            part.write(b'<?xml version="1.0"?><w:document><w:body>')
            chunk = b"<w:p/>" * (1024 * 1024 // 6)
            for _ in range(_BOMB_UNFOLDED // len(chunk)):
                part.write(chunk)
            part.write(b"</w:body></w:document>")
    return buf.getvalue()


_BOMB = _docx_bomb()
assert len(_BOMB) < 4 * 1024 * 1024


@pytest.fixture
def docx_reached(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """Every docx python-docx is handed, by size; the bomb is never opened.

    The real library would unfold the bomb in memory; the spy records that it
    was reached and refuses it the way a broken document is refused, so the
    test stays cheap whichever way the door behaves.
    """
    reached: list[int] = []
    real = extract_mod._extract_docx

    def spy(raw: bytes) -> str:
        reached.append(len(raw))
        if raw == _BOMB:
            msg = "python-docx was handed the bomb"
            raise RuntimeError(msg)
        return real(raw)

    monkeypatch.setattr(extract_mod, "_extract_docx", spy)
    yield reached


async def _door(
    monkeypatch: pytest.MonkeyPatch,
    project: dict[str, bytes],
    base: dict[str, bytes] | None = None,
    *,
    stored: frozenset[str] = frozenset(),
) -> tuple[DoorReading | None, _StoringHwRepo]:
    monkeypatch.setattr(mod, "project_context_budget_chars", lambda: 1_000_000)
    s3, base_id = _FakeS3(), None
    if base is not None:
        snapshot = normalize_archive(_zip(base, stored=stored), archive_kind="zip")
        row = _FakeBase(
            version=1,
            snapshot_key="base/k",
            manifest=manifest_to_jsonb(snapshot.manifest),
        )
        monkeypatch.setattr(
            mod, "ProjectBaseRepository", lambda session: _FakeRepo(row, row)
        )
        s3 = _FakeS3(base_snapshot_zip=snapshot.canonical_zip)
        base_id = uuid.uuid4()
    hw_repo = _StoringHwRepo()
    reading = await process_project_submission(
        session=_FakeSession(),  # type: ignore[arg-type]
        s3=s3,  # type: ignore[arg-type]
        hw_repo=hw_repo,  # type: ignore[arg-type]
        submission=_FakeSubmission(base_id=base_id, authored_document_id=uuid.uuid4()),  # type: ignore[arg-type]
        sid=uuid.uuid4(),
        jid=uuid.uuid4(),
        file_bytes=_zip(project, stored=stored),
        raw_key="homework/t/s/proj.zip",
        languages=_LANGUAGES,
        base_corpus=True,
    )
    return reading, hw_repo


class _StoringHwRepo(_FakeHwRepo):
    """The fake repository, keeping the manifest of the stored snapshot."""

    def __init__(self) -> None:
        super().__init__()
        self.manifest: dict[str, object] | None = None

    async def store_snapshot(
        self,
        sid: uuid.UUID,
        *,
        snapshot_key: str,
        snapshot_hash: str,
        snapshot_manifest: dict[str, object],
    ) -> None:
        await super().store_snapshot(
            sid,
            snapshot_key=snapshot_key,
            snapshot_hash=snapshot_hash,
            snapshot_manifest=snapshot_manifest,
        )
        self.manifest = snapshot_manifest


def _names(reading: DoorReading) -> list[str]:
    return [file.name for file in reading.files]


_MAIN_V1 = b"def solve(n):\n    return n\n"
_MAIN_V2 = b"def solve(n):\n    return n * 2\n"
_UTIL = b"def helper():\n    return 1\n"
# A terminal's coloured output saved as is: raw ESC bytes.
_TERMINAL_LOG = b"\x1b[32mPASSED\x1b[0m test_solve\n\x1b[31mFAILED\x1b[0m test_x\n"


# ── A: a docx bomb ────────────────────────────────────────────────────────


class TestADocxBomb:
    @pytest.mark.parametrize(
        ("base", "project"),
        [
            pytest.param(None, {"report.docx": _BOMB}, id="new"),
            pytest.param(
                {"main.py": _MAIN_V1, "report.docx": docx("Шаблон звіту")},
                {"report.docx": _BOMB},
                id="changed",
            ),
        ],
    )
    async def test_a_bomb_of_the_student_is_not_opened_and_never_unfolded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        docx_reached: list[int],
        base: dict[str, bytes] | None,
        project: dict[str, bytes],
    ) -> None:
        """Set aside like a broken docx: a real report unfolds past the bound too."""
        reading, hw_repo = await _door(
            monkeypatch,
            {"main.py": _MAIN_V2, **project},
            base,
            stored=frozenset({"report.docx"}),
        )

        assert len(_BOMB) not in docx_reached
        assert hw_repo.status is None, hw_repo.safety
        assert reading is not None
        # The category the guard refuses a docx submitted on its own with.
        assert (
            NotOpenedEntry(
                arcname="report.docx",
                reason=ErrorCategory.ARCHIVE_VIOLATION,
                size=len(_BOMB),
            )
            in reading.not_opened
        )
        assert _names(reading) == ["main.py"]

    async def test_a_bomb_of_the_base_is_left_out_and_the_work_goes_on(
        self, monkeypatch: pytest.MonkeyPatch, docx_reached: list[int]
    ) -> None:
        base = {"main.py": _MAIN_V1, "spec.docx": _BOMB}
        with capture_logs() as logs:
            reading, hw_repo = await _door(
                monkeypatch,
                {"main.py": _MAIN_V2},
                base,
                stored=frozenset({"spec.docx"}),
            )

        assert len(_BOMB) not in docx_reached
        assert hw_repo.status is None
        assert reading is not None
        assert [f.name for f in reading.base_files] == ["main.py"]
        assert {
            log["path"]
            for log in logs
            if log["event"] == "project_submission.base_document_unread"
        } == {"spec.docx"}

    async def test_an_unchanged_bomb_of_the_base_is_not_opened(
        self, monkeypatch: pytest.MonkeyPatch, docx_reached: list[int]
    ) -> None:
        """The author's docx handed back as is: not the student's to answer for."""
        base = {"main.py": _MAIN_V1, "spec.docx": _BOMB}
        reading, hw_repo = await _door(
            monkeypatch,
            {"main.py": _MAIN_V2, "spec.docx": _BOMB},
            base,
            stored=frozenset({"spec.docx"}),
        )

        assert len(_BOMB) not in docx_reached
        assert hw_repo.status is None
        assert reading is not None
        assert (
            NotOpenedEntry(
                arcname="spec.docx",
                reason=ErrorCategory.ARCHIVE_VIOLATION,
                size=len(_BOMB),
            )
            in reading.not_opened
        )
        assert _names(reading) == ["main.py"]

    async def test_control_a_real_docx_of_the_student_is_read(
        self, monkeypatch: pytest.MonkeyPatch, docx_reached: list[int]
    ) -> None:
        reading, hw_repo = await _door(
            monkeypatch,
            {"main.py": _MAIN_V2, "report.docx": docx("Звіт студента")},
        )

        assert hw_repo.status is None
        assert reading is not None
        report = next(f for f in reading.files if f.name == "report.docx")
        assert "Звіт студента" in report.text

    @pytest.mark.parametrize(
        "broken",
        [
            pytest.param(_zip({"notes.txt": b"not a document\n"}), id="no_ooxml"),
            pytest.param(docx("обрізаний")[:300], id="truncated"),
        ],
    )
    async def test_control_a_broken_docx_stays_not_opened(
        self, monkeypatch: pytest.MonkeyPatch, broken: bytes
    ) -> None:
        """A docx that does not open is named as before -- no new refusal."""
        reading, hw_repo = await _door(
            monkeypatch, {"main.py": _MAIN_V2, "old.docx": broken}
        )

        assert hw_repo.status is None
        assert reading is not None
        assert [(e.arcname, e.reason) for e in reading.not_opened] == [
            ("old.docx", ErrorCategory.MAGIC_MISMATCH)
        ]


# ── B: a file of the base refused every student ───────────────────────────


class TestBAuthorsFile:
    async def test_the_authors_file_handed_back_does_not_refuse_the_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = {"main.py": _MAIN_V1, "run.txt": _TERMINAL_LOG}

        reading, hw_repo = await _door(
            monkeypatch, {"main.py": _MAIN_V2, "run.txt": _TERMINAL_LOG}, base
        )

        assert reading is not None, hw_repo.safety
        assert hw_repo.status is None
        assert reading.not_opened == (
            NotOpenedEntry(
                arcname="run.txt",
                reason=ErrorCategory.SUSPICIOUS_UNICODE,
                size=len(_TERMINAL_LOG),
            ),
        )
        assert _names(reading) == ["main.py"]
        assert "PASSED" not in reading.text

    async def test_the_authors_file_set_aside_is_no_neighbour_either(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Named by the student's change, it still reaches no model (code review)."""
        base = {"main.py": _MAIN_V1, "run.txt": _TERMINAL_LOG}
        main = b"# see run.txt for the last run\n" + _MAIN_V2

        reading, hw_repo = await _door(
            monkeypatch, {"main.py": main, "run.txt": _TERMINAL_LOG}, base
        )

        assert reading is not None, hw_repo.safety
        assert "\x1b" not in reading.text
        assert "PASSED" not in reading.text

    async def test_control_the_same_esc_in_a_file_the_student_changed_refuses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = {"main.py": _MAIN_V1, "run.txt": _TERMINAL_LOG}

        reading, hw_repo = await _door(
            monkeypatch,
            {"main.py": _MAIN_V2, "run.txt": _TERMINAL_LOG + b"my run\n"},
            base,
        )

        assert reading is None
        assert hw_repo.status == "rejected"
        assert hw_repo.safety is not None
        assert hw_repo.safety["category"] == ErrorCategory.SUSPICIOUS_UNICODE.value

    async def test_control_the_esc_without_a_base_refuses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading, hw_repo = await _door(
            monkeypatch, {"main.py": _MAIN_V2, "run.txt": _TERMINAL_LOG}
        )

        assert reading is None
        assert hw_repo.safety is not None
        assert hw_repo.safety["category"] == ErrorCategory.SUSPICIOUS_UNICODE.value


# ── C: the project's folder in the archive ────────────────────────────────

_BASE_C = {"main.py": _MAIN_V1, "util.py": _UTIL}


class TestCProjectFolder:
    async def test_the_base_in_its_folder_has_no_changes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading, _ = await _door(
            monkeypatch,
            {"proj/main.py": _MAIN_V1, "proj/util.py": _UTIL},
            _BASE_C,
        )

        assert reading is not None
        # What the new path refuses with no_changes (path_runner K6).
        assert reading.files == ()
        assert reading.unread_changes == ()

    async def test_a_change_in_its_folder_is_exactly_that_change(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading, hw_repo = await _door(
            monkeypatch,
            {
                "proj/main.py": _MAIN_V2,
                "proj/util.py": _UTIL,
                "proj/node_modules/a/index.js": b"x\n",
                "__MACOSX/proj/._main.py": b"\x00\x05\x16\x07",
            },
            _BASE_C,
        )

        assert reading is not None
        assert _names(reading) == ["main.py"]
        assert hw_repo.manifest is not None
        stored = manifest_from_jsonb(hw_repo.manifest)
        assert [e.path for e in stored.included] == ["main.py", "util.py"]
        assert "node_modules/" in {e.path for e in stored.excluded}

    async def test_an_earlier_reading_sees_the_same_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = {"proj/main.py": _MAIN_V2, "proj/util.py": _UTIL}
        door, _ = await _door(monkeypatch, project, _BASE_C)

        earlier = await read_project_work(
            object(),  # type: ignore[arg-type]
            _FakeSubmission(base_id=uuid.uuid4(), authored_document_id=uuid.uuid4()),  # type: ignore[arg-type]
            file_bytes=_zip(project),
            languages=_LANGUAGES,
        )

        assert door is not None
        assert _names(earlier) == _names(door) == ["main.py"]

    async def test_control_without_a_base_nothing_is_taken_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading, _ = await _door(
            monkeypatch, {"proj/main.py": _MAIN_V2, "proj/util.py": _UTIL}
        )

        assert reading is not None
        assert _names(reading) == ["proj/main.py", "proj/util.py"]

    async def test_control_a_folder_the_base_has_too_is_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``src/`` is the base's own folder: the work is aligned already."""
        base = {"src/main.py": _MAIN_V1, "src/util.py": _UTIL}

        reading, _ = await _door(
            monkeypatch, {"src/main.py": _MAIN_V2, "src/util.py": _UTIL}, base
        )

        assert reading is not None
        assert _names(reading) == ["src/main.py"]

    async def test_a_first_segment_the_base_has_is_never_taken_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The base has ``proj/`` and a ``main.py`` of its own: no wrapper here.

        Taken off, ``proj/main.py`` would match the base's ``main.py`` -- the
        match rule alone would let it through; the first-segment rule must not
        (acceptance M-56, surviving mutation M3).
        """
        base = {"main.py": _MAIN_V2, "proj/main.py": _MAIN_V1}

        reading, hw_repo = await _door(monkeypatch, {"proj/main.py": _MAIN_V1}, base)

        assert reading is not None
        assert hw_repo.manifest is not None
        stored = manifest_from_jsonb(hw_repo.manifest)
        assert [e.path for e in stored.included] == ["proj/main.py"]
        assert reading.files == ()

    async def test_control_no_path_matches_after_taking_it_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A folder of other files is the student's own, not a wrapper."""
        reading, _ = await _door(
            monkeypatch, {"extra/new.py": _MAIN_V2, "extra/more.py": _UTIL}, _BASE_C
        )

        assert reading is not None
        assert _names(reading) == ["extra/more.py", "extra/new.py"]

    async def test_control_a_file_beside_the_folder_keeps_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading, _ = await _door(
            monkeypatch,
            {"proj/main.py": _MAIN_V1, "proj/util.py": _UTIL, "notes.md": b"hi\n"},
            _BASE_C,
        )

        assert reading is not None
        assert "proj/main.py" in _names(reading)

    async def test_exactly_one_level_is_taken_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = {"proj/main.py": _MAIN_V1, "proj/util.py": _UTIL}

        reading, _ = await _door(
            monkeypatch,
            {"outer/proj/main.py": _MAIN_V2, "outer/proj/util.py": _UTIL},
            base,
        )

        assert reading is not None
        assert _names(reading) == ["proj/main.py"]


class TestAlignToBase:
    def test_the_folder_taken_off_is_the_flat_snapshot(self) -> None:
        """Paths, hash and canonical zip: byte for byte the unwrapped project."""
        flat = {"main.py": _MAIN_V2, "util.py": _UTIL, "lib/x.py": b"y = 2\n"}
        base = normalize_archive(_zip(_BASE_C), archive_kind="zip").manifest

        aligned = align_to_base(
            normalize_archive(_zip(wrapped(flat, "proj")), archive_kind="zip"), base
        )
        expected = normalize_archive(_zip(flat), archive_kind="zip")

        assert aligned.manifest.included == expected.manifest.included
        assert aligned.snapshot_hash == expected.snapshot_hash
        assert aligned.canonical_zip == expected.canonical_zip

    def test_an_empty_base_takes_nothing_off(self) -> None:
        snapshot = normalize_archive(
            _zip({"proj/main.py": _MAIN_V1}), archive_kind="zip"
        )
        assert align_to_base(snapshot, _EMPTY_MANIFEST) is snapshot
