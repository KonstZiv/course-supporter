"""tar.gz header bounds: metadata is limited before ``tarfile`` reads it.

Zone 2 No. 2 (= zone 3 No. 16) of the external review, reproduced on
2026-12-18: ``tarfile`` reads GNU long-name and PAX header bodies whole into
memory while listing members, ahead of every byte measure of
``extract_archive_safely``. A 305 907-byte upload took peak memory from 68 MB
to 1.46-2.23 GB. The same listing also copies global PAX keywords into every
member, reads GNU sparse maps of any length, and inflates the whole stream to
find the next header -- each bounded here too.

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

# Ratified for task 4 (step-0 decision, 2026-12-19).
_META_CEILING = _MIB  # body of one L / K / x / X / g header
_RATIO = 100  # next header at most this many times the upload size
_GLOBAL_KEYWORDS_CEILING = 16

_PAYLOAD = b"print('hi')\n"
_ALLOWED = frozenset({"py", "md", "txt"})
_BUDGET = 10 * _MIB  # the homework unzip budget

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


def _classified(archive: bytes) -> list[ClassifiedEntry]:
    return list(
        extract_archive_safely(
            archive,
            archive_kind="tar.gz",
            max_unzipped_size=_BUDGET,
            max_nesting_depth=3,
            allowed_extensions=_ALLOWED,
            classify=True,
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

    @pytest.mark.parametrize("typeflag", [b"L", b"0"], ids=["meta", "regular"])
    def test_negative_size_rejected(self, typeflag: bytes) -> None:
        # Base-256 with the sign byte set: L declares -(256**11), the regular
        # member -1. A negative meta size would read the rest of the stream.
        size_field = b"\xff" + b"\x00" * 11 if typeflag == b"L" else b"\xff" * 12
        archive = _gzip(
            [
                _header(
                    b"././@LongLink" if typeflag == b"L" else b"a.py",
                    0,
                    typeflag,
                    size_field=size_field,
                ),
                *_member(b"b.py", _PAYLOAD),
                _END,
            ]
        )
        _violation(lambda: _strict(archive), match="negative size")

    def test_negative_size_from_pax_rejected(self) -> None:
        archive = _pax_then_member([("size", "-5")], _PAYLOAD)
        _violation(lambda: _strict(archive), match="negative size")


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
        # Behaviour change (a): 4 MiB of zeros under a skipped folder was never
        # read and so passed; it still inflates while tarfile seeks past it,
        # and now counts toward the ceiling.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (
                ("junk/zeros.bin", b"\0" * (4 * _MIB)),
                ("kept.py", _PAYLOAD),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        archive = buf.getvalue()
        assert _RATIO * len(archive) < 4 * _MIB
        _violation(lambda: _strict(archive, skip_matcher=_junk), match="stream")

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

    Compressible fixtures now meet the stream ceiling first, so each measure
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


def _members_with_full_pax_headers(count: int) -> bytes:
    """``count`` small files, each behind an ``x`` header just under 1 MiB.

    Each header holds ~80 000 distinct empty keywords -- the most dict entries
    a header within the ceiling can carry.
    """
    n_records = (_META_CEILING - 512) // 13
    records = b"".join(b"13 k%07d=\n" % i for i in range(n_records))
    chunks: list[bytes] = []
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
)
n = len(list(entries))
print(json.dumps({"entries": n, "growth": rss() - before}))
"""


def test_member_pax_dicts_are_not_kept(tmp_path: Path) -> None:
    # Within every header bound, tarfile keeps each member's parsed PAX
    # records until the listing ends. Peak RSS of the call in a child
    # interpreter (tracemalloc would take ~40 s over 3.2 M allocations).
    # Measured on macOS, three runs each: 270-318 MB with the records kept,
    # 36-43 MB with them dropped -- one header's records alive at a time.
    # 128 MiB sits ~3x above the second and ~2x below the first.
    path = tmp_path / "pax.tar.gz"
    path.write_bytes(_members_with_full_pax_headers(40))
    proc = subprocess.run(  # noqa: S603 -- fixed argv: this interpreter + own script
        [sys.executable, "-c", _EXTRACT_PEAK, str(path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    m = json.loads(proc.stdout.strip().splitlines()[-1])
    assert m["entries"] == 40  # premise: all 40 members were listed and read
    assert m["growth"] < 128 * _MIB, f"peak growth {m['growth']} bytes"


# ── Global PAX keywords ───────────────────────────────────────────


def _global_keywords(count: int) -> bytes:
    records = [(f"k{i:02d}", "v") for i in range(count)]
    return _pax_then_member(records, _PAYLOAD, typeflag=b"g")


class TestGlobalPaxKeywords:
    def test_over_ceiling_rejected(self) -> None:
        archive = _global_keywords(_GLOBAL_KEYWORDS_CEILING + 1)
        _violation(lambda: _strict(archive), match="global pax keywords")

    def test_at_ceiling_accepted(self) -> None:
        archive = _global_keywords(_GLOBAL_KEYWORDS_CEILING)
        assert [e.arcname for e in _strict(archive)] == ["a.py"]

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

_MEASURE = r"""
import json, resource, sys
def usage():
    r = resource.getrusage(resource.RUSAGE_SELF)
    rss = r.ru_maxrss if sys.platform == "darwin" else r.ru_maxrss * 1024
    return rss, r.ru_utime + r.ru_stime
data = open(sys.argv[1], "rb").read()
from course_supporter.security.exceptions import SecurityRejectedError
from course_supporter.security.stage1 import run_stage1
rss0, cpu0 = usage()
try:
    run_stage1(filename="work.tar.gz", content=data, context="homework")
    outcome = {"accepted": True}
except SecurityRejectedError as exc:
    outcome = {"accepted": False, "category": exc.category.value, "msg": str(exc)}
rss1, cpu1 = usage()
m = {"size": len(data), "growth": rss1 - rss0, "cpu": cpu1 - cpu0}
print(json.dumps({**m, **outcome}))
"""


@pytest.mark.slow
@pytest.mark.parametrize("typeflag", [b"L", b"x"], ids=["gnu-long-name", "pax"])
def test_reproduction_archive_refused_with_flat_memory(
    typeflag: bytes, tmp_path: Path
) -> None:
    # The reproduction shape: a 300 MiB header body, about 300 KB on the wire.
    # Before the bound: +1.46-2.23 GB (GNU, ~70 s CPU) and +0.56-0.72 GB (PAX).
    path = tmp_path / "work.tar.gz"
    path.write_bytes(_meta_then_member(typeflag, 300 * _MIB))
    proc = subprocess.run(  # noqa: S603 -- fixed argv: this interpreter + own script
        [sys.executable, "-c", _MEASURE, str(path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=600,
    )
    m = json.loads(proc.stdout.strip().splitlines()[-1])
    print(f"\n{typeflag.decode()}: {json.dumps(m)}")
    assert 100_000 < m["size"] < 1_000_000  # premise: the small upload of the finding
    assert m["category"] == ErrorCategory.ARCHIVE_VIOLATION.value
    assert m["growth"] < 32 * _MIB
    assert m["cpu"] < 5.0
