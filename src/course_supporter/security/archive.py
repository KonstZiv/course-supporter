"""Safe archive extraction for KD14 Stage 1 (KD-A).

Wraps stdlib ``zipfile`` / ``tarfile`` with multi-layer attack defense.
Reads in chunks against a shared byte budget; never delegates to
``extractall`` (which would happily honor path traversal); validates
each entry syntactically and structurally before yielding.

## Defense layers

1. **Path traversal** -- arcname syntactic validation: empty, null
   byte, backslash, leading ``/``, ``..`` segments all raise
   ``ARCHIVE_VIOLATION``. ``zipfile.extractall`` /
   ``tarfile.extractall`` are explicitly not used; iteration is
   manual per entry.

2. **Bombs (memory)** -- four checks per archive_kind, run on the member
   listing:

   * Pre-extract: ``sum(declared_size) > max_unzipped_size`` rejects.
   * Per-entry size cap = ``max_unzipped_size // 2`` rejects asymmetric
     bombs where one entry dominates the budget. Applied to both
     archive_kind for symmetric defense.
   * ZIP per-entry compression ratio ``> 100x`` rejects.
   * tar.gz total compression ratio ``= total_uncompressed / archive_bytes``
     rejects ``> 100x`` (gzip wraps the whole tar; per-entry ratio
     is not meaningful).

   For tar.gz the listing itself is bounded first: ``tarfile`` reads
   long-name and PAX header bodies whole into memory while it lists
   members, and inflates the stream to find each next header.
   :func:`_open_tar_gz_bounded` checks every header before tarfile acts on
   it -- a meta header body over 1 MiB (a global PAX header body over 512
   bytes), meta header bodies past max(16 MiB, 2 x archive_bytes) in all,
   more than 4 meta headers in a row, a negative size, a global PAX
   keyword outside a short list of archive-wide ones (or more than 16), a
   sparse member, or a header or meta body past the stream ceiling
   (max(100 x archive_bytes, unzipped budget + 32 MiB) of decompressed
   stream) -- and every member once built: the member metadata the listing
   holds past its budget (max(32 MiB, 2 x archive_bytes)). Each raises
   ``ARCHIVE_VIOLATION``.
   The ceiling counts skip-zone bytes too (layer 9); its floor keeps
   honest archives of many tiny files, whose headers compress past 100x,
   acceptable. Where ``100 x archive_bytes`` is the larger term, the
   ceiling implies the total-ratio check above; that check still answers
   for a size a header claims without occupying any stream (a directory)
   and for uploads small enough that the floor applies.

3. **Bombs (CPU-bound decompression)** -- bounded by bytes, not by time.
   ZIP members are inflated only after their declared size and ratio pass,
   and reading stops at the byte budget; a tar.gz is inflated no further
   than one 512-byte header block past the stream ceiling of layer 2, the
   meta header bodies tarfile parses are capped in total (layer 2), and the
   body of each global PAX header is capped at 512 bytes, which bounds
   every value tarfile parses again for each member. No wall-clock limit is
   applied here, and none can be assumed upstream: callers include ARQ
   workers (base-archive normalization), outside any HTTP request timeout.

4. **Symlink / hard-link / device / FIFO / sparse** -- TAR rejects any
   ``member.type`` other than ``REGTYPE`` / ``AREGTYPE`` / ``DIRTYPE``,
   and any sparse member, including the PAX-encoded GNU sparse members
   that carry a regular type (refused during the listing, layer 2).
   ZIP defensively rejects entries whose Unix-mode bits in
   ``external_attr`` indicate symlink / socket / device / FIFO.

5. **Nesting depth** -- two limits:

   * Directory depth within a single archive: ``arcname.count("/")
     > _MAX_DIRECTORY_DEPTH`` (16) rejects (DoS/sanity guard, not a
     security boundary; applied only to entries that survive the
     skip gate, see layer 9).
   * Archive-within-archive recursion: caller-supplied
     ``max_nesting_depth``. Semantics: ``current_depth >=
     max_nesting_depth`` raises. With ``max_nesting_depth=3`` per
     KD14 homework -- top-level archive plus up to 2 levels of
     nested archives are processed (3 total levels). The fourth
     level's recursion call is rejected before any of its entries
     are read.

6. **Filename encoding** -- ``zipfile`` auto-detects UTF-8 via the
   flag bit (0x800), CP437 fallback otherwise. The decoded arcname
   is then NFKC-normalized via the security layer's
   ``normalize_filename`` so look-alike attacks against the
   downstream extension whitelist resolve deterministically.

7. **Recursive whitelist propagation** -- entries whose arcname
   ends with a recognised archive suffix (``.zip``, ``.tar.gz``,
   ``.tgz``) are extracted recursively; their decompressed contents
   are revalidated against the same ``allowed_extensions`` set and
   the same shared byte budget. Non-archive entries pass
   ``allowed_extensions`` membership check then
   ``verify_extension_matches_content`` (extension matches content).

8. **PAX headers** -- bounded, not vetted: an oversized body (a global one
   over 512 bytes), bodies past their total, a run of meta headers, a
   global keyword outside the archive-wide list, any ``GNU.sparse.*``
   record, a negative ``size`` and names that push the held member
   metadata past its budget are refused during the listing (layer 2). The
   other extended records are parsed by ``tarfile`` and otherwise trusted;
   a PAX ``path`` override becomes the member name and passes the same
   arcname checks as any other name.

9. **Denylist skip (№14 jurisdiction split)** -- the member loop
   separates HOSTILITY (traversal / symlink / device: whole-archive
   reject, even for entries under a skip prefix -- an archive
   showing attack markers deserves no trust) from UNTIDINESS
   (denylist prefixes via the caller-supplied ``skip_matcher``:
   the entry is dropped BEFORE resource accounting -- never held in
   memory or extracted, never counted toward directory depth, per-entry
   caps, compression ratio, or the declared-size pre-check). Per-member
   check order: hostility -> skip -> accounting -> extraction.
   Skipping tightens rather than weakens the bomb defense: the best
   protection against a bomb inside ``node_modules`` is to never extract
   it. In a zip a skipped entry is never decompressed; in a tar.gz it is
   still inflated while ``tarfile`` seeks past it -- never held in
   memory -- and it counts toward the stream ceiling and, like every
   listed member, toward the member metadata budget of layer 2.
"""

from __future__ import annotations

import gzip
import io
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import IO, ClassVar, Literal, NoReturn, overload

import structlog

from course_supporter.config import get_settings
from course_supporter.security.exceptions import (
    ErrorCategory,
    SecurityRejectedError,
)
from course_supporter.security.file_type import (
    extension_of,
    verify_extension_matches_content,
)
from course_supporter.security.normalization import normalize_filename

logger = structlog.get_logger()

# Hardcoded directory-depth limit. A sanity/DoS guard, NOT a security
# boundary -- bombs are stopped by the byte budget / compression-ratio /
# per-entry caps. Honest Java packages and monorepos reach 10-12
# levels; 16 leaves headroom now that denylist junk is skipped before
# accounting (№14: raised from 8 after a real lesson archive was
# rejected because __MACOSX/ over .angular/cache pushed it to depth 9).
_MAX_DIRECTORY_DEPTH = 16

