"""Б-2: the pure rules of the student deletion — the neutral file name, the
reason, the rate-limit counters it deletes."""

from __future__ import annotations

import json
import time
import unicodedata
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from scripts import student_admin
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.homework.submission_core import (
    ALLOWED_HOMEWORK_EXTENSIONS,
    TEST_ANSWERS_FILENAME,
    homework_upload_key,
)
from course_supporter.storage.orm import SubmissionCriterionVerdict
from course_supporter.student_deletion import (
    DeletionRefusedError,
    RunProgress,
    neutral_key,
    neutral_name,
)
from course_supporter.student_deletion.file_names import name_replacer
from course_supporter.student_deletion.leftovers import submission_folder
from course_supporter.student_deletion.service import (
    _NAME_TARGETS,
    EMAIL_COUNTERS,
    STUDENT_COUNTERS,
    _name_change,
    _NameChange,
    _renames,
    _replace_names,
    check_reason,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("original", "neutral"),
    [
        ("Ivanenko_dz3.py", "submission.py"),
        ("Ivanenko HW.PDF", "submission.pdf"),
        ("project-ivanenko.tar.gz", "submission.tar.gz"),
        ("project.TGZ", "submission.tgz"),
        ("work.zip", "submission.zip"),
        ("README", "submission"),
        # An extension the upload door does not accept may be a word of the name.
        ("homework.ivanenko", "submission"),
    ],
)
def test_the_neutral_name_keeps_only_a_known_extension(
    original: str, neutral: str
) -> None:
    assert neutral_name(original) == neutral


def test_the_key_keeps_its_folder_and_takes_the_neutral_name() -> None:
    key = "homework/t-1/s-1/Ivanenko_dz3.py"
    assert neutral_key(key, "Ivanenko_dz3.py") == (
        "homework/t-1/s-1/submission.py",
        "submission.py",
    )


def test_a_name_with_slashes_stays_in_its_submission_folder() -> None:
    key = "homework/t-1/s-1/Users/ivanenko/hw.py"
    assert neutral_key(key, "Users/ivanenko/hw.py") == (
        "homework/t-1/s-1/submission.py",
        "submission.py",
    )


def test_a_tests_answers_keep_the_platforms_own_name() -> None:
    key = f"homework/t-1/s-1/{TEST_ANSWERS_FILENAME}"
    assert neutral_key(key, TEST_ANSWERS_FILENAME) is None


def test_an_already_neutral_key_is_left_alone() -> None:
    assert neutral_key("homework/t-1/s-1/submission.py", "submission.py") is None


@pytest.mark.parametrize(
    "extension", [*sorted(ALLOWED_HOMEWORK_EXTENSIONS), ".tar.gz", ""]
)
def test_a_generated_key_is_left_alone(extension: str) -> None:
    """Uploads are stored under ``upload.<extension>`` (#777): no name in it."""
    name = f"Ivanenko_dz3{extension}"
    assert neutral_key(homework_upload_key("t-1", "s-1", name), name) is None


def test_a_name_with_folders_is_also_known_by_its_last_part() -> None:
    submission = SimpleNamespace(
        id=uuid.uuid4(),
        deleted_at=None,
        file_url="homework/t-1/s-1/upload.py",
        original_filename="Users/x/Ivanenko.py",
        snapshot_key=None,
    )
    s3 = SimpleNamespace(extract_key=lambda url: url)
    (rename,) = _renames(cast(Any, s3), [cast(Any, submission)])
    assert rename.old_names == {"Users/x/Ivanenko.py", "Ivanenko.py"}


def test_an_old_key_that_only_looks_generated_is_renamed() -> None:
    assert neutral_key("homework/t-1/s-1/upload.ivanenko", "upload.ivanenko") == (
        "homework/t-1/s-1/submission",
        "submission",
    )


def test_without_an_original_name_the_key_names_the_file() -> None:
    assert neutral_key("homework/t-1/s-1/Ivanenko.py", None) == (
        "homework/t-1/s-1/submission.py",
        "submission.py",
    )


