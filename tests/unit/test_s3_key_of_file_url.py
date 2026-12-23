"""``S3Client.extract_key`` gives back the whole key — and so do its callers.

A key from before #777 ends with the student's own file name, which may hold
``#``, ``?`` or ``;``. The URL stores it as it is, so a URL parser cuts it.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import structlog

# ``api`` first: importing a homework module alone meets a circular import.
import course_supporter.api  # noqa: F401
from course_supporter.api import tasks
from course_supporter.api.routes import student_submissions
from course_supporter.homework import path_runner
from course_supporter.models.source import AssignmentType
from course_supporter.storage.s3 import S3Client

NAMES = ("dz #3.py", "dz?3.py", "dz;3.py", "a#b?c;d.py", "дз №3 #2.py", "a%23b.py")
KEYS = tuple(f"homework/t/s/{name}" for name in NAMES)


def _client(endpoint: str = "http://localhost:9000") -> S3Client:
    return S3Client(
        endpoint_url=endpoint,
        access_key="key",
        secret_key="secret",
        bucket="course-materials",
    )


@pytest.mark.parametrize("key", [*KEYS, "homework/t/s/a\nb.py", "a//b.py"])
@pytest.mark.parametrize("endpoint", ["http://localhost:9000", "https://s3.eu.test/"])
def test_the_key_is_whole(key: str, endpoint: str) -> None:
    client = _client(endpoint)
    assert client.extract_key(client.get_object_url(key)) == key


def test_the_key_is_whole_in_a_virtual_host_address() -> None:
    client = _client("https://s3.eu.test")
    url = "https://course-materials.s3.eu.test/homework/t/s/dz #3.py"
    assert client.extract_key(url) == "homework/t/s/dz #3.py"


@pytest.mark.parametrize(
    "query",
    [
        "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=900&X-Amz-Signature=ab12",
        "response-content-type=x&X-Amz-Signature=ab12",
        "AWSAccessKeyId=key&Signature=ab%2F12&Expires=1",
    ],
)
def test_the_query_of_a_presigned_link_is_not_the_key(query: str) -> None:
    client = _client()
    url = client.get_object_url("tenants/t/file.pdf")
    assert client.extract_key(f"{url}?{query}") == "tenants/t/file.pdf"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/course-materials/a.py",
        "https://example.com/?u=http://localhost:9000/course-materials/a.py",
        "http://localhost:9000/other/a.py",
        "http://localhost:9000",
        "localhost:9000/course-materials/a.py",
        "",
    ],
)
def test_a_foreign_address_has_no_key(url: str) -> None:
    assert _client().extract_key(url) is None


# ── The callers ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", KEYS)
async def test_the_ingest_downloads_the_whole_key(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    download = AsyncMock(return_value=tmp_path / "file")
    monkeypatch.setattr(client, "download_file", download)
    material = SimpleNamespace(source_url=client.get_object_url(key))

    async with tasks._resolve_s3_url(cast(Any, material), client):
        download.assert_awaited_once_with(key)


@pytest.mark.parametrize("key", KEYS)
async def test_the_path_opens_the_whole_key(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = tmp_path / "file"
    stored.write_bytes(b"{}")
    client = _client()
    download = AsyncMock(return_value=stored)
    monkeypatch.setattr(client, "download_file", download)
    languages = path_runner.DoorLanguages(
        task=cast(Any, SimpleNamespace(task_type=AssignmentType.TEST.value)),
        review="ukr",
        verify=["ukr"],
    )
    monkeypatch.setattr(
        path_runner, "door_languages", AsyncMock(return_value=languages)
    )
    submission = SimpleNamespace(
        id=uuid.uuid4(), file_url=client.get_object_url(key), student_note=None
    )

    _, reading, _ = await path_runner._open_the_doors(
        AsyncMock(),
        client,
        AsyncMock(),
        cast(Any, submission),
        job_id=uuid.uuid4(),
        log=structlog.get_logger(),
    )

    download.assert_awaited_once_with(key)
    assert reading is not None and reading.text == "{}"


@pytest.mark.parametrize("key", KEYS)
async def test_the_author_downloads_the_whole_key(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    link = AsyncMock(return_value="https://link")
    monkeypatch.setattr(client, "generate_presigned_get_url", link)
    submission = SimpleNamespace(
        id=uuid.uuid4(),
        authored_document_id=uuid.uuid4(),
        file_url=client.get_object_url(key),
        original_filename=None,
    )
    monkeypatch.setattr(
        student_submissions,
        "_require_submission",
        AsyncMock(return_value=(None, submission)),
    )

    await student_submissions.get_student_submission_file(
        uuid.uuid4(),
        submission.id,
        cast(Any, SimpleNamespace(tenant_id=uuid.uuid4())),
        AsyncMock(get=AsyncMock(return_value=None)),
        client,
    )

    assert link.await_args is not None and link.await_args.args == (key,)
