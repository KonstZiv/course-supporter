"""Honest files the file checks must keep taking (screen bypasses, step 1).

Written before the bypasses of the zone 3 review (17.12) are closed, green on
the code as it was: whatever closes a bypass must leave every file here
accepted and read as it is read now. The bypasses themselves are reproduced in
``test_screen_bypasses.py``.
"""

from __future__ import annotations

import io
import tarfile
import unicodedata
import zipfile
from collections.abc import Callable

import pytest

from course_supporter.homework.doors import (
    assemble_submission_work,
    extract_document_text,
)
from course_supporter.normalizer import normalize_archive
from course_supporter.normalizer.classify import denylist_prefix
from course_supporter.normalizer.models import EntryClass
from course_supporter.security.exceptions import ErrorCategory, SecurityRejectedError
from course_supporter.security.policies import is_secret_file_name
from course_supporter.security.stage1 import Stage1Result, run_stage1

LESSON = (
    "# Урок 3. Функції\n"
    "\n"
    "Функція приймає аргументи й повертає значення. Не забудьте про `return`.\n"
    "\n"
    "```python\n"
    "def area(width: float, height: float) -> float:\n"
    "    return width * height\n"
    "```\n"
    "\n"
    "Завдання: напишіть функцію `perimeter` і перевірте її на трьох прикладах.\n"
)
LESSON_WITH_A_PHRASE = (
    "# Lesson 1. Onboarding\n"
    "\n"
    "You are now a new member of the team. Read the README before you start.\n"
)

CODE = b"import csv\n\n\ndef total(path: str) -> float:\n    return 0.0\n"
README = (
    "# Домашнє завдання 4\n\nПорахував суму продажів за регіонами. "
    "Запуск: `python main.py`.\n"
).encode()
CSV = "дата,регіон,сума\n2026-12-01,північ,1250.50\n".encode() * 20

ARCHIVE = {"main.py": CODE, "README.md": README, "data/sales.csv": CSV}
TEMPLATES = {
    "main.py": CODE,
    ".env.example": b"API_KEY=\nDEBUG=true\n",
    "config.example.json": b'{"api_key": "", "debug": true}\n',
}

HONEST_NAMES = (
    pytest.param("домашня робота", id="cyrillic-and-a-space"),
    pytest.param("звіт-про-продажі_v2", id="cyrillic-and-hyphens"),
    pytest.param("my home work (final)", id="spaces-and-brackets"),
    pytest.param("week-04-loops", id="hyphens"),
    pytest.param("🚀 проєкт", id="an-emoji"),
    pytest.param("👨\u200d💻 notes", id="a-composed-emoji"),
    pytest.param("🇺🇦 розмовник", id="a-flag-of-two-letters"),
    pytest.param("🏴\u200d☠\ufe0f пірати", id="a-black-flag-of-its-own"),
    pytest.param("завдання №4 — розв'язок", id="a-dash-and-an-apostrophe"),
    pytest.param(
        unicodedata.normalize("NFD", "мій звіт"), id="decomposed-as-macos-writes-it"
    ),
)


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _docx(text: str) -> bytes:
    from docx import Document

    buf = io.BytesIO()
    document = Document()
    document.add_paragraph(text)
    document.save(buf)
    return buf.getvalue()


def _author(filename: str, content: bytes) -> Stage1Result:
    return run_stage1(
        filename=filename, content=content, context="authored", languages=("ukr",)
    )


def _student(filename: str, content: bytes) -> Stage1Result:
    """Stage 1 with the collaborators both homework roads give it."""
    return run_stage1(
        filename=filename,
        content=content,
        context="homework",
        languages=("ukr",),
        archive_skip_matcher=denylist_prefix,
        document_extractor=extract_document_text,
    )


def _read(result: Stage1Result) -> dict[str, bytes]:
    assert result.archive_entries is not None
    return {entry.arcname: entry.content for entry in result.archive_entries}


class TestAnAuthorsLesson:
    @pytest.mark.parametrize("filename", ["lesson.md", "lesson.markdown"])
    def test_a_plain_lesson_is_accepted(self, filename: str) -> None:
        result = _author(filename, LESSON.encode())
        assert result.filename == filename
        assert result.flags == ()

    @pytest.mark.parametrize("filename", ["lesson.md", "lesson.markdown"])
    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(("\ufeff" + LESSON).encode(), id="a-leading-bom"),
            pytest.param((LESSON + "\n👨\u200d💻 Успіхів!\n").encode(), id="an-emoji"),
            pytest.param((LESSON * 3).encode("cp1251"), id="cp1251-of-the-course"),
        ],
    )
    def test_a_lesson_as_editors_save_it_is_accepted(
        self, filename: str, content: bytes
    ) -> None:
        assert _author(filename, content).filename == filename

    def test_the_text_of_an_md_lesson_is_what_was_sent(self) -> None:
        assert _author("lesson.md", LESSON.encode()).nfc_text == LESSON

    def test_a_markdown_lesson_with_an_honest_phrase_is_accepted(self) -> None:
        """Today's answer, fixed as it is: ``.markdown`` takes the phrase.

        Its encoding and its characters are checked as those of ``.md`` are;
        its phrases are not, until the patterns stop taking this lesson for an
        attack (No. 13 and No. 28 of the review).
        """
        result = _author("lesson.markdown", LESSON_WITH_A_PHRASE.encode())
        assert result.extension == "markdown"

    def test_and_so_is_one_inside_an_archive(self) -> None:
        lesson = LESSON_WITH_A_PHRASE.encode()
        result = _author("lesson.zip", _zip({"docs/lesson.markdown": lesson}))
        assert _read(result) == {"docs/lesson.markdown": lesson}

    def test_the_same_phrase_in_an_md_lesson_is_refused_today(self) -> None:
        """Today's answer, fixed as it is, not as it should be.

        The pattern takes "you are now a new ..." for a change of role; the
        patterns broken on both sides are No. 13 and No. 28 of the review, a
        task of their own. Until then ``.md`` refuses what ``.markdown`` takes.
        """
        with pytest.raises(SecurityRejectedError) as refused:
            _author("lesson.md", LESSON_WITH_A_PHRASE.encode())
        assert refused.value.category is ErrorCategory.PROMPT_INJECTION


