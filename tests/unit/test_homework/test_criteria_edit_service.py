"""Unit tests for the author's edit of a criteria list (mentor-rebuild task 08, K5).

The pure parts: :func:`apply_edit` — identifiers kept or assigned, check
methods and concepts checked — the form an edit is sent in, and the README's
account of the routes. The service and the routes themselves run against a
live database in ``tests/integration/test_criteria_routes_db.py``.
"""

from __future__ import annotations

import doctest
import pathlib
import re
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from course_supporter.api.app import app
from course_supporter.api.schemas import CriteriaOverrideRequest
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework import criteria_edit_service
from course_supporter.homework.criteria_edit_service import (
    NOT_COMPOSED_MESSAGES,
    CriteriaEditService,
    CriteriaReasonCode,
    CriteriaRefusalCode,
    CriteriaRefusedError,
    CriteriaStatus,
    CriteriaView,
    apply_edit,
    mark_must_by_author,
)
from course_supporter.homework.criteria_form import (
    MAX_CONCEPTS,
    MAX_CRITERIA,
    MAX_POINT_CHARS,
    MAX_POINTS,
    MAX_TEXT_CHARS,
    Criterion,
    CriterionEdit,
    author_criteria_from_document,
    author_musts,
    criteria_from_document,
    criteria_to_document,
)
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.llm.error_categories import LadderStop

_CONCEPTS = ["Recursion", "Base Case", "HTML Template"]

_MODEL = criteria_from_document(
    [
        {
            "id": "c1",
            "text": "Handles n = 0",
            "evidence": "factorial(0) returns 1",
            "weight": "must",
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": ["Base Case"],
            "mandatory_points": [],
        },
        {
            "id": "c2",
            "text": "Uses recursion",
            "evidence": "the function calls itself",
            "weight": "should",
            "check_method": "mandatory_points",
            "soft_descent": False,
            "concepts": ["Recursion"],
            "mandatory_points": [
                {"id": "c2.p1", "text": "a recursive call"},
                {"id": "c2.p2", "text": "a smaller argument each time"},
            ],
        },
        {
            "id": "c3",
            "text": "Readable names",
            "evidence": "names say what they hold",
            "weight": "may",
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [],
        },
    ]
)


def _edit(**fields: Any) -> CriterionEdit:
    values: dict[str, Any] = {
        "text": "Explains the base case",
        "evidence": "a comment says why n = 0 stops",
        "weight": "should",
        "check_method": "model_verdict",
    }
    values.update(fields)
    return CriterionEdit.model_validate(values)


def _kept(criterion: Criterion, **changes: Any) -> CriterionEdit:
    """A criterion of the list, sent back as the author edits it."""
    values = criterion.model_dump(mode="json", exclude={"soft_descent"})
    values.update(changes)
    return CriterionEdit.model_validate(values)


def _apply(
    edits: list[CriterionEdit],
    *,
    base: tuple[Criterion, ...] = _MODEL,
    also_taken: tuple[Criterion, ...] = (),
    task_type: str = "task",
) -> tuple[Criterion, ...]:
    return apply_edit(
        edits,
        base=base,
        also_taken=also_taken,
        task_type=task_type,
        concepts=_CONCEPTS,
    )


def _refusal(edits: list[CriterionEdit], **kwargs: Any) -> CriteriaRefusedError:
    with pytest.raises(CriteriaRefusedError) as caught:
        _apply(edits, **kwargs)
    return caught.value


def test_the_module_examples_run() -> None:
    """The docstring examples are executed, not prose (``impl-rules`` habit)."""
    result = doctest.testmod(criteria_edit_service)

    assert result.attempted > 0, "the module has examples to run"
    assert result.failed == 0


class TestEveryReasonHasItsAdvice:
    """Task 09b, ``PRE-FLIGHT.md`` 9.2: a reason with nothing to do is unfinished.

    The module refuses to import without these (a guard at import), and these
    say so in the suite, where a change to the vocabulary shows by name.
    """

    def test_every_reason_code_has_a_message(self) -> None:
        assert set(NOT_COMPOSED_MESSAGES) == set(CriteriaReasonCode)
        assert all(message.strip() for message in NOT_COMPOSED_MESSAGES.values())

    def test_every_way_a_composition_ends_has_a_reason(self) -> None:
        reasons = criteria_edit_service._REASON_FOR_STOP

        assert set(reasons) == set(LadderStop)
        assert reasons[LadderStop.EXHAUSTED] is CriteriaReasonCode.MODELS_UNAVAILABLE
        assert reasons[LadderStop.OUTPUT_CEILING] is CriteriaReasonCode.LIMIT_REACHED
        assert reasons[LadderStop.MONEY_CEILING] is CriteriaReasonCode.LIMIT_REACHED


