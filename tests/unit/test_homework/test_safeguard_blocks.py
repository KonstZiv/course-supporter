"""The resubmission safeguard by the blocks of the work (task 13b, step 2).

The operator's rule of 2026-12-05: an item's earlier "met" holds only while no
block of the work the item depends on has changed since the submission where
the model itself said "met" — its ORIGIN. Changed — the model judges the item
anew, and its answer stands. An item of one place (``scope`` ``place``)
depends on the block that held the origin's quote; an item of the whole work
(``work``) — and one without the mark — on every block.

Pure: the origin's row and its work are given as the stage reads them
(``SubmissionVerdictRepository.origin_verdicts``, the earlier work's door).
The scenario of 2026-12-04 first, then each kind the brief names.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

from tests._helpers.safeguard_origins import Origin, origin_of, unreadable

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    SafeguardDecline,
    VerdictValue,
)
from course_supporter.homework import criteria_evaluation
from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.criteria_verdicts import (
    SafeguardOrigin,
    SubmittedWork,
    WorkFile,
    read_answer,
    settle_verdicts,
)
from course_supporter.homework.work_blocks import change_lines, compare
from course_supporter.storage.submission_verdict_repository import VerdictRecord

MET = VerdictValue.MET
NOT_MET = VerdictValue.NOT_MET

_LIST_ID = uuid.UUID("01999999-0000-7000-8000-0000000013b2")
_ORIGIN = uuid.UUID("01999999-0000-7000-8000-0000000000a1")
_LATEST = uuid.UUID("01999999-0000-7000-8000-0000000000a2")


def _criterion(cid: str, scope: str | None) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}",
            "evidence": f"What shows {cid}",
            "weight": "must",
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [],
            **({"scope": scope} if scope is not None else {}),
        }
    )


def _list(**scopes: str | None) -> CriteriaInForce:
    return CriteriaInForce(
        criteria=tuple(_criterion(cid, scope) for cid, scope in scopes.items()),
        layer=CriteriaLayer.MODEL,
        source_id=_LIST_ID,
    )


@dataclass(frozen=True)
class _Latest:
    """The latest earlier verdict (``previous_verdicts``): "met"."""

    quote: str
    submission_id: uuid.UUID = _LATEST
    criteria_layer: str = "model"
    criteria_source_id: uuid.UUID = _LIST_ID
    verdict: str = "met"


def _row(quote: str) -> Origin:
    return Origin(
        submission_id=_ORIGIN,
        criteria_layer="model",
        criteria_source_id=_LIST_ID,
        quote=quote,
    )


def _work(*files: tuple[str, str] | tuple[str, str, bool]) -> SubmittedWork:
    """A work of ``(name, text)`` files, ``(name, text, has_lines)`` for one
    without lines."""
    return SubmittedWork(
        [WorkFile(f[0], f[1], f[2] if len(f) > 2 else True) for f in files]
    )


def _settle(
    criteria: CriteriaInForce,
    work: SubmittedWork,
    *,
    origins: dict[str, SafeguardOrigin],
    said: dict[str, str] | None = None,
) -> dict[str, VerdictRecord]:
    """Settle the model's "not met" on every item, each with an earlier "met"
    (the origin's quote) and the given origin."""
    ids = [c.id for c in criteria.criteria]
    answer = read_answer(
        json.dumps(
            {
                "verdicts": [
                    {
                        "id": cid,
                        "verdict": "not_met",
                        "quote": None,
                        "missing": (said or {}).get(cid, "Не знайдено."),
                    }
                    for cid in ids
                ]
            }
        ),
        ids,
    )
    earlier = {
        cid: _Latest(quote=origin.verdict.quote or "")
        for cid, origin in origins.items()
    }
    records = settle_verdicts(
        criteria, answer, None, work=work, earlier=earlier, origins=origins
    )
    return {record.item_id: record for record in records}


def _origin(then: SubmittedWork, quote: str) -> SafeguardOrigin:
    return origin_of(_row(quote), then)


def _kept(record: VerdictRecord) -> bool:
    return record.verdict is MET and record.safeguard_submission_id == _ORIGIN


def _declined(record: VerdictRecord, reason: SafeguardDecline) -> bool:
    return (
        record.verdict is NOT_MET
        and record.model_verdict is NOT_MET
        and record.safeguard_submission_id is None
        and record.safeguard_declined is reason
    )


# ── The scenario of 2026-12-04 ──

_TASK = (
    "## Задача {n}\n"
    "Умова {n}.\n"
    "### Розв'язок\n"
    "x{n} = {n} * {n}\n"
    "### Тести\n"
    "assert x{n} == {sq}\n"
)


def _homework(*numbers: int, without_tests: tuple[int, ...] = ()) -> str:
    text = "# Домашня робота\n"
    for n in numbers:
        task = _TASK.format(n=n, sq=n * n)
        if n in without_tests:
            task = task.split("### Тести\n", 1)[0]
        text += task
    return text


_THREE = _work(("hw.md", _homework(1, 2, 3)))
_TWO = _work(("hw.md", _homework(1, 2)))

# c1 "exactly three tasks" and c2 "each of the three tasks has a Tests
# section" are of the whole work; c3 "task 1 computes its square" of a place.
_SCENARIO = _list(c1="work", c2="work", c3="place")
_SCENARIO_QUOTES = {
    "c1": "## Задача 3",
    "c2": "assert x3 == 9",
    "c3": "x1 = 1 * 1",
}


class TestTheScenarioOf20261204:
    """Three tasks with sections, then two: the model's "no" on the items of
    the whole work stands; the item of a place in the task left as it was
    is kept."""

    def _settled(self) -> dict[str, VerdictRecord]:
        origins = {
            cid: _origin(_THREE, quote) for cid, quote in _SCENARIO_QUOTES.items()
        }
        assert all(o.verdict.quote_file == "hw.md" for o in origins.values())
        return _settle(_SCENARIO, _TWO, origins=origins)

    def test_exactly_three_tasks_the_models_no_stands(self) -> None:
        assert _declined(self._settled()["c1"], SafeguardDecline.WORK_CHANGED)

    def test_a_section_in_each_of_three_tasks_the_models_no_stands(self) -> None:
        assert _declined(self._settled()["c2"], SafeguardDecline.WORK_CHANGED)

    def test_the_item_of_a_place_in_the_unchanged_task_is_kept(self) -> None:
        c3 = self._settled()["c3"]
        assert _kept(c3)
        assert c3.model_verdict is NOT_MET
        assert (c3.quote, c3.quote_file, c3.quote_lines) == (
            "x1 = 1 * 1",
            "hw.md",
            (5, 5),
        )

    def test_a_quote_still_in_the_work_no_longer_keeps_an_item_of_the_work(
        self,
    ) -> None:
        """Before step 2 an earlier quote still in the work was enough to keep
        the "met": both quotes below stand in task 1, which did not change.
        Now the whole work is compared, and the task removed is a change."""
        quotes = {"c1": "## Задача 1", "c2": "assert x1 == 1"}
        assert all(_TWO.find(quote) is not None for quote in quotes.values())
        origins = {cid: _origin(_THREE, quote) for cid, quote in quotes.items()}

        settled = _settle(_list(c1="work", c2="work"), _TWO, origins=origins)

        assert _declined(settled["c1"], SafeguardDecline.WORK_CHANGED)
        assert _declined(settled["c2"], SafeguardDecline.WORK_CHANGED)


# ── Each kind of the brief ──


class TestOfTheWholeWork:
    def test_a_fourth_task_added_without_its_section(self) -> None:
        then = _work(("hw.md", _homework(1, 2, 3)))
        now = _work(("hw.md", _homework(1, 2, 3, 4, without_tests=(4,))))
        quote = "assert x1 == 1"
        assert now.find(quote) is not None, "the quote is still in the work"

        c2 = _settle(_list(c2="work"), now, origins={"c2": _origin(then, quote)})["c2"]

        assert _declined(c2, SafeguardDecline.WORK_CHANGED)

    def test_an_absence_broken_in_another_block(self) -> None:
        """ "No global state": met on a function; a global added elsewhere."""
        then = _work(("main.py", "def total(xs):\n    return sum(xs)\n"))
        now = _work(("main.py", "CACHE = {}\n\n\ndef total(xs):\n    return sum(xs)\n"))
        quote = "return sum(xs)"

        c1 = _settle(_list(c1="work"), now, origins={"c1": _origin(then, quote)})["c1"]

        assert _declined(c1, SafeguardDecline.WORK_CHANGED)

    def test_reformatting_keeps_it(self) -> None:
        then = _work(("main.py", "def total(xs):\n    return sum(xs)\n"))
        now = _work(("main.py", "def total(xs):\r\n        return sum( xs )\r\n\r\n"))

        c1 = _settle(
            _list(c1="work"), now, origins={"c1": _origin(then, "return sum(xs)")}
        )["c1"]

        assert _kept(c1)
        assert c1.quote_lines == (2, 2)

    def test_an_item_without_the_mark_is_of_the_whole_work(self) -> None:
        then = _work(
            ("main.py", "def a():\n    return 1\n\n\ndef b():\n    return 2\n")
        )
        now = _work(("main.py", "def a():\n    return 1\n\n\ndef b():\n    return 3\n"))
        origins = {"c1": _origin(then, "return 1")}

        unmarked = _settle(_list(c1=None), now, origins=origins)["c1"]
        place = _settle(_list(c1="place"), now, origins=origins)["c1"]

        assert _declined(unmarked, SafeguardDecline.WORK_CHANGED)
        assert _kept(place)


_SOLVE = "def solve(n):\n    total = n * 2\n    return total\n"
_HELPER = "\n\ndef helper(data):\n    return len(data)\n"


class TestOfOnePlace:
    def test_a_function_body_changed_with_its_header_alive(self) -> None:
        then = _work(("main.py", _SOLVE + _HELPER))
        now = _work(("main.py", _SOLVE.replace("n * 2", "n * 3") + _HELPER))
        assert now.find("def solve(n):") is not None

        c1 = _settle(
            _list(c1="place"), now, origins={"c1": _origin(then, "def solve(n):")}
        )["c1"]

        assert _declined(c1, SafeguardDecline.BLOCK_CHANGED)

    def test_a_line_put_into_a_comment_in_the_same_block(self) -> None:
        then = _work(("main.py", _SOLVE + _HELPER))
        commented = _SOLVE.replace("    return total", "    # return total")
        now = _work(("main.py", commented + _HELPER))
        assert now.find("return total") is not None, "the search still finds it"

        c1 = _settle(
            _list(c1="place"), now, origins={"c1": _origin(then, "return total")}
        )["c1"]

        assert _declined(c1, SafeguardDecline.BLOCK_CHANGED)

    def test_the_quote_repeated_in_another_block_while_its_own_changed(self) -> None:
        line = "    result = compute(data)\n"
        then = _work(("main.py", "def a(data):\n" + line + "    return result\n"))
        now = _work(
            (
                "main.py",
                "def a(data):\n    return None\n\n\ndef b(data):\n"
                + line
                + "    return result\n",
            )
        )
        assert now.find("result = compute(data)") is not None

        c1 = _settle(
            _list(c1="place"),
            now,
            origins={"c1": _origin(then, "result = compute(data)")},
        )["c1"]

        assert _declined(c1, SafeguardDecline.BLOCK_CHANGED)

    def test_reformatting_keeps_it(self) -> None:
        then = _work(("main.py", _SOLVE + _HELPER))
        now = _work(("main.py", ("\n" + _SOLVE + _HELPER).replace("\n", "\r\n")))

        c1 = _settle(
            _list(c1="place"), now, origins={"c1": _origin(then, "return total")}
        )["c1"]

        assert _kept(c1)
        assert c1.quote_lines == (4, 4), "placed where it stands now"

    def test_the_block_moved_within_the_file_keeps_it(self) -> None:
        then = _work(("main.py", _SOLVE + _HELPER))
        now = _work(("main.py", _HELPER.lstrip("\n") + "\n\n" + _SOLVE))

        c1 = _settle(
            _list(c1="place"), now, origins={"c1": _origin(then, "return total")}
        )["c1"]

        assert _kept(c1)
        assert c1.quote_lines == (7, 7)

    def test_the_origin_block_is_found_by_its_lines_not_by_the_quote(self) -> None:
        """The quote stands in two blocks of the origin's work; its row names
        the second. The first changed, the second did not: kept — the block
        is read from the row's lines, never searched for."""
        line = "    return value\n"
        then = _work(("m.py", "def a(value):\n" + line + "\n\ndef b(value):\n" + line))
        now = _work(("m.py", "def a(value):\n    return 0\n\n\ndef b(value):\n" + line))
        row = Origin(
            submission_id=_ORIGIN,
            criteria_layer="model",
            criteria_source_id=_LIST_ID,
            quote="return value",
            quote_file="m.py",
            quote_line_start=6,
            quote_line_end=6,
        )
        origin = SafeguardOrigin(verdict=row, work=then.blocks)

        c1 = _settle(_list(c1="place"), now, origins={"c1": origin})["c1"]

        assert _kept(c1)
        assert c1.quote_lines == (6, 6)


class TestFilesAndProjects:
    def test_a_document_without_lines_is_one_block(self) -> None:
        essay = "Вступ.\nОсновна думка про рекурсію.\nВисновок.\n"
        then = _work(("essay.docx", essay, False))
        same = _work(("essay.docx", essay.replace("\n", " \n"), False))
        other = _work(("essay.docx", essay.replace("Вступ.", "Вступ змінено."), False))
        origins = {"c1": _origin(then, "Основна думка про рекурсію.")}
        assert origins["c1"].verdict.quote_line_start is None

        assert _kept(_settle(_list(c1="place"), same, origins=origins)["c1"])
        assert _declined(
            _settle(_list(c1="place"), other, origins=origins)["c1"],
            SafeguardDecline.BLOCK_CHANGED,
        )

    def test_a_change_in_another_file_of_a_project(self) -> None:
        a = ("a.py", "def f():\n    return 'a'\n")
        then = _work(a, ("b.py", "def g():\n    return 'b'\n"))
        now = _work(a, ("b.py", "def g():\n    return 'B'\n"))
        origins = {"c1": _origin(then, "return 'a'")}

        assert _kept(_settle(_list(c1="place"), now, origins=origins)["c1"])
        assert _declined(
            _settle(_list(c1="work"), now, origins=origins)["c1"],
            SafeguardDecline.WORK_CHANGED,
        )


class TestTheOrigin:
    _THEN = _work(("main.py", _SOLVE))

    def test_no_origin_keeps_nothing(self) -> None:
        answer = read_answer(
            json.dumps(
                {
                    "verdicts": [
                        {
                            "id": "c1",
                            "verdict": "not_met",
                            "quote": None,
                            "missing": "Ні.",
                        }
                    ]
                }
            ),
            ["c1"],
        )
        [c1] = settle_verdicts(
            _list(c1="place"),
            answer,
            None,
            work=self._THEN,
            earlier={"c1": _Latest(quote="return total")},
        )
        assert _declined(c1, SafeguardDecline.NO_ORIGIN)

    def test_an_unreadable_origin_work_keeps_nothing(self) -> None:
        origin = unreadable(_row("return total"), self._THEN)
        c1 = _settle(_list(c1="place"), self._THEN, origins={"c1": origin})["c1"]
        assert _declined(c1, SafeguardDecline.ORIGIN_UNREADABLE)

    def test_an_origin_quote_without_a_place_keeps_nothing(self) -> None:
        origin = SafeguardOrigin(verdict=_row("return total"), work=self._THEN.blocks)
        c1 = _settle(_list(c1="place"), self._THEN, origins={"c1": origin})["c1"]
        assert _declined(c1, SafeguardDecline.ORIGIN_UNREADABLE)

    def test_the_origin_is_named_not_the_latest_submission(self) -> None:
        c1 = _settle(
            _list(c1="place"),
            self._THEN,
            origins={"c1": _origin(self._THEN, "return total")},
        )["c1"]
        assert c1.safeguard_submission_id == _ORIGIN != _LATEST

    def test_an_origin_of_another_list_keeps_nothing(self) -> None:
        row = Origin(
            submission_id=_ORIGIN,
            criteria_layer="model",
            criteria_source_id=uuid.uuid4(),
            quote="return total",
            quote_file="main.py",
            quote_line_start=3,
            quote_line_end=3,
        )
        origin = SafeguardOrigin(verdict=row, work=self._THEN.blocks)
        c1 = _settle(_list(c1="place"), self._THEN, origins={"c1": origin})["c1"]
        assert _declined(c1, SafeguardDecline.NO_ORIGIN)

    def test_without_an_earlier_met_nothing_is_said(self) -> None:
        answer = read_answer(
            json.dumps(
                {
                    "verdicts": [
                        {
                            "id": "c1",
                            "verdict": "not_met",
                            "quote": None,
                            "missing": "Ні.",
                        }
                    ]
                }
            ),
            ["c1"],
        )
        [c1] = settle_verdicts(
            _list(c1="place"), answer, None, work=self._THEN, earlier={}
        )
        assert (c1.verdict, c1.safeguard_declined) == (NOT_MET, None)


class _Log:
    """A logger that keeps what it was told."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def info(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


@dataclass(frozen=True)
class _First:
    provider: str = "p"
    model: str = "m"


class TestTheLogLine:
    """Every earlier "met" not kept is logged with its reason, and whether
    the item had no mark (read as the whole work)."""

    def test_each_decline_says_its_reason_and_the_missing_mark(self) -> None:
        then = _work(("main.py", _SOLVE + _HELPER))
        now = _work(("main.py", _SOLVE.replace("n * 2", "n * 3") + _HELPER))
        criteria = _list(c1="place", c2=None, c3="work")
        origins = {
            "c1": _origin(then, "def solve(n):"),
            "c2": _origin(then, "return len(data)"),
            "c3": unreadable(_row("return total"), then),
        }
        records = tuple(_settle(criteria, now, origins=origins).values())
        log = _Log()

        criteria_evaluation._log_settled(
            log,
            records,
            _First(),
            listed=criteria,
            origins=origins,
        )

        declined = [
            f for e, f in log.events if e == "criteria_evaluation_safeguard_declined"
        ]
        assert declined == [
            {
                "item_id": "c1",
                "reason": "block_changed",
                "scope": "place",
                "unscoped": False,
                "place_read_as_work": False,
                "origin_submission_id": str(_ORIGIN),
            },
            {
                "item_id": "c2",
                "reason": "work_changed",
                "scope": None,
                "unscoped": True,
                "place_read_as_work": False,
                "origin_submission_id": str(_ORIGIN),
            },
            {
                "item_id": "c3",
                "reason": "origin_unreadable",
                "scope": "work",
                "unscoped": False,
                "place_read_as_work": False,
                "origin_submission_id": str(_ORIGIN),
            },
        ]

    def test_the_four_reasons_are_the_operators_words(self) -> None:
        assert {reason.value for reason in SafeguardDecline} == {
            "no_origin",
            "origin_unreadable",
            "block_changed",
            "work_changed",
        }


# ── The same file under another name (addendum 4, 2026-12-07) ──

_TASKS = _work(("tasks.md", _homework(1, 2, 3)))
_RENAMED = _work(("tasks-wrong.md", _homework(1, 2)))
_SOLUTION = ("main.py", "def solve(n):\n    return n * n\n")


def _project(*files: tuple[str, str]) -> SubmittedWork:
    return _work(_SOLUTION, *files)


class TestTheSameFileUnderAnotherName:
    """The scenario of 2026-12-04 as it was handed in: ``tasks.md`` at 07:51,
    then ``tasks-wrong.md`` at 08:03 — the same single file, task 3 removed.
    A work of one file is the same file whatever its name; a project's files
    are matched by path, as before."""

    def test_the_list_of_changes_names_only_the_blocks_of_task_3(self) -> None:
        lines = change_lines(compare(_TASKS.blocks, _RENAMED.blocks))

        assert lines == (
            "removed: tasks-wrong.md :: Домашня робота :: Задача 3",
            "removed: tasks-wrong.md :: Домашня робота :: Задача 3 :: Розв'язок",
            "removed: tasks-wrong.md :: Домашня робота :: Задача 3 :: Тести",
        )

    def test_a_place_in_the_unchanged_task_1_is_kept(self) -> None:
        origins = {"c3": _origin(_TASKS, "x1 = 1 * 1")}
        assert origins["c3"].verdict.quote_file == "tasks.md"

        c3 = _settle(_list(c3="place"), _RENAMED, origins=origins)["c3"]

        assert _kept(c3)
        assert c3.model_verdict is NOT_MET
        assert (c3.quote_file, c3.quote_lines) == ("tasks-wrong.md", (5, 5))

    def test_an_item_of_the_whole_work_still_sees_task_3_gone(self) -> None:
        c1 = _settle(
            _list(c1="work"), _RENAMED, origins={"c1": _origin(_TASKS, "## Задача 3")}
        )["c1"]

        assert _declined(c1, SafeguardDecline.WORK_CHANGED)

    def test_a_rename_alone_is_no_change(self) -> None:
        same = _work(("tasks (1).md", _homework(1, 2, 3)))

        assert compare(_TASKS.blocks, same.blocks).removed == ()
        c1 = _settle(
            _list(c1="work"), same, origins={"c1": _origin(_TASKS, "## Задача 3")}
        )["c1"]
        assert _kept(c1)

    def test_a_project_matches_its_files_by_path(self) -> None:
        then = _project(("tasks.md", _homework(1, 2, 3)))
        now = _project(("tasks-wrong.md", _homework(1, 2)))

        changes = compare(then.blocks, now.blocks)
        c3 = _settle(
            _list(c3="place"), now, origins={"c3": _origin(then, "x1 = 1 * 1")}
        )["c3"]

        assert {key.file for key in changes.removed} == {"tasks.md"}
        assert len(changes.removed) == 10
        assert {key.file for key in changes.added} == {"tasks-wrong.md"}
        assert len(changes.added) == 7
        assert changes.changed == ()
        assert _declined(c3, SafeguardDecline.BLOCK_CHANGED)
