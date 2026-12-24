"""tar.gz header bounds: metadata is limited before ``tarfile`` keeps it.

``tarfile`` reads GNU long-name and PAX header bodies whole into memory while
listing members, ahead of every byte measure of ``extract_archive_safely``,
and the same listing copies global PAX keywords into every member, follows a
run of meta headers by recursion, keeps every member until it ends and
inflates the whole stream to find the next header. The tests here pin the
bounds ``security.archive`` puts on that listing:

- the body of one meta header, and a smaller limit for a global one;
- the total of meta header bodies, in whole blocks, with a floor and a
  factor of the upload -- what bounds the CPU of parsing PAX records;
- the number of meta headers in a row;
- the member metadata the listing holds, counted as Python holds it;
- the offset the stream may reach, with a floor for honest archives of many
  tiny files;
- the keywords a global PAX header may carry;
- refusal of sparse members and of negative sizes.

The ratified numbers are written out below rather than imported, so a change
to any of them has to change this file as well.

Hostile archives are built byte by byte: the ``tarfile`` writer would have to
hold an oversized header body in memory to produce it, and refuses some shapes
(a negative size) outright. Honest archives come from real producers --
``tarfile`` in GNU and PAX format, the system ``tar``, ``git archive``.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tarfile
import tracemalloc
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from course_supporter.security.archive import (
    ClassifiedEntry,
    EntryVerdict,
    ExtractedFile,
    extract_archive_safely,
)
from course_supporter.security.exceptions import (
    ErrorCategory,
    SecurityRejectedError,
)

_MIB = 1024 * 1024
_GIB = 1024 * _MIB

# Ratified for task 4 (step-0 decision and the PR #790 review decision,
# both 2026-12-19).
_META_CEILING = _MIB  # body of one L / K / x / X / g header
_RATIO = 100  # next header at most this many times the upload size ...
_META_FLOOR = 32 * _MIB  # ... or the unzip budget plus this, if larger
_META_FACTOR = 2  # metadata budget: max(_META_FLOOR, this x the upload)
_MEMBER_BASE = 420  # held per member besides its strings and wide numbers
_GLOBAL_BODY_CEILING = 512  # body of one g header
_META_RUN_CEILING = 4  # meta headers in a row before one member
_GLOBAL_KEYWORDS_CEILING = 16
# Task 4b (2026-12-20): the meta header bodies of one listing, in whole blocks.
_META_BODY_FLOOR = 16 * _MIB
_META_BODY_FACTOR = 2  # ... or this x the upload, if larger
_GLOBAL_KEYWORDS_ALLOWED = {
    "comment": "homework",
    "mtime": "1700000000.5",
    "atime": "1700000000.5",
    "ctime": "1700000000.5",
    "charset": "ISO-IR 10646 2000 UTF-8",
    "hdrcharset": "ISO-IR 10646 2000 UTF-8",
    "uid": "1000",
    "gid": "1000",
}

_PAYLOAD = b"print('hi')\n"
_ALLOWED = frozenset({"py", "md", "txt"})
_BUDGET = 10 * _MIB  # the homework unzip budget
_AUTHORED_BUDGET = 200 * _MIB  # the authored and base-archive unzip budget

# One path component past 100 bytes: no producer can split it into the ustar
# prefix/name fields, so each must write a long-name meta header.
_LONG_FILE = "solution_" + "z" * 110 + ".py"


# ── Byte-level builders ───────────────────────────────────────────


def _header(
    name: bytes, size: int, typeflag: bytes, *, size_field: bytes | None = None
) -> bytes:
    """One 512-byte ustar/GNU header; ``size_field`` overrides the octal size."""
    header = bytearray(512)
    header[0 : len(name)] = name
    header[100:108] = b"0000644\0"
    header[108:116] = b"0000000\0"
    header[116:124] = b"0000000\0"
    header[124:136] = size_field if size_field is not None else b"%011o\0" % size
    header[136:148] = b"%011o\0" % 0
    header[148:156] = b" " * 8
    header[156:157] = typeflag
    header[257:265] = b"ustar  \0"
    header[148:156] = b"%06o\0 " % sum(header)
    return bytes(header)


def _pad(data: bytes) -> bytes:
    return data + b"\0" * (-len(data) % 512)


def _pax_record(key: str, value: str) -> bytes:
    """A PAX record ``"<len> key=value\\n"`` whose length counts itself."""
    body = f" {key}={value}\n".encode()
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


_LETTERS = bytes(ord("a") + i % 26 for i in range(256))


def _letters(n: int, seed: int) -> bytes:
    """``n`` deterministic lowercase letters that compress only ~1.6x.

    A body of zeros or of one repeated letter compresses ~1000x and would
    trip the stream ceiling before the bound under test is reached.
    """
    return random.Random(seed).randbytes(n).translate(_LETTERS)  # noqa: S311


def _held(*strings: str) -> int:
    """What the budget counts for one member with these strings."""
    return _MEMBER_BASE + sum(sys.getsizeof(s) for s in strings if s)


def _gzip(chunks: Iterable[bytes]) -> bytes:
    """Gzip a stream of chunks without ever joining the uncompressed bytes."""
    comp = zlib.compressobj(9, zlib.DEFLATED, 31)  # wbits 31 = gzip framing
    return b"".join(comp.compress(chunk) for chunk in chunks) + comp.flush()


def _member(name: bytes, data: bytes) -> list[bytes]:
    return [_header(name, len(data), b"0"), _pad(data)]


_END = b"\0" * 1024


def _meta_then_member(typeflag: bytes, body_size: int, *, body: bytes = b"") -> bytes:
    """One meta header of ``typeflag`` with a ``body_size`` body, then ``a.py``.

    The body is zeros for the PAX kinds (a valid, empty record set) and ``a``
    for the GNU kinds (a long name or link target), streamed 1 MiB at a time,
    unless ``body`` is given verbatim.
    """
    pax = typeflag in (b"x", b"X", b"g")
    name = b"././@PaxHeader" if pax else b"././@LongLink"
    fill = b"\0" if pax else b"a"

    def chunks() -> Iterator[bytes]:
        yield _header(name, body_size, typeflag)
        if body:
            yield _pad(body)
        else:
            remaining = body_size
            while remaining:
                n = min(remaining, _MIB)
                yield fill * n
                remaining -= n
            yield b"\0" * (-body_size % 512)
        yield from _member(b"a.py", _PAYLOAD)
        yield _END

    return _gzip(chunks())


def _pax_then_member(
    records: list[tuple[str, str]],
    data: bytes,
    *,
    typeflag: bytes = b"x",
    member_name: bytes = b"a.py",
) -> bytes:
    body = b"".join(_pax_record(key, value) for key, value in records)
    return _gzip(
        [
            _header(b"././@PaxHeader", len(body), typeflag),
            _pad(body),
            *_member(member_name, data),
            _END,
        ]
    )


def _typeflags(archive: bytes) -> list[bytes]:
    """Typeflags of every raw header of an honest (octal-size) tar.gz."""
    data = gzip.decompress(archive)
    flags: list[bytes] = []
    pos = 0
    while pos + 512 <= len(data):
        header = data[pos : pos + 512]
        if header == b"\0" * 512:
            break
        size = int(header[124:136].split(b"\0")[0].strip() or b"0", 8)
        flags.append(header[156:157])
        pos += 512 + -(-size // 512) * 512
    return flags


# ── Extraction helpers ────────────────────────────────────────────


def _junk(arcname: str) -> str | None:
    return "junk/" if arcname.startswith("junk/") else None


def _strict(
    archive: bytes,
    *,
    skip_matcher: Callable[[str], str | None] | None = None,
    allowed: frozenset[str] = _ALLOWED,
    budget: int = _BUDGET,
) -> list[ExtractedFile]:
    return list(
        extract_archive_safely(
            archive,
            archive_kind="tar.gz",
            max_unzipped_size=budget,
            max_nesting_depth=3,
            allowed_extensions=allowed,
            skip_matcher=skip_matcher,
        )
    )


def _classified(
    archive: bytes,
    *,
    skip_matcher: Callable[[str], str | None] | None = None,
    budget: int = _BUDGET,
) -> list[ClassifiedEntry]:
    return list(
        extract_archive_safely(
            archive,
            archive_kind="tar.gz",
            max_unzipped_size=budget,
            max_nesting_depth=3,
            allowed_extensions=_ALLOWED,
            classify=True,
            skip_matcher=skip_matcher,
        )
    )


def _extract(
    archive: bytes, *, classify: bool
) -> Sequence[ExtractedFile | ClassifiedEntry]:
    return _classified(archive) if classify else _strict(archive)


def _violation(call: Callable[[], object], match: str) -> SecurityRejectedError:
    """Assert ``call`` is refused as ``archive_violation`` by the named guard."""
    with pytest.raises(SecurityRejectedError, match=match) as info:
        call()
    assert info.value.category is ErrorCategory.ARCHIVE_VIOLATION
    return info.value


_META_TYPES = [b"L", b"K", b"x", b"X", b"g"]


# ── Meta header body ceiling ──────────────────────────────────────


class TestMetaHeaderCeiling:
    @pytest.mark.parametrize("classify", [False, True], ids=["strict", "classify"])
    @pytest.mark.parametrize("typeflag", _META_TYPES, ids=lambda t: t.decode())
    def test_body_over_ceiling_rejected(self, typeflag: bytes, classify: bool) -> None:
        archive = _meta_then_member(typeflag, _META_CEILING + 1)
        _violation(lambda: _extract(archive, classify=classify), match="header body")

    def test_pax_body_at_ceiling_accepted(self) -> None:
        # One comment record whose value fills the body to exactly 1 MiB.
        value = _letters(_META_CEILING - len("1048576 comment=\n"), seed=1)
        record = _pax_record("comment", value.decode())
        assert len(record) == _META_CEILING
        archive = _meta_then_member(b"x", _META_CEILING, body=record)
        assert [e.arcname for e in _strict(archive)] == ["a.py"]

    def test_gnu_long_name_at_ceiling_accepted(self) -> None:
        # A 1 MiB name is absurd but within the ratified limit: the ceiling
        # bounds memory, it does not judge names.
        name = _letters(_META_CEILING - 3, seed=2) + b".py"
        archive = _meta_then_member(b"L", _META_CEILING, body=name)
        entries = _strict(archive)
        assert len(entries) == 1
        assert entries[0].arcname == name.decode()
        assert entries[0].content == _PAYLOAD

    @pytest.mark.parametrize("typeflag", [b"L", b"x"], ids=["gnu-long-name", "pax"])
    def test_rejected_without_reading_the_body(self, typeflag: bytes) -> None:
        # The mechanism, not only the outcome: a 16 MiB body must never be
        # allocated. On the unbounded reader the peak is at least the body.
        archive = _meta_then_member(typeflag, 16 * _MIB)
        assert len(archive) < 64 * 1024  # the body compresses away
        outcome: SecurityRejectedError | None = None
        tracemalloc.start()
        try:
            try:
                _strict(archive)
            except SecurityRejectedError as exc:
                outcome = exc
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 2 * _MIB, f"peak {peak} bytes while refusing"
        assert outcome is not None
        assert outcome.category is ErrorCategory.ARCHIVE_VIOLATION

    @pytest.mark.parametrize(
        "typeflag", [b"L", b"0", b"5"], ids=["meta", "regular", "directory"]
    )
    def test_negative_size_rejected(self, typeflag: bytes) -> None:
        # Base-256 with the sign byte set: L declares -(256**11), the others
        # -1. A negative meta size would read the rest of the stream. tarfile
        # never rounds a directory's size, so only the header check sees it.
        size_field = b"\xff" + b"\x00" * 11 if typeflag == b"L" else b"\xff" * 12
        name = {b"L": b"././@LongLink", b"0": b"a.py", b"5": b"d/"}[typeflag]
        archive = _gzip(
            [
                _header(name, 0, typeflag, size_field=size_field),
                *_member(b"b.py", _PAYLOAD),
                _END,
            ]
        )
        _violation(lambda: _strict(archive), match="negative size")

    def test_negative_size_from_pax_rejected(self) -> None:
        # Python 3.13.2 moved the next header backwards here; 3.13.18 (CI and
        # the production image) ends the listing silently -- this archive
        # was accepted as empty there until _block refused the size.
        archive = _pax_then_member([("size", "-5")], _PAYLOAD)
        _violation(lambda: _strict(archive), match="negative size")


_NEGATIVE = "-1000000000"
_NEGATIVE_FORMS = {
    # A directory's size is never rounded by tarfile: only the check after
    # the member is built sees it.
    "directory-behind-x": (b"x", [("size", _NEGATIVE)], b"5", "negative size"),
    # A global size would be applied to every member after its offset is
    # computed; the global keyword list refuses it first.
    "global-g": (b"g", [("size", _NEGATIVE)], b"0", "global pax header"),
    # A lone realsize reaches no sparse hook; the GNU.sparse.* check refuses.
    "lone-sparse-realsize": (
        b"x",
        [("GNU.sparse.realsize", _NEGATIVE)],
        b"5",
        "sparse",
    ),
}


@pytest.mark.parametrize("form", sorted(_NEGATIVE_FORMS))
def test_negative_size_set_by_pax_rejected(form: str) -> None:
    # On c36a930d the directory form lowered the declared total and so
    # switched off the declared-size and ratio checks: accepted.
    meta, records, typeflag, match = _NEGATIVE_FORMS[form]
    body = b"".join(_pax_record(key, value) for key, value in records)
    target = _header(b"d/" if typeflag == b"5" else b"b.py", 0, typeflag)
    archive = _gzip(
        [
            _header(b"././@PaxHeader", len(body), meta),
            _pad(body),
            target,
            *_member(b"a.py", _PAYLOAD),
            _END,
        ]
    )
    _violation(lambda: _strict(archive), match=match)


# ── Runs of meta headers ──────────────────────────────────────────


def _meta_run(count: int, *, member: bool = True) -> bytes:
    """``count`` small ``x`` headers in a row, then ``a.py``."""
    body = _pax_record("comment", "honest note")
    run = [_header(b"././@PaxHeader", len(body), b"x"), _pad(body)] * count
    return _gzip([*run, *(_member(b"a.py", _PAYLOAD) if member else []), _END])


class TestMetaRun:
    def test_run_over_ceiling_rejected(self) -> None:
        archive = _meta_run(_META_RUN_CEILING + 1)
        _violation(lambda: _strict(archive), match="in a row")

    def test_run_at_ceiling_accepted(self) -> None:
        # Real writers put at most two in a row (GNU K + L; git archive g + x).
        archive = _meta_run(_META_RUN_CEILING)
        assert [e.arcname for e in _strict(archive)] == ["a.py"]

    def test_one_meta_header_per_member_accepted(self) -> None:
        # The run ends with each member: bsdtar and GNU tar --format=posix put
        # an x before every member with a non-ASCII name (28 009 of them in a
        # real node_modules archive).
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
            for i in range(10):
                info = tarfile.TarInfo(f"урок_{i}.py")
                info.size = len(_PAYLOAD)
                tf.addfile(info, io.BytesIO(_PAYLOAD))
        archive = buf.getvalue()
        assert _typeflags(archive).count(b"x") == 10  # premise
        assert len(_strict(archive)) == 10

    def test_long_empty_run_refused_not_recursion_error(self) -> None:
        # tarfile follows a run by recursion: ~330 empty L headers (855 bytes)
        # raised RecursionError on main, which nothing caught.
        run = [_header(b"././@LongLink", 0, b"L")] * 400
        archive = _gzip([*run, *_member(b"a.py", _PAYLOAD), _END])
        assert len(archive) < 2048
        _violation(lambda: _strict(archive), match="in a row")


# ── Metadata budget ───────────────────────────────────────────────


class TestMetaBudget:
    def test_many_headers_over_budget_rejected(self) -> None:
        # 80 000 empty members under a skipped folder: 38 MB of held member
        # metadata, past the 32 MiB floor, in 41 MB of stream, inside the
        # ceiling; tarfile would keep every one of them.
        count = 80_000
        archive = _gzip(
            [*(_header(b"junk/f%05d.txt" % i, 0, b"0") for i in range(count)), _END]
        )
        ceiling = max(_RATIO * len(archive), _BUDGET + _META_FLOOR)
        budget = max(_META_FLOOR, _META_FACTOR * len(archive))
        assert budget < count * _held("junk/f00000.txt")  # premise
        assert count * 512 < ceiling  # premise: only the budget is crossed
        _violation(lambda: _strict(archive, skip_matcher=_junk), match="metadata")

    def test_wide_names_count_at_their_held_size(self) -> None:
        # Fourth review round: one character outside the BMP makes tarfile
        # hold a name at four bytes a character. 40 names of 1 MiB ending in
        # an emoji: counted by encoded bytes ~32 piled up (133 MB traced);
        # counted as held, the 9th is refused at 36.8 MB traced -- hence 48 MiB.
        emoji = chr(0x1F600).encode()
        chunks: list[bytes] = []
        for i in range(40):
            body = b"%03d" % i + b"a" * (_META_CEILING - 64) + emoji + b".txt\0"
            chunks += [
                _header(b"././@LongLink", len(body), b"L"),
                _pad(body),
                *_member(b"x.txt", b"n\n"),
            ]
        archive = _gzip([*chunks, _END])
        outcome: SecurityRejectedError | None = None
        tracemalloc.start()
        try:
            try:
                _strict(archive, budget=_AUTHORED_BUDGET)
            except SecurityRejectedError as exc:
                outcome = exc
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert outcome is not None
        assert "metadata" in str(outcome)
        assert peak < 48 * _MIB, f"peak {peak} bytes while refusing"

    def test_member_counted_once_however_many_meta_headers_precede_it(
        self,
    ) -> None:
        # tarfile builds a member inside the hook of the first meta header of
        # its run, so every hook of the run sees it: 30 000 members behind an
        # x and an L header hold ~17 MB, counted three times ~52 MB. Their
        # 30.7 MB of meta header bodies pass the 16 MiB floor of that total,
        # so 15 MiB of incompressible filler lifts the upload to where the
        # total's factor admits them; the metadata budget stays at its floor.
        count = 30_000
        mtime = _pax_record("mtime", "1700000000")
        filler = random.Random(5).randbytes(15 * _MIB)  # noqa: S311 -- deterministic
        chunks: list[bytes] = [*_member(b"junk/filler.bin", filler)]
        for i in range(count):
            name = b"junk/" + b"d" * 100 + b"/f%05d.txt\0" % i
            chunks += [
                _header(b"././@PaxHeader", len(mtime), b"x"),
                _pad(mtime),
                _header(b"././@LongLink", len(name), b"L"),
                _pad(name),
                _header(b"junk/short", 0, b"0"),
            ]
        archive = _gzip([*chunks, *_member(b"kept.py", _PAYLOAD), _END])
        once = count * _held("junk/" + "d" * 100 + "/f00000.txt")
        budget = max(_META_FLOOR, _META_FACTOR * len(archive))
        assert once < budget < 2 * once  # premise
        assert _META_BODY_FLOOR < count * 2 * 512 < _META_BODY_FACTOR * len(archive)
        entries = _strict(archive, skip_matcher=_junk, budget=_AUTHORED_BUDGET)
        assert [e.arcname for e in entries] == ["kept.py"]

    def test_numbers_past_64_bits_count_at_their_held_size(self) -> None:
        # A PAX uid and gid of 4 299 digits are held as ints of ~1.9 KB each:
        # 20 000 such members held 264 MB from a 600 KB upload on main. The
        # total of meta header bodies stops such members after ~1 900 (16 MiB
        # of 8.5 KiB bodies), so 1 500 of them ride among 62 500 plain
        # members, which alone stay under the budget: only the numbers carry
        # the listing past it.
        body = _pax_record("uid", "7" * 4299) + _pax_record("gid", "7" * 4299)
        wide, plain = 1_500, 62_500
        chunks: list[bytes] = []
        for i in range(wide):
            chunks += [
                _header(b"././@PaxHeader", len(body), b"x"),
                _pad(body),
                _header(b"junk/w%05d.txt" % i, 0, b"0"),
            ]
        chunks += [_header(b"junk/f%05d.txt" % i, 0, b"0") for i in range(plain)]
        archive = _gzip([*chunks, _END])
        held = (wide + plain) * _held("junk/f00000.txt")
        numbers = wide * 2 * sys.getsizeof(int("7" * 4299))
        assert held < _META_FLOOR < held + numbers  # premise
        assert wide * len(_pad(body)) < _META_BODY_FLOOR  # premise
        _violation(
            lambda: _strict(archive, skip_matcher=_junk, budget=_AUTHORED_BUDGET),
            match="metadata",
        )

    def test_long_names_refused_before_they_pile_up(self) -> None:
        # The mechanism: 200 members, each named by a 1 MiB GNU long name that
        # compresses ~1000x. tarfile keeps every name until the listing ends.
        # Under the authored budget the stream ceiling (232 MiB) would let all
        # ~200 MiB of names pile up; the total of meta header bodies stops
        # them at its 16 MiB floor, before the metadata budget's 32 MiB
        # (35.9 MB of traced peak when that budget refused them).
        name = (b"n/" + b"0123456789abcdef" * 64 * 1024)[: _META_CEILING - 9]
        chunks: list[bytes] = []
        for i in range(200):
            body = b"%03d" % i + name + b".txt\0"
            assert len(body) == _META_CEILING - 1
            chunks += [
                _header(b"././@LongLink", len(body), b"L"),
                _pad(body),
                *_member(b"x.txt", b"n\n"),
            ]
        archive = _gzip([*chunks, _END])
        assert len(chunks) // 4 * _META_CEILING < _AUTHORED_BUDGET + _META_FLOOR
        outcome: SecurityRejectedError | None = None
        tracemalloc.start()
        try:
            try:
                _strict(archive, budget=_AUTHORED_BUDGET)
            except SecurityRejectedError as exc:
                outcome = exc
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert outcome is not None
        assert outcome.category is ErrorCategory.ARCHIVE_VIOLATION
        assert "meta header bodies" in str(outcome)
        assert peak < 40 * _MIB, f"peak {peak} bytes while refusing"


# ── Total of meta header bodies ───────────────────────────────────


def _empty_pax_runs(sizes: Sequence[int]) -> Iterator[bytes]:
    """``x`` headers with zero bodies of ``sizes``, four before each member.

    Zeros are an empty record set: tarfile stops parsing a body at its first
    byte, so these headers spend the total without spending parse time.
    """
    for start in range(0, len(sizes), _META_RUN_CEILING):
        for size in sizes[start : start + _META_RUN_CEILING]:
            yield _header(b"././@PaxHeader", size, b"x")
            remaining = -(-size // 512) * 512
            while remaining:
                n = min(remaining, _MIB)
                yield b"\0" * n
                remaining -= n
        yield from _member(b"e%05d.py" % start, _PAYLOAD)


class TestMetaBodyTotal:
    def test_total_at_floor_accepted(self) -> None:
        archive = _gzip([*_empty_pax_runs([_META_CEILING] * 16), _END])
        assert 16 * _META_CEILING == _META_BODY_FLOOR  # premise: exactly at it
        assert _META_BODY_FACTOR * len(archive) < _META_BODY_FLOOR  # premise
        assert len(_strict(archive)) == 4

    def test_total_over_floor_refused_before_reading(self) -> None:
        # One block past the floor, and the stream ends with that header:
        # the refusal must come before tarfile tries to read its body.
        chunks = [
            *_empty_pax_runs([_META_CEILING] * 16),
            _header(b"././@PaxHeader", 1, b"x"),
        ]
        _violation(lambda: _strict(_gzip(chunks)), match="meta header bodies")

    def test_padding_counts_as_a_whole_block(self) -> None:
        # tarfile reads a body in whole blocks and parses records up to the
        # first NUL, padding included: counted by declared size, headers of 1
        # byte would parse 512 each. Here 32 769 of them pass the floor by one
        # block while declaring 32 KiB in all.
        count = _META_BODY_FLOOR // 512 + 1
        archive = _gzip([*_empty_pax_runs([1] * count), _END])
        _violation(lambda: _strict(archive), match="meta header bodies")

    def test_empty_meta_header_counts_one_block(self) -> None:
        # Acceptance of #794, debt 2: tarfile reads and parses a header
        # declaring 0 bytes all the same, so a stream of them costs CPU while
        # adding nothing to a total of declared blocks. 32 769 empty x headers
        # pass the floor by one block.
        count = _META_BODY_FLOOR // 512 + 1
        archive = _gzip([*_empty_pax_runs([0] * count), _END])
        assert _META_BODY_FACTOR * len(archive) < _META_BODY_FLOOR  # premise
        _violation(
            lambda: _strict(archive),
            match=f"meta header bodies reach {_META_BODY_FLOOR + 512} bytes "
            f"> limit {_META_BODY_FLOOR}",
        )

    def test_upload_factor_raises_the_total(self) -> None:
        # Real projects carry a meta header per member in a quarter of their
        # upload or less; past the floor, the total follows the upload.
        filler = random.Random(9).randbytes(9 * _MIB)  # noqa: S311 -- deterministic
        sizes = [_META_CEILING] * 17
        archive = _gzip(
            [*_member(b"junk/filler.bin", filler), *_empty_pax_runs(sizes), _END]
        )
        assert _META_BODY_FLOOR < sum(sizes) < _META_BODY_FACTOR * len(archive)
        assert len(_strict(archive, skip_matcher=_junk)) == 5


# ── Stream ceiling ────────────────────────────────────────────────


class TestStreamCeiling:
    def test_member_past_ceiling_rejected_before_inflating(self) -> None:
        # One header declaring 1 GiB, then the gzip stream ends: reaching the
        # next header would take inflation that is not there. The refusal must
        # come from the ceiling, before tarfile seeks for it.
        archive = _gzip([_header(b"junk/blob.bin", _GIB, b"0")])
        assert _RATIO * len(archive) < _GIB
        _violation(lambda: _strict(archive, skip_matcher=_junk), match="stream")

    def test_skip_zone_bytes_count_toward_ceiling(self) -> None:
        # Behaviour change (a): 48 MiB of zeros under a skipped folder was never
        # read and so passed; it still inflates while tarfile seeks past it,
        # and now counts toward the ceiling (42 MiB under the homework budget).
        zeros = 48 * _MIB
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (
                ("junk/zeros.bin", b"\0" * zeros),
                ("kept.py", _PAYLOAD),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        archive = buf.getvalue()
        assert max(_RATIO * len(archive), _BUDGET + _META_FLOOR) < zeros
        _violation(lambda: _strict(archive, skip_matcher=_junk), match="stream")

    def test_meta_body_past_ceiling_rejected_before_reading(self) -> None:
        # 32.5 MiB of skipped zeros bring the stream close to the 33 MiB ceiling;
        # the x header after them claims 1 MiB and the stream ends there. The
        # refusal must come before tarfile tries to read that body.
        zeros = _META_FLOOR + _MIB // 2
        archive = _gzip(
            [
                _header(b"junk/zeros.bin", zeros, b"0"),
                b"\0" * zeros,
                _header(b"././@PaxHeader", _META_CEILING, b"x"),
            ]
        )
        budget = _MIB
        ceiling = max(_RATIO * len(archive), budget + _META_FLOOR)
        assert 1024 + zeros < ceiling < 1024 + zeros + _META_CEILING  # premise
        _violation(
            lambda: _strict(archive, skip_matcher=_junk, budget=budget),
            match="passes the stream ceiling",
        )

    @staticmethod
    def _tiny_files(count: int, data: bytes) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
            for i in range(count):
                info = tarfile.TarInfo(f"proj/pkg{i:04d}/__init__.py")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_many_tiny_files_accepted(self) -> None:
        # Headers and padding compress past 100x: 300 files of 17 bytes make
        # ~300 KB of stream from a ~2.4 KB upload. The floor keeps them.
        archive = self._tiny_files(300, b"# package marker\n")
        assert _RATIO * len(archive) < 300 * 1024  # premise: 100x alone refuses
        assert len(_strict(archive)) == 300

    def test_many_empty_files_accepted_in_classify_mode(self) -> None:
        archive = self._tiny_files(900, b"")
        assert _RATIO * len(archive) < 900 * 512  # premise: 100x alone refuses
        assert len(_classified(archive)) == 900

    @staticmethod
    def _node_modules(
        count: int,
        size: int,
        *,
        long_paths: bool = False,
        fmt: int = tarfile.GNU_FORMAT,
    ) -> bytes:
        # Small JS-like files of dictionary words: as compressible as source
        # text, so their headers outweigh the upload (third review round of #790).
        # Long paths pass 100 characters (106-112), as deep node_modules paths do.
        folder = (
            "proj/node_modules/@babel/plugin-transform-async-generator-functions/"
            "lib/helpers/internal/"
            if long_paths
            else "proj/node_modules/"
        )
        rng = random.Random(31)  # noqa: S311
        vocabulary = [
            "".join(rng.choices("abcdefghijklmnopqrstuvwxyz", k=rng.randint(3, 9)))
            for _ in range(2000)
        ]
        corpus = " ".join(rng.choices(vocabulary, k=count * size // 5)).encode()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=fmt) as tf:
            for name, data in [("proj/main.py", _PAYLOAD)] + [
                (
                    f"{folder}pkg{i // 50}/module_{i}.js",
                    corpus[i * size : (i + 1) * size],
                )
                for i in range(count)
            ]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    @pytest.mark.parametrize(("count", "size"), [(12_000, 200), (30_000, 300)])
    def test_many_small_files_in_skip_zone_accepted(
        self, count: int, size: int
    ) -> None:
        # main accepts these; under a 4 MiB floor the metadata budget
        # refused them. The 32 MiB floor keeps them, whatever the ratio.
        archive = self._node_modules(count, size)
        headers = (count + 1) * 512
        assert max(4 * _MIB, _META_FACTOR * len(archive)) < headers  # premise
        assert headers < _META_FLOOR
        entries = _classified(
            archive,
            skip_matcher=lambda a: (
                "proj/node_modules/" if a.startswith("proj/node_modules/") else None
            ),
            budget=_AUTHORED_BUDGET,
        )
        assert len(entries) == count + 1
        assert "proj/main.py" in {e.arcname for e in entries}

    @pytest.mark.parametrize(
        "fmt", [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT], ids=["gnu", "pax"]
    )
    def test_long_paths_in_skip_zone_accepted(self, fmt: int) -> None:
        # Fourth review round: a path past 100 characters gives each member an
        # L or x header -- 1 536 bytes a member while raw header blocks were
        # counted, so main accepted this and the branch refused it.
        count = 30_000
        archive = self._node_modules(count, 300, long_paths=True, fmt=fmt)
        budget = max(_META_FLOOR, _META_FACTOR * len(archive))
        assert budget < count * 3 * 512  # premise: raw blocks refused it
        entries = _classified(
            archive,
            skip_matcher=lambda a: (
                "proj/node_modules/" if a.startswith("proj/node_modules/") else None
            ),
            budget=_AUTHORED_BUDGET,
        )
        assert len(entries) == count + 1

    def test_ordinary_skip_zone_still_skipped(self) -> None:
        # Skip-zone content of an ordinary ratio is untouched by the ceiling:
        # still never read, still exempt from the unzip budget.
        # Deterministic incompressible bytes; not a secret.
        noise = random.Random(14).randbytes(256 * 1024)  # noqa: S311
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (("junk/cache.bin", noise), ("kept.py", _PAYLOAD)):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        entries = _strict(buf.getvalue(), skip_matcher=_junk)
        assert [e.arcname for e in entries] == ["kept.py"]

    def test_size_in_a_header_that_occupies_no_stream_still_hits_declared_ratio(
        self,
    ) -> None:
        # The ceiling follows the stream; a directory header may claim a size
        # it never occupies, and the post-listing declared-ratio check is what
        # still answers for that.
        archive = _gzip([_header(b"d/", _MIB, b"5"), *_member(b"a.py", _PAYLOAD), _END])
        _violation(lambda: _strict(archive), match="compression ratio")


class TestMeasuresBehindTheCeiling:
    """The post-listing measures still answer for incompressible content.

    Compressible fixtures may meet the stream ceiling first, so each measure
    is pinned here with bytes that do not compress (the ratio measure by the
    directory case above).
    """

    @staticmethod
    def _archive(sizes: list[int]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for i, size in enumerate(sizes):
                data = random.Random(i).randbytes(size)  # noqa: S311
                info = tarfile.TarInfo(f"part{i}.txt")
                info.size = size
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_declared_total(self) -> None:
        archive = self._archive([400 * 1024] * 3)  # each under the 512 KiB cap
        _violation(lambda: _strict(archive, budget=_MIB), match="declared total")

    def test_per_entry_cap(self) -> None:
        archive = self._archive([700 * 1024])
        _violation(lambda: _strict(archive, budget=_MIB), match="per-entry cap")


# ── Per-member PAX dicts ──────────────────────────────────────────


def test_member_pax_headers_are_dropped() -> None:
    # tarfile would keep each member's parsed PAX records until the listing
    # ends; the bounded reader drops them once the member is built.
    from course_supporter.security import archive

    honest = _tarfile_archive(tarfile.PAX_FORMAT)
    assert b"x" in _typeflags(honest)  # premise: PAX records are there
    with archive._open_tar_gz_bounded(honest, max_unzipped_size=_BUDGET) as tf:
        members = tf.getmembers()
    assert [m.name for m in members] == _LONG_NAMES  # premise: records applied
    assert all(m.pax_headers == {} for m in members)


def _members_with_full_pax_headers(count: int, *, pad: int) -> bytes:
    """``count`` small files, each behind an ``x`` header just under 1 MiB.

    Each header holds ~80 000 distinct empty keywords -- the most dict entries
    a header within the ceiling can carry. ``pad`` incompressible bytes under
    ``pad/`` raise the upload so the metadata stays inside its budget.
    """
    n_records = (_META_CEILING - 512) // 13
    records = b"".join(b"13 k%07d=\n" % i for i in range(n_records))
    noise = random.Random(7).randbytes(pad)  # noqa: S311 -- deterministic filler
    chunks: list[bytes] = [*_member(b"pad/noise.bin", noise)]
    for i in range(count):
        chunks += [
            _header(b"././@PaxHeader", len(records), b"x"),
            _pad(records),
            *_member(b"f%02d.txt" % i, b"note\n"),
        ]
    return _gzip([*chunks, _END])


_EXTRACT_PEAK = r"""
import json, resource, sys
def rss():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r if sys.platform == "darwin" else r * 1024  # Linux reports KiB
from course_supporter.security.archive import extract_archive_safely
data = open(sys.argv[1], "rb").read()
before = rss()
entries = extract_archive_safely(
    data, archive_kind="tar.gz", max_unzipped_size=10 * 2**20,
    max_nesting_depth=3, allowed_extensions=frozenset({"txt"}),
    skip_matcher=lambda a: "pad/" if a.startswith("pad/") else None,
)
n = len(list(entries))
print(json.dumps({"entries": n, "growth": rss() - before}))
"""


@pytest.mark.slow
def test_member_pax_dicts_peak_rss(tmp_path: Path) -> None:
    # Peak RSS of the call in a child interpreter (tracemalloc would take
    # ~20 s over 1.6 M allocations). Measured on macOS, three runs each:
    # 172 MB with the records kept, 33-38 MB with them dropped. 80 MiB sits
    # ~2.2x above the second and ~2x below the first.
    path = tmp_path / "pax.tar.gz"
    path.write_bytes(_members_with_full_pax_headers(20, pad=12 * _MIB))
    proc = subprocess.run(  # noqa: S603 -- fixed argv: this interpreter + own script
        [sys.executable, "-c", _EXTRACT_PEAK, str(path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    m = json.loads(proc.stdout.strip().splitlines()[-1])
    assert m["entries"] == 20  # premise: all 20 members were listed and read
    assert m["growth"] < 80 * _MIB, f"peak growth {m['growth']} bytes"


# ── Global PAX keywords ───────────────────────────────────────────


def _global_keywords(count: int) -> bytes:
    records = [(f"k{i:02d}", "v") for i in range(count)]
    return _pax_then_member(records, _PAYLOAD, typeflag=b"g")


class TestGlobalPaxKeywords:
    def test_over_ceiling_rejected(self) -> None:
        archive = _global_keywords(_GLOBAL_KEYWORDS_CEILING + 1)
        _violation(lambda: _strict(archive), match="global pax keywords")

    def test_global_body_over_limit_refused_before_reading(self) -> None:
        # Fourth review round: tarfile parses the global mtime, uid and gid
        # again for every member (three ~1 MiB values over 10 000 members:
        # ~50 s of CPU from 75 KB). The body is refused by its declared size:
        # the stream ends right after the header, so reading it would fail.
        archive = _gzip([_header(b"././@PaxHeader", _GLOBAL_BODY_CEILING + 1, b"g")])
        _violation(lambda: _strict(archive), match="global pax header body")

    def test_global_body_at_limit_accepted(self) -> None:
        value = "c" * (_GLOBAL_BODY_CEILING - len("512 comment=\n"))
        assert len(_pax_record("comment", value)) == _GLOBAL_BODY_CEILING
        archive = _pax_then_member([("comment", value)], _PAYLOAD, typeflag=b"g")
        assert [e.arcname for e in _strict(archive)] == ["a.py"]

    def test_listed_keywords_accepted(self) -> None:
        records = list(_GLOBAL_KEYWORDS_ALLOWED.items())
        archive = _pax_then_member(records, _PAYLOAD, typeflag=b"g")
        assert [e.arcname for e in _strict(archive)] == ["a.py"]

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("path", "other.py"),
            ("linkpath", "target.py"),
            ("size", "12"),
            ("uname", "student"),
            ("gname", "class"),
            ("GNU.sparse.realsize", "12"),
            ("SCHILY.xattr.user.note", "x"),
        ],
    )
    def test_unlisted_keyword_rejected(self, key: str, value: str) -> None:
        archive = _pax_then_member([(key, value)], _PAYLOAD, typeflag=b"g")
        _violation(lambda: _strict(archive), match="global pax header")

    def test_global_path_refused_before_it_is_copied(self) -> None:
        # The mechanism: tarfile copies a global path ending in "/" anew into
        # every member -- 2 719 bytes held 301 MiB across 300 members. The
        # refusal must come before the first copy.
        record = _pax_record("path", "a" * (_META_CEILING - 64) + "/")
        archive = _gzip(
            [
                _header(b"././@PaxHeader", len(record), b"g"),
                _pad(record),
                *(_header(b"e%03d.txt" % i, 0, b"0") for i in range(300)),
                _END,
            ]
        )
        assert len(archive) < 4096  # premise: the small upload of the finding
        outcome: SecurityRejectedError | None = None
        tracemalloc.start()
        try:
            try:
                _strict(archive)
            except SecurityRejectedError as exc:
                outcome = exc
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert outcome is not None
        assert "global pax header" in str(outcome)
        assert peak < 8 * _MIB, f"peak {peak} bytes while refusing"

    @pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
    def test_git_archive_output_accepted(self, tmp_path: Path) -> None:
        # git archive writes one global header (the commit id), and a PAX
        # extended header for a path the ustar name/prefix split cannot hold.
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / _LONG_FILE).write_bytes(_PAYLOAD)
        (repo / "README.md").write_bytes(b"# Homework\n")
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        def git(*args: str) -> bytes:
            return subprocess.run(  # noqa: S603 -- fixed argv, own temp repo
                ["git", "-C", str(repo), *args],  # noqa: S607 -- git from PATH by design
                check=True,
                capture_output=True,
                env=env,
            ).stdout

        git("init", "-q")
        git("add", ".")
        git(
            "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "hw"
        )
        archive = git("archive", "--format=tar.gz", "HEAD")

        flags = _typeflags(archive)
        assert b"g" in flags  # premise: the global header is really there
        assert b"x" in flags  # premise: so is a PAX extended header
        names = {e.arcname for e in _strict(archive)}
        assert names == {
            "README.md",
            f"src/{_LONG_FILE}",
        }


# ── Sparse members ────────────────────────────────────────────────


_SPARSE_PAX = {
    "0.0": [
        ("GNU.sparse.size", "12"),
        ("GNU.sparse.numblocks", "1"),
        ("GNU.sparse.offset", "0"),
        ("GNU.sparse.numbytes", "12"),
        ("GNU.sparse.name", "a.py"),
    ],
    "0.1": [
        ("GNU.sparse.size", "12"),
        ("GNU.sparse.numblocks", "1"),
        ("GNU.sparse.map", "0,12"),
        ("GNU.sparse.name", "a.py"),
    ],
    "1.0": [
        ("GNU.sparse.major", "1"),
        ("GNU.sparse.minor", "0"),
        ("GNU.sparse.name", "a.py"),
        ("GNU.sparse.realsize", "12"),
    ],
}


class TestSparseRejected:
    @pytest.mark.parametrize("version", sorted(_SPARSE_PAX))
    def test_pax_sparse_rejected(self, version: str) -> None:
        # Behaviour change (b): these were accepted as regular files.
        data = _pad(b"1\n0\n12\n") + _PAYLOAD if version == "1.0" else _PAYLOAD
        archive = _pax_then_member(
            _SPARSE_PAX[version], data, member_name=b"GNUSparseFile.0/a.py"
        )
        _violation(lambda: _strict(archive), match="sparse")

    def test_endless_sparse_map_rejected_before_reading_it(self) -> None:
        # A 1.0 map claiming a billion entries: the unbounded reader collects
        # numbers until the stream ends, then fails with a bare ValueError.
        # Varied numbers, so the stream ceiling is not what refuses it.
        rng = random.Random(3)  # noqa: S311 -- deterministic filler
        numbers = b"".join(b"%d\n" % rng.randrange(10**6) for _ in range(32 * 1024))
        data = b"1000000000\n" + numbers
        archive = _pax_then_member(
            _SPARSE_PAX["1.0"], data, member_name=b"GNUSparseFile.0/a.py"
        )
        _violation(lambda: _strict(archive), match="sparse")

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("GNU.sparse.realsize", "300000"),
            ("GNU.sparse.name", "b.py"),
            ("GNU.sparse.major", "2"),
        ],
    )
    def test_lone_sparse_record_rejected(self, key: str, value: str) -> None:
        # None of these reaches a _proc_gnusparse_* hook; realsize alone would
        # make the member read past its own data.
        archive = _pax_then_member([(key, value)], b"x")
        _violation(lambda: _strict(archive), match="sparse")

    def test_old_gnu_sparse_type_rejected(self) -> None:
        archive = _gzip([_header(b"b.py", 0, b"S"), _END])
        _violation(lambda: _strict(archive), match="sparse")


# ── Honest archives with long names ───────────────────────────────


_LONG_NAMES = [
    "proj/" + "/".join(["segment_" + "x" * 90] * 10) + "/module.py",
    "proj/" + "/".join(["d" * 250] * 14) + "/m.py",  # ~3.5 KiB, depth 15
    "proj/завдання_" + "дуже_довга_назва_" * 8 + ".py",
]


def _tarfile_archive(fmt: int) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=fmt) as tf:
        for name in _LONG_NAMES:
            info = tarfile.TarInfo(name)
            info.size = len(_PAYLOAD)
            tf.addfile(info, io.BytesIO(_PAYLOAD))
    return buf.getvalue()


class TestHonestLongNamesAccepted:
    @pytest.mark.parametrize(
        ("fmt", "meta"),
        [(tarfile.GNU_FORMAT, b"L"), (tarfile.PAX_FORMAT, b"x")],
        ids=["gnu", "pax"],
    )
    def test_tarfile_writer(self, fmt: int, meta: bytes) -> None:
        archive = _tarfile_archive(fmt)
        assert meta in _typeflags(archive)  # premise: long names used meta headers
        entries = _strict(archive)
        assert [e.arcname for e in entries] == _LONG_NAMES
        assert all(e.content == _PAYLOAD for e in entries)

    @pytest.mark.skipif(shutil.which("tar") is None, reason="needs tar")
    def test_system_tar(self, tmp_path: Path) -> None:
        # GNU tar (Linux, CI) writes L headers, bsdtar (macOS) PAX x headers.
        root = tmp_path / "proj"
        (root / "lesson").mkdir(parents=True)
        (root / "lesson" / _LONG_FILE).write_bytes(_PAYLOAD)
        (root / "завдання_з_довгою_назвою_для_перевірки.md").write_bytes(b"# Note\n")
        out = tmp_path / "hw.tar.gz"
        # COPYFILE_DISABLE: no AppleDouble ._ sidecars from macOS bsdtar.
        env = {**os.environ, "COPYFILE_DISABLE": "1"}
        subprocess.run(  # noqa: S603 -- fixed argv into own temp dir
            ["tar", "-czf", str(out), "-C", str(tmp_path), "proj"],  # noqa: S607
            check=True,
            env=env,
        )
        archive = out.read_bytes()
        flags = _typeflags(archive)
        assert b"L" in flags or b"x" in flags  # premise: a long-name header
        names = {e.arcname for e in _strict(archive)}
        assert names == {
            f"proj/lesson/{_LONG_FILE}",
            "proj/завдання_з_довгою_назвою_для_перевірки.md",
        }


# ── Guard on tarfile's private hooks ──────────────────────────────


_HOOKS = [
    "_proc_member",
    "_block",
    "_proc_gnusparse_00",
    "_proc_gnusparse_01",
    "_proc_gnusparse_10",
]


class TestHookGuard:
    def test_this_python_has_the_hooks(self) -> None:
        from course_supporter.security import archive

        archive._require_tarinfo_hooks(tarfile.TarInfo)

    @pytest.mark.parametrize("hook", _HOOKS)
    def test_missing_hook_fails_loudly(self, hook: str) -> None:
        from course_supporter.security import archive

        class Stripped(tarfile.TarInfo):
            pass

        setattr(Stripped, hook, None)
        with pytest.raises(RuntimeError, match=hook):
            archive._require_tarinfo_hooks(Stripped)


# ── Classify mode keeps its verdicts on honest input ──────────────


def test_classify_mode_unchanged_on_long_names() -> None:
    entries = _classified(_tarfile_archive(tarfile.GNU_FORMAT))
    assert [(e.arcname, e.verdict) for e in entries] == [
        (name, EntryVerdict.INCLUDED) for name in _LONG_NAMES
    ]


# ── Slow: peak memory and CPU in a child interpreter ──────────────

# The record of the blocking finding of the PR #790 acceptance review (issue
# comment 7884262147): keyword and value are invalid UTF-8, so tarfile raises
# and catches two UnicodeDecodeError per 6 bytes. The costliest to parse of
# the records tried.
_FLOOD_RECORD = b"6 \xff=\xff\n"

# CPU limits below are not seconds but MiB of _FLOOD_RECORD: what plain
# ``tarfile``, without the bounds under test, spends on that many, timed in
# the same child just before the attack. A fixed 5 s failed on slow machines
# with the bounds intact, and no larger constant would do: a machine 1.5x
# faster would then pass with them removed. Seconds a MiB, by machine: 0.21-
# 0.23 (Mac arm64, PR #794), 0.26 and 0.36 (cloud, reviews of #790 and #794),
# 0.22-0.29 (cloud, 2026-12-24).
#
# Noise only ever adds CPU time (the same call took 3.9-6.4 s within minutes),
# so the calibration is the fastest of many short samples, 55-75 ms each.
_CALIBRATION_BODY = _FLOOD_RECORD * (_MIB // 4 // len(_FLOOD_RECORD))
_CALIBRATION_SAMPLES = 12

_CHILD_PRELUDE = r"""
import io, json, resource, sys, tarfile
def cpu():
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime
def rss():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r if sys.platform == "darwin" else r * 1024  # Linux reports KiB
def calibrate():
    sample = open(sys.argv[2], "rb").read()
    spent = []
    for _ in range(int(sys.argv[3])):
        start = cpu()
        tarfile.open(fileobj=io.BytesIO(sample), mode="r:gz").getmembers()
        spent.append(cpu() - start)
    return min(spent)
