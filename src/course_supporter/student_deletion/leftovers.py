"""The old objects a deletion left in the storage: which they are.

A submission of the homework doors has a folder of its own,
``homework/<tenant>/<submission>/``, holding the submitted file and, for a
project, its snapshot. After the deletion everything else in it is an old key,
named after the student's file.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from course_supporter.storage.orm import HomeworkSubmission
    from course_supporter.storage.s3 import S3Client


@dataclass(slots=True)
class Leftovers:
    """What a look into the submissions' folders found."""

    stale: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    """(submission, key) of every old object that may be deleted."""
    file_missing: list[uuid.UUID] = field(default_factory=list)
    """Submissions with old objects whose own file (``file_url``) is not in
    the storage: an old object may be the only copy of the work, so none of
    theirs is in ``stale``."""
    unread: list[uuid.UUID] = field(default_factory=list)
    """Submissions whose folder could not be listed."""


def submission_folder(key: str) -> str | None:
    """The submission's own folder, or None for a key of another shape: what
    lies next to such an object is not known to be this submission's."""
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != "homework":
        return None
    return "/".join(parts[:3]) + "/"


async def find_leftovers(
    s3: S3Client, submissions: list[HomeworkSubmission]
) -> Leftovers:
    """The old objects in the folders of a deleted student's submissions."""
    found = Leftovers()
    keys = {s.id: s3.extract_key(s.file_url) for s in submissions}
    keep = {*keys.values(), *(s.snapshot_key for s in submissions)}
    for submission_id, key in keys.items():
        folder = submission_folder(key) if key is not None else None
        if folder is None:
            continue
        try:
            listed = {obj["key"] for obj in await s3.list_objects(folder)}
        except (ClientError, BotoCoreError, OSError):
            found.unread.append(submission_id)
            continue
        old = sorted(listed - keep)
        if old and key not in listed:
            found.file_missing.append(submission_id)
            continue
        found.stale += [(submission_id, stale) for stale in old]
    return found