@pytest.mark.parametrize("reason", ["", "   ", "asked by ivan@example.org", "x@y"])
def test_a_reason_that_is_empty_or_holds_an_address_is_refused(reason: str) -> None:
    with pytest.raises(DeletionRefusedError):
        check_reason(reason)


def test_a_reason_is_stripped() -> None:
    assert check_reason("  ticket 42 ") == "ticket 42"


def test_the_counters_deleted_are_the_ones_the_routes_keep() -> None:
    """The deletion names the rate-limit counters by the routes' limit names;
    a renamed limit would leave its counter behind, so the names are checked
    against the route that counts them."""
    routes = (ROOT / "src/course_supporter/api/routes/portal_join.py").read_text()
    for name in (*EMAIL_COUNTERS, *STUDENT_COUNTERS):
        assert f'"{name}"' in routes, name


# ── The old name, replaced in texts (addendum 1) ───────────────────────────

_REPLACE = {"Ivanenko_dz3.py": "submission.py", "a.py": "submission.py"}


@pytest.mark.parametrize(
    ("before", "after", "found"),
    [
        ("Ivanenko_dz3.py", "submission.py", 1),
        ("*файл Ivanenko_dz3.py:12-14*", "*файл submission.py:12-14*", 1),
        ("see a.py.", "see submission.py.", 1),
        ("(a.py, a.py)", "(submission.py, submission.py)", 2),
        # Part of a longer name or word: not the file.
        ("data.py", "data.py", 0),
        ("a.pyc", "a.pyc", 0),
        ("a.py.bak", "a.py.bak", 0),
        ("my-a.py", "my-a.py", 0),
        # After a path separator: a path inside an archive, the work's.
        ("src/a.py:3", "src/a.py:3", 0),
        ("src\\a.py", "src\\a.py", 0),
    ],
)
def test_only_the_whole_name_standing_alone_is_replaced(
    before: str, after: str, found: int
) -> None:
    assert name_replacer(_REPLACE).text(before) == (after, found)


@pytest.mark.parametrize("stored", ["NFC", "NFD"])
@pytest.mark.parametrize("written", ["NFC", "NFD"])
def test_a_name_is_found_in_either_unicode_form(
    stored: Literal["NFC", "NFD"], written: Literal["NFC", "NFD"]
) -> None:
    """Stage 1 writes the name in NFC; macOS uploads it in NFD."""
    old = unicodedata.normalize(stored, "Андрій_Їжак.py")
    text = f"*файл {unicodedata.normalize(written, 'Андрій_Їжак.py')}:3*"
    replacer = name_replacer({old: "submission.py"})
    assert replacer.text(text) == ("*файл submission.py:3*", 1)


def test_a_decomposed_letter_before_the_name_is_a_letter() -> None:
    text = unicodedata.normalize("NFD", "мійa.py")
    assert name_replacer(_REPLACE).text(text) == (text, 0)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Markdown emphasis with underscores, around the name or a phrase.
        ("_Їжак.py_", "_submission.py_"),
        ("__Їжак.py__.", "__submission.py__."),
        ("_Їжак.py:12 and on_", "_submission.py:12 and on_"),
        ("_the file Їжак.py_", "_the file submission.py_"),
        (r"\_Їжак.py\_", r"\_submission.py\_"),
        ("run ./Їжак.py now", "run ./submission.py now"),
        # Raw JSON text: whole, cut off, inside a fence, JSON within JSON.
        (r'{"a": "see:\nЇжак.py"}', r'{"a": "see:\nsubmission.py"}'),
        (r'{"a": "\tЇжак.py', r'{"a": "\tsubmission.py'),
        (json.dumps({"f": "Їжак.py:1"}), '{"f": "submission.py:1"}'),
        (json.dumps("«Їжак.py»").upper().replace("PY", "py").replace(r"\U", r"\u"),
         r'"\u00ABsubmission.py\u00BB"'),
        (json.dumps(json.dumps({"f": "a\nЇжак.py"})),
         json.dumps(json.dumps({"f": "a\nsubmission.py"}))),
    ],
)  # fmt: skip
def test_the_name_is_found_in_common_text_forms(before: str, after: str) -> None:
    replacer = name_replacer({"Їжак.py": "submission.py"})
    assert replacer.text(before) == (after, 1)