data = open(sys.argv[1], "rb").read()
"""


def _measure_in_child(
    script: str, archive: bytes, tmp_path: Path, *args: str, cpu_limit_mib: float
) -> dict[str, Any]:
    """Run ``script`` on ``archive`` in a child interpreter; its measurements.

    ``script`` follows ``_CHILD_PRELUDE`` and prints a JSON object with at
    least ``cpu`` and ``calibration`` (from ``calibrate()``). Added here:
    ``s_per_mib``, the calibration as seconds a MiB of ``_FLOOD_RECORD``, and
    ``cpu_limit``, the seconds ``cpu_limit_mib`` of them cost on this machine.
    """
    path = tmp_path / "work.tar.gz"
    path.write_bytes(archive)
    calibration = tmp_path / "calibration.tar.gz"
    calibration.write_bytes(
        _meta_then_member(b"x", len(_CALIBRATION_BODY), body=_CALIBRATION_BODY)
    )
    argv = [str(path), str(calibration), str(_CALIBRATION_SAMPLES), *args]
    proc = subprocess.run(  # noqa: S603 -- fixed argv: this interpreter + own script
        [sys.executable, "-c", _CHILD_PRELUDE + script, *argv],
        capture_output=True,
        text=True,
        check=True,
        timeout=900,
    )
    m: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    m["s_per_mib"] = m["calibration"] * _MIB / len(_CALIBRATION_BODY)
    m["cpu_limit"] = cpu_limit_mib * m["s_per_mib"]
    print(f"\n{json.dumps(m)}")
    return m


def _assert_cpu_within_limit(m: dict[str, Any]) -> None:
    assert m["cpu"] < m["cpu_limit"], (
        f"{m['cpu']:.2f} s of CPU from {m['size']} bytes, limit "
        f"{m['cpu_limit']:.2f} s at {m['s_per_mib']:.3f} s a MiB of records"
    )


# The memory baseline is read before the calibration: ru_maxrss is a high-
# water mark, and a baseline read after it would hide that much growth.
_MEASURE = r"""
from course_supporter.security.exceptions import SecurityRejectedError
from course_supporter.security.stage1 import run_stage1
rss0 = rss()
calibration = calibrate()
cpu0 = cpu()
try:
    run_stage1(filename="work.tar.gz", content=data, context="homework")
    outcome = {"accepted": True}