class TestIdentifiers:
    def test_what_is_edited_keeps_its_id_and_what_is_new_takes_the_next(
        self,
    ) -> None:
        result = _apply(
            [
                _kept(_MODEL[2], text="Names say what they hold"),
                _edit(),
                _kept(_MODEL[0]),
            ]
        )

        assert [criterion.id for criterion in result] == ["c3", "c4", "c1"]
        assert result[0].text == "Names say what they hold"

    def test_a_new_criterion_never_takes_an_id_another_list_gave(self) -> None:
        edit = _apply([_kept(_MODEL[0]), _kept(_MODEL[1])])

        result = _apply([_edit()], base=edit, also_taken=_MODEL)

        # The premise: without the model's list, ``c3`` would be free again.
        assert [c.id for c in _apply([_edit()], base=edit)] == ["c3"]
        assert [c.id for c in result] == ["c4"]

    def test_kept_points_keep_their_ids_and_new_ones_follow_their_criterions(
        self,
    ) -> None:
        points = [{"id": "c2.p2", "text": "a smaller argument"}, {"text": "no loop"}]

        [criterion] = _apply([_kept(_MODEL[1], mandatory_points=points)])

        assert [(p.id, p.text) for p in criterion.mandatory_points] == [
            ("c2.p2", "a smaller argument"),
            ("c2.p3", "no loop"),
        ]

    def test_a_new_criterions_points_are_counted_from_one(self) -> None:
        points = [{"text": "a base case"}, {"text": "a recursive call"}]

        [criterion] = _apply(
            [_edit(check_method="mandatory_points", mandatory_points=points)]
        )

        assert criterion.id == "c4"
        assert [p.id for p in criterion.mandatory_points] == ["c4.p1", "c4.p2"]

    def test_an_id_the_list_does_not_have_is_refused_not_reissued(self) -> None:
        refusal = _refusal(
            [
                _kept(_MODEL[0], id="c9"),
                _kept(
                    _MODEL[2],
                    check_method="mandatory_points",
                    mandatory_points=[{"id": "c3.p1", "text": "a point c3 never had"}],
                ),
                _edit(
                    check_method="mandatory_points",
                    mandatory_points=[{"id": "c2.p1", "text": "borrowed"}],
                ),
            ]
        )

        assert refusal.code is CriteriaRefusalCode.UNKNOWN_CRITERION_ID
        for identifier in ("c9", "c3.p1", "c2.p1"):
            assert identifier in refusal.details


class TestMethodsAndConcepts:
    def test_code_test_is_refused_outside_a_project(self) -> None:
        refusal = _refusal([_kept(_MODEL[0], check_method="code_test")])

        assert refusal.code is CriteriaRefusalCode.CHECK_METHOD_NOT_ADMITTED
        assert "criteria.0" in refusal.details

    def test_code_test_in_a_project_is_marked_soft_descent_by_the_code(self) -> None:
        [criterion] = _apply(
            [_kept(_MODEL[0], check_method="code_test")], task_type="project"
        )

        assert criterion.soft_descent is True

    def test_a_concept_outside_the_list_is_refused_not_dropped(self) -> None:
        refusal = _refusal([_kept(_MODEL[0], concepts=["Recursion", "Monads"])])

        assert refusal.code is CriteriaRefusalCode.UNKNOWN_CONCEPT
        assert "Monads" in refusal.details
        assert "Recursion" not in refusal.details

    def test_a_concept_is_kept_in_the_lists_spelling_once(self) -> None:
        [criterion] = _apply(
            [_kept(_MODEL[0], concepts=["html-templates", "recursion", "Recursion"])]
        )

        assert criterion.concepts == ("HTML Template", "Recursion")


