"""The criterion form of task 08: what a task's criteria list is made of.

Purpose:
    A task version's criteria list is composed once, by a model, and then read
    by every review of that version, by the author's edit routes and by the
    verdicts of task 09b, which point at single criteria and points. All of
    them read the one form defined here: data models and pure functions, no
    session and no model call, so the agent that composes a list, the service
    that stores it and the routes that edit it judge a document the same way.

Interface:
    :class:`Criterion` and :class:`MandatoryPoint` — a criterion as stored in
    ``task_criteria_lists.criteria`` and ``task_criteria_overrides.criteria``.
    :class:`CriterionDraft` — a criterion as its composer writes it: everything
    but the identifiers, which are the code's.
    :class:`CriterionEdit` and :class:`MandatoryPointEdit` — a criterion as the
    author sends it in an edit: identifiers only for what the author kept.
    :func:`compose_criteria` — drafts to criteria: identifiers assigned,
    concepts kept only when the input had them (:func:`keep_input_concepts`).
    Its result, :class:`CriteriaComposition`, is what one composition yields.
    :func:`criteria_from_document` and :func:`criteria_to_document` — the
    stored JSON document and back, the whole form checked on the way in.
    :func:`author_criteria_from_document` — the author's edit, read so that
    every criterion carries ``must_by_author``; :func:`author_musts` — the
    criteria the author made mandatory themselves.
    :func:`check_methods_for` — the check methods a task type admits.
    :class:`ItemScope` — what the verdict of an item depends on: one place of
    the work or the whole work (task 13b, step 1).
    :data:`WHOLE_WORK_SIGNS` — the net under a model's ``place``;
    :func:`model_scope` — the mark stored for a model's mark;
    :func:`whole_work_sign` — the first sign of the whole work in a text.

The author's own "must" (the product owner's decision of 2026-11-17):
    A criterion of the author's edit carries ``must_by_author``: whether the
    author made it mandatory themselves, or kept a "must" the model put. The
    edit service sets it once, when the edit is stored
    (``criteria_edit_service.mark_must_by_author``), and only these criteria
    make the pass strict (``criteria_verdicts.pass_decision``). The model's
    list never carries it: the field is ``None`` there and is not stored, so
    a list composed in this form is stored exactly as before. An edit stored
    before the field reads ``False`` for every criterion — the rows are not
    rewritten.

What an item depends on (task 13b, step 1, ratified 2026-12-04):
    The item that gets a verdict carries ``scope`` (:class:`ItemScope`):
    ``place`` — the verdict depends on one place of the work, the block its
    quote stands in; ``work`` — on the whole work ("exactly three tasks",
    "in each of the tasks", "no print"). A criterion without mandatory points
    carries it itself; a criterion with points carries it on each point, and
    its own is empty. The composer writes it (form 3), the author may change
    it, and ``scripts/criteria_admin.py mark-scope`` writes it into the lists
    stored before. Empty is not stored, as ``must_by_author``: a list without
    the marks reads and is written byte for byte as before. Reading such a
    list is right; what an item without the mark means is the rule of the
    next step.

Whose mark it is (task 13b, step 3, ratified 2026-12-09):
    A model's mark — the composer's, or the administrator's marking — is
    stored through the net (:func:`model_scope`): ``place`` on a text with a
    sign of the whole work (:data:`WHOLE_WORK_SIGNS`) is stored as ``work``,
    so what is stored is what the safeguard applies. A mark the author set
    is stored as set, with ``scope_by_author`` ``True``
    (``criteria_edit_service.apply_edit``), and neither the net nor the
    marking's ``--remark`` touches it. A ``place`` the author sends on a text
    with a sign is theirs even when the stored mark is ``place`` already: the
    editor warns there, so it is a choice. ``scope_by_author`` is not stored
    when ``None``, so a list without it is written byte for byte as before.

Extending:
    The form is versioned: :data:`CRITERIA_FORM_VERSION` is stored with every
    list, and the form is the response contract of
    ``prompts/criteria_decomposition/v3.md`` and of the two after it, which
    add no field: ``v4.md`` — examples of ``scope``, ``v5.md`` — the author's
    guide and expectations (M-66). A new form is a new prompt file,
    a new version number and readers that know both — never an in-place edit
    of this one, because lists composed in it stay in storage. Form 3 adds
    ``scope``, optional on the stored form, so one reader reads both 2 and 3.
    ``must_by_author`` is no new form: it is not the composer's, and every
    list stored without it reads as it did.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Final, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from course_supporter.concept_dedup import normalization_key
from course_supporter.criteria_kinds import (
    CRITERION_ID_PATTERN,
    POINT_ID_PATTERN,
    WeightCategory,
)
from course_supporter.models.source import AssignmentType
from course_supporter.models.stored_read import read_stored_with

if TYPE_CHECKING:
    import uuid

CRITERIA_FORM_VERSION: Final = 3
"""The form this module defines, as ``task_criteria_lists.form_version`` stores it.