# A skip matcher decides, per NFKC-normalized arcname, whether the entry
# sits under a denylisted prefix (untidiness jurisdiction, №14): it
# returns the matched prefix, or None to process the entry normally.
# The canonical production matcher is the normalizer's
# ``denylist_prefix`` -- injected by callers so the security layer keeps
# zero upward imports.
SkipMatcher = Callable[[str], str | None]

# Compression-ratio threshold above which an archive entry (ZIP) or
# the whole archive (tar.gz) is treated as a bomb. For tar.gz it also caps
# how far into the decompressed stream the member listing may go, never
# below the unzipped budget plus _TAR_META_FLOOR (see _open_tar_gz_bounded).
_COMPRESSION_RATIO_LIMIT = 100

# Body ceiling for one tar meta header -- GNU long name / long link (``L`` /
# ``K``), PAX extended / global (``x`` / ``X`` / ``g``) -- checked before
# tarfile reads the body. The member listing reads such bodies whole into
# memory, ahead of every byte measure; unbounded, a ~300 KB upload grew the
# worker by 1.5-2.2 GB. 1 MiB is Go archive/tar's ``maxSpecialFileSize`` for
# the same headers (src/archive/tar/format.go); honest ones are tiny -- 136
# bytes at most across a real 28 000-entry macOS archive.
_MAX_TAR_META_BYTES = 1024 * 1024

# tarfile copies the global PAX keywords into EVERY following member, so their
# cost multiplies by the member count (50 keywords over 60 000 empty headers:
# +120 MB from a 134 KB upload). ``git archive`` writes one, the commit id.
# _GLOBAL_PAX_KEYWORDS_ALLOWED below now caps the distinct keywords at eight;
# this count is checked first and names an oversized set as such.
_MAX_TAR_GLOBAL_PAX_KEYWORDS = 16

# The only keywords a global PAX header (``g``) may carry: archive-wide
# metadata. Any other would be applied to every following member -- ``path``,
# ``linkpath``, ``size``, ``uname``, ``gname``, ``GNU.sparse.*`` rewrite each
# one, and a ``path`` ending in ``/`` is even copied anew per member (2 719
# bytes held 301 MiB across 300 members). Of the writers checked -- bsdtar,
# GNU tar (``--format=posix`` included), ``git archive`` -- only git archive
# writes a ``g``, with ``comment`` alone.
_GLOBAL_PAX_KEYWORDS_ALLOWED = frozenset(
    {"comment", "mtime", "atime", "ctime", "charset", "hdrcharset", "uid", "gid"}
)

# Most bytes in the body of one global PAX header. tarfile parses the global
# ``mtime``, ``uid`` and ``gid`` again for every following member, so their
# cost multiplies by the member count: three values of ~1 MiB over 10 000
# members took ~50 s of CPU from a 75 KB upload, and int() of 4 KiB of digits
# still takes ~120 us. At 512 bytes a value costs ~2 us per member. git
# archive writes a 52-byte body.
_MAX_TAR_GLOBAL_PAX_BYTES = 512

# Most meta headers in a row before one member. tarfile follows such a run by
# recursion, each frame holding its body (up to _MAX_TAR_META_BYTES) and its
# parsed records until the member at the end is built: 40 chained ``x``
# headers held +529 MB from a 7.6 MB upload, and ~330 empty ``L`` headers
# (855 bytes) overflowed the interpreter stack. Real writers put at most two
# in a row -- ``K`` + ``L`` from GNU tar and from bsdtar ``--format gnutar``;
# PAX writers (bsdtar, GNU tar ``--format=posix``) one ``x``, ``git archive``
# one ``g`` or ``x``.
_MAX_TAR_META_RUN = 4

# Budget of the member metadata one tar.gz listing holds: for every member,
# _TAR_MEMBER_BASE plus its name, linkname, uname and gname as Python holds
# them (sys.getsizeof: one character outside the BMP makes a name take four
# bytes a character) and any size, uid or gid past 64 bits (PAX allows ~4300
# digits: such numbers on 20 000 members held 264 MB from a 600 KB upload),
# up to max(_TAR_META_FLOOR, _TAR_META_UPLOAD_FACTOR x the upload). tarfile
# keeps every member until the listing ends, so this is what bounds that
# memory; the stream ceiling alone let it reach ~100x the upload. Meta header
# bodies are not counted here: each is at most _MAX_TAR_META_BYTES, at most
# _MAX_TAR_META_RUN come in a row, and they are released once their member
# is built (their total, a CPU bound, is _TAR_META_BODY_FLOOR's). Honest
# archives stay under the upload factor, but many small files in a skipped
# folder go far past it (12 000 files of 200 bytes from a 1.4 MB upload) and
# empty files compress 108x: no factor of the upload tells those apart from
# an attack, an absolute floor does. 32 MiB holds 47 000-
# 68 000 members of any compressibility (names of 30-140 characters). The
# traced peak stays near the budget: 36.8 MB when 40 names of 1 MiB ending
# in an emoji are refused, 33.0 MB for 60 000 members carrying global values
# of 495 bytes. The same floor, added to the unzipped budget, is the lowest
# stream ceiling.
_TAR_META_FLOOR = 32 * 1024 * 1024
_TAR_META_UPLOAD_FACTOR = 2

# What tarfile holds for one listed member besides its four strings: the
# TarInfo object (__slots__), its numbers, an emptied pax_headers dict and a
# list slot -- 420 bytes, measured on CPython 3.13.2 and 3.13.18.
_TAR_MEMBER_BASE = 420

# Total of the meta header bodies one tar.gz listing may read: max(floor,
# factor x the upload). tarfile parses PAX records one at a time in Python,
# and the bounds above hold per header or per member, so a stream of them
# costs CPU in proportion to the stream ceiling: 6-byte records of invalid
# UTF-8, four ~1 MiB x headers before each empty member, took 61 s of CPU
# from a 362 KB upload (0.21-0.27 s a MiB). Counted in whole 512-byte blocks,
# as tarfile reads a body: its PAX parser walks the padding too, up to the
# first NUL, so counting declared sizes would let headers declaring 1 byte
# parse 512 bytes of records each; a header declaring 0 bytes counts one
# block too, as tarfile still reads and processes it. Honest PAX writers
# put an x before every member (macOS bsdtar by default, GNU tar
# --format=posix, tarfile), GNU tar
# an L before every path past 100 characters -- a block each: 15.4 MB for
# 30 000 such paths, 14.6 MB for a real front-end project of 28 608 members.
# The floor covers both; a MiB of the worst records costs ~0.25 s of CPU, so
# 16 MiB refuses such a stream within ~4 s. Real projects take a quarter of
# their upload or less (those 28 608 members came in 73 MB; with a Python
# venv beside them, 67 237 members took 34.4 MB of a 304 MB upload), so the
# factor -- the metadata budget's -- admits them past the floor; beyond
# 8 MiB of upload the worst case grows ~0.5 s a further MiB.
_TAR_META_BODY_FLOOR = 16 * 1024 * 1024
_TAR_META_BODY_UPLOAD_FACTOR = 2

