"""How much of a project its review will read, told from its zip unpacked by no one.

The price of a project's review is asked before the submission, so the size it
is made of comes from the archive's table of contents
(``normalizer/listing.py``) and not from the files. These tests hold that size
to the real door's: the same archive goes through ``process_project_submission``
(``tests/_helpers/recorded_project.read_project``), and the characters of its
context are the characters the run is priced on.
"""

from __future__ import annotations

import io
import os
import struct
import time
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

import pytest

from course_supporter.billing.quotes import SentArchive
from course_supporter.homework.mentor_context import DOCUMENT_MOST_CHARS
from course_supporter.homework.project_submission import listed_project_chars
from course_supporter.homework.text_budget import project_context_budget_chars
from course_supporter.normalizer import (
    _PROJECT_NORMALIZE_LIMITS,
    EntryClass,
    Manifest,
    NormalizerLimitError,
    align_to_base,
    compute_delta,
    list_zip,
    manifest_to_jsonb,
    normalize_archive,
)
from course_supporter.security.exceptions import SecurityRejectedError
from tests._helpers.recorded_project import read_project

FILES = 1_000
"""The most kept files a review takes (``safety_archive_max_files``)."""

CODE = b"def add(a, b):\n    return a + b\n"
AUTHORS: dict[str, bytes] = {
    "main.py": CODE * 20,
    "pkg/__init__.py": b"",
    "pkg/core.py": CODE * 100,
    "README.md": b"# The task\n",
}