Version 1 is the ``{statement, evidence}`` pair of ``task_criteria`` and of
``prompts/criteria_decomposition/v1.md``; version 2 adds identifiers, weight
categories, check methods, concepts and mandatory points; version 3
(``v3.md``, task 13b) adds ``scope`` on every item that gets a verdict. The
stored form reads 2 and 3 alike: ``scope`` is optional there.
"""

# The limits of decision 17 (``TASK.md`` section 9). The decision sets them for
# the author's edit; they bind the model's list as well, because the author
# edits by replacing the WHOLE list: a list the model may hold but the author
# may not send back would have the author's first edit refused over text the
# author never wrote.
MAX_CRITERIA: Final = 60
MAX_TEXT_CHARS: Final = 600
"""A criterion's text and its evidence, each."""
MAX_POINTS: Final = 10
"""Mandatory points of one criterion."""
MAX_POINT_CHARS: Final = 300
MAX_CONCEPTS: Final = 10
"""Concepts of one criterion."""


WEIGHT_NUMBERS: Final[Mapping[WeightCategory, int]] = MappingProxyType(
    {WeightCategory.MUST: 3, WeightCategory.SHOULD: 2, WeightCategory.MAY: 1}
)
"""What each weight category counts for (``TASK.md`` 3.1)."""


class CheckMethod(StrEnum):
    """How a criterion is checked (``TASK.md`` 3.1).

    * ``MODEL_VERDICT`` — a reviewing model judges the submission against the
      criterion's text and evidence.
    * ``MANDATORY_POINTS`` — the criterion holds when each of its mandatory
      points is present; the points travel with the criterion.
    * ``CODE_TEST`` — a check by running code. Nothing runs code tests in the
      first echelon, so every such criterion carries ``soft_descent`` and is
      judged by a model verdict meanwhile (``03-BINDING.md`` 2.4).
    """

    MODEL_VERDICT = "model_verdict"
    MANDATORY_POINTS = "mandatory_points"
    CODE_TEST = "code_test"


class ItemScope(StrEnum):
    """What the verdict of an item depends on (task 13b, step 1).

    * ``PLACE`` — one place of the work: the block the item's quote stands in.
    * ``WORK`` — the whole work: a count ("exactly three", "at least two"),
      "each of" / "all", the absence of something ("no print"), the agreement
      of two places, the size of the work.

    The composer writes ``work`` when in doubt (``v3.md``). An item stored
    without the mark has none (``None``); what that means is the next step's
    rule, not this form's.
    """

    PLACE = "place"
    WORK = "work"


WHOLE_WORK_SIGNS: Final[tuple[str, ...]] = (
    # a count
    "рівно",
    "щонайменше",
    "щонайбільше",
    "не менше",
    "не більше",
    "exactly",
    "at least",
    "at most",
    "no more than",
    # each of / all
    "кожн",
    "кожен",
    "усі",
    "усіх",
    "всі",
    "всіх",
    "будь-як",
    "обидв",
    "обох ",
    "обом",
    "each",
    "every",
    "all ",
    "any ",
    "both ",
    # an absence
    "без ",
    "немає",
    "жодн",
    "жоден",
    "відсутн",
    "не використ",
    "не міст",
    "лише ",
    "тільки ",
    "no ",
    "none",
    "without",
    "never",
    "does not ",
    "doesn't",
    "do not ",
    "don't",
    "only ",
    # the agreement of two places
    "узгод",
    "відповіда",
    "збіга",
    "consistent",
    "match",
)
"""The signs of an item of the whole work in its text (addendum 3, 2026-12-07).

The safety net under a ``place`` mark a model wrote: the marking of the
stored lists on prod (2026-12-07) put ``place`` on "each of the three tasks
has a section" — the very case of 2026-12-04 the safeguard by blocks exists
for. A model's ``place`` on a text with one of these is stored as ``work``
(:func:`model_scope`, step 3, ratified 2026-12-09) and read as ``work`` by the
safeguard (``criteria_verdicts.item_scopes``); a ``work`` mark and a missing
one are never narrowed, and a mark the author set (``scope_by_author``) is
never touched. The four kinds of the composer's rule
(``prompts/criteria_decomposition/v3.md``): a count, "each of" / "all", an
absence, the agreement of two places — in Ukrainian and English. "Only" is an
absence: of anything else.

Each sign is a word's beginning, read in lower case: it matches a word that
starts with it, whatever its ending (``кожн`` — ``кожній``, ``кожного``), and
never inside a word (``each`` is not in ``reach``). A sign that ends with a
space is a whole word (``all`` — not ``allows``; ``без`` — not
``безпечно``); one of two words matches across any whitespace, and an
apostrophe is either of the two in use. Some signs are not signs beside some
words (:data:`_NO_SIGN_BESIDE`). The net only ever widens: a sign read where
none was meant costs a kept "met", never a wrong one.
"""

