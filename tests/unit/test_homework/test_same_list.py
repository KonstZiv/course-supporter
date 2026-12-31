"""Whether two criteria lists are the same list (M-71, part 3): the rule alone."""

from __future__ import annotations

from typing import Any

import pytest

from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.same_list import same_criteria

_CHECKED: dict[str, Any] = {
    "id": "c1",
    "text": "The function handles an empty list",
    "evidence": "returns [] for []",
    "weight": "must",
    "check_method": "model_verdict",
    "soft_descent": False,
    "concepts": ["lists"],
    "mandatory_points": [],
    "scope": "place",
}
_WITH_POINTS: dict[str, Any] = {
    "id": "c2",
    "text": "The work is tested",
    "evidence": "the tests",
    "weight": "should",
    "check_method": "mandatory_points",
    "soft_descent": False,
    "concepts": [],
    "mandatory_points": [
        {"id": "c2.p1", "text": "An empty list", "scope": "place"},
        {"id": "c2.p2", "text": "A long list", "scope": "work"},
    ],
}


def _list(*criteria: dict[str, Any]) -> tuple[Criterion, ...]:
    return tuple(Criterion.model_validate(criterion) for criterion in criteria)


def _points(**changed: Any) -> list[dict[str, Any]]:
    first, second = _WITH_POINTS["mandatory_points"]
    return [{**first, **changed}, second]


_THE_LIST = _list(_CHECKED, _WITH_POINTS)


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(_THE_LIST, id="itself"),
        pytest.param(_list(_WITH_POINTS, _CHECKED), id="another order"),
        pytest.param(
            _list({**_CHECKED, "concepts": []}, _WITH_POINTS), id="other concepts"
        ),
        pytest.param(
            _list(
                {**_CHECKED, "must_by_author": False},
                {**_WITH_POINTS, "must_by_author": False},
            ),
            id="the model's list kept by the author",
        ),
    ],
)
def test_the_same_list(other: tuple[Criterion, ...]) -> None:
    assert same_criteria(_THE_LIST, other)
    assert same_criteria(other, _THE_LIST)


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(_list({**_CHECKED, **changed}, _WITH_POINTS), id=name)
        for name, changed in {
            "id": {"id": "c3"},
            "text": {"text": "The function handles a None"},
            "evidence": {"evidence": "returns None"},
            "weight": {"weight": "should"},
            "check method": {"check_method": "code_test", "soft_descent": True},
            "made mandatory by the author": {"must_by_author": True},
            "where it is seen": {"scope": "work"},
            "where it is seen, not said": {"scope": None},
            "where it is seen, by the author": {"scope_by_author": True},
        }.items()
    ]
    + [
        pytest.param(
            _list(_CHECKED, {**_WITH_POINTS, "mandatory_points": points}), id=name
        )
        for name, points in {
            "a point's id": _points(id="c2.p3"),
            "a point's text": _points(text="A list of one"),
            "where a point is seen": _points(scope="work"),
            "where a point is seen, by the author": _points(scope_by_author=True),
            "a point less": _points()[1:],
        }.items()
    ]
    + [
        pytest.param(_list(_CHECKED), id="a criterion less"),
        pytest.param(
            _list(_CHECKED, _WITH_POINTS, {**_CHECKED, "id": "c3"}),
            id="a criterion more",
        ),
    ],
)
def test_another_list(other: tuple[Criterion, ...]) -> None:
    assert not same_criteria(_THE_LIST, other)
    assert not same_criteria(other, _THE_LIST)