class TestTheFormOfAnEdit:
    def test_soft_descent_is_not_the_authors_to_send(self) -> None:
        """Sent back with the reading, it is ignored: it follows the method."""
        sent = {**_edit().model_dump(mode="json"), "soft_descent": True}

        edit = CriterionEdit.model_validate(sent)
        [stored] = _apply([edit])

        assert edit == _edit()
        assert stored.soft_descent is False

    @pytest.mark.parametrize(
        ("method", "points"),
        [("mandatory_points", []), ("model_verdict", [{"text": "a point"}])],
    )
    def test_points_come_with_their_method_and_only_with_it(
        self, method: str, points: list[dict[str, str]]
    ) -> None:
        with pytest.raises(ValidationError, match="mandatory_points"):
            _edit(check_method=method, mandatory_points=points)

    def test_a_point_id_is_sent_once(self) -> None:
        points = [{"id": "c2.p1", "text": "one"}, {"id": "c2.p1", "text": "two"}]

        with pytest.raises(ValidationError, match="repeat"):
            _kept(_MODEL[1], mandatory_points=points)

    def test_a_criterion_id_is_sent_once(self) -> None:
        with pytest.raises(ValidationError, match="repeat"):
            CriteriaOverrideRequest.model_validate(
                {
                    "criteria": [
                        _kept(_MODEL[0]).model_dump(mode="json"),
                        _kept(_MODEL[0]).model_dump(mode="json"),
                    ]
                }
            )

    @pytest.mark.parametrize(
        "criteria",
        [
            pytest.param([], id="none"),
            pytest.param([{}] * (MAX_CRITERIA + 1), id="too-many-criteria"),
            pytest.param([{"text": "x" * (MAX_TEXT_CHARS + 1)}], id="text"),
            pytest.param([{"evidence": "x" * (MAX_TEXT_CHARS + 1)}], id="evidence"),
            pytest.param(
                [
                    {
                        "check_method": "mandatory_points",
                        "mandatory_points": [{"text": "p"}] * (MAX_POINTS + 1),
                    }
                ],
                id="too-many-points",
            ),
            pytest.param(
                [
                    {
                        "check_method": "mandatory_points",
                        "mandatory_points": [{"text": "x" * (MAX_POINT_CHARS + 1)}],
                    }
                ],
                id="point-text",
            ),
            pytest.param(
                [{"concepts": ["Recursion"] * (MAX_CONCEPTS + 1)}],
                id="too-many-concepts",
            ),
        ],
    )
    def test_the_limits_hold_at_the_boundary(
        self, criteria: list[dict[str, Any]]
    ) -> None:
        """Decision 17's limits, the stored form's, hold for the request."""
        body = {
            "criteria": [
                {**_edit().model_dump(mode="json"), **changes} for changes in criteria
            ]
        }

        with pytest.raises(ValidationError):
            CriteriaOverrideRequest.model_validate(body)

    def test_the_limits_themselves_are_accepted(self) -> None:
        """The premise of the test above: one past the limit fails, not the limit."""
        body = {
            "criteria": [
                {
                    **_edit().model_dump(mode="json"),
                    "text": "x" * MAX_TEXT_CHARS,
                    "check_method": "mandatory_points",
                    "mandatory_points": [{"text": "x" * MAX_POINT_CHARS}] * MAX_POINTS,
                    "concepts": ["Recursion"] * MAX_CONCEPTS,
                }
            ]
            * MAX_CRITERIA
        }

        assert len(CriteriaOverrideRequest.model_validate(body).criteria) == (
            MAX_CRITERIA
        )


def _stored_edit(
    edits: list[CriterionEdit],
    *,
    previous: tuple[Criterion, ...] = (),
    model: tuple[Criterion, ...] = _MODEL,
) -> tuple[Criterion, ...]:
    """What ``CriteriaEditService.replace`` stores: ids given, then marks settled.

    The edit is made on the edit it replaces, when there is one, else on the
    model's list — the list in force.
    """
    criteria = _apply(edits, base=previous or model, also_taken=model)
    return mark_must_by_author(
        list(zip(criteria, (edit.must_by_author for edit in edits), strict=True)),
        model=model,
        previous=previous,
    )


def _marks(criteria: tuple[Criterion, ...]) -> dict[str, bool | None]:
    return {criterion.id: criterion.must_by_author for criterion in criteria}