_NO_SIGN_BESIDE: Final[Mapping[str, tuple[str, str]]] = MappingProxyType(
    {
        "відповіда": ("", r"(?!льн|\w*\s+на\s+(?:за)?питан[нь])"),
        "лише ": (r"(?<!\bне\s)", ""),
        "only ": (r"(?<!\w-)", ""),
        "does not ": ("", r"(?!\s+exist(?!\w))"),
        "doesn't": ("", r"(?!\s+exist(?!\w))"),
    }
)
"""What must not stand right before and right after a sign, by the sign.

``відповіда`` is the agreement of two places («значення відповідають таблиці»),
but before «на питання» or «на запитання» it is an answer that is there
(DD-SP-DY) — an item of one file; «відповідальність» is another word, and so is
"read-only". "When the key does not exist" is a condition of one function, not
an absence from the work, and «не лише» is the opposite of "only".
"""


def _sign_pattern(sign: str) -> str:
    """One sign as a pattern: a word's beginning, a whole word with a space."""
    body = r"\s+".join(re.escape(word) for word in sign.split())
    body = body.replace("'", "['\u2019]")
    if sign.endswith(" "):
        body += r"(?!\w)"
    before, after = _NO_SIGN_BESIDE.get(sign, ("", ""))
    return rf"(?<!\w){before}{body}{after}"


# One group a sign, so a match names the sign it is (:func:`whole_work_sign`).
_WHOLE_WORK: Final = re.compile(
    "|".join(f"({_sign_pattern(sign)})" for sign in WHOLE_WORK_SIGNS)
)


def whole_work_sign(text: str) -> str | None:
    """The first sign of the whole work in ``text``, as the net lists it.

    The sign that stands first in the text (:data:`WHOLE_WORK_SIGNS`), without
    the space that makes a sign a whole word; ``None`` — the text has none.

    >>> whole_work_sign("Each of the three tasks has a Goal section")
    'each'
    >>> whole_work_sign("The function returns the area") is None
    True
    """
    found = _WHOLE_WORK.search(text.lower())
    if found is None or found.lastindex is None:
        return None
    return WHOLE_WORK_SIGNS[found.lastindex - 1].strip()


def has_whole_work_sign(text: str) -> bool:
    """Whether ``text`` has a sign of the whole work (:data:`WHOLE_WORK_SIGNS`)."""
    return whole_work_sign(text) is not None


def model_scope(scope: ItemScope | None, text: str) -> ItemScope | None:
    """The mark to store, and to read, for a mark a model wrote on ``text``.

    ``place`` on a text with a sign of the whole work (:data:`WHOLE_WORK_SIGNS`)
    is ``work``; any other mark, or none, is as written. The one net of the
    model's mark (step 3, ratified 2026-12-09): the composition stores it
    (:func:`compose_criteria`), the administrator's marking writes it
    (``criteria_scope_marking``), and the safeguard reads every mark but the
    author's through it (``criteria_verdicts.item_scopes``) — so what is
    stored is what is applied. A mark the author set is never passed here.

    >>> model_scope(ItemScope.PLACE, "Each of the three tasks has a Goal")
    <ItemScope.WORK: 'work'>
    >>> model_scope(ItemScope.PLACE, "The function returns the area")
    <ItemScope.PLACE: 'place'>
    """
    if scope is ItemScope.PLACE and has_whole_work_sign(text):
        return ItemScope.WORK
    return scope