_TAR_META_TYPES = frozenset(
    {
        tarfile.GNUTYPE_LONGNAME,
        tarfile.GNUTYPE_LONGLINK,
        tarfile.XHDTYPE,
        tarfile.XGLTYPE,
        tarfile.SOLARIS_XHDTYPE,
    }
)

# The private tarfile.TarInfo hooks _BoundedTarInfo overrides. A Python
# upgrade that renamed one would silently switch a bound off; the import-time
# guard below turns that into a failure at startup instead.
_TARINFO_HOOKS = (
    "_proc_member",
    "_block",
    "_proc_gnusparse_00",
    "_proc_gnusparse_01",
    "_proc_gnusparse_10",
)

# Streaming chunk size for content extraction.
_CHUNK_SIZE = 64 * 1024

# Enough decompressed bytes to prove a gzip stream is real without giving a
# decompression bomb anywhere to go.
_GZIP_PROBE_BYTES = 512

# Unix-mode bit positions for ZIP external_attr (creator system 3 == Unix).
_ZIP_MODE_MASK = 0xF000
_ZIP_MODE_REGULAR = 0x8000
_ZIP_MODE_DIRECTORY = 0x4000


@dataclass(frozen=True, slots=True)
class ExtractedFile:
    """A single validated file yielded from an archive.

    Attributes:
        arcname: NFKC-normalized, path-validated archive entry name.
            Safe to pass to downstream filesystem operations -- no
            absolute paths, no ``..`` segments, no backslash, no
            null bytes, no directory depth beyond
            :data:`_MAX_DIRECTORY_DEPTH`.
        content: Full decompressed bytes. Memory bound by the
            ``max_unzipped_size`` budget passed to
            :func:`extract_archive_safely`.
        depth: Archive-recursion depth at which this entry was
            extracted. ``0`` for entries inside the top-level
            archive; increments on each level of nested archive.
    """

    arcname: str
    content: bytes
    depth: int


class EntryVerdict(StrEnum):
    """Per-entry content-gate outcome, surfaced only in classify mode.

    In the default (strict) mode the content gate raises instead of
    yielding a verdict (see :func:`extract_archive_safely`). The
    structural guards (traversal, bomb, symlink, declared-size) are
    orthogonal -- they raise in both modes and never produce a
    verdict.
    """

    INCLUDED = "included"
    """Extension is whitelisted and content matches the extension."""
    FORBIDDEN_TYPE = "forbidden_type"
    """Extension is not in ``allowed_extensions`` (strict mode raises
    ``FORBIDDEN_TYPE`` here instead)."""
    MAGIC_MISMATCH = "magic_mismatch"
    """Whitelisted extension but content disagrees / is empty (strict
    mode raises ``MAGIC_MISMATCH`` here instead)."""
    NESTED_ARCHIVE = "nested_archive"
    """Entry is itself an archive; in classify mode it is NOT opened
    (the nested-archive bomb vector stays unreachable) -- strict mode
    recurses into it instead."""
    DENYLIST_SKIP = "denylist_skip"
    """Entry sits under a caller-supplied skip prefix (untidiness
    jurisdiction, №14). It is never opened: ``content`` is empty and
    ``declared_size`` carries the header-declared size. Strict mode
    silently drops the entry instead of yielding."""


@dataclass(frozen=True, slots=True)
class ClassifiedEntry:
    """Structurally-valid archive entry annotated with its verdict.

    Yielded only by ``extract_archive_safely(classify=True)``. Mirrors
    :class:`ExtractedFile` (same ``arcname`` / ``content`` / ``depth``
    guarantees) and adds :attr:`verdict`. The normalizer (KD18)
    consumes the full annotated stream to build a manifest that covers
    excluded content, rather than aborting on the first
    non-whitelisted entry.

    Attributes:
        arcname: NFKC-normalized, path-validated archive entry name.
        content: Full decompressed bytes. For ``NESTED_ARCHIVE`` this
            is the nested archive's own raw bytes -- it is never
            opened, so the caller hashes it as an opaque blob. For
            ``DENYLIST_SKIP`` it is always empty (the entry is never
            read).
        depth: Archive-recursion depth. Always the top level in
            classify mode, since nested archives are not opened.
        verdict: The content-gate outcome (:class:`EntryVerdict`).
        declared_size: Uncompressed size in bytes. Equals
            ``len(content)`` for every read verdict; for
            ``DENYLIST_SKIP`` the entry's content is never held or
            extracted, so this is the archive-header-declared size -- trusted for
            manifest/structure reporting only, never for budget
            accounting.
    """

    arcname: str
    content: bytes
    depth: int
    verdict: EntryVerdict
    declared_size: int


