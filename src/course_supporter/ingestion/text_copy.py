"""UTF-8 copy of a text material saved in an old encoding, for the portal.

The student's browser takes the file straight from storage, so the server
cannot correct its encoding on the way. When ``TextProcessor`` recovers a text
that is not UTF-8, the ``arq_ingest_material`` seam stores that text next to the
original, and the portal links to the copy. The original is never touched.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

import structlog

if TYPE_CHECKING:
    import uuid

    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger()

# One type for every extension: the portal's link overrides it by extension.
_CONTENT_TYPE: Final = "text/plain; charset=utf-8"


def _text_copy_key(
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    document_id: uuid.UUID,
    original_key: str,
) -> str:
    """The S3 key of a material's copy: the same on every run.

    It ends with the original's extension, because the portal picks how to
    show a file by the extension in the link.
    """
    extension = PurePosixPath(original_key).suffix
    return f"tenants/{tenant_id}/nodes/{node_id}/text/{document_id}/utf-8{extension}"


async def persist_text_copy(
    s3: S3Client,
    *,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    document_id: uuid.UUID,
    original_key: str,
    text: str,
) -> str:
    """Upload ``text`` as it is, in UTF-8, and return the copy's key.

    An upload failure propagates: the material's processing fails and the
    author may retry it.
    """
    key = _text_copy_key(tenant_id, node_id, document_id, original_key)
    data = text.encode("utf-8")
    await s3.upload_file(key, data, _CONTENT_TYPE)
    logger.info(
        "text_copy_persisted", document_id=str(document_id), size_bytes=len(data)
    )
    return key