def check_methods_for(task_type: str) -> frozenset[CheckMethod]:
    """The check methods a criterion of a task of ``task_type`` may have.

    ``code_test`` belongs to projects alone: a short task and a task never get
    one (decision 15), and neither does a test, which is answered by choosing
    options rather than by code.

    >>> sorted(method.value for method in check_methods_for("project"))
    ['code_test', 'mandatory_points', 'model_verdict']
    >>> sorted(method.value for method in check_methods_for("task"))
    ['mandatory_points', 'model_verdict']
    """
    if task_type == AssignmentType.PROJECT:
        return frozenset(CheckMethod)
    return frozenset(CheckMethod) - {CheckMethod.CODE_TEST}


def criterion_id(number: int) -> str:
    """The identifier of the ``number``-th criterion of a list, counted from 1.

    >>> criterion_id(3)
    'c3'
    """
    return f"c{number}"


def point_id(criterion: str, number: int) -> str:
    """The identifier of a criterion's ``number``-th mandatory point, from 1.

    >>> point_id("c3", 2)
    'c3.p2'
    """
    return f"{criterion}.p{number}"


_Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_CHARS),
]
_PointText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_POINT_CHARS),
]
_Concept = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _absent(value: object) -> bool:
    """Whether an optional mark is absent — then it is neither stored nor sent.

    ``must_by_author`` on the model's list; ``scope`` on a list stored before
    the mark, or on a criterion whose points carry it; ``scope_by_author`` on
    a mark the author did not set.
    """
    return value is None


_SCOPE_DESCRIPTION: Final = (
    "What the verdict of this item depends on: ``place`` — one place of the "
    "work, the block its quote stands in; ``work`` — the whole work. Carried "
    "by the item that gets a verdict: a criterion without mandatory points, "
    "or each mandatory point. Absent from a criterion with points and from a "
    "list stored before the mark."
)
_SCOPE_BY_AUTHOR_DESCRIPTION: Final = (
    "``true`` — the author set this item's ``scope`` themselves, and it is "
    "read as set; absent — the model's mark, which a ``place`` on a text with "
    "a sign of the whole work never is (it is stored as ``work``)."
)
_SCOPE_EDIT_DESCRIPTION: Final = (
    "What the verdict of this item depends on: ``place`` — one place of the "
    "work; ``work`` — the whole work. On a criterion without mandatory points "
    "or on each mandatory point; a criterion with points that sends its own "
    "is refused. Omitted — an item kept by its ``id`` keeps its mark in the "
    "list being edited, a new one has none."
)


def _points_follow_method(method: CheckMethod, points: int) -> None:
    """Mandatory points belong to the ``mandatory_points`` method, and it to them."""
    if method is CheckMethod.MANDATORY_POINTS and not points:
        raise ValueError(
            "check_method 'mandatory_points' needs a non-empty mandatory_points list"
        )
    if method is not CheckMethod.MANDATORY_POINTS and points:
        raise ValueError(
            "mandatory_points must be empty unless check_method is "
            f"'mandatory_points' (it is {method.value!r})"
        )


def _scope_on_the_judged_item(scope: ItemScope | None, points: int) -> None:
    """A criterion with points carries no ``scope``: its points get the verdicts."""
    if points and scope is not None:
        raise ValueError(
            "a criterion with mandatory points carries no scope of its own; "
            "each point carries its own"
        )


def _author_set_a_scope(scope: ItemScope | None, by_author: bool | None) -> None:
    """``scope_by_author`` marks a ``scope``: without one it says nothing."""
    if by_author is not None and scope is None:
        raise ValueError("scope_by_author goes with a scope")