_C1, _C2, _C3 = _MODEL


class TestMustByAuthor:
    """The rule of 2026-11-17, row by row: which "must" the author made theirs.

    ``mark_must_by_author``'s table, with the clarification of 2026-11-18: an
    explicit choice of the author's survives a later edit that does not send
    the field. The model's list ``_MODEL`` has c1 "must", c2 "should", c3
    "may".
    """

    def test_a_new_must_is_the_authors(self) -> None:
        stored = _stored_edit([_kept(_C1), _edit(weight="must")])

        assert _marks(stored) == {"c1": False, "c4": True}

    def test_a_must_whose_weight_the_author_raised_is_the_authors(self) -> None:
        stored = _stored_edit([_kept(_C1), _kept(_C3, weight="must")])

        assert _marks(stored) == {"c1": False, "c3": True}

    def test_a_kept_must_without_the_field_is_not(self) -> None:
        """The model's "must", kept by an author who corrected a word in it."""
        stored = _stored_edit([_kept(_C1, text="Handles n = 0 and n = 1")])

        assert _marks(stored) == {"c1": False}
        assert author_musts(stored) == frozenset()

    def test_a_kept_must_sent_true_is_the_authors(self) -> None:
        stored = _stored_edit([_kept(_C1, must_by_author=True)])

        assert _marks(stored) == {"c1": True}

    def test_an_own_must_sent_false_is_not(self) -> None:
        stored = _stored_edit(
            [
                _edit(weight="must", must_by_author=False),
                _kept(_C3, weight="must", must_by_author=False),
            ]
        )

        assert _marks(stored) == {"c4": False, "c3": False}

    @pytest.mark.parametrize("weight", ["should", "may"])
    def test_true_on_a_criterion_that_is_not_a_must_is_refused(
        self, weight: str
    ) -> None:
        edits = [_kept(_C1), _kept(_C2, weight=weight, must_by_author=True)]

        with pytest.raises(CriteriaRefusedError) as caught:
            _stored_edit(edits)

        assert caught.value.code is CriteriaRefusalCode.MUST_BY_AUTHOR_WITHOUT_MUST
        assert "criteria.1" in caught.value.details

    def test_false_or_nothing_on_a_criterion_that_is_not_a_must_is_no(self) -> None:
        stored = _stored_edit([_kept(_C2, must_by_author=False), _kept(_C3)])

        assert _marks(stored) == {"c2": False, "c3": False}

    def test_a_second_edit_without_the_field_keeps_the_first_ones_marks(
        self,
    ) -> None:
        first = _stored_edit(
            [_kept(_C1, must_by_author=True), _kept(_C2), _edit(weight="must")]
        )
        assert _marks(first) == {"c1": True, "c2": False, "c4": True}
        resent = [
            CriterionEdit.model_validate(
                criterion.model_dump(
                    mode="json", exclude={"soft_descent", "must_by_author"}
                )
            )
            for criterion in first
        ]

        second = _stored_edit(resent, previous=first)

        assert _marks(second) == _marks(first)

    def test_a_second_edit_keeps_a_kept_must_not_the_authors(self) -> None:
        first = _stored_edit([_kept(_C1)])

        second = _stored_edit([_kept(first[0], must_by_author=None)], previous=first)

        assert _marks(second) == {"c1": False}

    def test_an_own_must_sent_false_stays_no_in_the_next_edit_without_it(
        self,
    ) -> None:
        """(a): a new "must" and a raised one the author said "no" to."""
        first = _stored_edit(
            [
                _kept(_C1),
                _kept(_C3, weight="must", must_by_author=False),
                _edit(weight="must", must_by_author=False),
            ]
        )
        assert _marks(first) == {"c1": False, "c3": False, "c4": False}

        second = _stored_edit(
            [
                _kept(first[0], must_by_author=None),
                _kept(first[1], must_by_author=None, text="Readable names, always"),
                _kept(first[2], must_by_author=None),
            ],
            previous=first,
        )

        assert _marks(second) == {"c1": False, "c3": False, "c4": False}

    def test_a_kept_must_sent_true_stays_yes_in_the_next_edit_without_it(
        self,
    ) -> None:
        """(a): the model's "must" the author made mandatory stays so."""
        first = _stored_edit([_kept(_C1, must_by_author=True)])

        second = _stored_edit(
            [_kept(first[0], must_by_author=None, text="Handles n = 0 and n = 1")],
            previous=first,
        )

        assert _marks(second) == {"c1": True}

    def test_a_must_lowered_and_raised_back_without_the_field_is_the_authors(
        self,
    ) -> None:
        """(b): raised to "must" by this edit, from the edit it replaces."""
        lowered = _stored_edit([_kept(_C1, weight="should")])
        assert _marks(lowered) == {"c1": False}

        raised = _stored_edit(
            [_kept(lowered[0], weight="must", must_by_author=None)], previous=lowered
        )

        assert _marks(raised) == {"c1": True}

    def test_an_id_the_replaced_edit_lacks_reads_the_models_list(self) -> None:
        """(c) with an edit to replace: what it does not have, the model says."""
        replaced = _stored_edit([_kept(_C2)])
        new = _C1.model_copy(update={"id": "c9"})

        marked = mark_must_by_author(
            [(_C1, None), (new, None)], model=_MODEL, previous=replaced
        )

        assert _marks(marked) == {"c1": False, "c9": True}

    def test_an_edit_after_a_reset_inherits_nothing(self) -> None:
        """A reset leaves no edit to replace: a kept "must" is the model's again."""
        before_the_reset = _stored_edit([_kept(_C1, must_by_author=True)])
        assert _marks(before_the_reset) == {"c1": True}

        after_the_reset = _stored_edit([_kept(_C1)], previous=())

        assert _marks(after_the_reset) == {"c1": False}

    def test_the_mark_is_stored_on_every_criterion_of_the_edit(self) -> None:
        stored = criteria_to_document(
            _stored_edit([_kept(_C1), _kept(_C2), _edit(weight="must")])
        )

        assert [criterion["must_by_author"] for criterion in stored] == [
            False,
            False,
            True,
        ]


