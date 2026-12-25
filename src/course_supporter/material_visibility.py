"""Which materials a student may see — one rule for every reader (task 10, xg5).

A student sees a document ⇔ all three hold:

* its ROLE is shown — :func:`role_visible_to_student`;
* its processing STATE is shown (``ready``) — :func:`state_visible_to_student`;
* it does not wait for its author — a code archive whose file split the author
  has not confirmed yet stays hidden, although its state reads ``ready``.

The rule has two forms, and no reader combines the parts by itself:

* :func:`document_visible_to_student` — asked of a loaded document by the
  course tree (``portal_courses``) and the material route
  (``portal_materials``);
* :func:`document_visible_in_sql` — the same rule as a query condition, for
  the candidates of the concept search (``storage``).

They are locked together by ``test_visibility_in_sql_is_the_python_rule``.

The gates that open a task for a new answer (``portal_submissions``: the file
submission, the test and estimate routes, the project base download) ask the
same parts in two steps, because they answer them differently: a task hidden
by its role or waiting for its author is a missing one, 404
(:func:`document_shown_once_ready`); a task the student sees but whose state is
not shown yet is answered 409, "not ready" (:func:`state_visible_to_student`).
The list of attempts of a student who has none asks the first step only: a task
not ready has no attempts so far, a hidden one is missing.

One exception, on purpose: a student's OWN attempts on a task are returned
(``list_portal_submissions``) without asking about the task at all. It is
history, not material: it hands out nothing of the document, and it must not
disappear while the author reprocesses the task or has yet to confirm its file
split.

The module sits below both the routes and the storage layer and imports
neither at run time: a document tells its own ``state`` and
``awaiting_author`` (hybrids of ``orm.AuthoredDocument``), and the rule only
combines them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, not_

from course_supporter.models.source import MaterialRole, MaterialState

if TYPE_CHECKING:
    from course_supporter.storage.orm import AuthoredDocument


def document_visible_to_student(document: AuthoredDocument) -> bool:
    """Whether a student may see this document — the whole rule.

    Its role and its processing only: whether the document is deleted, which
    course it is in and who is enrolled there are the caller's own gates.
    """
    return document_shown_once_ready(document) and state_visible_to_student(
        document.state
    )


def document_shown_once_ready(document: AuthoredDocument) -> bool:
    """The rule without the state: is READY all that is left to wait for?

    ``False`` — the document is hidden from students whatever its state: by its
    role, or until its author confirms the file split. For a gate that says
    "not ready yet" of a task the student knows, and nothing of a hidden one.
    """
    return (
        role_visible_to_student(document.material_role) and not document.awaiting_author
    )


def document_visible_in_sql(document: type[AuthoredDocument]) -> ColumnElement[bool]:
    """:func:`document_visible_to_student` as a condition on the mapped class.

    Built of the same parts: the role and state rules asked per member of
    their vocabularies, and the SQL side of ``awaiting_author``. The class is
    passed in, so this module needs no import of the storage layer.
    """
    return and_(
        document.material_role.in_(student_visible_roles()),
        document.state.in_(student_visible_states()),
        not_(document.awaiting_author),
    )


def role_visible_to_student(material_role: str) -> bool:
    """Whether a material of this ROLE may be seen by a student in the portal.

    Allowlist by design: visible ⇔ the role is exactly ``educational``. A
    methodological material (mentor-check instructions, reference solutions) is
    hidden from students on every portal surface that addresses a document.

    Written as an allowlist, NOT ``!= 'methodological'``, on purpose: when a
    third role is later added to the enum it stays hidden until a visibility
    rule is chosen for it explicitly, rather than leaking to students by
    default. The completeness test
    (``test_portal_role_visibility.py``) pins one assertion per enum member, so
    a new role cannot enter the vocabulary without a deliberate decision here.

    Scoped to the material's ROLE only — the name says "role", not "visibility"
    in general, so the future publication predicate (DD-6-F) sits beside this
    rather than dissolving into it. Compares against the canonical
    :class:`MaterialRole` member the author side writes (``update_material_role``
    stores ``MaterialRole.<X>.value`` into the ``str`` column), never a bare
    string literal.
    """
    return material_role == MaterialRole.EDUCATIONAL.value


def student_visible_roles() -> list[str]:
    """Every role :func:`role_visible_to_student` lets a student see.

    The same rule asked of each role in the vocabulary, for a reader that
    filters in SQL (``material_role IN (...)``) rather than per loaded
    document. Asked at call time, so the list cannot drift from the rule; a
    value outside :class:`MaterialRole` is never in it — hidden, as the rule's
    allowlist hides it.
    """
    return [role.value for role in MaterialRole if role_visible_to_student(role.value)]


def state_visible_to_student(material_state: str) -> bool:
    """Whether a document in this processing STATE is shown to a student.

    Allowlist, like the role rule: shown ⇔ the state is exactly ``ready``. A
    document being (re)processed (``pending``) or failed (``error``) is hidden
    from the student until it is ready again. The state itself is
    derived by ``orm.AuthoredDocument.state`` — on a loaded document, or in
    SQL on the class.
    """
    return material_state == MaterialState.READY.value


def student_visible_states() -> list[str]:
    """Every state :func:`state_visible_to_student` shows a student.

    The SQL-side form of the rule (``state IN (...)``), asked of each member
    of :class:`MaterialState` at call time, as :func:`student_visible_roles`
    is.
    """
    return [
        state.value for state in MaterialState if state_visible_to_student(state.value)
    ]
