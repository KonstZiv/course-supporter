"""Unit tests for homework S3 upload keys, filename clamping, and URL round-trip."""

from __future__ import annotations

import uuid

import pytest

# ``homework.submission_core`` imports ``api.upload_validation``, and
# ``api/__init__`` eagerly imports the FastAPI app -- importing ``api`` first
# avoids a pre-existing circular import when this module runs in isolation.
import course_supporter.api  # noqa: F401
from course_supporter.homework.submission_core import (
    ORIGINAL_FILENAME_MAX_LENGTH,
    clamp_original_filename,
    homework_upload_key,
)
from course_supporter.storage.s3 import S3Client

_TRICKY_FILENAMES: list[tuple[str, str]] = [
    ("ДЗ #3.zip", "upload.zip"),
    ("Lab#2.zip", "upload.zip"),
    ("a?b.zip", "upload.zip"),
    ("x;y.txt", "upload.txt"),
    ("../../other/work.zip", "upload.zip"),
    ("snapshot.zip", "upload.zip"),
    ("робота з пробілом.py", "upload.py"),
    ("archive.tar.gz", "upload.tar.gz"),
    ("ARCHIVE.TGZ", "upload.tgz"),
    ("a" * 597 + ".py", "upload.py"),
]


class TestHomeworkUploadKey:
    """Tests for ``homework_upload_key``."""

    @pytest.mark.parametrize(("filename", "expected_leaf"), _TRICKY_FILENAMES)
    def test_safe_key_for_tricky_filenames(
        self, filename: str, expected_leaf: str
    ) -> None:
        tenant_id = uuid.uuid4()
        submission_id = uuid.uuid4()
        key = homework_upload_key(tenant_id, submission_id, filename)

        prefix = f"homework/{tenant_id}/{submission_id}/"
        assert key.startswith(prefix)
        leaf = key[len(prefix) :]
        assert "/" not in leaf
        assert leaf == expected_leaf
        for forbidden in ("#", "?", ";", ".."):
            assert forbidden not in key

    @pytest.mark.parametrize(
        "filename",
        [None, "", "noext", "../../other/work", "weird.foo#?;"],
    )
    def test_unknown_or_missing_extension_falls_back_to_upload(
        self, filename: str | None
    ) -> None:
        tenant_id = uuid.uuid4()
        submission_id = uuid.uuid4()
        key = homework_upload_key(tenant_id, submission_id, filename)

        assert key == f"homework/{tenant_id}/{submission_id}/upload"
        for forbidden in ("#", "?", ";", ".."):
            assert forbidden not in key


class TestClampOriginalFilename:
    """Tests for ``clamp_original_filename``."""

    def test_none_and_short_names_preserved_verbatim(self) -> None:
        assert clamp_original_filename(None) is None
        assert clamp_original_filename("ДЗ #3.zip") == "ДЗ #3.zip"
        exact = "a" * (ORIGINAL_FILENAME_MAX_LENGTH - 3) + ".py"
        assert clamp_original_filename(exact) == exact

    def test_over_500_chars_clamped_preserving_simple_extension(self) -> None:
        long_name = "a" * 597 + ".py"
        assert len(long_name) == 600

        clamped = clamp_original_filename(long_name)
        assert clamped is not None
        assert len(clamped) == ORIGINAL_FILENAME_MAX_LENGTH
        assert clamped.endswith(".py")

    def test_over_500_chars_clamped_preserving_compound_extension(self) -> None:
        long_name = "b" * 593 + ".tar.gz"
        assert len(long_name) == 600

        clamped = clamp_original_filename(long_name)
        assert clamped is not None
        assert len(clamped) == ORIGINAL_FILENAME_MAX_LENGTH
        assert clamped.endswith(".tar.gz")

    def test_over_500_chars_preserves_extension_case(self) -> None:
        long_name = "c" * 597 + ".PY"
        clamped = clamp_original_filename(long_name)
        assert clamped is not None
        assert len(clamped) == ORIGINAL_FILENAME_MAX_LENGTH
        assert clamped.endswith(".PY")


class TestHomeworkKeyUrlRoundTrip:
    """Round-trip ``extract_key(get_object_url(key)) == key``."""

    @pytest.mark.parametrize(
        "key",
        [
            *[
                homework_upload_key("t", "s", filename)
                for filename, _ in _TRICKY_FILENAMES
            ],
            "homework/t/s/homework1.zip",
        ],
    )
    def test_extract_key_roundtrips_get_object_url(self, key: str) -> None:
        client = S3Client(
            endpoint_url="http://localhost:9000",
            access_key="key",
            secret_key="secret",
            bucket="course-materials",
        )
        assert client.extract_key(client.get_object_url(key)) == key
