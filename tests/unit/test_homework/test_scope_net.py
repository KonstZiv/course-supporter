"""The safety net under a ``place`` mark (task 13b, step 2, addendum 3).

The marking of the stored lists on prod (2026-12-07) put ``place`` on items of
the whole work of the list ``02-hw-base`` — "each of the three tasks has a
section …" among them, the very case of 2026-12-04. With such a mark the rule
by blocks would keep the "met" again. So an item marked ``place`` whose text
has a sign of the whole work (``WHOLE_WORK_SIGNS``) is read as ``work``; the
log line of a declined "met" says when the net, not the mark, did it.

The net was widened, and made to pass «відповідає на питання» by, on 2026-12-25
(xm6): the honest examples are the locks of what it reads and what it does not.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from tests._helpers.safeguard_origins import Origin, origin_of

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    SafeguardDecline,
    VerdictValue,
)
from course_supporter.homework import criteria_evaluation
from course_supporter.homework.criteria_form import (
    WHOLE_WORK_SIGNS,
    Criterion,
    ItemScope,
    has_whole_work_sign,
    whole_work_sign,
)
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.criteria_verdicts import (
    SafeguardOrigin,
    SubmittedWork,
    WorkFile,
    item_scopes,
    judged_items,
    places_read_as_work,
    read_answer,
    settle_verdicts,
)
from course_supporter.storage.submission_verdict_repository import VerdictRecord

PLACE = ItemScope.PLACE
WORK = ItemScope.WORK

_LIST_ID = uuid.UUID("01999999-0000-7000-8000-0000000013b3")
_ORIGIN = uuid.UUID("01999999-0000-7000-8000-0000000000b1")

# The texts of 02-hw-base the operator named (addendum 3); the sections of
# c4's points and the endings after "…" are the test's.
_SECTIONS = ("Goal", "Context", "Steps", "Done when")
C4_POINTS = {
    f"c4.p{n}": f"У кожній із трьох задач присутня секція {section}."
    for n, section in enumerate(_SECTIONS, start=1)
}
C5 = (
    "Кожна секція кожної задачі заповнена змістовно: без порожніх заглушок "
    "на кшталт TODO."
)
C6 = "Кожен критерій у секції Done when кожної задачі можна перевірити."
C2 = "Робота містить рівно три окремі задачі."
C3_P1 = "Задача для побажання 1 стосується обчислення площі кола."


def _criterion(
    cid: str,
    text: str,
    scope: str | None = None,
    points: dict[str, tuple[str, str | None]] | None = None,
) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": text,
            "evidence": f"What shows {cid}",
            "weight": "must",
            "check_method": "mandatory_points" if points else "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [
                {"id": pid, "text": ptext, **({"scope": ps} if ps else {})}
                for pid, (ptext, ps) in (points or {}).items()
            ],
            **({"scope": scope} if scope is not None else {}),
        }
    )


def _hw_base(scopes: dict[str, str | None]) -> CriteriaInForce:
    """The items of 02-hw-base with the marks given, ``place`` by default."""
    return CriteriaInForce(
        criteria=(
            _criterion("c2", C2, scopes.get("c2", "work")),
            _criterion(
                "c3",
                "Кожна задача стосується одного з побажань.",
                points={"c3.p1": (C3_P1, scopes.get("c3.p1", "place"))},
            ),
            _criterion(
                "c4",
                "Задачі мають усі секції шаблону.",
                points={
                    pid: (text, scopes.get(pid, "place"))
                    for pid, text in C4_POINTS.items()
                },
            ),
            _criterion("c5", C5, scopes.get("c5", "place")),
            _criterion("c6", C6, scopes.get("c6", "place")),
        ),
        layer=CriteriaLayer.MODEL,
        source_id=_LIST_ID,
    )


_AS_MARKED_ON_PROD = _hw_base({})
"""The marks of 2026-12-07: c2 ``work``, every other item ``place``."""


class TestTheTextsOf02HwBase:
    def test_the_items_of_the_whole_work_marked_place_are_read_as_work(
        self,
    ) -> None:
        scopes = item_scopes(_AS_MARKED_ON_PROD.criteria)
        assert {item: scopes[item] for item in [*C4_POINTS, "c5", "c6"]} == {
            item: WORK for item in [*C4_POINTS, "c5", "c6"]
        }

    def test_the_count_marked_work_stays_work(self) -> None:
        assert item_scopes(_AS_MARKED_ON_PROD.criteria)["c2"] is WORK

    def test_the_item_of_one_task_stays_place(self) -> None:
        assert item_scopes(_AS_MARKED_ON_PROD.criteria)["c3.p1"] is PLACE

    def test_the_items_the_net_widened_are_named(self) -> None:
        assert places_read_as_work(_AS_MARKED_ON_PROD.criteria) == frozenset(
            [*C4_POINTS, "c5", "c6"]
        )


class TestTheSigns:
    @pytest.mark.parametrize(
        "text",
        [
            # a count
            "Рівно три задачі.",
            "Щонайменше два тести.",
            "Не менше  двох прикладів.",
            "Не більше п'яти функцій.",
            "Exactly three tasks.",
            "At least two tests.",
            "At most five functions.",
            "No more than\nten lines.",
            # each of / all
            "У кожній задачі є Goal.",
            "Кожен тест проходить.",
            "Усі функції мають docstring.",
            "Для всіх задач є тести.",
            "Будь-яка функція має тип.",
            "Each task has a Goal.",
            "Every function is typed.",
            "All tests pass.",
            "Any input is checked.",
            # an absence
            "Код без print.",
            "У коді немає глобальних змінних.",
            "Жодна функція не довша за 30 рядків.",
            "Відсутні порожні заглушки.",
            "No global state.",
            "None of the functions prints.",
            "Works without globals.",
            "Never uses eval.",
            # the agreement of two places
            "Назви узгоджені між задачами.",
            "Done when відповідає Goal.",
            "Відповідь збігається з умовою.",
            "Names are consistent across files.",
            "The output matches the README.",
        ],
    )
    def test_a_sign_makes_a_place_the_whole_work(self, text: str) -> None:
        assert has_whole_work_sign(text)
        assert item_scopes([_criterion("c1", text, "place")]) == {"c1": WORK}

    @pytest.mark.parametrize(
        "text",
        [
            C3_P1,
            "Функція area повертає площу кола.",
            "Безпечно читає файл.",  # «без » is a whole word
            "Install the package with a small call.",  # «all » is a whole word
            "Many a company uses it.",  # «any » is a whole word
            "The node notes its piano.",  # «no » is a whole word
            "Teach and reach the goal.",  # «each» begins a word
        ],
    )
    def test_a_place_without_a_sign_stays_place(self, text: str) -> None:
        assert not has_whole_work_sign(text)
        assert item_scopes([_criterion("c1", text, "place")]) == {"c1": PLACE}

    def test_the_net_never_narrows(self) -> None:
        texts = {"c1": C3_P1, "c2": C2}
        scopes = item_scopes(
            [
                _criterion("c1", texts["c1"], "work"),
                _criterion("c2", texts["c2"], None),
            ]
        )
        assert scopes == {"c1": WORK, "c2": None}

    def test_the_signs_are_lower_case(self) -> None:
        assert all(sign == sign.lower() for sign in WHOLE_WORK_SIGNS)


# ── The honest examples (xm6, 2026-12-25) ──

# (text, the sign it has). The first five are items of the lists stored on prod
# (2026-12-10), cut at 80 characters where they end in "…".
_HONEST: list[tuple[str, str | None]] = [
    (
        "REFLECTION.md відповідає на питання, скільки обертів циклу зробив агент "
        "приблизн…",
        None,
    ),
    (
        "REFLECTION.md відповідає на питання, чи запускав агент скрипт сам, чи "
        "довелося п…",
        None,
    ),
    ("команда `python word_stats.py sample.txt` завершується без помилок", "без"),
    ("Відповіді FoodData Central кешуються локально.", None),
    (
        "Система пропонує збалансоване меню на день або тиждень із наявних рецептів.",
        None,
    ),
    ("Назви функцій у README збігаються з назвами у коді", "збіга"),
    ("Значення в таблиці відповідають результатам запуску скрипта", "відповіда"),
    ("Жоден модуль не використовує глобальних змінних", "жоден"),
    ("The script does not print anything to stdout", "does not"),
    ("Функція повертає щонайбільше п'ять елементів", "щонайбільше"),
    ("Uses only the standard library", "only"),
    ("Both tests pass", "both"),
    ("The function returns the area of the circle", None),
    ("Each of the three tasks has a Goal section", "each"),
]

# Each sign added by xm6: a text that has it, and one that has none though a
# word of it comes near.
_ADDED: dict[str, tuple[str, str]] = {
    "щонайбільше": (
        "Щонайбільше п'ять функцій.",
        "Функція повертає найбільше число списку.",
    ),
    "обидв": ("Обидва тести проходять.", "Функція обирає найкоротший шлях."),
    "обох": ("У тексті обох задач є Goal.", "Функція обходить список задач."),
    "обом": (
        "Площу кола пораховано обома способами.",
        "Обмеження описано в README.",
    ),
    "both": ("Both tasks have a Goal.", "The comment says why to bother with n = 0."),
    "жоден": ("Жоден тест не падає.", "Рядок журналу має час події."),
    "не використ": (
        "Код не використовує print().",
        "Функція area використовує math.pi.",
    ),
    "не міст": (
        "README не містить порожніх заглушок.",
        "README містить секцію Goal.",
    ),
    "лише": ("Використано лише math.", "Функція повертає залишок від ділення."),
    "тільки": ("Імпортовано тільки math.", "Цикл робить стільки обертів, як задано."),
    "does not": ("The code does not call print().", "The script does notify the user."),
    "doesn't": ("The code doesn't call print().", "The README says what it does."),
    "do not": (
        "The functions do not print.",
        "The callback may do nothing on an empty list.",
    ),
    "don't": ("The functions don't print.", "The script is done in one run."),
    "only": ("Imports only math.", "The counter has a commonly used name."),
    "узгод": (
        "Назви узгоджуються між README і кодом.",
        "Угоду про найменування описано в README.",
    ),
    "відповіда": (
        "Імена в коді мають відповідати назвам у README.",
        "Функція area має одну відповідальність.",
    ),
    "збіга": (
        "Вивід скрипта має збігатися з README.",
        "Функція повертає перший збіг.",
    ),
}


class TestTheHonestExamples:
    @pytest.mark.parametrize(("text", "sign"), _HONEST)
    def test_the_net_reads_it_as_meant(self, text: str, sign: str | None) -> None:
        assert whole_work_sign(text) == sign
        assert item_scopes([_criterion("c1", text, "place")]) == {
            "c1": PLACE if sign is None else WORK
        }

    @pytest.mark.parametrize("sign", _ADDED)
    def test_each_added_sign_and_a_word_near_it(self, sign: str) -> None:
        signed, near = _ADDED[sign]
        assert whole_work_sign(signed) == sign
        assert whole_work_sign(near) is None

    @pytest.mark.parametrize(
        "text",
        ["The file is opened in read-only mode.", "The table is append-only."],
    )
    def test_only_inside_a_compound_is_another_word(self, text: str) -> None:
        assert whole_work_sign(text) is None

    @pytest.mark.parametrize(
        "text",
        [
            "Raises KeyError when the key does not exist.",
            "Raises ValueError when the file doesn't exist.",
            "Raises ValueError when the file doesn\u2019t  exist.",
            "README описує не лише запуск, а й тести.",
        ],
    )
    def test_a_condition_and_not_only_are_no_absence(self, text: str) -> None:
        assert whole_work_sign(text) is None

    @pytest.mark.parametrize(
        ("text", "sign"),
        [
            ("The script does not print anything.", "does not"),
            ("The code doesn't call print().", "doesn't"),
            ("Модуль не використовує print().", "не використ"),
            ("Імпортовано лише math.", "лише"),
            # «не» is a whole word, not a word's end.
            ("Виведене лише один раз.", "лише"),
            # Another sign beside the condition.
            ("If the key does not exist, it does not print.", "does not"),
        ],
    )
    def test_an_absence_stays_a_sign(self, text: str, sign: str) -> None:
        assert whole_work_sign(text) == sign

    def test_either_apostrophe_is_read(self) -> None:
        assert whole_work_sign("The code doesn\u2019t call print().") == "doesn't"


class TestAnAnswerIsNoAgreement:
    """«Відповідати на питання» is an answer that is there: one place (DD-SP-DY)."""

    @pytest.mark.parametrize(
        "text",
        [
            "REFLECTION.md відповідає на питання 1.",
            "Коментарі відповідають  на\nзапитання умови.",
            "README має відповідати на питання умови.",
            "Відповідає на питання 1.",
            *(
                f"README відповідає на {form} умови."
                for form in ("питання", "питань", "запитання", "запитань")
            ),
        ],
    )
    def test_no_sign_in_any_form(self, text: str) -> None:
        assert whole_work_sign(text) is None

    @pytest.mark.parametrize(
        ("text", "sign"),
        [
            # «на» without a question after it, and no «на» at all.
            ("Результат відповідає на 100% таблиці в README.", "відповіда"),
            ("Імена відповідають назвам у README.", "відповіда"),
            # Another agreement, or another sign, beside the answer.
            ("Відповідає на питання 1 і відповідає шаблону.", "відповіда"),
            ("Відповідає на питання без води.", "без"),
            # The other verbs of agreement keep theirs.
            ("Результати збігаються на Linux і Windows.", "збіга"),
        ],
    )
    def test_the_agreement_stays_a_sign(self, text: str, sign: str) -> None:
        assert whole_work_sign(text) == sign


# ── The scenario of 2026-12-04, with the marks of 2026-12-07 ──


def _task(n: int) -> str:
    return (
        f"## Задача {n}\n"
        f"### Goal\nОбчислити площу фігури {n}.\n"
        f"### Context\nФігура {n} задана радіусом.\n"
        f"### Steps\nПрочитати радіус {n}, порахувати площу.\n"
        f"### Done when\nФункція {n} повертає площу.\n"
    )


def _work(*numbers: int) -> SubmittedWork:
    text = "# Домашня робота 2\n" + "".join(_task(n) for n in numbers)
    return SubmittedWork([WorkFile("hw.md", text, True)])


_THREE = _work(1, 2, 3)
_TWO = _work(1, 2)

# Every quote of the origin stands in task 1, which the student did not touch.
_QUOTES = {
    "c3.p1": "Обчислити площу фігури 1.",
    "c4.p1": "Обчислити площу фігури 1.",
    "c4.p2": "Фігура 1 задана радіусом.",
    "c4.p3": "Прочитати радіус 1, порахувати площу.",
    "c4.p4": "Функція 1 повертає площу.",
    "c5": "Фігура 1 задана радіусом.",
    "c6": "Функція 1 повертає площу.",
}


@dataclass(frozen=True)
class _Latest:
    """The latest earlier verdict (``previous_verdicts``): "met"."""

    quote: str
    submission_id: uuid.UUID = _ORIGIN
    criteria_layer: str = "model"
    criteria_source_id: uuid.UUID = _LIST_ID
    verdict: str = "met"


def _origin(quote: str) -> SafeguardOrigin:
    row = Origin(
        submission_id=_ORIGIN,
        criteria_layer="model",
        criteria_source_id=_LIST_ID,
        quote=quote,
    )
    return origin_of(row, _THREE)


def _settle_the_scenario(
    criteria: CriteriaInForce,
) -> tuple[dict[str, VerdictRecord], dict[str, SafeguardOrigin]]:
    """Two tasks now; the model says "not met" on every item, each of which
    the model itself said "met" on when there were three."""
    ids = judged_items(criteria.criteria)
    answer = read_answer(
        json.dumps(
            {
                "verdicts": [
                    {
                        "id": item,
                        "verdict": "not_met",
                        "quote": None,
                        "missing": "Лише дві задачі.",
                    }
                    for item in ids
                ]
            }
        ),
        ids,
    )
    origins = {item: _origin(quote) for item, quote in _QUOTES.items()}
    earlier = {item: _Latest(quote=quote) for item, quote in _QUOTES.items()}
    records = settle_verdicts(
        criteria, answer, None, work=_TWO, earlier=earlier, origins=origins
    )
    return {record.item_id: record for record in records}, origins


class TestTheScenarioOf20261204MarkedPlace:
    """The student removed a task. The items of the whole work marked
    ``place`` are not kept: the model's "no" stands. The item of the task left
    as it was is kept."""

    def test_the_items_of_each_task_are_not_kept(self) -> None:
        settled, _ = _settle_the_scenario(_AS_MARKED_ON_PROD)
        for item in [*C4_POINTS, "c5", "c6"]:
            record = settled[item]
            assert (record.verdict, record.safeguard_submission_id) == (
                VerdictValue.NOT_MET,
                None,
            ), item
            assert record.safeguard_declined is SafeguardDecline.WORK_CHANGED, item
        assert settled["c4"].verdict is VerdictValue.NOT_MET

    def test_the_item_of_the_task_left_as_it_was_is_kept(self) -> None:
        settled, _ = _settle_the_scenario(_AS_MARKED_ON_PROD)
        c3_p1 = settled["c3.p1"]
        assert c3_p1.verdict is VerdictValue.MET
        assert c3_p1.safeguard_submission_id == _ORIGIN

    def test_the_log_says_the_net_read_them_as_the_whole_work(self) -> None:
        settled, origins = _settle_the_scenario(_AS_MARKED_ON_PROD)
        log = _Log()

        criteria_evaluation._log_settled(
            log,
            tuple(settled.values()),
            _First(),
            listed=_AS_MARKED_ON_PROD,
            origins=origins,
        )

        declined = {
            str(fields["item_id"]): (
                fields["reason"],
                fields["scope"],
                fields["place_read_as_work"],
            )
            for event, fields in log.events
            if event == "criteria_evaluation_safeguard_declined"
        }
        assert declined == {
            item: ("work_changed", "work", True) for item in [*C4_POINTS, "c5", "c6"]
        }

    def test_a_work_mark_declines_without_the_flag(self) -> None:
        criteria = _hw_base(dict.fromkeys(C4_POINTS, "work"))
        settled, origins = _settle_the_scenario(criteria)
        log = _Log()

        criteria_evaluation._log_settled(
            log, tuple(settled.values()), _First(), listed=criteria, origins=origins
        )

        flags = {
            str(fields["item_id"]): fields["place_read_as_work"]
            for event, fields in log.events
            if event == "criteria_evaluation_safeguard_declined"
        }
        assert {item: flags[item] for item in C4_POINTS} == dict.fromkeys(
            C4_POINTS, False
        )


class _Log:
    """A logger that keeps what it was told."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))


@dataclass(frozen=True)
class _First:
    provider: str = "p"
    model: str = "m"