except SecurityRejectedError as exc:
    outcome = {"accepted": False, "category": exc.category.value, "msg": str(exc)}
m = {"size": len(data), "growth": rss() - rss0, "cpu": cpu() - cpu0}
print(json.dumps({**m, "calibration": calibration, **outcome}))
"""

# Refused at the first header in ~2 ms, 0.01 MiB. With the bounds on a meta
# body off (its size, the total, the stream ceiling before it) the 300 MiB are
# read: 0.40-0.45 s, 1.6-1.8 MiB.
_REPRODUCTION_CPU_MIB = 0.5


@pytest.mark.slow
@pytest.mark.parametrize("typeflag", [b"L", b"x"], ids=["gnu-long-name", "pax"])
def test_reproduction_archive_refused_with_flat_memory(
    typeflag: bytes, tmp_path: Path
) -> None:
    # The reproduction shape: a 300 MiB header body, about 300 KB on the wire.
    # Before the bound: +1.46-2.23 GB (GNU, ~70 s CPU) and +0.56-0.72 GB (PAX).
    m = _measure_in_child(
        _MEASURE,
        _meta_then_member(typeflag, 300 * _MIB),
        tmp_path,
        cpu_limit_mib=_REPRODUCTION_CPU_MIB,
    )
    assert 100_000 < m["size"] < 1_000_000  # premise: the small upload of the finding
    assert m["category"] == ErrorCategory.ARCHIVE_VIOLATION.value
    # The bound on one header: the stream ceiling would refuse this one too.
    assert f"header body {300 * _MIB} bytes > limit {_META_CEILING}" in m["msg"]
    assert m["growth"] < 32 * _MIB
    _assert_cpu_within_limit(m)


# The archive of that finding: every x header inside every per-header bound --
# ~1 MiB, four in a row, one cheap member per run. Without a total the stream
# ceiling alone bounded it: 361 845 bytes cost 61.3 s of CPU and were accepted
# through the project entry, 63 523 bytes 10.2 s through homework.
#
# A run is 4 MiB + 512 bytes of stream. The stream ceiling, max(100 x upload,
# budget + 32 MiB), is 232 MiB for a project submission (200 MiB): 57 runs.
# For homework Stage 1 (10 MiB) it is 42 MiB, only 2.5x the 16 MiB the total
# admits -- too close to tell a lost bound from noise. 1 MB that does not
# compress lifts it past 100 MiB and leaves the total at its floor: 25 runs.
_FLOOD_RUNS = {"project-submission": 57, "homework-stage1": 25}
_FLOOD_PAD = {"project-submission": 0, "homework-stage1": 1_000_000}


def _incompressible_member(size: int) -> list[bytes]:
    data = random.Random(size).randbytes(size)  # noqa: S311
    return _member(b"pad.txt", data) if size else []


def _pax_record_flood(runs: int, *, pad: int) -> bytes:
    body = _FLOOD_RECORD * ((_MIB - 512) // len(_FLOOD_RECORD))
    block = _header(b"././@PaxHeader", len(body), b"x") + _pad(body)

    def chunks() -> Iterator[bytes]:
        for i in range(runs):
            yield block * _META_RUN_CEILING
            yield _header(b"e%05d.txt" % i, 0, b"0")
        yield from _incompressible_member(pad)
        yield _END

    return _gzip(chunks())


# The entries are imported before the clock starts: a worker has them loaded,
# and what is measured is the CPU one upload costs it.
_FLOOD_MEASURE = r"""
from course_supporter.normalizer import _PROJECT_NORMALIZE_LIMITS, normalize_archive
from course_supporter.security.exceptions import SecurityRejectedError
from course_supporter.security.stage1 import run_stage1
entry = sys.argv[4]
calibration = calibrate()
cpu0 = cpu()
try:
    if entry == "project-submission":
        # What arq_process_homework runs for a project submission
        # (homework/project_submission.py), and the base-normalize worker.
        normalize_archive(data, archive_kind="tar.gz", limits=_PROJECT_NORMALIZE_LIMITS)
    else:
        run_stage1(filename="work.tar.gz", content=data, context="homework")
    outcome = {"accepted": True}
