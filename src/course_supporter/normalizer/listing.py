"""What a project's zip would be kept as, told from its table of contents.

The price of a project's review is asked before the submission, and an archive
may hold 100 MB: it is not unpacked for a number on a button. A zip names every
file and its size in one place, its central directory, so :func:`list_zip`
reads that alone and answers with the :class:`~.models.Manifest` the run would
make -- by the normalizer's own rules: the denylist, the names that may hold a
secret, the nested archives, the class of a file, the folder a project was
packed in.

What the directory cannot tell:

* the hash. A file with the path and the size it has in the base counts as the
  author's, unchanged; any other has no hash, so the delta reads it as changed
  or new. A file changed within its size is thus missed.
* the content. A file the run would leave out for a content that is not what
  its extension says is listed as kept.
* the truth. A directory may state a size the file does not have; the run
  refuses such an archive or reads no more than the size stated
  (``security/archive.py``).

A tar.gz has no directory: its names lie between the files, and reading them is
unpacking it all.
"""

from __future__ import annotations

import zipfile
from dataclasses import replace
from typing import BinaryIO, Final

from course_supporter.normalizer.classify import (
    ExtensionClassifier,
    denylist_prefix,
    denylist_rows,
)
from course_supporter.normalizer.core import out_of_folder, wrapping_folder
from course_supporter.normalizer.exceptions import NormalizerLimitError
from course_supporter.normalizer.hashing import canonicalize_path
from course_supporter.normalizer.models import (
    ExcludedEntry,
    ExcludedReason,
    Manifest,
    ManifestEntry,
)
from course_supporter.security.archive import archive_kind_for_arcname
from course_supporter.security.normalization import normalize_filename
from course_supporter.security.policies import is_secret_file_name

# The bounds of one listing: together they hold it under a second and 50 MB
# (``tests/unit/test_project_price_size.py``).
_MAX_ENTRIES: Final[int] = 50_000
_MAX_DIRECTORY_BYTES: Final[int] = 6_000_000
_ENTRY_SIGNATURE: Final[bytes] = b"PK\x01\x02"
"""What every entry of a central directory begins with."""

_NO_HASH: Final[str] = ""


class _BoundedReads:
    """The file as ``zipfile`` reads it, no read past the bounds.

    ``zipfile`` reads the whole directory at once and builds an object for
    every entry before it hands back the first one, so a check of the list it
    returns comes after the memory is spent. The one place before that is the
    read itself, whatever offsets and sizes the archive states.
    """

    def __init__(self, file: BinaryIO) -> None:
        self._file = file
        self.seek = file.seek
        self.tell = file.tell

    def read(self, size: int = -1) -> bytes:
        most = _MAX_DIRECTORY_BYTES + 1
        data = self._file.read(most if size < 0 else min(size, most))
        if len(data) == most or data.count(_ENTRY_SIGNATURE) > _MAX_ENTRIES:
            raise NormalizerLimitError("the zip's directory is too large to list")
        return data


def list_zip(file: BinaryIO, base: Manifest, *, max_files: int) -> Manifest:
    """The manifest of a zip against ``base``, no file of it unpacked.

    Args:
        file: The archive; read from its end, never whole.
        base: The author's base, the empty manifest without one.
        max_files: The most entries outside the denylist the run takes
            (``safety_archive_max_files``); more is a refusal there.

    Returns:
        The kept and the left out, with the paths ``base`` has. A kept file's
        ``hash`` is the base's when its path and size are, else empty, and so
        is the ``aggregate_hash``: this manifest is a size, not an identity.

    Raises:
        NormalizerLimitError: past ``max_files`` or the bounds of a listing.
        zipfile.BadZipFile: not a zip, or a broken one. Other errors of
            ``zipfile`` on a hostile directory come as they are.
    """
    with zipfile.ZipFile(_BoundedReads(file)) as archive:
        entries = archive.infolist()

    classifier = ExtensionClassifier()
    denied: dict[str, list[int]] = {}
    kept: list[ManifestEntry] = []
    left_out: list[ExcludedEntry] = []
    outside_the_denylist = 0
    for entry in entries:
        name, size = normalize_filename(entry.filename), entry.file_size
        prefix = denylist_prefix(name)
        if prefix is not None:
            if not entry.is_dir():
                denied.setdefault(prefix, []).append(size)
            continue
        outside_the_denylist += 1
        if outside_the_denylist > max_files:
            raise NormalizerLimitError("more files than a review takes")
        if entry.is_dir():
            continue
        path = canonicalize_path(name)
        if is_secret_file_name(path):
            reason = ExcludedReason.MAY_CONTAIN_SECRETS
        elif archive_kind_for_arcname(path) is not None:
            reason = ExcludedReason.NESTED_ARCHIVE
        else:
            cls = classifier.classify(path, b"")
            kept.append(ManifestEntry(path=path, size=size, hash=_NO_HASH, cls=cls))
            continue
        left_out.append(ExcludedEntry(path=path, reason=reason, entries=1, size=size))

    left_out.extend(denylist_rows(denied))
    folder = wrapping_folder(kept, base)
    if folder is not None:
        kept, left_out = out_of_folder(folder, kept), out_of_folder(folder, left_out)
    authors = {(entry.path, entry.size): entry.hash for entry in base.included}
    return Manifest(
        schema=base.schema,
        aggregate_hash=_NO_HASH,
        included=tuple(
            replace(entry, hash=authors.get((entry.path, entry.size), _NO_HASH))
            for entry in sorted(kept, key=lambda entry: entry.path)
        ),
        excluded=tuple(sorted(left_out, key=lambda entry: entry.path)),
        total_files=len(kept) + sum(entry.entries for entry in left_out),
        total_bytes=sum(entry.size for entry in kept)
        + sum(entry.size for entry in left_out),
    )
