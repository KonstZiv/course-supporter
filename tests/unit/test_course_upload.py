"""``scripts/course_upload.py``: what ``check`` finds in a course list.

No network and no database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from scripts import course_upload

GOOD_TEST = """\
questions:
- text: Чи 1 непарне?
  options:
  - text: так
    correct: true
  - text: ні
    correct: false
"""


class NoNetwork(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"check asked the network: {request.url}")


async def check(folder: Path, data: Any) -> tuple[int, str]:
    manifest = folder / "course.yaml"
    manifest.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    lines: list[str] = []
    code = await course_upload.run(
        ["check", str(manifest)], say=lines.append, transport=NoNetwork()
    )
    return code, "\n".join(lines)


def course(*materials: dict[str, Any], key: str = "01") -> dict[str, Any]:
    return {
        "title": "Python Starter",
        "language": "uk",
        "sections": [{"key": key, "title": "Тема 1", "materials": list(materials)}],
    }


async def test_a_sound_list_passes(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    (tmp_path / "t.yaml").write_text(GOOD_TEST, encoding="utf-8")

    code, out = await check(
        tmp_path,
        course(
            {"key": "g", "purpose": "guide", "file": "a.md"},
            {"key": "t", "purpose": "lesson_test", "file": "t.yaml", "title": "Тест"},
            {"key": "v", "purpose": "lecture_video", "url": None, "title": "Ролик"},
        ),
    )

    assert code == 0, out


async def test_every_fault_of_the_list_is_named_at_once(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "unfinished.yaml").write_text(
        "questions:\n- text: ?\n  options: []\n", encoding="utf-8"
    )
    (tmp_path / "broken.yaml").write_text("questions: {", encoding="utf-8")
    faults = [
        {"key": "missing", "purpose": "notes", "file": "no.md", "title": "x"},
        {"key": "utf", "purpose": "notes", "file": "bad.md", "title": "x"},
        {"key": "ext", "purpose": "slides", "file": "a.md", "title": "x"},
        {"key": "long", "purpose": "notes", "file": "a.md", "title": "я" * 201},
        {"key": "lines", "purpose": "notes", "file": "a.md", "title": "a\nb"},
        {"key": "untitled", "purpose": "notes", "file": "a.md"},
        {"key": "both", "purpose": "notes", "file": "a.md", "url": "x", "title": "x"},
        {"key": "none", "purpose": "notes", "title": "x"},
        {"key": "what", "purpose": "podcast", "file": "a.md", "title": "x"},
        {
            "key": "unfin",
            "purpose": "short_test",
            "file": "unfinished.yaml",
            "title": "x",
        },
        {"key": "broken", "purpose": "short_test", "file": "broken.yaml", "title": "x"},
        {
            "key": "base",
            "purpose": "notes",
            "file": "a.md",
            "base": "a.md",
            "title": "x",
        },
        {
            "key": "zip",
            "purpose": "project",
            "file": "a.md",
            "base": "a.md",
            "title": "x",
        },
        {"key": "twice", "purpose": "notes", "file": "a.md", "title": "x"},
        {"key": "twice", "purpose": "notes", "file": "a.md", "title": "x"},
        {"key": "01", "purpose": "notes", "file": "a.md", "title": "x"},
        {"key": "typo", "purpose": "notes", "file": "a.md", "titel": "x", "title": "x"},
    ]

    code, out = await check(tmp_path, course(*faults))

    assert code == 2, out
    for fault in faults:
        assert f"«{fault['key']}»" in out, fault["key"]


async def test_a_file_the_screens_refuse_is_named_with_the_rest(tmp_path: Path) -> None:
    hidden = GOOD_TEST.replace("так", "\u202eтак")  # a bidirectional override
    (tmp_path / "hidden.yaml").write_text(hidden, encoding="utf-8")

    code, out = await check(
        tmp_path,
        course(
            {
                "key": "bidi",
                "purpose": "short_test",
                "file": "hidden.yaml",
                "title": "x",
            },
            {"key": "gone", "purpose": "notes", "file": "no.md", "title": "x"},
        ),
    )

    assert code == 2, out
    assert "«bidi»" in out and "«gone»" in out, out


@pytest.mark.parametrize(
    ("purpose", "source"),
    [
        ("notes", {"file": None}),
        ("homework", {"file": None}),
        ("task_data", {"file": None}),
        ("lecture_video", {"url": ""}),
    ],
)
async def test_an_empty_source_is_a_fault_not_a_video_in_waiting(
    tmp_path: Path, purpose: str, source: dict[str, str | None]
) -> None:
    material = {"key": "empty", "purpose": purpose, "title": "x", **source}

    code, out = await check(tmp_path, course(material))

    assert code == 2, out
    assert "«empty»" in out, out


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"title": "x", "language": "uk"},
        {"title": "x", "language": "tlh", "sections": []},
        {"title": "x", "language": "uk", "sections": [{"key": "1", "title": "t"}]},
    ],
)
async def test_a_list_of_the_wrong_shape_is_refused(tmp_path: Path, data: Any) -> None:
    code, out = await check(tmp_path, data)

    assert code == 2, out


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("http://[::1]:8000", True),
        ("http://localhost.example.test", False),
        ("https://api.example.test", True),
        ("http://localhost:8000", True),
        ("http://127.0.0.1:8000", True),
        ("http://api.example.test", False),
        ("https://user:secret@api.example.test", False),
        ("api.example.test", False),
    ],
)
def test_the_key_goes_only_over_https_or_to_this_machine(
    url: str, accepted: bool
) -> None:
    if accepted:
        assert course_upload.api_base(url) == url
    else:
        with pytest.raises(course_upload.ListError):
            course_upload.api_base(url)


def nested(**section: Any) -> dict[str, Any]:
    """A list of one section, ``s``, described by the given fields."""
    return {
        "title": "Python Starter",
        "language": "uk",
        "sections": [{"key": "s", "title": "Тема", **section}],
    }


def inside(key: str, **fields: Any) -> dict[str, Any]:
    note = {"key": f"{key}.n", "purpose": "notes", "file": "a.md", "title": "x"}
    return {"key": key, "title": "Проєкт", "materials": [note], **fields}


@pytest.mark.parametrize("description", ["", "  \n ", None, "я" * 5001])
@pytest.mark.parametrize("key", ["перелік", "s", "s.1"])
async def test_an_empty_or_endless_description_is_a_fault_with_its_key(
    tmp_path: Path, key: str, description: str | None
) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    data = nested(sections=[inside("s.1")])
    holder = {"перелік": data, "s": data["sections"][0]}
    holder.get(key, data["sections"][0]["sections"][0])["description"] = description

    code, out = await check(tmp_path, data)

    assert code == 2, out
    assert f"«{key}»: description: опис має бути 1–5000 знаків" in out, out


async def test_a_description_of_the_full_length_passes(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    text = f"  {'я' * 4998}\nя  "
    data = nested(sections=[inside("s.1", description=text)], description=text)

    code, out = await check(tmp_path, data | {"description": text})

    assert code == 0, out


@pytest.mark.parametrize(
    ("section", "fault"),
    [
        ({}, "потрібні materials чи sections"),
        ({"materials": []}, "потрібні materials чи sections"),
        ({"sections": []}, "потрібні materials чи sections"),
        (
            {"sections": [inside("s.1", sections=[inside("s.1.1")])]},
            "«s.1»: глибше одного вкладеного рівня не можна",
        ),
        ({"sections": [{"key": "s.1", "title": "x"}]}, "потрібні materials чи"),
        ({"sections": [inside("s")]}, "ключ повторюється"),
    ],
)
async def test_the_shape_of_the_sections_is_checked(
    tmp_path: Path, section: dict[str, Any], fault: str
) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")

    code, out = await check(tmp_path, nested(**section))

    assert code == 2, out
    assert fault in out, out


async def test_check_reads_the_files_of_every_level(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# a\n", encoding="utf-8")
    gone = {"key": "gone", "purpose": "notes", "file": "no.md", "title": "x"}
    data = nested(sections=[inside("s.1", materials=[gone]), inside("s.2")])

    code, out = await check(tmp_path, data)

    assert code == 2, out
    assert "«gone»" in out, out
