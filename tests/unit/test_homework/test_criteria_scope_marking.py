"""The pure parts of the scope marking of stored lists (task 13b, step 1).

What the model is asked about, how its answer is read, and how the marks go
into the stored document — the run itself, against the database, is in
``tests/integration/test_criteria_scope_marking_db.py``.
"""

from __future__ import annotations

import json
import re
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from scripts import criteria_admin

from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework.criteria_form import (
    ItemScope,
    author_criteria_from_document,
    criteria_from_document,
)
from course_supporter.homework.criteria_scope_marking import (
    STAGE_NAME,
    AnswerRefusedError,
    ListReport,
    Outcome,
    RunReport,
    UnmarkedList,
    estimate_usd,
    items_to_mark,
    read_answer,
    with_scopes,
)
from course_supporter.homework.criteria_verdicts import has_whole_work_sign
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.llm.registry import load_registry

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _form_2() -> list[dict[str, Any]]:
    """A list stored in form 2: no marks, as a v2 composition wrote it."""
    return [
        {
            "id": "c1",
            "text": "Функція рекурсивна",
            "evidence": "Виклик самої себе",
            "weight": "must",
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": ["рекурсія"],
            "mandatory_points": [],
        },
        {
            "id": "c2",
            "text": "Обробка країв",
            "evidence": "Гілки для n = 0 і n < 0",
            "weight": "should",
            "check_method": "mandatory_points",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [
                {"id": "c2.p1", "text": "n = 0 повертає 1"},
                {"id": "c2.p2", "text": "Жодного циклу"},
            ],
        },
    ]


_ALL = {"c1": ItemScope.PLACE, "c2.p1": ItemScope.PLACE, "c2.p2": ItemScope.WORK}


class TestItemsToMark:
    def test_a_criterion_with_its_evidence_and_each_point_with_its_text(
        self,
    ) -> None:
        items = items_to_mark(criteria_from_document(_form_2()))

        assert items == (
            {"id": "c1", "text": "Функція рекурсивна", "evidence": "Виклик самої себе"},
            {"id": "c2.p1", "text": "n = 0 повертає 1"},
            {"id": "c2.p2", "text": "Жодного циклу"},
        )

    def test_a_marked_item_is_not_asked_about(self) -> None:
        document = _form_2()
        document[0]["scope"] = "work"
        document[1]["mandatory_points"][1]["scope"] = "work"

        assert [
            item["id"] for item in items_to_mark(criteria_from_document(document))
        ] == ["c2.p1"]

    def test_a_fully_marked_list_has_nothing_to_ask(self) -> None:
        marked = with_scopes(_form_2(), _ALL)

        assert items_to_mark(criteria_from_document(marked)) == ()

    def test_remark_asks_about_the_marked_items_too(self) -> None:
        """``--remark`` (addendum 3): every judged item, as the model saw it."""
        marked = criteria_from_document(with_scopes(_form_2(), _ALL))

        assert items_to_mark(marked, remark=True) == items_to_mark(
            criteria_from_document(_form_2())
        )


class TestReadAnswer:
    _IDS = ("c1", "c2.p1", "c2.p2")

    def test_every_item_marked(self) -> None:
        answer = json.dumps({"c2.p2": "work", "c1": "place", "c2.p1": "place"})

        assert read_answer(answer, self._IDS) == _ALL

    @pytest.mark.parametrize(
        ("answer", "reason"),
        [
            pytest.param({"c1": "place", "c2.p1": "place"}, "unmarked", id="partial"),
            pytest.param(
                {"c1": "place", "c2.p1": "place", "c2.p2": "work", "c3": "work"},
                "not asked about: ['c3']",
                id="extra",
            ),
            pytest.param(
                {"c1": "місце", "c2.p1": "place", "c2.p2": "work"},
                "neither 'place' nor 'work' for ['c1']",
                id="translated",
            ),
            pytest.param(
                {"c1": None, "c2.p1": "place", "c2.p2": "work"},
                "neither",
                id="null",
            ),
            pytest.param(["c1", "c2.p1", "c2.p2"], "not an object", id="list"),
        ],
    )
    def test_anything_else_is_refused(self, answer: object, reason: str) -> None:
        with pytest.raises(AnswerRefusedError, match=reason.replace("[", r"\[")):
            read_answer(json.dumps(answer), self._IDS)

    def test_not_json_is_refused(self) -> None:
        with pytest.raises(AnswerRefusedError, match="not JSON"):
            read_answer("Here you go: {c1: place}", self._IDS)

    def test_the_reason_names_ids_not_texts(self) -> None:
        with pytest.raises(AnswerRefusedError) as refused:
            read_answer(json.dumps({"c1": "Функція рекурсивна"}), self._IDS)

        assert "Функція" not in str(refused.value)


