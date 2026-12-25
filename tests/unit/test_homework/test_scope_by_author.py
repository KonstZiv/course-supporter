"""Whose scope mark it is (task 13b, step 3, ratified by the operator 2026-12-09).

* A model's mark — the composer's, the administrator's ``mark-scope`` (and
  ``--remark``) — is stored through the net: ``place`` on a text with a sign
  of the whole work is stored as ``work``, so what is stored is what the
  safeguard applies.
* A mark the author set is stored as set, with ``scope_by_author``; the
  safeguard (``item_scopes``) reads it as set, and ``--remark`` neither asks
  about it nor writes over it. Saving the same marks again sets no flag — but
  for a ``place`` left on a text with a sign, which is the author's (xm6).
* ``normalize-scope`` finds the stored model's ``place`` the net reads as
  ``work``, never an author's — by the safeguard's own rule (xm6).
* The criteria screen gets ``whole_work_sign`` on each item that gets a
  verdict — computed, never stored.

No model is called: the composer's answer is drafts, the marking's answer is
the mapping ``read_answer`` returns.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from course_supporter.api.schemas import CriteriaInForceResponse, criteria_views
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework import criteria_verdicts
from course_supporter.homework.criteria_edit_service import (
    apply_edit,
    mark_must_by_author,
)
from course_supporter.homework.criteria_form import (
    Criterion,
    CriterionDraft,
    CriterionEdit,
    ItemScope,
    compose_criteria,
    criteria_from_document,
    criteria_to_document,
    model_scope,
    whole_work_sign,
)
from course_supporter.homework.criteria_scope_marking import (
    items_to_mark,
    scopes_to_normalize,
    scopes_to_write,
    with_scopes,
)
from course_supporter.homework.criteria_verdicts import (
    item_scopes,
    places_read_as_work,
)

PLACE = ItemScope.PLACE
WORK = ItemScope.WORK

# The item of 02-hw-base the operator named: one section, every task checked.
EACH = "У кожній із трьох задач присутня секція Goal."
ONE = "Задача для побажання 1 стосується роботи з файлами."
NONE_OF = "У коді немає жодного виклику print()."


def _stored(
    cid: str,
    text: str,
    scope: str | None = None,
    *,
    by_author: bool | None = None,
    points: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A criterion as a row stores it."""
    criterion: dict[str, Any] = {
        "id": cid,
        "text": text,
        "evidence": f"What shows {cid}",
        "weight": "must",
        "check_method": "mandatory_points" if points else "model_verdict",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": points or [],
    }
    if scope is not None:
        criterion["scope"] = scope
    if by_author is not None:
        criterion["scope_by_author"] = by_author
    return criterion


def _criteria(*stored: dict[str, Any]) -> tuple[Criterion, ...]:
    return criteria_from_document(list(stored))


def _edit(criterion: Criterion, **changes: Any) -> CriterionEdit:
    """A stored criterion as the editor sends it back, every mark included."""
    sent = criterion.model_dump(
        exclude={"soft_descent", "must_by_author", "scope_by_author"}
    )
    sent["mandatory_points"] = [
        {key: value for key, value in point.items() if key != "scope_by_author"}
        for point in sent["mandatory_points"]
    ]
    sent.update(changes)
    return CriterionEdit.model_validate(sent)


def _apply(edits: list[CriterionEdit], base: tuple[Criterion, ...]) -> Any:
    return apply_edit(edits, base=base, task_type="task", concepts=[])


# ── The form ─────────────────────────────────────────────────────────


class TestTheFlagInTheForm:
    def test_a_list_without_the_flag_is_written_byte_for_byte(self) -> None:
        document = [
            _stored("c1", EACH, "work"),
            _stored("c2", "Points", points=[{"id": "c2.p1", "text": ONE}]),
        ]
        assert criteria_to_document(criteria_from_document(document)) == document

    def test_the_flag_is_stored_beside_the_mark(self) -> None:
        document = [
            _stored("c1", EACH, "place", by_author=True),
            _stored(
                "c2",
                "Points",
                points=[
                    {
                        "id": "c2.p1",
                        "text": NONE_OF,
                        "scope": "place",
                        "scope_by_author": True,
                    }
                ],
            ),
        ]
        assert criteria_to_document(criteria_from_document(document)) == document

    def test_the_flag_without_a_mark_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="scope_by_author goes with"):
            _criteria(_stored("c1", EACH, None, by_author=True))


# ── What the reading adds, sent back ─────────────────────────────────

_READ_ONLY = {
    "scope_by_author": True,
    "soft_descent": True,
    "whole_work_sign": {"of": ["any", "shape"]},
}
_SENT_POINT = {"text": NONE_OF, "scope": "place"}
_SENT = {
    "text": EACH,
    "evidence": "e",
    "weight": "must",
    "check_method": "mandatory_points",
    "mandatory_points": [_SENT_POINT],
}