def _zip(files: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buf.getvalue()


def _manifest(files: dict[str, bytes], base: Manifest | None = None) -> Manifest:
    """What the run makes of these files."""
    snapshot = normalize_archive(
        _zip(files), archive_kind="zip", limits=_PROJECT_NORMALIZE_LIMITS
    )
    return (snapshot if base is None else align_to_base(snapshot, base)).manifest


def _chars(data: bytes | BinaryIO, base: dict[str, bytes] | None = None) -> int:
    file = io.BytesIO(data) if isinstance(data, bytes) else data
    if base is None:
        return listed_project_chars(file, base_manifest=None, base_version=None)
    return listed_project_chars(
        file, base_manifest=manifest_to_jsonb(_manifest(base)), base_version=1
    )


# ── The table of contents says what the run keeps ─────────────────────

ZOO: dict[str, bytes] = {
    "main.py": CODE,
    "./src/dots.py": CODE,
    "src/empty.py": b"",
    "src/\uff41.py": CODE,
    "Makefile": b"all:\n",
    "notes.docx": _zip({"word/document.xml": b"<w/>", "[Content_Types].xml": b"<t/>"}),
    "photo.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
    "data.unknown": b"\x00\x01",
    "node_modules/react/index.js": CODE,
    "src/__pycache__/main.pyc": b"\x00",
    "__MACOSX/._main.py": b"\x00",
    ".env": b"KEY=1\n",
    "keys/id_rsa": b"-\n",
    ".env.example": b"KEY=\n",
    "inner.zip": _zip({"a.py": CODE}),
    "inner.tar.gz": b"\x1f\x8b",
}


def _of(manifest: Manifest) -> tuple[list[tuple[str, int, EntryClass]], list[str]]:
    return (
        sorted((entry.path, entry.size, entry.cls) for entry in manifest.included),
        sorted(entry.path for entry in manifest.excluded),
    )


@pytest.mark.parametrize("folder", ["", "proj/"], ids=["flat", "in_a_folder"])
def test_the_listing_is_the_runs_manifest(folder: str) -> None:
    """One list of rules: what the normalizer drops, the price drops too."""
    base = _manifest(AUTHORS)
    files = {f"{folder}{name}": content for name, content in ZOO.items()}

    listed = list_zip(io.BytesIO(_zip(files)), base, max_files=FILES)

    run = _manifest(files, base)
    assert _of(listed) == _of(run)
    listed_delta, delta = compute_delta(base, listed), compute_delta(base, run)
    assert listed_delta == delta
    assert delta.new, "the fixture has something to compare"


# ── The size is the run's ─────────────────────────────────────────────


@pytest.mark.parametrize("name", ["report.docx", "report.pdf"])
def test_the_pictures_of_a_report_are_not_read_as_text(name: str) -> None:
    """A report with screenshots is megabytes of what no review reads."""
    with_a_report = _chars(_zip({"main.py": CODE, name: os.urandom(3_000_000)}))

    without = _chars(_zip({"main.py": CODE}))
    assert without < with_a_report < without + DOCUMENT_MOST_CHARS + 200
    assert with_a_report < project_context_budget_chars() / 4


def test_a_short_document_counts_as_large_as_it_is() -> None:
    sizes = [_chars(_zip({"a.docx": b"PK" + b"x" * size})) for size in (1_100, 6_100)]

    assert sizes[1] - sizes[0] == 5_000


@pytest.mark.parametrize(
    ("base", "project"),
    [
        pytest.param({}, {"main.py": CODE * 30, "tests/a.py": CODE}, id="no_base"),
        pytest.param(AUTHORS, {**AUTHORS, "new.py": CODE * 50}, id="one_new_file"),
        pytest.param(AUTHORS, {**AUTHORS, "main.py": CODE * 40}, id="one_changed"),
        pytest.param(
            AUTHORS,
            {f"proj/{name}": body for name, body in AUTHORS.items()}
            | {"proj/new.py": CODE, "proj/logo.png": b"\x89PNG\r\n\x1a\n"},
            id="packed_with_its_folder",
        ),
    ],
)
async def test_plain_code_is_counted_to_the_character(
    monkeypatch: pytest.MonkeyPatch, base: dict[str, bytes], project: dict[str, bytes]
) -> None:
    reading = await read_project(monkeypatch, base=base, project=project)

    assert _chars(_zip(project), base or None) == len(reading.text)


async def test_a_byte_is_a_character_so_cyrillic_is_never_understated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = {"main.py": CODE * 20, "звіт.md": "Мій звіт про роботу.\n".encode() * 200}

    run = len((await read_project(monkeypatch, base={}, project=project)).text)

    assert run < _chars(_zip(project)) < 2 * run


def test_what_the_normalizer_drops_costs_nothing() -> None:
    junk = {f"node_modules/p{i}/index.js": CODE * 100 for i in range(50)}

    assert _chars(_zip(AUTHORS | junk)) == _chars(_zip(AUTHORS))


def test_the_authors_files_are_not_the_students() -> None:
    """On the base only the one new file is read; without it, everything."""
    project = _zip({**AUTHORS, "new.py": CODE * 10})
    unchanged = _chars(_zip(AUTHORS), AUTHORS)

    on_the_base = _chars(project, AUTHORS)

    new = len(CODE) * 10
    assert unchanged + new < on_the_base < unchanged + new + 200
    assert _chars(project) > sum(map(len, AUTHORS.values())) + new


def test_a_file_changed_within_its_size_is_taken_for_the_authors() -> None:
    """The stated limit: the platform carries it, and it is rare."""
    same_size = {**AUTHORS, "main.py": AUTHORS["main.py"].replace(b"+", b"-")}

    assert _chars(_zip(same_size), AUTHORS) == _chars(_zip(AUTHORS), AUTHORS)


def test_no_more_than_a_review_can_read() -> None:
    budget = project_context_budget_chars()
    near, over = (budget // len(CODE) - 100, budget // len(CODE) + 1)

    assert _chars(_zip({"main.py": CODE * near})) < budget
    assert _chars(_zip({"main.py": CODE * over})) == budget


# ── An archive that lies, and one that is not one ─────────────────────


def _lying(size: int, *, forge_crc: bool) -> bytes:
    """A megabyte of code the table of contents calls ``size`` bytes."""
    body = CODE * 32_768
    raw = bytearray(_zip({"main.py": body}, zipfile.ZIP_STORED))
    record = raw.rfind(b"PK\x01\x02")
    struct.pack_into("<I", raw, record + 24, size)
    if forge_crc:
        crc = zlib.crc32(body[:size])
        struct.pack_into("<I", raw, record + 16, crc)
        struct.pack_into("<I", raw, 14, crc)
    return bytes(raw)


@pytest.mark.parametrize("forge_crc", [False, True], ids=["as_is", "crc_forged"])
@pytest.mark.parametrize("size", [0, 1, 600])
def test_an_archive_that_lies_about_a_size_buys_no_cheap_review(
    size: int, forge_crc: bool
) -> None:
    """The run refuses it, or reads no more than the price was made of."""
    raw = _lying(size, forge_crc=forge_crc)
    try:
        run = normalize_archive(
            raw, archive_kind="zip", limits=_PROJECT_NORMALIZE_LIMITS
        ).manifest
    except SecurityRejectedError:
        return
    assert sum(entry.size for entry in run.included) <= size
    assert forge_crc, "a size alone is not enough: the checksum refuses it"


@pytest.mark.parametrize(
    "raw",
    [b"", b"not a zip", _zip(AUTHORS)[:-40]],
    ids=["empty", "text", "cut_short"],
)
def test_a_broken_zip_has_no_size(raw: bytes) -> None:
    with pytest.raises((zipfile.BadZipFile, ValueError, OSError)):
        _chars(raw)


def test_a_zip_whose_files_are_damaged_is_refused_by_the_run() -> None:
    """Its table of contents still reads, so it has a price; no review comes."""
    raw = b"\x00" * 4 + _zip(AUTHORS)[4:]

    assert _chars(raw) > 0
    with pytest.raises(SecurityRejectedError):
        normalize_archive(raw, archive_kind="zip")


# ── The bounds of one price request: a second and 50 MB ───────────────


def _measured(run: Callable[[], object]) -> tuple[float, float]:
    """Seconds, and the megabytes held at the most; each measured on its own.

    The processor's seconds, the best of three: the listing's own work, not
    what else the machine that runs the tests is busy with.
    """

    def seconds_of_one() -> float:
        started = time.thread_time()
        run()
        return time.thread_time() - started

    seconds = min(seconds_of_one() for _ in range(3))
    tracemalloc.start()
    try:
        run()
        return seconds, tracemalloc.get_traced_memory()[1] / 1_000_000
    finally:
        tracemalloc.stop()


def _many(count: int, name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
        for i in range(count):
            archive.writestr(zipfile.ZipInfo(name.format(i)), b"")
    return buf.getvalue()


def test_fifty_thousand_entries_fit_the_bounds() -> None:
    raw = _many(49_999, "proj/node_modules/some-package/dist/esm/part/file_{:05}.js")
    file = io.BytesIO(raw)
    with zipfile.ZipFile(file, "a") as archive:
        archive.writestr("proj/main.py", CODE)

    seconds, megabytes = _measured(lambda: _chars(file))

    assert seconds < 1
    assert megabytes < 50
    assert _chars(file) == _chars(_zip({"proj/main.py": CODE}))


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(lambda: _many(50_001, "node_modules/{}"), id="entries"),
        pytest.param(lambda: _many(FILES + 1, "src/{}.py"), id="kept_files"),
        pytest.param(lambda: _many(400, "node_modules/{:040000}"), id="long_names"),
    ],
)
def test_past_the_bounds_the_listing_stops(raw: Callable[[], bytes]) -> None:
    """Before the entries are built, not after: the bound is the protection."""
    file = io.BytesIO(raw())

    def refused() -> None:
        with pytest.raises(NormalizerLimitError):
            _chars(file)

    seconds, megabytes = _measured(refused)
    assert seconds < 1
    assert megabytes < 50


def test_the_largest_archive_is_never_held_in_memory(tmp_path: Path) -> None:
    """A hundred megabytes on the disk: hashed by pieces, listed in place."""
    path = tmp_path / "project.zip"
    piece = os.urandom(1_000_000)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("main.py", CODE)
        for i in range(100):
            archive.writestr(f"dist/{i}.bin", piece)

    with path.open("rb") as file:
        seconds, megabytes = _measured(
            lambda: (SentArchive.hash_of(file), _chars(file))
        )
        assert _chars(file) == _chars(_zip({"main.py": CODE}))

    assert seconds < 1
    assert megabytes < 5