except SecurityRejectedError as exc:
    outcome = {"accepted": False, "category": exc.category.value, "msg": str(exc)}
m = {"entry": entry, "size": len(data), "cpu": cpu() - cpu0}
print(json.dumps({**m, "calibration": calibration, **outcome}))
"""

# The total admits 16 MiB of these records, and that is what a refusal costs:
# 15-20 MiB as measured, noise included. With the total removed homework costs
# 98-122 MiB and a project submission 221: at least 2.4x the limit, which is
# itself 2x above the slowest refusal.
_FLOOD_CPU_MIB = 40


@pytest.mark.slow
@pytest.mark.parametrize("entry", sorted(_FLOOD_RUNS))
def test_pax_record_flood_refused_within_seconds(entry: str, tmp_path: Path) -> None:
    pad = _FLOOD_PAD[entry]
    m = _measure_in_child(
        _FLOOD_MEASURE,
        _pax_record_flood(_FLOOD_RUNS[entry], pad=pad),
        tmp_path,
        entry,
        cpu_limit_mib=_FLOOD_CPU_MIB,
    )
    assert m["size"] < 400_000 + pad  # premise: the small upload of the finding
    # Before the category: an archive let through has none, and the failure
    # should say what it cost.
    _assert_cpu_within_limit(m)
    assert m["category"] == ErrorCategory.ARCHIVE_VIOLATION.value
    assert "meta header bodies" in m["msg"]


def _empty_headers_then_padding_flood(
    empty_members: int, members: int, *, pad: int
) -> bytes:
    """Acceptance of #794, debt 2: empty meta headers, then bodies at the floor.

    ``empty_members`` members each behind four ``x`` headers declaring 0
    bytes, parsed all the same; then ``members`` members each behind four
    ``x`` headers declaring 6 bytes, whose block holds 85 invalid records in
    its padding (one block each, 16 775 168 bytes for 8 191 members: under the
    floor). The empties come first, so that counting them ends the listing
    before the costly bodies and not counting them costs the whole archive.
    """
    costly = _header(b"././@PaxHeader", len(_FLOOD_RECORD), b"x") + (
        _FLOOD_RECORD * 85 + b"\0\0"
    )
    empty = _header(b"././@PaxHeader", 0, b"x")

    def chunks() -> Iterator[bytes]:
        for i in range(empty_members):
            yield empty * _META_RUN_CEILING
            yield _header(b"z%05d.txt" % i, 0, b"0")
        for i in range(members):
            yield costly * _META_RUN_CEILING
            yield _header(b"c%05d.txt" % i, 0, b"0")
        yield from _incompressible_member(pad)
        yield _END

    return _gzip(chunks())


# Refused after 32 768 empty headers: 2-3 MiB. With empty headers uncounted,
# or the total removed, the whole archive is parsed: 40-52 MiB.
_EMPTY_HEADERS_CPU_MIB = 15


@pytest.mark.slow
@pytest.mark.parametrize("entry", sorted(_FLOOD_RUNS))
def test_empty_meta_headers_after_a_flood_refused_within_seconds(
    entry: str, tmp_path: Path
) -> None:
    # The acceptance's "combo": 1.19 MB cost ~19.5 s of CPU on the project
    # entry while an empty header added nothing to the total.
    pad = _FLOOD_PAD[entry]
    m = _measure_in_child(
        _FLOOD_MEASURE,
        _empty_headers_then_padding_flood(61_000, 8_191, pad=pad),
        tmp_path,
        entry,
        cpu_limit_mib=_EMPTY_HEADERS_CPU_MIB,
    )
    assert m["size"] < 1_300_000 + pad  # premise: the small upload of the finding
    _assert_cpu_within_limit(m)
    assert m["category"] == ErrorCategory.ARCHIVE_VIOLATION.value
    assert "meta header bodies" in m["msg"]