class TestTheReadOnlyFieldsOfAnEdit:
    """The code's own fields: taken back and ignored (xm6, decided 2026-12-16)."""

    def test_they_leave_no_trace_in_the_edit(self) -> None:
        sent = {
            **_SENT,
            **_READ_ONLY,
            "mandatory_points": [{**_SENT_POINT, **_READ_ONLY}],
        }

        edit = CriterionEdit.model_validate(sent)

        assert edit == CriterionEdit.model_validate(_SENT)
        assert "scope_by_author" not in repr(edit)

    @pytest.mark.parametrize("field", ["must_by_autor", "weight_number", "scope_by"])
    def test_any_other_field_is_refused(self, field: str) -> None:
        for sent in (
            {**_SENT, field: 1},
            {**_SENT, "mandatory_points": [{**_SENT_POINT, field: 1}]},
        ):
            with pytest.raises(ValidationError, match=field):
                CriterionEdit.model_validate(sent)


# ── The net on writing a model's mark ─────────────────────────────────


class TestTheModelsMarkIsStoredThroughTheNet:
    def test_model_scope(self) -> None:
        assert model_scope(PLACE, EACH) is WORK
        assert model_scope(PLACE, ONE) is PLACE
        assert model_scope(WORK, ONE) is WORK
        assert model_scope(None, EACH) is None

    def test_the_composition_stores_place_on_each_of_three_as_work(self) -> None:
        drafts = [
            CriterionDraft(
                text=EACH,
                evidence="Goal in each task",
                weight="must",
                check_method="model_verdict",
                scope=PLACE,
            ),
            CriterionDraft(
                text=ONE,
                evidence="file I/O",
                weight="should",
                check_method="model_verdict",
                scope=PLACE,
            ),
            CriterionDraft.model_validate(
                {
                    "text": "Clean code",
                    "evidence": "e",
                    "weight": "may",
                    "check_method": "mandatory_points",
                    "mandatory_points": [
                        {"text": NONE_OF, "scope": "place"},
                        {"text": ONE, "scope": "place"},
                    ],
                }
            ),
        ]

        composed = compose_criteria(drafts, [], input_concepts=[]).criteria
        document = criteria_to_document(composed)

        assert [c.get("scope") for c in document] == ["work", "place", None]
        assert [p["scope"] for p in document[2]["mandatory_points"]] == [
            "work",
            "place",
        ]
        assert all("scope_by_author" not in c for c in document)
        assert item_scopes(composed) == {
            "c1": WORK,
            "c2": PLACE,
            "c3.p1": WORK,
            "c3.p2": PLACE,
        }

    def test_mark_scope_writes_place_on_each_of_three_as_work(self) -> None:
        items = items_to_mark(_criteria(_stored("c1", EACH), _stored("c2", ONE)))

        written = scopes_to_write({"c1": PLACE, "c2": PLACE}, items)

        assert written == {"c1": WORK, "c2": PLACE}

    def test_mark_scope_remark_writes_through_the_net_too(self) -> None:
        criteria = _criteria(_stored("c1", EACH, "work"), _stored("c2", ONE, "work"))
        items = items_to_mark(criteria, remark=True)

        assert [item["id"] for item in items] == ["c1", "c2"]
        assert scopes_to_write({"c1": PLACE, "c2": PLACE}, items) == {
            "c1": WORK,
            "c2": PLACE,
        }


# ── The author's mark ────────────────────────────────────────────────


