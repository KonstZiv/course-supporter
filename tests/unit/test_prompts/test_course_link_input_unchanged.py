"""Places below the score threshold never reach the explanation model (task 10).

The product owner's decision of 2026-11-13: a place the search found with a
score below ``MIN_COURSE_LINK_SCORE`` is kept in the row for review and is not
shown to the model (production 2026-11-12: two places of 0.14, both given).

Lock ґ — the model's input for a criterion without a low place is what it was
before the decision, byte for byte. The digest was taken on ``main`` before the
threshold (f797553), on the search's row below as it stands without its weak
places; the same row WITH its weak places — a weak third place of c2, c3 left
with only weak ones — renders to the same digest, because they are not shown.
A change of any byte the model reads is then a decision made on purpose, with a
new digest in this file.

The explanation prompt v3 (2026-11-13) is such a decision: the stage reads
``prompts/review_explanation/v3.md`` since, so the request is rendered by the
stage's own prompt and pinned anew. v3 moves the system message alone: the
digest taken on main is kept for v2's request, which v2 still renders, and the
user message — the only part the course links reach — is v2's byte for byte.

The explanation prompt v4 (task 13, 2026-11-23) is the next: the stage's
request is rendered by v4 from the input the stage builds now — with the
limit of examples — and pinned anew; v3's request, rendered from the input
without it as v3's stage built it, keeps the digest taken for v3. The weak
places still change not a byte of either.

The explanation prompt v5 (task 12b, 2026-12-03) moves the system message
alone on this input, whose rows carry no rung: the stage's request is pinned
anew, and v4 keeps its digest on the same input.

The explanation prompt v6 (task 13b, step 2, 2026-12-07) adds to the user
message the list of the work's changed blocks — empty on this input, a first
attempt — and nothing else the links reach: the stage's request is pinned
anew, and v5 keeps its digest on the same input.
"""

from __future__ import annotations

import uuid

from course_supporter.agents import review_explainer
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework.course_links import (
    CriterionLinks,
    FoundCourseLinks,
    LinkCandidate,
)
from course_supporter.homework.review_explanation import links_to_show
from course_supporter.homework.verdict_explanation import (
    example_limits,
    explanation_facts,
)
from course_supporter.storage.document_segment_repository import SegmentAnchor
from tests.unit.test_prompts.test_text_stage_inputs_unchanged import (
    _CRITERIA,
    _ROWS,
    _WORK,
    _digest,
    _rendered,
    _the_stages_prompt,
)

# sha256 of the rendered request (system, NUL, user) for ``_WITHOUT_WEAK``:
# v2's, taken on main before the threshold; v3's (2026-11-13), re-taken on
# purpose — only its system message differs; and the stage's since prompt v4
# (task 13, 2026-11-23), re-taken on purpose — its request shows the limit of
# examples.
#
# All three re-taken on purpose by DD-SP-DQ (2026-11-27): the shared input's c3
# is a "may" the work does not have, so the request no longer lists it among
# the criteria nor among the places of the course — nothing else in it moved.
#
# The stage's re-taken on purpose by task 12b (2026-12-03): the stage reads
# prompt v5, whose system message adds the rung of the hint; v4's digest is
# kept for v4's request on the same input. Re-taken the same day, on purpose:
# v5's rungs 2 and 3 sharpened after the paid measurement (before:
# bfe4a3f9…).
#
# The stage's re-taken on purpose by task 13b, step 2 (2026-12-07): the stage
# reads prompt v6, whose user message adds the (here empty) list of the work's
# changed blocks; v5's digest is kept for v5's request on the same input.
_V2_REQUEST_DIGEST = "4383360f5b17c5b94e40a3e14434e644741374ab7ce506f34ab88043f94a4087"
_V3_REQUEST_DIGEST = "965399c2d2f5f5f6b2dbfc6474880e3dce02e9f0811a67340d6d3bddb966a608"
_V4_REQUEST_DIGEST = "4f8ba0a5fb7565ef97d3c749dc8744f7db924ab9e3929629318609bdd5c01961"
_V5_REQUEST_DIGEST = "3d3c301b913df0a06439a328e8f86946ea1715736cc282eef2fe5d00448f7e69"
_REQUEST_DIGEST = "0fc8f09e4b2a80d60502498d401c1b0977b4f9cdc4aa2469824aa3c10060e975"


def _place(title: str, paragraph: int, confidence: float) -> LinkCandidate:
    return LinkCandidate(
        segment_id=uuid.uuid4(),
        authored_document_id=uuid.uuid4(),
        material_title=title,
        source_type="text",
        anchor=SegmentAnchor("paragraph", paragraph, paragraph + 1),
        excerpt=f"Початок: {title}",
        later_in_course=False,
        confidence=confidence,
        matched_concepts=("testing",),
    )