class TestTheReadme:
    """The README's account of the routes, held to the application."""

    _README = (
        pathlib.Path(__file__).parents[3]
        / "src"
        / "course_supporter"
        / "homework"
        / "README.md"
    )

    def test_the_documented_criteria_routes_are_the_served_ones(self) -> None:
        text = self._README.read_text(encoding="utf-8")
        documented = {
            path.replace("$DOC_ID", "{document_id}").replace("$NODE_ID", "{node_id}")
            for path in re.findall(
                r"/api/v1/(?:documents/\$DOC_ID|nodes/\$NODE_ID)/criteria[\w/]*", text
            )
        }
        served = {
            # ``app.routes`` is typed ``BaseRoute``, which has no ``path``; the
            # filter keeps only routes that carry one.
            route.path  # type: ignore[attr-defined]
            for route in app.routes
            if "/criteria" in getattr(route, "path", "")
        }

        assert documented, "the document shows some requests"
        assert served, "the application serves some criteria routes"
        assert documented == served, f"documented {documented}, served {served}"

    def test_every_refusal_code_of_the_criteria_routes_is_documented(self) -> None:
        text = self._README.read_text(encoding="utf-8")
        real = {code.value for code in CriteriaRefusalCode}

        assert real, "the vocabulary under test is not empty"
        undocumented = sorted(code for code in real if f"`{code}`" not in text)
        assert not undocumented, f"undocumented: {undocumented}"

    def test_every_state_and_reason_of_a_reading_without_a_list_is_documented(
        self,
    ) -> None:
        text = self._README.read_text(encoding="utf-8")
        real = {status.value for status in CriteriaStatus} | {
            reason.value for reason in CriteriaReasonCode
        }

        assert real, "the vocabulary under test is not empty"
        undocumented = sorted(code for code in real if f"`{code}`" not in text)
        assert not undocumented, f"undocumented: {undocumented}"