class MandatoryPoint(BaseModel):
    """One mandatory point of a criterion — one thing a reviewer finds or not."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, StringConstraints(pattern=POINT_ID_PATTERN)]
    text: _PointText
    scope: ItemScope | None = Field(
        default=None, exclude_if=_absent, description=_SCOPE_DESCRIPTION
    )
    scope_by_author: bool | None = Field(
        default=None, exclude_if=_absent, description=_SCOPE_BY_AUTHOR_DESCRIPTION
    )

    @model_validator(mode="after")
    def _check_scope(self) -> Self:
        _author_set_a_scope(self.scope, self.scope_by_author)
        return self


class Criterion(BaseModel):
    """One criterion of a task version, as storage keeps it and readers take it.

    ``id`` is the code's, unique in its list and fixed for the list's life; a
    mandatory point's ``id`` extends it (``c3`` → ``c3.p1``), so a point can be
    named on its own and still says whose it is. The weight number is
    computed, never stored.

    ``must_by_author`` is the author's layer's alone (module): ``True`` — the
    author made this "must" mandatory themselves; ``False`` — they did not;
    ``None`` — the model's list, which has no such mark. ``None`` is neither
    stored nor answered, so the model's list keeps its form.

    ``scope`` (:class:`ItemScope`) is the mark of the item that gets a verdict:
    here on a criterion without mandatory points, on each point otherwise —
    a criterion with points carries none of its own. ``None`` is neither
    stored nor answered, as ``must_by_author``. ``scope_by_author`` — ``True``
    when the author set the mark themselves (the edit service, step 3); ``None``
    — the model's mark, stored through the net (:func:`model_scope`). Not
    stored when ``None``, so the lists without it are written byte for byte.

    >>> criterion = Criterion(
    ...     id="c1",
    ...     text="Handles an empty list",
    ...     evidence="returns [] for []",
    ...     weight="should",
    ...     check_method="model_verdict",
    ...     soft_descent=False,
    ...     concepts=(),
    ...     mandatory_points=(),
    ... )
    >>> criterion.weight_number
    2
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, StringConstraints(pattern=CRITERION_ID_PATTERN)]
    text: _Text
    evidence: _Text
    weight: WeightCategory
    check_method: CheckMethod
    soft_descent: bool
    concepts: Annotated[tuple[_Concept, ...], Field(max_length=MAX_CONCEPTS)]
    mandatory_points: Annotated[
        tuple[MandatoryPoint, ...], Field(max_length=MAX_POINTS)
    ]
    must_by_author: bool | None = Field(
        default=None,
        exclude_if=_absent,
        description=(
            "The author's edit only: ``true`` — the author made this ``must`` "
            "mandatory for the pass themselves; ``false`` — not (a ``must`` the "
            "automatic check proposed weighs in the score alone). Absent from the "
            "model's list."
        ),
    )
    scope: ItemScope | None = Field(
        default=None, exclude_if=_absent, description=_SCOPE_DESCRIPTION
    )
    scope_by_author: bool | None = Field(
        default=None, exclude_if=_absent, description=_SCOPE_BY_AUTHOR_DESCRIPTION
    )

    @property
    def weight_number(self) -> int:
        """What the criterion counts for, by its weight category."""
        return WEIGHT_NUMBERS[self.weight]

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        _points_follow_method(self.check_method, len(self.mandatory_points))
        _scope_on_the_judged_item(self.scope, len(self.mandatory_points))
        _author_set_a_scope(self.scope, self.scope_by_author)
        if self.must_by_author and self.weight is not WeightCategory.MUST:
            raise ValueError(
                f"must_by_author marks a 'must' criterion; {self.id} weighs "
                f"{self.weight.value!r}"
            )
        # Nothing runs code tests in the first echelon, so the mark and the
        # method go together; an executor would make code_test without the
        # mark legal, and this rule is where that change lands.
        if self.soft_descent != (self.check_method is CheckMethod.CODE_TEST):
            raise ValueError(
                "soft_descent marks exactly the code_test criteria while "
                "nothing runs code tests"
            )
        prefix = f"{self.id}.p"
        ids = [point.id for point in self.mandatory_points]
        if not all(i.startswith(prefix) for i in ids):
            raise ValueError(f"the point ids of {self.id} must start with {prefix!r}")
        if len(set(ids)) != len(ids):
            raise ValueError(f"the point ids of {self.id} repeat")
        return self