class TestWithScopes:
    def test_only_the_marks_are_added(self) -> None:
        stored = _form_2()

        marked = with_scopes(stored, _ALL)

        assert stored == _form_2(), "the row as read is not changed in place"
        assert marked[0] == {**stored[0], "scope": "place"}
        assert marked[1] == {
            **stored[1],
            "mandatory_points": [
                {"id": "c2.p1", "text": "n = 0 повертає 1", "scope": "place"},
                {"id": "c2.p2", "text": "Жодного циклу", "scope": "work"},
            ],
        }
        assert "scope" not in marked[1]
        assert list(marked[0]) == [*stored[0], "scope"]

    def test_an_authors_edit_keeps_its_keys(self) -> None:
        """An edit stored before task 13a has no ``must_by_author``: none is added."""
        stored = _form_2()

        marked = with_scopes(stored, _ALL)

        assert all("must_by_author" not in criterion for criterion in marked)
        assert [c.scope for c in author_criteria_from_document(marked)] == [
            ItemScope.PLACE,
            None,
        ]

    def test_a_mark_is_replaced_in_its_place(self) -> None:
        """``--remark``: the new mark where the old one was, nothing else."""
        stored = with_scopes(_form_2(), _ALL)
        again = {"c1": ItemScope.WORK, "c2.p1": ItemScope.WORK, "c2.p2": ItemScope.WORK}

        remarked = with_scopes(stored, again)

        assert remarked[0] == {**stored[0], "scope": "work"}
        assert list(remarked[0]) == list(stored[0])
        assert [point["scope"] for point in remarked[1]["mandatory_points"]] == [
            "work",
            "work",
        ]
        assert remarked == with_scopes(_form_2(), again)

    def test_an_unknown_id_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"no items \['c9'\]"):
            with_scopes(_form_2(), {**_ALL, "c9": ItemScope.WORK})

    def test_a_mark_on_a_criterion_with_points_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="carries no scope of its own"):
            with_scopes(_form_2(), {**_ALL, "c2": ItemScope.WORK})


class TestEstimate:
    def _unmarked(self) -> UnmarkedList:
        document = _form_2()
        return UnmarkedList(
            layer=CriteriaLayer.MODEL,
            list_id=uuid.uuid4(),
            authored_document_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            course_node_id=uuid.uuid4(),
            document=document,
            items=items_to_mark(criteria_from_document(document)),
        )

    def test_the_first_rung_prices_the_rendered_request(self) -> None:
        stage = load_ladder_config(_REPO_ROOT / "config").get_stage(STAGE_NAME)
        registry = load_registry(_REPO_ROOT / "config" / "external_services.yaml")

        one = estimate_usd([self._unmarked()], stage=stage, registry=registry)
        two = estimate_usd(
            [self._unmarked(), self._unmarked()], stage=stage, registry=registry
        )

        assert one is not None and one > 0
        assert two == pytest.approx(2 * one)

    def test_the_output_is_priced_at_the_rungs_ceiling(self) -> None:
        """The first rung reasons; its reasoning is billed as output."""
        stage = load_ladder_config(_REPO_ROOT / "config").get_stage(STAGE_NAME)
        registry = load_registry(_REPO_ROOT / "config" / "external_services.yaml")
        rung = stage.ladder[0]
        model = registry.models[rung.model]
        assert rung.max_output_tokens is not None
        assert model.cost_per_1k is not None

        one = estimate_usd([self._unmarked()], stage=stage, registry=registry)

        assert one is not None
        ceiling = rung.max_output_tokens * model.cost_per_1k.output / 1000
        assert ceiling < one < ceiling + 0.01

    def test_the_prompt_renders_the_items_and_their_texts_only(self) -> None:
        stage = load_ladder_config(_REPO_ROOT / "config").get_stage(STAGE_NAME)
        rendered = load_prompt(stage.prompt_ref, base_path=_REPO_ROOT).render(
            items=list(self._unmarked().items)
        )

        assert rendered.user is not None
        shown = rendered.user.split("<items>\n", 1)[1].split("\n</items>", 1)[0]
        assert json.loads(shown) == list(self._unmarked().items)
        assert "weight" not in shown and "must" not in shown