class TestTheServiceCarriesTheMarks:
    """``CriteriaEditService.replace`` itself, its storage replaced by doubles.

    The table above runs ``mark_must_by_author`` as the service calls it; this
    runs the service, so a call that stops handing it the edit being replaced
    fails here and not only on a live database.
    """

    async def test_a_second_edit_without_the_field_keeps_the_marks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stored: list[list[dict[str, Any]]] = []

        class _Overrides:
            def __init__(self, session: object) -> None:
                del session

            async def replace(
                self, *, criteria: list[dict[str, Any]], **_: Any
            ) -> None:
                stored.append(criteria)

        async def view(_: object) -> CriteriaView:
            author = author_criteria_from_document(stored[-1]) if stored else None
            return CriteriaView(
                status=CriteriaStatus.READY,
                reason_code=None,
                waiting_submissions=0,
                message=None,
                model=_MODEL,
                author=author,
                in_force=CriteriaInForce(
                    criteria=author or _MODEL,
                    layer=CriteriaLayer.AUTHOR if author else CriteriaLayer.MODEL,
                    source_id=uuid.uuid4(),
                ),
                contradictions=(),
                concepts=tuple(_CONCEPTS),
            )

        async def text_task(task_id: uuid.UUID) -> SimpleNamespace:
            return SimpleNamespace(
                document=SimpleNamespace(id=task_id),
                content_hash="h1",
                task_type="task",
            )

        monkeypatch.setattr(
            criteria_edit_service, "TaskCriteriaOverrideRepository", _Overrides
        )
        service = CriteriaEditService(session=None)  # type: ignore[arg-type]
        monkeypatch.setattr(service, "_require_text_task", text_task)
        monkeypatch.setattr(service, "_view", view)
        task_id = uuid.uuid4()

        first = await service.replace(
            task_id, [_kept(_C1, must_by_author=True), _kept(_C2)]
        )
        second = await service.replace(
            task_id, [_kept(_C1, text="Handles n = 0 and n = 1"), _kept(_C2)]
        )

        assert first.author is not None and second.author is not None
        assert _marks(first.author) == {"c1": True, "c2": False}
        assert _marks(second.author) == {"c1": True, "c2": False}
        assert author_musts(second.author) == frozenset({"c1"})


# A form-3 list: c1 and c3 judged on their own, c2 by its points, each item
# with its scope mark (task 13b, step 1).
_MARKED = criteria_from_document(
    [
        {**_C1.model_dump(mode="json"), "scope": "work"},
        {
            **_C2.model_dump(mode="json"),
            "mandatory_points": [
                {"id": "c2.p1", "text": "a recursive call", "scope": "place"},
                {
                    "id": "c2.p2",
                    "text": "a smaller argument each time",
                    "scope": "work",
                },
            ],
        },
        {**_C3.model_dump(mode="json"), "scope": "place"},
    ]
)


def _unmarked(criterion: Criterion, **changes: Any) -> CriterionEdit:
    """A criterion of the list sent back with no ``scope`` on it or its points."""
    values = criterion.model_dump(mode="json", exclude={"soft_descent", "scope"})
    values["mandatory_points"] = [
        {key: value for key, value in point.items() if key != "scope"}
        for point in values["mandatory_points"]
    ]
    values.update(changes)
    return CriterionEdit.model_validate(values)


def _scopes(criteria: tuple[Criterion, ...]) -> dict[str, str | None]:
    marks: dict[str, str | None] = {}
    for criterion in criteria:
        marks[criterion.id] = criterion.scope
        for point in criterion.mandatory_points:
            marks[point.id] = point.scope
    return marks