def member_size_cap(max_unzipped_size: int) -> int:
    """The largest one file of an archive may be, of the budget for all of them."""
    return max(max_unzipped_size // 2, 1)


class _Budget:
    """Mutable byte counter shared across recursive extraction.

    Raises :class:`SecurityRejectedError` (``ARCHIVE_VIOLATION``)
    when cumulative consumption exceeds the configured limit.
    Intentionally not exposed in the public API; callers observe
    overruns through the exception, not direct counter inspection.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0

    def consume(self, n: int) -> None:
        self._used += n
        if self._used > self._limit:
            raise SecurityRejectedError(
                ErrorCategory.ARCHIVE_VIOLATION,
                f"unzipped size exceeds budget {self._limit} bytes",
            )


@overload
def extract_archive_safely(
    archive_bytes: bytes,
    *,
    archive_kind: Literal["zip", "tar.gz"],
    max_unzipped_size: int,
    max_nesting_depth: int,
    allowed_extensions: frozenset[str],
    classify: Literal[False] = False,
    skip_matcher: SkipMatcher | None = None,
) -> Iterator[ExtractedFile]: ...


@overload
def extract_archive_safely(
    archive_bytes: bytes,
    *,
    archive_kind: Literal["zip", "tar.gz"],
    max_unzipped_size: int,
    max_nesting_depth: int,
    allowed_extensions: frozenset[str],
    classify: Literal[True],
    skip_matcher: SkipMatcher | None = None,
) -> Iterator[ClassifiedEntry]: ...


def extract_archive_safely(
    archive_bytes: bytes,
    *,
    archive_kind: Literal["zip", "tar.gz"],
    max_unzipped_size: int,
    max_nesting_depth: int,
    allowed_extensions: frozenset[str],
    classify: bool = False,
    skip_matcher: SkipMatcher | None = None,
) -> Iterator[ExtractedFile | ClassifiedEntry]:
    """Iterate validated files from an archive; raise on first violation.

    Args:
        archive_bytes: Raw archive bytes (already validated against
            magic-bytes / size limits at Stage 1 entry).
        archive_kind: ``"zip"`` or ``"tar.gz"`` -- caller must
            specify; this function does not autodetect.
        max_unzipped_size: Cumulative byte budget for ALL extracted
            content across nested archives. Per-entry hard cap is
            ``max_unzipped_size // 2`` (asymmetric-bomb defense).
        max_nesting_depth: Maximum total levels of archive nesting
            allowed. ``current_depth >= max_nesting_depth`` raises.
            For homework context per vision §KD14, value is 3 --
            meaning top-level archive plus up to 2 levels of nested
            archives are processed.
        allowed_extensions: Lower-cased extension whitelist applied
            to every non-archive entry. Archive extensions
            (``zip`` / ``gz`` / ``tgz``) are recognised structurally
            and recursed regardless of membership; the contents
            inside them must satisfy this whitelist.
        skip_matcher: Optional per-entry skip gate (№14 jurisdiction
            split). Called with the NFKC-normalized arcname; a
            non-None return (the matched denylist prefix) drops the
            entry BEFORE resource accounting: its content is never held
            or extracted, and it does not count toward directory depth,
            per-entry caps, compression ratio, or the declared-size
            pre-check. In a tar.gz it is still inflated while tarfile
            seeks past it, so it counts toward the stream ceiling, and
            its header toward the member metadata budget.
            Hostility checks still run first and reject the whole
            archive even inside the skip zone. In classify mode a
            skipped entry surfaces as a ``DENYLIST_SKIP`` verdict
            carrying ``declared_size``; in strict mode it is silently
            dropped. The canonical production matcher is the
            normalizer's ``denylist_prefix``, injected by the caller
            so this module keeps zero upward imports.

    Yields:
        :class:`ExtractedFile` per non-archive, non-directory entry,
        in archive iteration order. Recursive calls flatten nested
        archive contents into the same iterator.

    Raises:
        SecurityRejectedError: with ``ARCHIVE_VIOLATION`` on any
            structural violation (path traversal, bomb, symlink,
            depth limit, encoding, a tar.gz header bound -- see
            :func:`_open_tar_gz_bounded`); ``ARCHIVE_BOMB`` when the member
            count exceeds ``settings.safety_archive_max_files``;
            ``MAGIC_MISMATCH`` when a ``tar.gz`` turns out to be a
            bare single-file gzip rather than a tar, and on
            extension/content disagreement for a non-archive entry;
            ``FORBIDDEN_TYPE`` on whitelist failure for a file inside
            the archive. In classify mode the three content-level
            signals are demoted to annotated yields (see below); the
            structural guards -- including the member-count ceiling --
            still raise in both modes.

    Classify mode (``classify=True``, KD18 P1 KD-A): yields
    :class:`ClassifiedEntry` instead of :class:`ExtractedFile`.
    Non-whitelisted extensions, magic mismatches, and nested archives
    no longer raise / recurse -- they surface as ``FORBIDDEN_TYPE`` /
    ``MAGIC_MISMATCH`` / ``NESTED_ARCHIVE`` verdicts so the caller
    sees the full tree (needed to build a manifest that covers
    excluded content). Nested archives are NOT opened in this mode,
    so the nested-archive bomb vector stays unreachable. The
    structural unpack-guards (traversal, bomb, symlink,
    declared-size) are unchanged and still raise. The default
    ``classify=False`` preserves the byte-identical strict path used
    by production Stage 1 callers.
    """
    budget = _Budget(max_unzipped_size)
    # Read once at the entry point rather than per archive level: the ceiling
    # is a deployment knob, and threading it keeps the recursive helpers free
    # of global lookups.
    yield from _extract_recursive(
        archive_bytes,
        archive_kind=archive_kind,
        budget=budget,
        max_unzipped_size=max_unzipped_size,
        max_nesting_depth=max_nesting_depth,
        max_files=get_settings().safety_archive_max_files,
        allowed_extensions=allowed_extensions,
        current_depth=0,
        classify=classify,
        skip_matcher=skip_matcher,
    )


def _check_entry_count(count: int, *, kind: str, max_files: int) -> None:
    """Refuse an archive carrying more members than the configured ceiling.

    Inherited from the legacy submission extractor, which was the only place
    that had it; the canonical extractor bounded total BYTES but not member
    COUNT, so an archive of a hundred thousand empty files passed the budget
    and cost its price downstream instead. Applied to both kinds and in both
    modes: the annotated mode sets members aside rather than raising, which
    would otherwise turn this ceiling into a very long list of annotations.

    Skip-zone members are exempt, mirroring the byte accounting above (№14):
    packaging noise is not the student's file count.
    """
    if count > max_files:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_BOMB,
            f"{kind} archive contains {count} files; max allowed: {max_files}",
        )


# ── Internal recursion ─────────────────────────────────────────────


def _extract_recursive(
    archive_bytes: bytes,
    *,
    archive_kind: str,
    budget: _Budget,
    max_unzipped_size: int,
    max_nesting_depth: int,
    max_files: int,
    allowed_extensions: frozenset[str],
    current_depth: int,
    classify: bool,
    skip_matcher: SkipMatcher | None,
) -> Iterator[ExtractedFile | ClassifiedEntry]:
    if current_depth >= max_nesting_depth:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"archive nesting depth {current_depth} reaches limit "
            f"{max_nesting_depth}; further recursion rejected",
        )

    if archive_kind == "zip":
        yield from _extract_zip(
            archive_bytes,
            budget=budget,
            max_unzipped_size=max_unzipped_size,
            max_nesting_depth=max_nesting_depth,
            max_files=max_files,
            allowed_extensions=allowed_extensions,
            current_depth=current_depth,
            classify=classify,
            skip_matcher=skip_matcher,
        )
    elif archive_kind == "tar.gz":
        yield from _extract_tar_gz(
            archive_bytes,
            budget=budget,
            max_unzipped_size=max_unzipped_size,
            max_nesting_depth=max_nesting_depth,
            max_files=max_files,
            allowed_extensions=allowed_extensions,
            current_depth=current_depth,
            classify=classify,
            skip_matcher=skip_matcher,
        )
    else:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"unsupported archive_kind {archive_kind!r}",
        )


def _extract_zip(
    archive_bytes: bytes,
    *,
    budget: _Budget,
    max_unzipped_size: int,
    max_nesting_depth: int,
    max_files: int,
    allowed_extensions: frozenset[str],
    current_depth: int,
    classify: bool,
    skip_matcher: SkipMatcher | None,
) -> Iterator[ExtractedFile | ClassifiedEntry]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes))
    except zipfile.BadZipFile as exc:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"malformed zip archive: {exc}",
        ) from exc

    with zf:
        infos = zf.infolist()
        per_entry_cap = member_size_cap(max_unzipped_size)

        # Pre-extract: total declared uncompressed size. Skip-zone
        # entries are exempt from accounting (№14), matched on the same
        # NFKC-normalized name the in-loop gate uses.
        declared_total = sum(
            info.file_size
            for info in infos
            if skip_matcher is None
            or skip_matcher(normalize_filename(info.filename)) is None
        )
        if declared_total > max_unzipped_size:
            raise SecurityRejectedError(
                ErrorCategory.ARCHIVE_VIOLATION,
                f"zip declared total size {declared_total} > "
                f"budget {max_unzipped_size}",
            )
        _check_entry_count(
            sum(
                1
                for info in infos
                if skip_matcher is None
                or skip_matcher(normalize_filename(info.filename)) is None
            ),
            kind="zip",
            max_files=max_files,
        )

        for info in infos:
            # Per-member jurisdiction order (№14): hostility -> skip ->
            # accounting -> extraction. Hostile shapes reject the whole
            # archive even under a skip prefix.
            arcname = _validate_arcname(info.filename)
            skip_prefix = skip_matcher(arcname) if skip_matcher is not None else None

            if info.is_dir():
                if skip_prefix is None:
                    _check_directory_depth(info.filename)
                continue  # hostility validated above; no content to yield

            # Symlink / device / fifo defense via Unix mode bits --
            # hostility, so it runs before the skip gate.
            mode = (info.external_attr >> 16) & _ZIP_MODE_MASK
            if mode and mode not in {_ZIP_MODE_REGULAR, _ZIP_MODE_DIRECTORY}:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"non-regular zip entry {arcname!r} (Unix mode {mode:#o})",
                )

            if skip_prefix is not None:
                if classify:
                    yield ClassifiedEntry(
                        arcname=arcname,
                        content=b"",
                        depth=current_depth,
                        verdict=EntryVerdict.DENYLIST_SKIP,
                        declared_size=info.file_size,
                    )
                continue

            _check_directory_depth(info.filename)

            # Per-entry size cap (asymmetric bomb defense).
            if info.file_size > per_entry_cap:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"zip entry {arcname!r} size {info.file_size} > "
                    f"per-entry cap {per_entry_cap}",
                )

            # Per-entry compression ratio.
            if info.compress_size > 0:
                ratio = info.file_size / info.compress_size
                if ratio > _COMPRESSION_RATIO_LIMIT:
                    raise SecurityRejectedError(
                        ErrorCategory.ARCHIVE_VIOLATION,
                        f"zip entry {arcname!r} compression ratio "
                        f"{ratio:.0f}x > limit {_COMPRESSION_RATIO_LIMIT}",
                    )

            try:
                with zf.open(info, "r") as src:
                    content = _read_chunked(src, budget)
            except zipfile.BadZipFile as exc:
                # A directory that states fewer bytes than the entry has ends
                # here: the read stops at the stated size, and the checksum is
                # of the whole. Refused as any other lie about a size.
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"zip entry {arcname!r} is not what its directory states: {exc}",
                ) from exc

            # Declared-vs-actual size mismatch.
            if info.file_size and len(content) != info.file_size:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"zip entry {arcname!r} actual size {len(content)} != "
                    f"declared {info.file_size}",
                )

            yield from _yield_or_recurse(
                arcname=arcname,
                content=content,
                depth=current_depth,
                budget=budget,
                max_unzipped_size=max_unzipped_size,
                max_nesting_depth=max_nesting_depth,
                max_files=max_files,
                allowed_extensions=allowed_extensions,
                classify=classify,
                skip_matcher=skip_matcher,
            )


def _tar_gz_open_failure(
    archive_bytes: bytes, exc: tarfile.TarError
) -> SecurityRejectedError:
    """Tell a bare gzip apart from a genuinely corrupt tar.gz.

    Both reach here as a ``TarError``, but they are different mistakes and
    deserve different answers. ``work.py.gz`` is a single compressed file: the
    gzip framing is perfectly valid, only the payload is not a tar. Reporting
    that as a malformed archive tells the student their file is broken when it
    is merely the wrong shape, and gives them nothing to do about it.

    The probe decompresses a bounded prefix only -- enough to prove the gzip
    stream is real, never enough for a decompression bomb to matter. It
    separates VALID framing from BROKEN framing, not complete from truncated:
    a tar.gz cut off mid-body still starts as a real gzip and lands on the
    content answer. That is the tolerable side to err on -- the student is
    told to repack, which fixes a truncated upload too.

    ``zlib.error`` is caught alongside the OS errors deliberately: a corrupt
    deflate stream raises it and it is NOT an ``OSError``, unlike
    ``BadGzipFile``. Missing it would report broken bytes as a bare gzip.
    """
    if archive_bytes.startswith(b"\x1f\x8b"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes)) as gz:
                gz.read(_GZIP_PROBE_BYTES)
        except (OSError, EOFError, zlib.error):
            pass  # gzip framing itself is broken -> genuinely malformed
        else:
            return SecurityRejectedError(
                ErrorCategory.MAGIC_MISMATCH,
                (
                    "single compressed file, not a project archive: the gzip "
                    "stream is valid but its payload is not a tar"
                ),
            )
    return SecurityRejectedError(
        ErrorCategory.ARCHIVE_VIOLATION,
        f"malformed tar.gz archive: {exc}",
    )


# ── tar.gz header bounds ───────────────────────────────────────────


def _require_tarinfo_hooks(tarinfo_cls: type[tarfile.TarInfo]) -> None:
    """Fail loudly if ``tarinfo_cls`` lacks a hook the header bounds rely on.

    Called once at import with :class:`tarfile.TarInfo`, so an interpreter
    whose ``tarfile`` no longer has these private hooks stops the app and the
    workers at startup instead of extracting tar.gz uploads unbounded.

    Raises:
        RuntimeError: naming every hook of :data:`_TARINFO_HOOKS` that is
            missing or not callable.
    """
    missing = [
        name
        for name in _TARINFO_HOOKS
        if not callable(getattr(tarinfo_cls, name, None))
    ]
    if missing:
        raise RuntimeError(
            f"tarfile.TarInfo lacks {', '.join(missing)}: the tar.gz header "
            "bounds of course_supporter.security.archive cannot run on this "
            "Python"
        )


_require_tarinfo_hooks(tarfile.TarInfo)


def _tar_violation(message: str) -> SecurityRejectedError:
    return SecurityRejectedError(ErrorCategory.ARCHIVE_VIOLATION, message)


@dataclass(slots=True)
class _TarListing:
    """Bounds and running totals of one tar.gz listing."""

    stream_ceiling: int
    held_budget: int
    meta_body_budget: int
    meta_run: int = 0
    held_bytes: int = 0
    meta_body_bytes: int = 0
    # Hooks in progress: tarfile builds a member inside the hook of the first
    # meta header of its run, so the member is final only at depth 0.
    depth: int = 0


class _BoundedTarInfo(tarfile.TarInfo):
    """A ``TarInfo`` that checks each tar header before ``tarfile`` acts on it.

    ``tarfile`` builds every member through ``TarInfo._proc_member``, which its
    source documents as the extension point for subclasses; the subclass is
    passed through the public ``tarinfo=`` argument of :func:`tarfile.open`.
    The checks therefore run inside ``tarfile.open`` and ``getmembers()``:
    those on the 512-byte header itself -- the stream ceiling and the total
    of meta header bodies included -- before a meta header's body is read;
    the member metadata budget once the member is built and its meta
    records applied, counted once per member; the stream ceiling again
    before tarfile seeks -- inflates -- towards the next header. A negative
    size in the header is refused with the header; one a PAX ``size``
    record sets is refused in ``_block``, through which tarfile rounds
    every size it reads or skips, or -- where tarfile never rounds it (a
    directory's size) -- once the member is built. So are the member's
    ``GNU.sparse.*`` records. Each raises
    ``ARCHIVE_VIOLATION``.

    ``listing`` is set per archive by :func:`_open_tar_gz_bounded`.
    """

    listing: ClassVar[_TarListing]

    def _proc_member(self, tf: tarfile.TarFile) -> tarfile.TarInfo:
        listing = self.listing
        if self.size < 0:
            # A negative meta size would make tarfile read the rest of the
            # stream as the header body; on a member it lowers the declared
            # total and so weakens the declared-size and ratio checks.
            # _block and the check after super() catch this too; it stays so
            # the header is refused before tarfile acts on it, whatever path a
            # future tarfile takes for its type.
            raise _tar_violation(
                f"tar header {self.name!r} declares negative size {self.size}"
            )
        is_meta = self.type in _TAR_META_TYPES
        if is_meta and self.size > _MAX_TAR_META_BYTES:
            raise _tar_violation(
                f"tar {self.type!r} header body {self.size} bytes > limit "
                f"{_MAX_TAR_META_BYTES}"
            )
        if self.type == tarfile.XGLTYPE and self.size > _MAX_TAR_GLOBAL_PAX_BYTES:
            raise _tar_violation(
                f"tar global pax header body {self.size} bytes > limit "
                f"{_MAX_TAR_GLOBAL_PAX_BYTES}"
            )
        if self.type == tarfile.GNUTYPE_SPARSE:
            # Refused here, before tarfile walks its chain of extension blocks;
            # the member loop would refuse the type anyway.
            raise _tar_violation(f"sparse tar member {self.name!r} rejected")
        # A ``g`` header's records are already in ``tf.pax_headers`` here,
        # and tarfile copies them into this member only inside super().
        global_keywords = len(tf.pax_headers or ())
        if global_keywords > _MAX_TAR_GLOBAL_PAX_KEYWORDS:
            raise _tar_violation(
                f"tar.gz carries {global_keywords} global pax keywords; "
                f"max allowed: {_MAX_TAR_GLOBAL_PAX_KEYWORDS}"
            )
        unlisted = sorted(set(tf.pax_headers or ()) - _GLOBAL_PAX_KEYWORDS_ALLOWED)
        if unlisted:
            raise _tar_violation(
                f"tar.gz global pax header carries {unlisted!r}; allowed: "
                f"{sorted(_GLOBAL_PAX_KEYWORDS_ALLOWED)!r}"
            )
        # A run of meta headers is counted here and ended by the member it
        # describes; tarfile reads the whole run before building that member.
        if is_meta:
            listing.meta_run += 1
            if listing.meta_run > _MAX_TAR_META_RUN:
                raise _tar_violation(
                    f"tar.gz has more than {_MAX_TAR_META_RUN} meta headers in a row"
                )
        else:
            listing.meta_run = 0
        # The body tarfile is about to read, counted as at least one block:
        # tarfile reads and processes an empty meta header all the same.
        body = max(self._block(self.size), tarfile.BLOCKSIZE) if is_meta else 0
        if is_meta and self.offset + tarfile.BLOCKSIZE + body > listing.stream_ceiling:
            raise _tar_violation(
                f"tar {self.type!r} header body at offset {self.offset} passes "
                f"the stream ceiling {listing.stream_ceiling}"
            )
        if is_meta:
            listing.meta_body_bytes += body
            if listing.meta_body_bytes > listing.meta_body_budget:
                raise _tar_violation(
                    f"tar.gz meta header bodies reach {listing.meta_body_bytes} "
                    f"bytes > limit {listing.meta_body_budget}"
                )

        listing.depth += 1
        try:
            member: tarfile.TarInfo = super()._proc_member(tf)  # type: ignore[misc]
        finally:
            listing.depth -= 1
        # GNU sparse records that reach none of the _proc_gnusparse_* hooks
        # (a lone ``GNU.sparse.realsize``, say) still rewrite the member.
        sparse_keys = sorted(
            k for k in member.pax_headers if k.startswith("GNU.sparse.")
        )
        if sparse_keys:
            raise _tar_violation(
                f"sparse tar member {member.name!r} rejected ({sparse_keys!r})"
            )
        member.pax_headers = {}
        # A size a PAX record sets where tarfile never rounds it -- a
        # directory's -- does not pass through _block.
        if member.size < 0:
            raise _tar_violation(
                f"tar member {member.name!r} declares negative size {member.size}"
            )
        # What the listing keeps of this member, counted once: by the hook of
        # the first header of its run, after the meta records are applied.
        # Empty strings are one shared object and cost nothing per member;
        # a number a PAX record set past 64 bits is held at its own size.
        if listing.depth == 0:
            strings = (member.name, member.linkname, member.uname, member.gname)
            numbers = (member.size, member.uid, member.gid)
            listing.held_bytes += (
                _TAR_MEMBER_BASE
                + sum(sys.getsizeof(s) for s in strings if s)
                + sum(sys.getsizeof(n) for n in numbers if n.bit_length() > 64)
            )
            if listing.held_bytes > listing.held_budget:
                raise _tar_violation(
                    f"tar.gz listing holds {listing.held_bytes} bytes of member "
                    f"metadata > budget {listing.held_budget}"
                )

        # ``tf.offset`` is where the next header starts: tarfile inflates up to
        # it on its next step, so refuse before it gets there.
        if tf.offset > listing.stream_ceiling:
            raise _tar_violation(
                f"tar.gz stream reaches offset {tf.offset} > "
                f"ceiling {listing.stream_ceiling}"
            )
        return member

    def _block(self, count: int) -> int:
        # Every size tarfile reads or skips is rounded here -- a meta body, a
        # member's data, the next-header offset after a PAX ``size`` record.
        # Negative, it can move the next header backwards (Python 3.13.2) or
        # end the listing silently (3.13.18 raises InvalidHeaderError, which
        # TarFile.next() takes for the end of the archive).
        if count < 0:
            raise _tar_violation(
                f"tar member {self.name!r} declares negative size {count}"
            )
        block: int = super()._block(count)  # type: ignore[misc]
        return block

    # GNU sparse maps encoded in PAX records sit on members of a REGULAR type,
    # so the member loop would let them through, and version 1.0 reads its map
    # from the stream with no length limit. The module refuses sparse members;
    # these hooks refuse them before tarfile builds a list of extents -- for
    # 1.0, before it reads the map at all (0.0 / 0.1 maps are PAX text, already
    # bounded by the header ceiling).

    def _proc_gnusparse_00(self, *_: object) -> NoReturn:
        raise _tar_violation("sparse tar member rejected (GNU sparse 0.0)")

    def _proc_gnusparse_01(self, *_: object) -> NoReturn:
        raise _tar_violation("sparse tar member rejected (GNU sparse 0.1)")

    def _proc_gnusparse_10(self, *_: object) -> NoReturn:
        raise _tar_violation("sparse tar member rejected (GNU sparse 1.0)")


def _open_tar_gz_bounded(
    archive_bytes: bytes, *, max_unzipped_size: int
) -> tarfile.TarFile:
    """Open ``archive_bytes`` as tar.gz with every header bounded before use.

    The seam between the extractor and the tar reader. Input: the raw upload.
    Output: an open :class:`tarfile.TarFile` whose listing -- the open itself
    and every later ``getmembers()`` / ``next()`` -- raises
    ``SecurityRejectedError(ARCHIVE_VIOLATION)`` as soon as a header breaks a
    bound, before tarfile reads that header's body or inflates past it, or a
    built member does:

    * a meta header body (``L`` / ``K`` / ``x`` / ``X`` / ``g``) over
      :data:`_MAX_TAR_META_BYTES`, a global one (``g``) over
      :data:`_MAX_TAR_GLOBAL_PAX_BYTES`;
    * meta header bodies past ``max(_TAR_META_BODY_FLOOR,
      _TAR_META_BODY_UPLOAD_FACTOR * len(archive_bytes))`` in all, counted
      in whole 512-byte blocks;
    * more than :data:`_MAX_TAR_META_RUN` meta headers in a row;
    * member metadata the listing holds -- :data:`_TAR_MEMBER_BASE` per
      member plus its name, linkname, uname and gname as Python holds them
      and any size, uid or gid past 64 bits -- past
      ``max(_TAR_META_FLOOR, _TAR_META_UPLOAD_FACTOR * len(archive_bytes))``,
      checked once each member is built;
    * a negative size, in the header or from a PAX ``size`` record;
    * more than :data:`_MAX_TAR_GLOBAL_PAX_KEYWORDS` global PAX keywords, or
      one outside :data:`_GLOBAL_PAX_KEYWORDS_ALLOWED`, before tarfile copies
      it into a member;
    * a sparse member in any encoding, a lone ``GNU.sparse.*`` record
      included;
    * a next header or a meta body past the stream ceiling,
      ``max(_COMPRESSION_RATIO_LIMIT * len(archive_bytes), max_unzipped_size
      + _TAR_META_FLOOR)`` bytes of decompressed stream -- skip-zone members
      included, since tarfile inflates them too while seeking past.

    Within the bounds the result is a plain ``TarFile`` whose members carry
    empty ``pax_headers``: nothing here reads them, and tarfile would keep
    each member's parsed PAX records for the whole listing (20 members with
    ~1 MiB ``x`` headers beside 12 MiB of other content: 172 MB of peak RSS
    instead of 33-38 MB). A replacement
    reader (an own parser, libarchive) keeps this contract and its caller
    does not change.

    Args:
        archive_bytes: The raw upload.
        max_unzipped_size: The caller's unzipped budget; it sets the floor of
            the stream ceiling.

    Raises:
        SecurityRejectedError: ``ARCHIVE_VIOLATION`` for a bound broken by
            the first header, which tarfile reads while opening.
        tarfile.TarError: malformed input; the caller triages it with
            :func:`_tar_gz_open_failure`.
    """
    listing = _TarListing(
        stream_ceiling=max(
            _COMPRESSION_RATIO_LIMIT * len(archive_bytes),
            max_unzipped_size + _TAR_META_FLOOR,
        ),
        held_budget=max(_TAR_META_FLOOR, _TAR_META_UPLOAD_FACTOR * len(archive_bytes)),
        meta_body_budget=max(
            _TAR_META_BODY_FLOOR, _TAR_META_BODY_UPLOAD_FACTOR * len(archive_bytes)
        ),
    )

    class _ForThisArchive(_BoundedTarInfo):
        pass

    _ForThisArchive.listing = listing

    return tarfile.open(
        fileobj=io.BytesIO(archive_bytes), mode="r:gz", tarinfo=_ForThisArchive
    )


def _extract_tar_gz(
    archive_bytes: bytes,
    *,
    budget: _Budget,
    max_unzipped_size: int,
    max_nesting_depth: int,
    max_files: int,
    allowed_extensions: frozenset[str],
    current_depth: int,
    classify: bool,
    skip_matcher: SkipMatcher | None,
) -> Iterator[ExtractedFile | ClassifiedEntry]:
    try:
        tf = _open_tar_gz_bounded(archive_bytes, max_unzipped_size=max_unzipped_size)
    except tarfile.TarError as exc:
        raise _tar_gz_open_failure(archive_bytes, exc) from exc

    with tf:
        # The header bounds run while tarfile lists members -- in the open
        # above and in this call (see _open_tar_gz_bounded); the four measures
        # below need the full listing, so they come after.
        members = tf.getmembers()
        per_entry_cap = member_size_cap(max_unzipped_size)

        # Pre-extract: total declared size (skip-zone entries exempt,
        # №14 -- same normalization as the in-loop gate).
        declared_total = sum(
            m.size
            for m in members
            if skip_matcher is None or skip_matcher(normalize_filename(m.name)) is None
        )
        if declared_total > max_unzipped_size:
            raise SecurityRejectedError(
                ErrorCategory.ARCHIVE_VIOLATION,
                f"tar.gz declared total size {declared_total} > "
                f"budget {max_unzipped_size}",
            )
        _check_entry_count(
            sum(
                1
                for m in members
                if skip_matcher is None
                or skip_matcher(normalize_filename(m.name)) is None
            ),
            kind="tar.gz",
            max_files=max_files,
        )

        # Total compression ratio (gzip wraps whole tar).
        if archive_bytes:
            total_ratio = declared_total / len(archive_bytes)
            if total_ratio > _COMPRESSION_RATIO_LIMIT:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"tar.gz total compression ratio {total_ratio:.0f}x > "
                    f"limit {_COMPRESSION_RATIO_LIMIT}",
                )

        for member in members:
            # Per-member jurisdiction order (№14): hostility -> skip ->
            # accounting -> extraction (mirror of the zip loop).
            arcname = _validate_arcname(member.name)
            skip_prefix = skip_matcher(arcname) if skip_matcher is not None else None

            if member.isdir():
                if skip_prefix is None:
                    _check_directory_depth(member.name)
                continue

            # Reject anything other than regular files. Symlinks,
            # hard links, devices, FIFOs all rejected -- hostility, so it
            # runs before the skip gate. Sparse members never get here:
            # _BoundedTarInfo refused them during the listing.
            if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"non-regular tar entry {arcname!r} type {member.type!r}",
                )

            if skip_prefix is not None:
                if classify:
                    yield ClassifiedEntry(
                        arcname=arcname,
                        content=b"",
                        depth=current_depth,
                        verdict=EntryVerdict.DENYLIST_SKIP,
                        declared_size=member.size,
                    )
                continue

            _check_directory_depth(member.name)

            if member.size > per_entry_cap:
                raise SecurityRejectedError(
                    ErrorCategory.ARCHIVE_VIOLATION,
                    f"tar entry {arcname!r} size {member.size} > "
                    f"per-entry cap {per_entry_cap}",
                )

            extractor = tf.extractfile(member)
            if extractor is None:
                # Defensive: should be unreachable given the type check
                # above. tarfile returns None for non-regular members.
                continue

            with extractor as src:
                content = _read_chunked(src, budget)

            yield from _yield_or_recurse(
                arcname=arcname,
                content=content,
                depth=current_depth,
                budget=budget,
                max_unzipped_size=max_unzipped_size,
                max_nesting_depth=max_nesting_depth,
                max_files=max_files,
                allowed_extensions=allowed_extensions,
                classify=classify,
                skip_matcher=skip_matcher,
            )


def _yield_or_recurse(
    *,
    arcname: str,
    content: bytes,
    depth: int,
    budget: _Budget,
    max_unzipped_size: int,
    max_nesting_depth: int,
    max_files: int,
    allowed_extensions: frozenset[str],
    classify: bool,
    skip_matcher: SkipMatcher | None,
) -> Iterator[ExtractedFile | ClassifiedEntry]:
    """Yield ``content`` as an entry, or recurse if it's an archive.

    In strict mode (``classify=False``) this is the fail-closed
    content gate: nested archives recurse, non-whitelisted extensions
    and magic mismatches raise. In classify mode the same three
    content-level signals become annotated :class:`ClassifiedEntry`
    yields instead -- the caller sees the full tree. The upstream
    structural guards (in ``_extract_zip`` / ``_extract_tar_gz``) have
    already run and raise in both modes.
    """
    nested_kind = archive_kind_for_arcname(arcname)
    if nested_kind is not None:
        if classify:
            # Never open a nested archive in classify mode: the
            # zip-bomb-via-recursion vector stays unreachable and the
            # caller records the entry as an opaque raw-hashed blob.
            yield ClassifiedEntry(
                arcname=arcname,
                content=content,
                depth=depth,
                verdict=EntryVerdict.NESTED_ARCHIVE,
                declared_size=len(content),
            )
            return
        yield from _extract_recursive(
            content,
            archive_kind=nested_kind,
            budget=budget,
            max_unzipped_size=max_unzipped_size,
            max_nesting_depth=max_nesting_depth,
            max_files=max_files,
            allowed_extensions=allowed_extensions,
            current_depth=depth + 1,
            classify=classify,
            skip_matcher=skip_matcher,
        )
        return

    ext = extension_of(arcname)
    if ext not in allowed_extensions:
        if classify:
            yield ClassifiedEntry(
                arcname=arcname,
                content=content,
                depth=depth,
                verdict=EntryVerdict.FORBIDDEN_TYPE,
                declared_size=len(content),
            )
            return
        raise SecurityRejectedError(
            ErrorCategory.FORBIDDEN_TYPE,
            f"archive entry {arcname!r} extension {ext!r} not in whitelist",
        )

    if classify:
        # Extension is whitelisted; the remaining content signal is the
        # magic gate, whose outcome maps to a verdict:
        #   * empty content -- no magic to check, not a mismatch; the
        #     extension is whitelisted, so INCLUDE (e.g. __init__.py).
        #   * MAGIC_MISMATCH -- genuine ext/content disagreement on a
        #     recognised extension (a .py carrying an ELF, a .pdf carrying
        #     a PE); a security signal -> surface as MAGIC_MISMATCH.
        #   * FORBIDDEN_TYPE -- the extension is whitelisted by the caller
        #     but absent from the magic layer's family table (.sql /
        #     .yaml / .go / ...). The magic layer has NO opinion; this is
        #     not a content mismatch, so INCLUDE it (the caller's
        #     allowlist already accepted the extension).
        if not content:
            yield ClassifiedEntry(
                arcname=arcname,
                content=content,
                depth=depth,
                verdict=EntryVerdict.INCLUDED,
                declared_size=len(content),
            )
            return
        try:
            verify_extension_matches_content(arcname, content)
        except SecurityRejectedError as exc:
            verdict = (
                EntryVerdict.MAGIC_MISMATCH
                if exc.category is ErrorCategory.MAGIC_MISMATCH
                else EntryVerdict.INCLUDED
            )
            yield ClassifiedEntry(
                arcname=arcname,
                content=content,
                depth=depth,
                verdict=verdict,
                declared_size=len(content),
            )
            return
        yield ClassifiedEntry(
            arcname=arcname,
            content=content,
            depth=depth,
            verdict=EntryVerdict.INCLUDED,
            declared_size=len(content),
        )
        return

    verify_extension_matches_content(arcname, content)

    yield ExtractedFile(arcname=arcname, content=content, depth=depth)


def archive_kind_for_arcname(arcname: str) -> str | None:
    """Return ``"zip"`` / ``"tar.gz"`` if the arcname is recursable, else None.

    Compound suffix ``.tar.gz`` and the conventional ``.tgz`` alias
    map to the same archive_kind. Bare ``.gz`` (single-file gzip,
    not a tar) is intentionally NOT recursed -- it has no internal
    file structure to validate and is currently rejected upstream
    by extension whitelist if a caller doesn't allow it.
    """
    norm = normalize_filename(arcname).lower()
    if norm.endswith(".tar.gz") or norm.endswith(".tgz"):
        return "tar.gz"
    if norm.endswith(".zip"):
        return "zip"
    return None


def _validate_arcname(arcname: str) -> str:
    """Validate arcname against hostile shapes; return NFKC-normalized form.

    Hostility jurisdiction only (№14 split): empty, null byte,
    backslash, leading ``/``, ``..`` segment -- cheap-fail-fast order.
    Directory depth is resource accounting, not hostility; it lives in
    :func:`_check_directory_depth` and runs only for entries that
    survive the skip gate. Structural checks operate on the
    pre-normalized string so attempts to encode ``..`` as
    compatibility characters do not bypass the path check; the
    NFKC-normalized arcname is returned for downstream callers.
    """
    if not arcname:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            "empty arcname",
        )
    if "\x00" in arcname:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"null byte in arcname {arcname!r}",
        )
    if "\\" in arcname:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"backslash in arcname {arcname!r}",
        )
    if arcname.startswith("/"):
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"absolute arcname {arcname!r}",
        )

    parts = arcname.split("/")
    if any(p == ".." for p in parts):
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"path traversal in arcname {arcname!r}",
        )

    return normalize_filename(arcname)


def _check_directory_depth(arcname: str) -> None:
    """Reject arcnames nested deeper than ``_MAX_DIRECTORY_DEPTH``.

    Resource accounting, not a hostility gate (№14): callers run this
    only for entries that survive the skip gate. Operates on the
    pre-normalized string for the same bypass-resistance reasoning as
    :func:`_validate_arcname`.
    """
    cleaned = arcname.rstrip("/")
    depth = cleaned.count("/")
    if depth > _MAX_DIRECTORY_DEPTH:
        raise SecurityRejectedError(
            ErrorCategory.ARCHIVE_VIOLATION,
            f"arcname {arcname!r} directory depth {depth} > {_MAX_DIRECTORY_DEPTH}",
        )


def _read_chunked(stream: IO[bytes], budget: _Budget) -> bytes:
    """Read all bytes from ``stream`` in chunks, charging the budget.

    Raises :class:`SecurityRejectedError` (``ARCHIVE_VIOLATION``)
    via the budget counter as soon as cumulative reads exceed the
    limit; callers do not need to wrap the return value.
    """
    buf = bytearray()
    while True:
        chunk = stream.read(_CHUNK_SIZE)
        if not chunk:
            break
        budget.consume(len(chunk))
        buf.extend(chunk)
    return bytes(buf)