@pytest.mark.parametrize(
    "text",
    [
        "_a.py is a private module",
        "../a.py",
        "src/./a.py",
        r'{"path": "src\/a.py"}',
        r'{"path": "src\\a.py"}',
        json.dumps("йa.py"),
        json.dumps("a.pyй"),
        r"a.py\_old",
        "a.py_old",
    ],
)
def test_a_longer_name_or_a_path_is_still_not_the_file(text: str) -> None:
    assert name_replacer(_REPLACE).text(text) == (text, 0)


def test_a_long_line_of_unclosed_emphasis_takes_no_quadratic_time() -> None:
    """20 000 names on one line took 26 s when each looked to the line's end."""
    text = "_a.py x " * 20_000
    started = time.perf_counter()
    assert name_replacer(_REPLACE).text(text) == (text, 0)
    assert time.perf_counter() - started < 5


def test_long_text_full_of_escapes_does_not_break_the_replacer() -> None:
    text = "\\u005c" + "u005c" * 5000 + "\\" * 5000 + " a.py"
    assert name_replacer(_REPLACE).text(text)[0].endswith(" submission.py")


def test_json_keys_and_values_are_rewritten_and_counted() -> None:
    value = {
        "Ivanenko_dz3.py": {"lines": [1, 2]},
        "remarks": [{"position": {"value": "a.py:1"}}, None, 3, True],
    }
    assert name_replacer(_REPLACE).value(value) == (
        {
            "submission.py": {"lines": [1, 2]},
            "remarks": [{"position": {"value": "submission.py:1"}}, None, 3, True],
        },
        2,
    )


def test_nothing_to_replace_finds_nothing() -> None:
    assert name_replacer({"submission.py": "submission.py"}).text("submission.py") == (
        "submission.py",
        0,
    )


class _FakeSession:
    """In-memory AsyncSession stand-in recording compiled UPDATE statements."""

    def __init__(self, rowcount: int = 1) -> None:
        self._rowcount = rowcount
        self.updates: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, stmt: Any) -> SimpleNamespace:
        self.updates.append((stmt.table.name, dict(stmt.compile().params)))
        return SimpleNamespace(rowcount=self._rowcount)


async def test_replace_names_rewrites_plain_text_remark_place_and_json_string() -> None:
    replacer = name_replacer({"Ivanenko_dz3.py": "submission.py"})
    target = next(t for t in _NAME_TARGETS if t.model is SubmissionCriterionVerdict)
    row_id = uuid.uuid4()
    change = _name_change(
        target,
        (
            row_id,
            "Review of Ivanenko_dz3.py completed.",
            '{"quote_file": "Ivanenko_dz3.py"}',
            "Ivanenko_dz3.py:12",
        ),
        replacer,
    )
    assert change is not None

    session = _FakeSession()
    await _replace_names(cast(AsyncSession, session), [change])

    assert session.updates == [
        (
            "submission_criterion_verdicts",
            {
                "quote_file": "Review of submission.py completed.",
                "quote": '{"quote_file": "submission.py"}',
                "missing": "submission.py:12",
                "id_1": row_id,
            },
        )
    ]


@pytest.mark.parametrize("text", ["my_Ivanenko_dz3.py_old", "src/Ivanenko_dz3.py"])
async def test_replace_names_ignores_word_parts_and_archive_paths(text: str) -> None:
    replacer = name_replacer({"Ivanenko_dz3.py": "submission.py"})
    rewritten, found = replacer.text(text)
    assert (rewritten, found) == (text, 0)
    assert rewritten is text

    target = next(t for t in _NAME_TARGETS if t.model is SubmissionCriterionVerdict)
    assert _name_change(target, (uuid.uuid4(), text, None, None), replacer) is None

    session = _FakeSession()
    await _replace_names(cast(AsyncSession, session), [])
    assert session.updates == []