class MandatoryPointDraft(BaseModel):
    """A mandatory point as its composer writes it: its text and its ``scope``.

    No identifier, as in :class:`CriterionDraft`: one sent is refused as an
    extra field. ``scope`` is required — a point is an item that gets a
    verdict, and form 3 marks every such item.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: _PointText
    scope: ItemScope


class CriterionDraft(BaseModel):
    """A criterion as its composer writes it: everything but the identifiers.

    The model answers with one draft per criterion
    (``prompts/criteria_decomposition/v5.md``, form 3). Identifiers and the
    soft-descent mark are not fields — :func:`compose_criteria` assigns both —
    so a draft that brings its own is refused as an extra field rather than
    trusted; a mandatory point is ``{text, scope}``
    (:class:`MandatoryPointDraft`), without an identifier for the same reason.
    ``concepts`` is the composer's claim, and :func:`keep_input_concepts`
    decides which of them survive.

    ``scope`` (:class:`ItemScope`) is on the item that gets a verdict: a draft
    without mandatory points carries it, a draft with points carries it on
    each point and none of its own. A draft that leaves a mark out is
    refused: the mark is information the list cannot have otherwise.

    The two lists default to empty: an answer that leaves out an empty list
    says the same as ``[]``, and refusing it would buy a paid retry for no
    information.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: _Text
    evidence: _Text
    weight: WeightCategory
    check_method: CheckMethod
    scope: ItemScope | None = None
    mandatory_points: Annotated[
        tuple[MandatoryPointDraft, ...], Field(max_length=MAX_POINTS)
    ] = ()
    concepts: Annotated[tuple[_Concept, ...], Field(max_length=MAX_CONCEPTS)] = ()

    @model_validator(mode="after")
    def _check_points(self) -> Self:
        _points_follow_method(self.check_method, len(self.mandatory_points))
        _scope_on_the_judged_item(self.scope, len(self.mandatory_points))
        if not self.mandatory_points and self.scope is None:
            raise ValueError(
                "a criterion without mandatory points needs scope: 'place' or 'work'"
            )
        return self


READ_ONLY_FIELDS: Final = frozenset(
    {"whole_work_sign", "scope_by_author", "soft_descent"}
)
"""What the reading shows on an item and an edit does not set: the code's own.

An edit that sends them is taken and the values are dropped (the coordinator's
decision of 2026-12-16), so that a body read, changed and sent back is an edit.
"""


class _SentByAuthor(BaseModel):
    """An item of the author's edit: :data:`READ_ONLY_FIELDS` dropped unread.

    Dropped before the fields are read, so no value of theirs reaches the edit
    service; any other field the form does not have is refused.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _drop_read_only(cls, sent: object) -> object:
        if not isinstance(sent, Mapping):
            return sent
        return {key: sent[key] for key in sent if key not in READ_ONLY_FIELDS}


class MandatoryPointEdit(_SentByAuthor):
    """A mandatory point as the author sends it in an edit of a list.

    ``id`` names a point of the list being edited, which the edit keeps; a
    point without one is new, and the code gives it the next identifier of
    its criterion (``TASK.md`` section 9, decisions 17 and 21).

    ``scope`` — see :class:`CriterionEdit`.
    """

    id: Annotated[str, StringConstraints(pattern=POINT_ID_PATTERN)] | None = None
    text: _PointText
    scope: ItemScope | None = Field(default=None, description=_SCOPE_EDIT_DESCRIPTION)


class CriterionEdit(_SentByAuthor):
    """A criterion as the author sends it: the stored form, identifiers optional.

    The author replaces the whole list and may change every field of a
    criterion (``TASK.md`` section 9, decision 17), except what stays the
    code's: the identifiers of what is new, ``soft_descent``, which follows
    ``check_method``, ``scope_by_author`` and ``whole_work_sign`` — the last
    three are taken and ignored (:data:`READ_ONLY_FIELDS`), so the reading can
    be sent back as it is. ``id`` names a criterion of the list
    being edited, which the edit keeps; a criterion without one is new. The
    limits are the stored form's. Whether an identifier, a check method or a
    concept fits the task is decided against the task, by the author's edit
    service, not here.

    ``must_by_author`` is the author's explicit word on a "must": ``True`` —
    make it mandatory for the pass, ``False`` — do not; ``None`` — not said,
    and the edit service settles it
    (``criteria_edit_service.mark_must_by_author``), as it refuses ``True`` on
    a criterion that is not a "must".

    ``scope`` (:class:`ItemScope`) is the author's word on what the item's
    verdict depends on, on the criterion without points or on each point —
    a criterion with points that sends its own is refused. ``None`` — not
    said: a kept item (``id`` sent) keeps the mark the list being edited
    gives it, a new one has none (``criteria_edit_service.apply_edit``).
    """

    id: Annotated[str, StringConstraints(pattern=CRITERION_ID_PATTERN)] | None = None
    text: _Text
    evidence: _Text
    weight: WeightCategory
    check_method: CheckMethod
    concepts: Annotated[tuple[_Concept, ...], Field(max_length=MAX_CONCEPTS)] = ()
    mandatory_points: Annotated[
        tuple[MandatoryPointEdit, ...], Field(max_length=MAX_POINTS)
    ] = ()
    must_by_author: bool | None = Field(
        default=None,
        description=(
            "For a ``must`` criterion: ``true`` — mandatory for the pass, "
            "``false`` — weighs in the score alone. Omitted — a ``must`` of the "
            "edit this one replaces keeps its value there; one this edit raises "
            "to ``must`` (from that edit, or from the model's list when that "
            "edit has no such criterion) and a new one are mandatory; a ``must`` "
            "of the model's list is not. ``true`` on a criterion that is not a "
            "``must`` is refused."
        ),
    )
    scope: ItemScope | None = Field(default=None, description=_SCOPE_EDIT_DESCRIPTION)

    @model_validator(mode="after")
    def _check_points(self) -> Self:
        _points_follow_method(self.check_method, len(self.mandatory_points))
        _scope_on_the_judged_item(self.scope, len(self.mandatory_points))
        ids = [point.id for point in self.mandatory_points if point.id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("the point ids of a criterion repeat")
        return self


@dataclass(frozen=True, slots=True)
class CriteriaComposition:
    """What one composition of a task version's criteria list yields.

    Of the list-level form of ``TASK.md`` 3.1, the parts that come out of the
    model's answer. The rest describes the answer's input, which the list
    service gathers and records beside it: the input fingerprint and whether
    a node or root summary, the source of concepts, was available
    (``input_fingerprint`` and ``concepts_in_input`` of
    ``task_criteria_lists``). The form version is
    :data:`CRITERIA_FORM_VERSION`.

    Attributes:
        criteria: The criteria, identified by code, each concept one the
            input had.
        contradictions: Where the task contradicts its node's description —
            for the author only, never a criterion and never a score.
        dropped_concept_count: Concepts the model named that the input did
            not have, dropped by code.
    """

    criteria: tuple[Criterion, ...]
    contradictions: tuple[str, ...]
    dropped_concept_count: int


def _concept_index(input_concepts: Sequence[str]) -> dict[str, str]:
    """Grouping key → the input's spelling; the first spelling of a key wins."""
    index: dict[str, str] = {}
    for concept in input_concepts:
        index.setdefault(normalization_key(concept), concept)
    return index