def _row(**kept: list[LinkCandidate]) -> FoundCourseLinks:
    return FoundCourseLinks(
        criteria=tuple(
            CriterionLinks(item_id=item_id, candidates=tuple(places))
            for item_id, places in kept.items()
        )
    )


# c2, c3 and c4 are the unmet criteria of the shared input; c3 has no place.
_WITHOUT_WEAK = _row(
    c2=[_place("Рекурсія", 3, 0.9), _place("Функції", 1, 0.55)],
    c3=[],
    c4=[
        _place("Лекція 3", 2, 0.8),
        _place("Відео", 4, 0.31),
        _place("Практикум", 6, 0.3),
    ],
)
# The same row as the search keeps it now: c2 gets a weak third place and c3
# only weak ones (0.14 twice, as on production); c4 is full already.
_WITH_WEAK = _row(
    c2=[
        _place("Рекурсія", 3, 0.9),
        _place("Функції", 1, 0.55),
        _place("Фінальний проєкт", 2, 0.29),
    ],
    c3=[_place("Фінальний проєкт", 5, 0.14), _place("Підсумок", 7, 0.14)],
    c4=list(_WITHOUT_WEAK.candidates_of("c4")),
)


def _context(found: FoundCourseLinks, *, task_13: bool = True) -> dict[str, object]:
    """The prompt's variables; ``task_13`` — as the stage builds them since
    (the list of task 13b too: empty on a first attempt, unread before v6)."""
    facts = explanation_facts(_CRITERIA, _ROWS, layer=CriteriaLayer.MODEL)
    shown = review_explainer.ExplanationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        facts=facts,
        submission_text=_WORK,
        language="Ukrainian",
        course_links=links_to_show(facts.unmet, found),
        example_limits=example_limits(len(_CRITERIA)) if task_13 else None,
        work_changes=() if task_13 else None,
    )
    return review_explainer.render_context(shown)


def _request(found: FoundCourseLinks, ref: str | None = None) -> str:
    """The request's digest, by ``ref`` from the input its stage built, or
    else by the stage's own prompt from the input the stage builds now."""
    if ref is None:
        return _digest(_the_stages_prompt(), _context(found))
    return _digest(ref, _context(found, task_13=False))


def test_a_request_without_weak_places_is_byte_for_byte_the_same() -> None:
    assert _request(_WITHOUT_WEAK) == _REQUEST_DIGEST


def test_weak_places_in_the_row_change_not_a_byte_of_the_request() -> None:
    assert _request(_WITH_WEAK) == _REQUEST_DIGEST


def test_v3_moved_the_system_message_alone() -> None:
    """v2 still renders the request pinned on main; v3 renders the same user
    message — the links in it — and another system message."""
    v2, v3 = "review_explanation/v2.md", "review_explanation/v3.md"
    for found in (_WITHOUT_WEAK, _WITH_WEAK):
        assert _request(found, v2) == _V2_REQUEST_DIGEST
        assert _request(found, v3) == _V3_REQUEST_DIGEST
        system, user = _rendered(v3, _context(found, task_13=False))
        v2_system, v2_user = _rendered(v2, _context(found, task_13=False))
        assert user == v2_user
        assert system != v2_system


def test_v5_moved_the_system_message_alone() -> None:
    """v4 still renders the request pinned for it; v5 renders the same user
    message — no row of this input has a rung — and another system message
    (task 12b)."""
    v4, v5 = "review_explanation/v4.md", "review_explanation/v5.md"
    for found in (_WITHOUT_WEAK, _WITH_WEAK):
        assert _digest(v4, _context(found)) == _V4_REQUEST_DIGEST
        system, user = _rendered(v5, _context(found))
        v4_system, v4_user = _rendered(v4, _context(found))
        assert user == v4_user
        assert system != v4_system


def test_v6_moved_the_user_message_by_the_empty_list_alone() -> None:
    """v5 still renders the request pinned for it; v6 renders v5's user message
    with the empty list of the work's changed blocks before the submission, the
    links as they were (task 13b, step 2). The stage's own prompt since M-66,
    v7, renders v6's request byte for byte: this section has no guide."""
    v5, v6 = "review_explanation/v5.md", "review_explanation/v6.md"
    slot = "<work_changes>\n[]\n</work_changes>\n\n"
    for found in (_WITHOUT_WEAK, _WITH_WEAK):
        assert _digest(v5, _context(found)) == _V5_REQUEST_DIGEST
        _, user = _rendered(v6, _context(found))
        _, v5_user = _rendered(v5, _context(found))
        head, tail = user.split("### The blocks of the work changed", 1)
        assert head + tail.split(slot, 1)[1] == v5_user
        assert _rendered(_the_stages_prompt(), _context(found)) == (
            _rendered(v6, _context(found))
        )