class TestTheAuthorsMark:
    def test_a_conscious_place_on_a_sign_is_stored_and_read_as_place(self) -> None:
        model = _criteria(_stored("c1", EACH, "work"), _stored("c2", ONE, "place"))

        edited = _apply([_edit(model[0], scope="place"), _edit(model[1])], model)
        document = criteria_to_document(edited)

        assert document[0]["scope"] == "place"
        assert document[0]["scope_by_author"] is True
        assert "scope_by_author" not in document[1]
        assert item_scopes(edited) == {"c1": PLACE, "c2": PLACE}
        assert places_read_as_work(edited) == frozenset()

    def test_the_same_marks_saved_again_set_no_flag(self) -> None:
        """The editor sends every item's mark on every save."""
        model = _criteria(
            _stored("c1", EACH, "work"),
            _stored(
                "c2",
                "Points",
                points=[{"id": "c2.p1", "text": ONE, "scope": "place"}],
            ),
        )

        first = _apply([_edit(c) for c in model], model)
        second = _apply([_edit(c) for c in first], first)

        for saved in (first, second):
            document = criteria_to_document(saved)
            assert document == criteria_to_document(model)

    def test_a_flag_stays_when_the_author_saves_the_same_mark_again(self) -> None:
        model = _criteria(_stored("c1", EACH, "work"))
        first = _apply([_edit(model[0], scope="place")], model)

        again = _apply([_edit(first[0])], first)
        unsent = _apply([_edit(first[0], scope=None)], first)

        for saved in (again, unsent):
            assert (saved[0].scope, saved[0].scope_by_author) == (PLACE, True)

    def test_a_place_left_on_a_sign_becomes_the_authors(self) -> None:
        """The sign is in the text sent, whatever text the list had (xm6)."""
        model = _criteria(
            _stored("c1", ONE, "place"),
            _stored("c2", EACH, "place"),
            _stored(
                "c3",
                "Points",
                points=[
                    {"id": "c3.p1", "text": ONE, "scope": "place"},
                    {"id": "c3.p2", "text": ONE, "scope": "place"},
                ],
            ),
        )
        points = [
            {"id": "c3.p1", "text": NONE_OF, "scope": "place"},
            {"id": "c3.p2", "text": ONE, "scope": "place"},
        ]

        edited = _apply(
            [
                _edit(model[0], text=EACH),
                _edit(model[1]),
                _edit(model[2], mandatory_points=points),
            ],
            model,
        )

        marked = [*edited[:2], *edited[2].mandatory_points]
        assert [(item.scope, item.scope_by_author) for item in marked] == [
            (PLACE, True),
            (PLACE, True),
            (PLACE, True),
            (PLACE, None),
        ]
        assert set(item_scopes(edited).values()) == {PLACE}

    def test_a_sign_taken_out_of_the_text_sets_no_flag(self) -> None:
        model = _criteria(_stored("c1", EACH, "place"))

        [edited] = _apply([_edit(model[0], text=ONE)], model)

        assert (edited.scope, edited.scope_by_author) == (PLACE, None)

    def test_a_point_changed_by_the_author_carries_the_flag(self) -> None:
        model = _criteria(
            _stored(
                "c2",
                "Points",
                points=[
                    {"id": "c2.p1", "text": NONE_OF, "scope": "work"},
                    {"id": "c2.p2", "text": ONE, "scope": "place"},
                ],
            )
        )
        points = [
            {"id": "c2.p1", "text": NONE_OF, "scope": "place"},
            {"id": "c2.p2", "text": ONE, "scope": "place"},
            {"text": EACH, "scope": "place"},
            {"text": "A new point without a mark"},
        ]

        [criterion] = _apply([_edit(model[0], mandatory_points=points)], model)

        assert [
            (p.id, p.scope, p.scope_by_author) for p in criterion.mandatory_points
        ] == [
            ("c2.p1", PLACE, True),
            ("c2.p2", PLACE, None),
            ("c2.p3", PLACE, True),
            ("c2.p4", None, None),
        ]
        assert (criterion.scope, criterion.scope_by_author) == (None, None)
        assert item_scopes([criterion])["c2.p3"] is PLACE

    def test_a_new_criterion_with_a_mark_is_the_authors(self) -> None:
        model = _criteria(_stored("c1", ONE, "place"))
        new = CriterionEdit(
            text=EACH,
            evidence="e",
            weight="should",
            check_method="model_verdict",
            scope=PLACE,
        )

        edited = _apply([_edit(model[0]), new], model)

        assert (edited[1].id, edited[1].scope, edited[1].scope_by_author) == (
            "c2",
            PLACE,
            True,
        )

    def test_must_by_author_leaves_the_flag_as_it_is(self) -> None:
        model = _criteria(_stored("c1", EACH, "work"))
        edits = [_edit(model[0], scope="place")]
        edited = _apply(edits, model)

        [marked] = mark_must_by_author([(edited[0], None)], model=model, previous=())

        assert (marked.scope, marked.scope_by_author) == (PLACE, True)

    def test_the_safeguard_nets_a_models_place_but_never_the_authors(self) -> None:
        criteria = _criteria(
            _stored("c1", EACH, "place"),
            _stored("c2", EACH, "place", by_author=True),
            _stored("c3", ONE, "place", by_author=True),
            _stored("c4", ONE, "work", by_author=True),
        )

        assert item_scopes(criteria) == {
            "c1": WORK,
            "c2": PLACE,
            "c3": PLACE,
            "c4": WORK,
        }
        assert places_read_as_work(criteria) == frozenset({"c1"})


class TestRemarkLeavesTheAuthorsMark:
    def test_remark_does_not_ask_about_an_authors_mark(self) -> None:
        criteria = _criteria(
            _stored("c1", EACH, "place", by_author=True),
            _stored("c2", ONE, "place"),
            _stored(
                "c3",
                "Points",
                points=[
                    {
                        "id": "c3.p1",
                        "text": NONE_OF,
                        "scope": "place",
                        "scope_by_author": True,
                    },
                    {"id": "c3.p2", "text": ONE, "scope": "work"},
                ],
            ),
        )

        assert [i["id"] for i in items_to_mark(criteria, remark=True)] == [
            "c2",
            "c3.p2",
        ]
        assert items_to_mark(criteria) == ()


