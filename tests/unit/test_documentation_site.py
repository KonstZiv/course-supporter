"""The documentation site names every code of a test written in the system (task 07c).

A reader acts on a refusal by its code: the errors page lists it, and its link
leads to the code's own section on the authors' API page. Until commit B6 of task
07c nothing read these pages — a code dropped from the errors page left every
test green. The codes are the set the README lock reads
(:func:`tests._helpers.written_test_codes.written_test_codes`), so a new one
reaches both locks. Only the Markdown is read — no build, no database — so this
lock runs wherever the tests run, CI included.

The refusals of a student's reply to a remark (task 12a, K3) are held the same
way, by their lower-case codes: the errors page lists each with a row that
leads to its anchor on the API page.

The two refusals of a student's comment (hotfix 6) are held the same way: the
errors page lists them, and the API page — where a school's platform reads
about the comment — has a section for each. So are the refusals of the
criteria routes (task 08): the errors page lists each with a row that leads to
its anchor on the authors' API page.

Task 09b adds two. The authors' API page names every state of a reading without a
list and every reason code, and quotes every sentence the reading carries word
for word: the texts were approved as they stand in the code, and a page that
retold them would drift unseen. The errors page lists the reason a text task's
review fails with, ``review_parts_missing``, with a row.

The two refusals of a submission by its price (Б-2, 30.12) are held as the
replies' are, on the pages of both languages, with the form field the refused
client answers with.

That each link finds its anchor is the site build's to prove: ``mkdocs build
--strict`` fails on a link to an anchor a page does not have
(``validation.links.anchors`` in ``mkdocs.yml``).
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

import pytest
import yaml

# ``homework.submission_core`` imports ``api.upload_validation``, and
# ``api/__init__`` eagerly imports the FastAPI app -- so importing the door
# module first hits a pre-existing circular import (``test_policies.py``).
import course_supporter.api  # noqa: F401
from course_supporter.billing.quotes import INSUFFICIENT_UNITS, PRICE_CHANGED
from course_supporter.homework.criteria_edit_service import (
    AWAITING_FIRST_SUBMISSION_MESSAGE,
    COMPOSING_MESSAGE,
    NOT_COMPOSED_MESSAGES,
    CriteriaReasonCode,
    CriteriaRefusalCode,
    CriteriaStatus,
)
from course_supporter.homework.reply_core import ReplyRefusal
from course_supporter.homework.submission_core import (
    STUDENT_NOTE_REJECTED,
    STUDENT_NOTE_TOO_LONG,
)
from course_supporter.homework.text_result import REVIEW_PARTS_MISSING
from tests._helpers.written_test_codes import written_test_codes

_PAGES = pathlib.Path(__file__).parents[2] / "docs" / "uk"
_ERRORS = _PAGES / "errors" / "index.md"
_AUTHORS_API = _PAGES / "authors" / "api.md"
_API = _PAGES / "api" / "index.md"

# The first cell of a table row: the code, linked or as it is.
_ROW_CODE = re.compile(r"^\| \[?`([A-Z][A-Z0-9_]+)`", re.MULTILINE)
# The first cell of a row whose code is a lower-case reason of the webhook's
# ``failed`` event, linked or as it is.
_ROW_REASON = re.compile(r"^\| \[?`([a-z][a-z0-9_]+)`", re.MULTILINE)
# The first cell of a row whose code links to its own anchor on the authors'
# API page. ``TASK_NOT_READY`` also has an unlinked row among the answer-key codes,
# which :data:`_ROW_CODE` would count for the criteria routes too.
_ROW_LINKED_TO_AUTHORS_API = re.compile(
    r"^\| \[`([A-Z][A-Z0-9_]+)`\]\(\.\./authors/api\.md#\1\)", re.MULTILINE
)
# A row whose lower-case code links to its own anchor on the API page.
_ROW_LINKED_TO_API = re.compile(
    r"^\| \[`([a-z][a-z0-9_]+)`\]\(\.\./api/index\.md#\1\)", re.MULTILINE
)
# A lower-case anchor at the end of a heading (the codes of a reply).
_LOWER_ANCHOR = re.compile(r"\{#([a-z][a-z0-9_]+)\}[ \t]*$", re.MULTILINE)
# An anchor the page declares (attr_list): at the end of a heading, or of a
# table cell. Anywhere else the braces are text, not an anchor.
_ANCHOR = re.compile(r"\{#([A-Z][A-Z0-9_]+)\}(?=[ \t]*(?:\||$))", re.MULTILINE)


def _front_matter(text: str) -> dict[str, Any]:
    """The YAML between a page's two opening ``---`` lines."""
    _, block, _ = text.split("---\n", 2)
    loaded = yaml.safe_load(block)
    assert isinstance(loaded, dict), "the page opens with its front matter"
    return loaded


class TestTheSiteNamesEveryCodeOfAWrittenTest:
    def test_the_errors_page_lists_every_code(self) -> None:
        listed = _front_matter(_ERRORS.read_text(encoding="utf-8"))["error_codes"]

        assert listed, "the page lists some codes"
        missing = sorted(written_test_codes() - set(listed))
        assert not missing, f"not in error_codes: {missing}"

    def test_the_errors_page_has_a_row_for_every_code(self) -> None:
        rows = set(_ROW_CODE.findall(_ERRORS.read_text(encoding="utf-8")))

        assert rows, "the page has rows of codes"
        missing = sorted(written_test_codes() - rows)
        assert not missing, f"no row on the errors page: {missing}"

    def test_the_authors_api_page_has_an_anchor_for_every_code(self) -> None:
        anchors = set(_ANCHOR.findall(_AUTHORS_API.read_text(encoding="utf-8")))

        assert anchors, "the page declares some anchors"
        missing = sorted(written_test_codes() - anchors)
        assert not missing, f"no anchor on the authors' API page: {missing}"