def _keep(
    named: Sequence[str], index: Mapping[str, str]
) -> tuple[tuple[str, ...], int]:
    kept: list[str] = []
    seen: set[str] = set()
    dropped = 0
    for concept in named:
        key = normalization_key(concept)
        if key in seen:
            continue
        seen.add(key)
        spelling = index.get(key)
        if spelling is None:
            dropped += 1
        else:
            kept.append(spelling)
    return tuple(kept), dropped


def keep_input_concepts(
    named: Sequence[str], input_concepts: Sequence[str]
) -> tuple[tuple[str, ...], int]:
    """Keep the concepts a composer named that its input had; count the rest.

    A list may refer only to concepts from its input (``TASK.md`` 3.2); one
    from anywhere else is dropped here, not refused, and counted. Concepts are
    compared on :func:`~course_supporter.concept_dedup.normalization_key`, so
    case, hyphens and a plural ``s`` do not make a new concept, and a kept one
    takes the INPUT's spelling: every list names a concept exactly as the
    course does, and a lookup by that name finds it. A concept named twice is
    kept, or counted, once.

    Args:
        named: The concepts as the composer wrote them.
        input_concepts: The concepts the composer was given.

    Returns:
        The kept concepts in the order they were named, and how many named
        concepts were dropped.

    >>> keep_input_concepts(
    ...     ["html templates", "Recursion", "Monads"], ["HTML Template", "recursion"]
    ... )
    (('HTML Template', 'recursion'), 1)
    """
    return _keep(named, _concept_index(input_concepts))