async def test_replace_names_replaces_multiple_and_keeps_clean_text() -> None:
    replacer = name_replacer({"Ivanenko_dz3.py": "submission.py"})
    clean = "No student file name is mentioned here."
    clean_out, clean_found = replacer.text(clean)
    assert clean_found == 0
    assert clean_out is clean

    target = next(t for t in _NAME_TARGETS if t.model is SubmissionCriterionVerdict)
    row_id = uuid.uuid4()
    change = _name_change(
        target,
        (row_id, "First Ivanenko_dz3.py, then Ivanenko_dz3.py:12.", clean, None),
        replacer,
    )
    assert change is not None
    assert change.occurrences == {"quote_file": 2}

    session = _FakeSession()
    await _replace_names(cast(AsyncSession, session), [change])

    assert session.updates == [
        (
            "submission_criterion_verdicts",
            {
                "quote_file": "First submission.py, then submission.py:12.",
                "id_1": row_id,
            },
        )
    ]


async def test_replace_names_refuses_when_row_disappeared() -> None:
    row_id = uuid.uuid4()
    change = _NameChange(
        SubmissionCriterionVerdict,
        row_id,
        {SubmissionCriterionVerdict.quote: "submission.py"},
        {"quote": 1},
    )
    session = _FakeSession(rowcount=0)
    with pytest.raises(DeletionRefusedError, match="changed under the run"):
        await _replace_names(cast(AsyncSession, session), [change])


# ── What the command prints when the database fails ──────────────────────


def test_a_database_error_prints_its_type_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _fail(*_: object) -> tuple[str, int]:
        raise IntegrityError(
            "UPDATE remark_comments SET body=%(body)s",
            {"body": "Ivanenko"},
            Exception("DETAIL: Failing row contains (Ivanenko)"),
        )

    monkeypatch.setattr(student_admin, "run", _fail)
    argv = ["finish-storage", "--tenant", "t", "--actor", "x"]
    assert student_admin.main([*argv, "--student", str(uuid.uuid4())]) == 4
    out, err = capsys.readouterr()
    assert (out, "Ivanenko" in err, "IntegrityError" in err) == ("", False, True)


async def test_the_commands_engine_hides_statement_parameters() -> None:
    async with student_admin._infrastructure(with_redis=False) as (factory, _, _):
        assert factory.kw["bind"].sync_engine.hide_parameters is True


def test_a_report_that_cannot_be_printed_after_the_commit_is_code_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``delete ... | head``: the pipe is closed, the student is deleted."""

    async def _run(_: object, progress: RunProgress) -> tuple[str, int]:
        progress.committed = True
        return "deleted", 0

    def _closed(_: str) -> int:
        raise BrokenPipeError

    monkeypatch.setattr(student_admin, "run", _run)
    monkeypatch.setattr(student_admin.sys.stdout, "write", _closed)
    argv = ["finish-storage", "--tenant", "t", "--actor", "x"]
    assert student_admin.main([*argv, "--student", str(uuid.uuid4())]) == 3
    assert "the student IS deleted" in capsys.readouterr().err


# ── The submission's own folder ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "folder"),
    [
        ("homework/t/s/upload.py", "homework/t/s/"),
        ("homework/t/s/a/b.py", "homework/t/s/"),
        # Not a submission's folder: what lies beside such a key is others'.
        ("homework/b.py", None),
        ("homework/t/b.py", None),
        ("courses/t/s/b.py", None),
    ],
)
def test_only_a_submissions_own_folder_is_cleaned(key: str, folder: str | None) -> None:
    assert submission_folder(key) == folder
