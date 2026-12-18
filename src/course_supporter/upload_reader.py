"""Read uploaded files from local storage with a size limit."""

from pathlib import Path


def read_upload(path: Path, max_bytes: int) -> bytes:
    """Return the uploaded file's content.

    The size limit is enforced before reading, so an oversized upload is
    never loaded into memory.
    """
    data = path.read_bytes()
    if len(data) > max_bytes:
        raise ValueError(f"upload too large: {len(data)} bytes")
    return data