class TestAStudentsArchive:
    @pytest.mark.parametrize(
        ("filename", "pack"),
        [
            pytest.param("hw.zip", _zip, id="zip"),
            pytest.param("hw.tar.gz", _tar_gz, id="tar-gz"),
            pytest.param("hw.tgz", _tar_gz, id="tgz"),
        ],
    )
    def test_code_a_ukrainian_readme_and_data_are_read(
        self, filename: str, pack: Callable[[dict[str, bytes]], bytes]
    ) -> None:
        raw = pack(ARCHIVE)
        result = _student(filename, raw)
        assert _read(result) == ARCHIVE
        assert result.not_opened == ()
        assert result.flags == ()

        text, not_opened, files = assemble_submission_work(
            result, file_bytes=raw, filename=filename
        )
        assert not_opened == ()
        assert {f.name: f.text for f in files} == {
            name: content.decode() for name, content in ARCHIVE.items()
        }
        assert "NOT OPENED" not in text

    @pytest.mark.parametrize("stem", HONEST_NAMES)
    def test_a_member_with_an_honest_name_is_read(self, stem: str) -> None:
        result = _student("hw.zip", _zip({f"{stem}.md": README, "main.py": CODE}))
        assert sorted(_read(result).values()) == sorted([README, CODE])
        assert result.not_opened == ()
        assert result.flags == ()


class TestAFileSentOnItsOwn:
    @pytest.mark.parametrize("stem", HONEST_NAMES)
    def test_a_text_with_an_honest_name(self, stem: str) -> None:
        result = _student(f"{stem}.md", README)
        assert result.nfc_text == README.decode()
        assert result.filename == unicodedata.normalize("NFC", f"{stem}.md")
        assert result.flags == ()

    @pytest.mark.parametrize("stem", HONEST_NAMES)
    def test_a_document_with_an_honest_name(self, stem: str) -> None:
        result = _student(f"{stem}.docx", _docx("Моя робота про цикли."))
        assert "Моя робота про цикли." in (result.nfc_text or "")
        assert result.flags == ()

    @pytest.mark.parametrize("stem", HONEST_NAMES)
    def test_an_archive_with_an_honest_name(self, stem: str) -> None:
        result = _student(f"{stem}.zip", _zip({"main.py": CODE}))
        assert _read(result) == {"main.py": CODE}
        assert result.flags == ()

    @pytest.mark.parametrize(
        ("filename", "content"),
        [
            ("package.json", b'{"name": "app"}\n'),
            ("config.example.json", b'{"api_key": ""}\n'),
            ("data (1).json", b'{"rows": []}\n'),
            ("credentials.py", CODE),
        ],
    )
    def test_a_name_that_is_no_secret_is_read(
        self, filename: str, content: bytes
    ) -> None:
        assert _student(filename, content).nfc_text == content.decode()


class TestTemplatesAreNotSecrets:
    def test_a_project_keeps_and_reads_them(self) -> None:
        snapshot = normalize_archive(_zip(TEMPLATES), archive_kind="zip")
        assert {e.path: e.cls for e in snapshot.manifest.included} == dict.fromkeys(
            TEMPLATES, EntryClass.TEXT
        )
        assert snapshot.manifest.excluded == ()
        with zipfile.ZipFile(io.BytesIO(snapshot.canonical_zip)) as zf:
            assert {name: zf.read(name) for name in zf.namelist()} == TEMPLATES

    def test_a_homework_archive_reads_them(self) -> None:
        result = _student("hw.zip", _zip(TEMPLATES))
        assert _read(result) == TEMPLATES
        assert result.not_opened == ()

    @pytest.mark.parametrize(
        "path",
        [
            "config.example.json",
            "credentials.py",
            "credentials.md",
            "credentials.example.json",
            "credentials.example (1).json",
            "credentials (1).md",
            "credentials (1) (1).md",
            "credentials.example (1) (1).json",
            "report (1) (1).json",
            "Copy of Copy of report.json",
            "credentials copywriting.json",
            "my credentials 2.json",
            "package (1).json",
            "copy.json",
            "Copy of report.json",
            "Копія.json",
            "(1).json",
            ".env.example",
            "src/test_credentials.json",
            "package.json",
            "environment.yml",
            "env.py",
            "dotenv.py",
            "envrc.md",
            "netrc.py",
            "npmrc.md",
            "ed25519.py",
            "test_id_ed25519.py",
            "p12.py",
            "pfx.md",
        ],
    )
    def test_a_name_that_only_resembles_a_secret(self, path: str) -> None:
        assert not is_secret_file_name(path)
