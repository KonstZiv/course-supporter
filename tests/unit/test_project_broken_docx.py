"""A docx that does not open is "not opened", never a failed job (acceptance M-56).

The structural docx guard of the project door unpacks a docx's members, so a
docx whose zip directory is whole but a member is damaged -- a flipped byte
in a deflate stream, the encryption flag set on a member -- raises from the
guard what the extractor raised on main (``zlib.error``, ``RuntimeError``,
``BadZipFile``). On main every such docx was set aside as not opened
(``MAGIC_MISMATCH``) in the work and logged and left out in the base; it
must stay so, or one damaged document of the author's fails every student's
work on that base.

The probe of the acceptance comment, kept as it was run: on main 8072e426
all nine pass; on 9fdc940 eight failed.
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
from tests.unit.test_project_submission import (
    _FakeBase,
    _FakeHwRepo,
    _FakeRepo,
    _FakeS3,
    _FakeSession,
    _FakeSubmission,
)


def real_docx(text: str) -> bytes:
    """A real docx with one paragraph, as the probe made it."""
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def _bitflip() -> bytes:
    """A real docx with one byte of its first member's deflate stream flipped."""
    damaged = bytearray(real_docx("hello"))
    damaged[60] ^= 0xFF
    return bytes(damaged)


def _encrypted_flag() -> bytes:
    """A docx whose member carries the encryption flag, local and central."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<x/>")
    raw = buf.getvalue()
    raw = raw.replace(b"PK\x03\x04\x14\x00\x00\x00", b"PK\x03\x04\x14\x00\x01\x00")
    return raw.replace(
        b"PK\x01\x02\x14\x03\x14\x00\x00\x00", b"PK\x01\x02\x14\x03\x14\x00\x01\x00"
    )


_BROKEN: dict[str, Callable[[], bytes]] = {
    "bitflip": _bitflip,
    "encrypted_flag": _encrypted_flag,
}


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


async def _door(
    monkeypatch: pytest.MonkeyPatch,
    project: dict[str, bytes],
    base: dict[str, bytes] | None = None,
) -> DoorReading | None:
    monkeypatch.setattr(mod, "project_context_budget_chars", lambda: 1_000_000)
    s3, base_id = _FakeS3(), None
    if base is not None:
        snapshot = normalize_archive(_zip(base), archive_kind="zip")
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
    submission = _FakeSubmission(base_id=base_id, authored_document_id=uuid.uuid4())
    submission.original_filename = "w.zip"
    return await process_project_submission(
        session=_FakeSession(),  # type: ignore[arg-type]
        s3=s3,  # type: ignore[arg-type]
        hw_repo=_FakeHwRepo(),  # type: ignore[arg-type]
        submission=submission,  # type: ignore[arg-type]
        sid=uuid.uuid4(),
        jid=uuid.uuid4(),
        file_bytes=_zip(project),
        raw_key="k/w.zip",
        languages=("ukr",),
        base_corpus=True,
    )


@pytest.mark.parametrize("kind", list(_BROKEN))
async def test_student_broken_docx_is_not_opened(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    reading = await _door(
        monkeypatch, {"main.py": b"print(1)\n", "r.docx": _BROKEN[kind]()}
    )
    assert reading is not None
    assert [(e.arcname, e.reason) for e in reading.not_opened] == [
        ("r.docx", ErrorCategory.MAGIC_MISMATCH)
    ]


@pytest.mark.parametrize("kind", list(_BROKEN))
async def test_student_broken_docx_with_base(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    base = {"main.py": b"print(1)\n"}
    reading = await _door(
        monkeypatch, {"main.py": b"print(2)\n", "r.docx": _BROKEN[kind]()}, base
    )
    assert reading is not None
    assert [e.arcname for e in reading.not_opened] == ["r.docx"]


@pytest.mark.parametrize("kind", list(_BROKEN))
async def test_authors_broken_docx_in_base_does_not_fail_students(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    base = {"main.py": b"print(1)\n", "guide.docx": _BROKEN[kind]()}
    reading = await _door(
        monkeypatch, {"main.py": b"print(2)\n", "guide.docx": _BROKEN[kind]()}, base
    )
    assert reading is not None
    assert [e.name for e in reading.files] == ["main.py"]


@pytest.mark.parametrize("kind", list(_BROKEN))
async def test_authors_broken_docx_in_base_student_drops_it(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    base = {"main.py": b"print(1)\n", "guide.docx": _BROKEN[kind]()}
    reading = await _door(monkeypatch, {"main.py": b"print(2)\n"}, base)
    assert reading is not None


async def test_control_real_docx_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    reading = await _door(
        monkeypatch, {"main.py": b"print(1)\n", "r.docx": real_docx("hello")}
    )
    assert reading is not None
    assert not reading.not_opened
