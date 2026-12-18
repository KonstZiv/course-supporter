from pathlib import Path

import pytest

from course_supporter.upload_reader import read_upload


def test_read_upload_returns_content(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"hello")
    assert read_upload(path, max_bytes=10) == b"hello"


def test_read_upload_rejects_oversized(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"x" * 11)
    with pytest.raises(ValueError):
        read_upload(path, max_bytes=10)