# ── normalize-scope ──────────────────────────────────────────────────


class TestWhatNormalizeFinds:
    def test_only_a_models_place_the_net_reads_as_work(self) -> None:
        criteria = _criteria(
            _stored("c1", EACH, "place"),
            _stored("c2", EACH, "place", by_author=True),
            _stored("c3", ONE, "place"),
            _stored("c4", EACH, "work"),
            _stored("c5", EACH),
            _stored(
                "c6",
                "Each point",
                points=[
                    {"id": "c6.p1", "text": NONE_OF, "scope": "place"},
                    {"id": "c6.p2", "text": ONE, "scope": "place"},
                ],
            ),
        )

        assert scopes_to_normalize(criteria) == {"c1": WORK, "c6.p1": WORK}

    def test_what_it_writes_is_what_the_safeguard_applies(self) -> None:
        """The lock of the one rule (xm6), over every kind of mark."""
        items = [
            (text, scope, by_author)
            for text in (EACH, ONE, "Функція area повертає площу кола.")
            for scope, by_author in (
                (None, None),
                ("place", None),
                ("place", True),
                ("work", None),
                ("work", True),
            )
        ]
        document = [
            _stored(f"c{n}", text, scope, by_author=by_author)
            for n, (text, scope, by_author) in enumerate(items, start=1)
        ]
        points = [
            {
                key: value
                for key, value in {**item, "id": f"c99.p{n}"}.items()
                if key in {"id", "text", "scope", "scope_by_author"}
            }
            for n, item in enumerate(document[:10], start=1)
        ]
        document.append(_stored("c99", "Points", points=points))
        criteria = _criteria(*document)

        written = with_scopes(document, scopes_to_normalize(criteria))

        after = criteria_from_document(written)
        assert item_scopes(after) == item_scopes(criteria)
        stored = {
            item.id: item.scope for c in after for item in (c.mandatory_points or (c,))
        }
        assert stored == item_scopes(after)
        assert set(scopes_to_normalize(criteria)) == {"c2", "c99.p2"}

    def test_it_has_no_rule_of_its_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Change what the safeguard reads, and the command follows."""
        monkeypatch.setattr(
            criteria_verdicts,
            "model_scope",
            lambda scope, text: WORK if scope else None,
        )
        criteria = _criteria(_stored("c1", ONE, "place"), _stored("c2", ONE))

        assert scopes_to_normalize(criteria) == {"c1": WORK}

    def test_a_normalized_list_has_nothing_left(self) -> None:
        criteria = _criteria(_stored("c1", EACH, "work"), _stored("c2", ONE, "place"))
        assert scopes_to_normalize(criteria) == {}


# ── whole_work_sign on the criteria screen ───────────────────────────


class TestWholeWorkSign:
    def test_the_first_sign_in_the_text(self) -> None:
        assert whole_work_sign(EACH) == "кожн"
        assert whole_work_sign(NONE_OF) == "немає"
        assert whole_work_sign("Uses no global state at all") == "no"
        assert whole_work_sign("At least two helpers, each tested") == "at least"
        assert whole_work_sign(ONE) is None

    def test_on_each_item_that_gets_a_verdict_and_never_stored(self) -> None:
        criteria = _criteria(
            _stored("c1", EACH, "place", by_author=True),
            _stored("c2", ONE, "place"),
            _stored(
                "c3",
                "Each point holds",
                points=[
                    {"id": "c3.p1", "text": NONE_OF, "scope": "work"},
                    {"id": "c3.p2", "text": ONE, "scope": "place"},
                ],
            ),
        )

        body = CriteriaInForceResponse(
            layer=CriteriaLayer.AUTHOR, criteria=criteria_views(criteria)
        ).model_dump(mode="json")

        shown = body["criteria"]
        assert [c["whole_work_sign"] for c in shown] == ["кожн", None, None]
        assert [p["whole_work_sign"] for p in shown[2]["mandatory_points"]] == [
            "немає",
            None,
        ]
        assert shown[0]["scope_by_author"] is True
        assert "scope_by_author" not in shown[1]
        assert all("whole_work_sign" not in c for c in criteria_to_document(criteria))

    def test_the_schema_names_it_for_the_interface(self) -> None:
        schema = CriteriaInForceResponse.model_json_schema(mode="serialization")
        criterion = schema["$defs"]["CriterionView"]["properties"]
        point = schema["$defs"]["MandatoryPointView"]["properties"]
        for properties in (criterion, point):
            field = properties["whole_work_sign"]
            assert "first sign of the whole work" in field["description"]
            assert {"type": "null"} in field["anyOf"]