class TestScope:
    """The scope mark in the author's edit (task 13b, step 1).

    Not sent for a kept item — the mark of the list being edited stays, as
    ``must_by_author``; not sent for a new item — none; sent — written.
    """

    def test_a_kept_item_sent_without_its_mark_keeps_the_lists(self) -> None:
        result = _apply(
            [
                _unmarked(_MARKED[0], text="Handles n = 0 and n = 1"),
                _unmarked(_MARKED[1]),
                _unmarked(_MARKED[2]),
            ],
            base=_MARKED,
        )

        assert _scopes(result) == {
            "c1": "work",
            "c2": None,
            "c2.p1": "place",
            "c2.p2": "work",
            "c3": "place",
        }

    def test_a_new_item_sent_without_a_mark_has_none(self) -> None:
        result = _apply(
            [
                _unmarked(
                    _MARKED[1],
                    mandatory_points=[
                        {"id": "c2.p1", "text": "a recursive call"},
                        {"text": "no loop"},
                    ],
                ),
                _edit(),
            ],
            base=_MARKED,
        )

        assert _scopes(result) == {
            "c2": None,
            "c2.p1": "place",
            "c2.p3": None,
            "c4": None,
        }

    def test_a_mark_the_author_sends_is_written(self) -> None:
        result = _apply(
            [
                _unmarked(_MARKED[0], scope="place"),
                _unmarked(
                    _MARKED[1],
                    mandatory_points=[
                        {"id": "c2.p1", "text": "a recursive call", "scope": "work"},
                        {"text": "no loop", "scope": "work"},
                    ],
                ),
                _edit(scope="work"),
            ],
            base=_MARKED,
        )

        assert _scopes(result) == {
            "c1": "place",
            "c2": None,
            "c2.p1": "work",
            "c2.p3": "work",
            "c4": "work",
        }

    def test_a_criterion_that_gains_points_carries_none_of_its_own(self) -> None:
        [criterion] = _apply(
            [
                _unmarked(
                    _MARKED[0],
                    check_method="mandatory_points",
                    mandatory_points=[{"text": "factorial(0) is 1", "scope": "place"}],
                )
            ],
            base=_MARKED,
        )

        assert criterion.scope is None
        assert [point.scope for point in criterion.mandatory_points] == ["place"]

    def test_a_list_without_marks_stays_without_them(self) -> None:
        result = _apply([_kept(_C1), _kept(_C2), _edit()])

        assert set(_scopes(result).values()) == {None}
        assert all(
            "scope" not in criterion
            and all("scope" not in point for point in criterion["mandatory_points"])
            for criterion in criteria_to_document(result)
        )

    def test_the_request_takes_the_mark_and_refuses_it_on_a_criterion_with_points(
        self,
    ) -> None:
        body = {
            "criteria": [
                {
                    "id": "c1",
                    "text": "Handles n = 0",
                    "evidence": "factorial(0) returns 1",
                    "weight": "must",
                    "check_method": "model_verdict",
                    "scope": "work",
                }
            ]
        }
        assert CriteriaOverrideRequest.model_validate(body).criteria[0].scope == "work"

        body["criteria"][0] |= {
            "check_method": "mandatory_points",
            "mandatory_points": [{"text": "a", "scope": "place"}],
        }
        with pytest.raises(ValidationError, match="carries no scope of its own"):
            CriteriaOverrideRequest.model_validate(body)

    async def test_the_service_keeps_a_mark_a_second_edit_does_not_send(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stored: list[list[dict[str, Any]]] = []

        class _Overrides:
            def __init__(self, session: object) -> None:
                del session

            async def replace(
                self, *, criteria: list[dict[str, Any]], **_: Any
            ) -> None:
                stored.append(criteria)

        async def view(_: object) -> CriteriaView:
            author = author_criteria_from_document(stored[-1]) if stored else None
            return CriteriaView(
                status=CriteriaStatus.READY,
                reason_code=None,
                waiting_submissions=0,
                message=None,
                model=_MODEL,
                author=author,
                in_force=CriteriaInForce(
                    criteria=author or _MODEL,
                    layer=CriteriaLayer.AUTHOR if author else CriteriaLayer.MODEL,
                    source_id=uuid.uuid4(),
                ),
                contradictions=(),
                concepts=tuple(_CONCEPTS),
            )

        async def text_task(task_id: uuid.UUID) -> SimpleNamespace:
            return SimpleNamespace(
                document=SimpleNamespace(id=task_id),
                content_hash="h1",
                task_type="task",
            )

        monkeypatch.setattr(
            criteria_edit_service, "TaskCriteriaOverrideRepository", _Overrides
        )
        service = CriteriaEditService(session=None)  # type: ignore[arg-type]
        monkeypatch.setattr(service, "_require_text_task", text_task)
        monkeypatch.setattr(service, "_view", view)
        task_id = uuid.uuid4()

        first = await service.replace(
            task_id, [_unmarked(_C1, scope="work"), _unmarked(_C3)]
        )
        second = await service.replace(
            task_id, [_unmarked(_C1, text="Handles n = 0 and n = 1"), _unmarked(_C3)]
        )

        assert first.author is not None and second.author is not None
        assert _scopes(first.author) == {"c1": "work", "c3": None}
        assert _scopes(second.author) == {"c1": "work", "c3": None}
        assert stored[-1][0]["scope"] == "work"
        assert "scope" not in stored[-1][1]