def compose_criteria(
    drafts: Sequence[CriterionDraft],
    contradictions: Sequence[str],
    *,
    input_concepts: Sequence[str],
) -> CriteriaComposition:
    """Turn a composer's drafts into criteria of the stored form.

    * Identifiers are the code's: the ``n``-th draft becomes ``c{n}`` and its
      ``m``-th mandatory point ``c{n}.p{m}``, so the same drafts always get
      the same identifiers and a draft has no way to bring its own.
    * Concepts survive only if the input had them (:func:`keep_input_concepts`);
      the dropped ones are counted over the whole list.
    * ``soft_descent`` marks every ``code_test`` criterion (see
      :class:`CheckMethod`).
    * ``scope`` stays where the draft put it: on the criterion, or on each of
      its points — through the net (:func:`model_scope`): a ``place`` on a
      text with a sign of the whole work is stored as ``work``.

    Args:
        drafts: The criteria as composed, in the composer's order.
        contradictions: The contradictions the composer reported.
        input_concepts: Every concept the composer was given.

    Returns:
        The composition, its criteria checked as one stored document.
    """
    index = _concept_index(input_concepts)
    criteria: list[Criterion] = []
    dropped = 0
    for number, draft in enumerate(drafts, start=1):
        identifier = criterion_id(number)
        concepts, lost = _keep(draft.concepts, index)
        dropped += lost
        criteria.append(
            Criterion(
                id=identifier,
                text=draft.text,
                evidence=draft.evidence,
                weight=draft.weight,
                check_method=draft.check_method,
                soft_descent=draft.check_method is CheckMethod.CODE_TEST,
                concepts=concepts,
                mandatory_points=tuple(
                    MandatoryPoint(
                        id=point_id(identifier, place),
                        text=point.text,
                        scope=model_scope(point.scope, point.text),
                    )
                    for place, point in enumerate(draft.mandatory_points, start=1)
                ),
                scope=model_scope(draft.scope, draft.text),
            )
        )
    return CriteriaComposition(
        criteria=_DOCUMENT.validate_python(tuple(criteria)),
        contradictions=tuple(contradictions),
        dropped_concept_count=dropped,
    )


def _unique_ids(criteria: tuple[Criterion, ...]) -> tuple[Criterion, ...]:
    ids = [criterion.id for criterion in criteria]
    if len(set(ids)) != len(ids):
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        raise ValueError(f"criterion ids repeat: {repeated}")
    return criteria


# The whole-list rules of a stored document: 1 to MAX_CRITERIA criteria, ids
# unique. A document is never empty — the model's list has a semantic minimum
# and an empty edit is refused by the database (``TASK.md`` section 9, 20).
_DOCUMENT: Final[TypeAdapter[tuple[Criterion, ...]]] = TypeAdapter(
    Annotated[
        tuple[Criterion, ...],
        Field(min_length=1, max_length=MAX_CRITERIA),
        AfterValidator(_unique_ids),
    ]
)


def criteria_from_document(
    document: Sequence[Mapping[str, Any]],
    *,
    submission_id: uuid.UUID | None = None,
) -> tuple[Criterion, ...]:
    """Read a stored criteria document, checking the whole form.

    The models are strict for writing; reading leaves out a field they do not
    know — a newer release wrote it, and this one is older — with a warning,
    instead of refusing a list whose data is whole
    (:func:`~course_supporter.models.stored_read.read_stored_with`).
    ``submission_id`` is only for that warning.

    Raises:
        pydantic.ValidationError: The document is not a list of this form.
    """
    return read_stored_with(
        _DOCUMENT, document, name="criteria", submission_id=submission_id
    )


def author_criteria_from_document(
    document: Sequence[Mapping[str, Any]],
    *,
    submission_id: uuid.UUID | None = None,
) -> tuple[Criterion, ...]:
    """Read the author's stored edit: every criterion with ``must_by_author``.

    An edit stored before the mark existed has none, and reads ``False`` for
    every criterion (2026-11-17): its "must" criteria were kept, not made
    mandatory. The row is a snapshot verdicts point at, so it is read so, not
    rewritten.

    >>> document = [{
    ...     "id": "c1", "text": "Handles []", "evidence": "returns []",
    ...     "weight": "must", "check_method": "model_verdict",
    ...     "soft_descent": False, "concepts": [], "mandatory_points": [],
    ... }]
    >>> author_criteria_from_document(document)[0].must_by_author
    False

    Raises:
        pydantic.ValidationError: See :func:`criteria_from_document`.
    """
    return tuple(
        criterion
        if criterion.must_by_author is not None
        else criterion.model_copy(update={"must_by_author": False})
        for criterion in criteria_from_document(document, submission_id=submission_id)
    )


def author_musts(criteria: Iterable[Criterion]) -> frozenset[str]:
    """The ids of the criteria the author made mandatory themselves.

    Empty for the model's list, which carries no mark, and for an edit
    stored before it (:func:`author_criteria_from_document`).
    """
    return frozenset(
        criterion.id for criterion in criteria if criterion.must_by_author is True
    )


def criteria_to_document(criteria: Sequence[Criterion]) -> list[dict[str, Any]]:
    """The JSON document ``criteria`` are stored as — checked as a whole first.

    Raises:
        pydantic.ValidationError: The criteria break a whole-list rule.
    """
    checked = _DOCUMENT.validate_python(tuple(criteria))
    return [criterion.model_dump(mode="json") for criterion in checked]