class TestTheSiteNamesTheCodesOfAStudentsComment:
    _CODES = frozenset({STUDENT_NOTE_TOO_LONG, STUDENT_NOTE_REJECTED})

    def test_the_errors_page_lists_them_with_a_row_each(self) -> None:
        text = _ERRORS.read_text(encoding="utf-8")

        missing = self._CODES - set(_front_matter(text)["error_codes"])
        assert not missing, f"not in error_codes: {sorted(missing)}"
        missing = self._CODES - set(_ROW_CODE.findall(text))
        assert not missing, f"no row on the errors page: {sorted(missing)}"

    def test_the_api_page_has_an_anchor_for_each(self) -> None:
        anchors = set(_ANCHOR.findall(_API.read_text(encoding="utf-8")))

        missing = self._CODES - anchors
        assert not missing, f"no anchor on the API page: {sorted(missing)}"


class TestTheSiteNamesEveryCodeOfTheCriteriaRoutes:
    _CODES = frozenset(code.value for code in CriteriaRefusalCode)

    def test_the_errors_page_lists_them_with_a_linked_row_each(self) -> None:
        text = _ERRORS.read_text(encoding="utf-8")

        assert self._CODES, "the vocabulary under test is not empty"
        missing = self._CODES - set(_front_matter(text)["error_codes"])
        assert not missing, f"not in error_codes: {sorted(missing)}"
        missing = self._CODES - set(_ROW_LINKED_TO_AUTHORS_API.findall(text))
        assert not missing, f"no linked row on the errors page: {sorted(missing)}"

    def test_the_authors_api_page_has_an_anchor_for_each(self) -> None:
        anchors = set(_ANCHOR.findall(_AUTHORS_API.read_text(encoding="utf-8")))

        missing = self._CODES - anchors
        assert not missing, f"no anchor on the authors' API page: {sorted(missing)}"


class TestTheSiteSaysWhyATaskHasNoList:
    def test_the_authors_api_page_names_every_state_and_reason(self) -> None:
        text = _AUTHORS_API.read_text(encoding="utf-8")
        codes = {status.value for status in CriteriaStatus} | {
            reason.value for reason in CriteriaReasonCode
        }

        assert codes, "the vocabulary under test is not empty"
        missing = sorted(code for code in codes if f"`{code}`" not in text)
        assert not missing, f"not on the authors' API page: {missing}"

    def test_the_authors_api_page_gives_each_sentence_word_for_word(self) -> None:
        text = _AUTHORS_API.read_text(encoding="utf-8")
        # Each advice in the row of its own reason: a page that kept every
        # sentence but under the wrong code would mislead as surely as one
        # that retold them.
        rows = [
            f"| `{reason.value}` | {NOT_COMPOSED_MESSAGES[reason]} |"
            for reason in CriteriaReasonCode
        ]
        quotes = [f"> {AWAITING_FIRST_SUBMISSION_MESSAGE}", f"> {COMPOSING_MESSAGE}"]

        assert rows, "there are reasons to advise on"
        missing = [line[:60] for line in (*rows, *quotes) if line not in text]
        assert not missing, f"not word for word on the authors' API page: {missing}"


class TestTheSiteNamesTheFailureOfATextTasksReview:
    def test_the_errors_page_lists_it_with_a_row(self) -> None:
        text = _ERRORS.read_text(encoding="utf-8")
        rows = set(_ROW_REASON.findall(text))

        assert REVIEW_PARTS_MISSING in _front_matter(text)["error_codes"]
        assert rows, "the page has rows of lower-case reasons"
        assert REVIEW_PARTS_MISSING in rows, f"no row on the errors page: {rows}"


class TestTheSiteNamesEveryCodeOfAReply:
    _CODES = frozenset(code.value for code in ReplyRefusal)

    def test_the_errors_page_lists_them_with_a_linked_row_each(self) -> None:
        text = _ERRORS.read_text(encoding="utf-8")

        assert len(self._CODES) == 7, "the vocabulary under test is the whole one"
        missing = self._CODES - set(_front_matter(text)["error_codes"])
        assert not missing, f"not in error_codes: {sorted(missing)}"
        missing = self._CODES - set(_ROW_LINKED_TO_API.findall(text))
        assert not missing, f"no linked row on the errors page: {sorted(missing)}"

    def test_the_api_page_has_an_anchor_for_each(self) -> None:
        anchors = set(_LOWER_ANCHOR.findall(_API.read_text(encoding="utf-8")))

        missing = self._CODES - anchors
        assert not missing, f"no anchor on the API page: {sorted(missing)}"


class TestTheSiteNamesTheRefusalsOfAPrice:
    _CODES = frozenset({INSUFFICIENT_UNITS, PRICE_CHANGED})

    @pytest.mark.parametrize("language", ["uk", "en"])
    def test_both_pages_name_them_and_the_field(self, language: str) -> None:
        pages = _PAGES.parent / language
        errors = (pages / "errors" / "index.md").read_text(encoding="utf-8")
        api = (pages / "api" / "index.md").read_text(encoding="utf-8")

        assert set(_front_matter(errors)["error_codes"]) >= self._CODES
        assert set(_ROW_LINKED_TO_API.findall(errors)) >= self._CODES
        assert set(_LOWER_ANCHOR.findall(api)) >= self._CODES
        assert "`shown_price_units`" in api
        assert "`shown_price_units`" in errors