class TestRender:
    def test_a_real_run_prints_ids_counts_calls_and_prices(self) -> None:
        marked, skipped = uuid.uuid4(), uuid.uuid4()
        call = uuid.uuid4()
        report = RunReport(
            dry_run=False,
            found_lists=2,
            found_items=5,
            lists=[
                ListReport(
                    layer=CriteriaLayer.MODEL,
                    list_id=marked,
                    outcome=Outcome.MARKED,
                    items=3,
                    place=2,
                    work=1,
                    call_id=call,
                    cost_usd=Decimal("0.000150"),
                ),
                ListReport(
                    layer=CriteriaLayer.AUTHOR,
                    list_id=skipped,
                    outcome=Outcome.ANSWER_REFUSED,
                    items=2,
                    reason="unmarked: ['c2']; not asked about: none",
                ),
            ],
        )

        out = criteria_admin.render(report)

        assert (
            f"model  {marked}  marked  place 2  work 1  call {call}  $0.000150" in out
        )
        assert f"author {skipped}  SKIPPED answer_refused" in out
        assert "marked 1  skipped 1  total $0.000150" in out

    def test_a_dry_run_prints_counts_and_the_estimate(self) -> None:
        out = criteria_admin.render(
            RunReport(dry_run=True, found_lists=4, found_items=17, estimate_usd=0.0021)
        )

        assert out.splitlines() == [
            "dry run: nothing sent, nothing written",
            "lists to mark: 4",
            "items to mark: 17",
            f"estimate (stage {STAGE_NAME}, first rung, output at its ceiling): "
            "$0.002100",
        ]


class TestTheStage:
    """The stage's prompt and ladder (task 13b, step 2, addendum 3)."""

    _MARKING_V1 = "prompts/criteria_scope_marking/v1.md"
    _MARKING_V2 = "prompts/criteria_scope_marking/v2.md"
    _BEGIN = "{# ── 13b addendum 3: examples of scope — begin ── #}"
    _END = "{# ── 13b addendum 3: examples of scope — end ── #}"

    def _block(self) -> str:
        raw = (_REPO_ROOT / self._MARKING_V2).read_text(encoding="utf-8")
        assert raw.count(self._BEGIN) == raw.count(self._END) == 1
        return raw[raw.index(self._BEGIN) + len(self._BEGIN) : raw.index(self._END)]

    def test_the_stage_reads_v2(self) -> None:
        stage = load_ladder_config(_REPO_ROOT / "config").get_stage(STAGE_NAME)
        assert stage.prompt_ref == self._MARKING_V2

    def test_v2_is_v1_with_one_marked_block_of_examples(self) -> None:
        items = [{"id": "c1", "text": "Функція рекурсивна", "evidence": "Виклик"}]
        v1 = load_prompt(self._MARKING_V1, base_path=_REPO_ROOT).render(items=items)
        v2 = load_prompt(self._MARKING_V2, base_path=_REPO_ROOT).render(items=items)

        assert v2.user == v1.user
        assert v2.system is not None
        block = self._block()
        assert block.strip() in v2.system
        assert v2.system.replace(block, "", 1) == v1.system

    def test_the_examples_agree_with_the_net(self) -> None:
        """Each example of ``place`` has no sign of the whole work; each of
        ``work`` that is a count, "each of", an absence or an agreement has
        one — the prompt and the safeguard's net read the same rule."""
        examples = re.findall(
            r'^- "(.+?)" → `(place|work)`:\s+(\S+ \S+)', self._block(), re.M
        )
        assert len(examples) == 7
        for text, scope, kind in examples:
            if scope == "place":
                assert not has_whole_work_sign(text), text
            elif kind != "the size":
                assert has_whole_work_sign(text), text
        assert [scope for _, scope, _ in examples].count("place") == 2

    def test_the_first_rung_is_the_composers_and_the_cheap_tier_below(self) -> None:
        ladders = load_ladder_config(_REPO_ROOT / "config")
        marking = ladders.get_stage(STAGE_NAME).ladder
        composer = ladders.get_stage("criteria_decomposition").ladder

        assert (marking[0].provider, marking[0].model) == (
            composer[0].provider,
            composer[0].model,
        )
        assert marking[0].max_output_tokens == composer[0].max_output_tokens
        assert [(rung.provider, rung.model) for rung in marking[1:]] == [
            ("mistral", "mistral-small-latest"),
            ("deepseek", "deepseek-flash"),
            ("gemini", "gemini-3.5-flash-lite"),
        ]
