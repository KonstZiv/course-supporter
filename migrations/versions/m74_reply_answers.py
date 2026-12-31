"""The Mentor's answer to one reply, given at once (M-74).

Revision ID: m74_reply_answers
Revises: material_purpose_and_opened
Create Date: 2026-12-31

A student's reply to their review was answered by the check of the next
submission alone. It can now be answered at once: a job of its own, paid for as
an action of its own.

Adds ``remark_comments.remark_was_wrong`` — boolean, NULL, no default: on the
Mentor's answer, whether it owned that the remark was wrong.
``ck_remark_comments_was_wrong_of_mentor`` keeps it off the student's comments.

Rewrites SIX CHECKs, each to a superset (a Postgres CHECK cannot be altered in
place, so each is a drop and a re-add). Another draft that touches one of them
has to be put in order with this one before either is merged:

1. ``ck_jobs_job_type`` — gains ``reply_answer``;
2. ``ck_jobs_subject_type_legal`` — gains ``(reply_answer, remark_comment)``;
3. ``ck_remark_comments_item_id_shape`` — gains the item ``work``: a question
   about the work as a whole;
4. ``ck_billing_reservations_action_kind``,
5. ``ck_billing_differences_action_kind``,
6. ``ck_billing_movements_action_kind`` — each gains ``reply_answer``.

``ck_billing_payment_rules_action_kind`` stays as it is: whoever pays for the
student's reviews pays for these answers, and no rule names them. So does
``ck_action_cost_estimates_action_kind``: the expected cost is kept on the job.

A nullable column without a default is added without rewriting the table; a
CHECK reads its rows once, and every existing row meets the wider condition.
The lock timeout comes from ``migrations/env.py``. A process that still runs the
code below this revision writes none of the new values.

Frozen SQL: the ORM builds its CHECKs from enums, and a migration must not
change meaning when the code later does; ``test_l1b_invariants`` holds the two
``jobs`` ones equal to the code. Comments are copied from the ORM.
Hand-written; ``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade restores the narrower sets. It works only on a database with no job,
movement, reservation or comment of the new kinds; with one, the re-added CHECK
refuses it and the whole downgrade fails. The journal of the units takes no
deletion, so after the first answer paid for there is no way back by this file:
the feature is turned off by its switch (``REPLY_ANSWERS_ENABLED``), and the
schema and the code that reads the rows stay.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "m74_reply_answers"
down_revision: str | Sequence[str] | None = "material_purpose_and_opened"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COMMENTS = "remark_comments"
_WAS_WRONG = "remark_was_wrong"
_WAS_WRONG_CHECK = "ck_remark_comments_was_wrong_of_mentor"

_JOB_TYPES_OLD = (
    "'document_processing', 'node_summary_regeneration', "
    "'homework_processing', 's3_cleanup', 'base_normalize', "
    "'document_preparation', 'key_explanation', 'criteria_composition', "
    "'criteria_scope_marking'"
)
# Named as the migrations before it name them: ``test_l1b_invariants`` reads both.
_JOB_TYPE_VALUES_NEW = f"{_JOB_TYPES_OLD}, 'reply_answer'"

_SUBJECT_PAIRS_OLD = (
    "(job_type = 'document_processing' AND subject_type = 'authored_document') "
    "OR (job_type = 'document_preparation' AND subject_type = 'authored_document') "
    "OR (job_type = 'homework_processing' AND subject_type = 'homework_submission') "
    "OR (job_type = 'node_summary_regeneration' AND subject_type = 'course_node') "
    "OR (job_type = 'base_normalize' AND subject_type = 'project_base') "
    "OR (job_type = 'key_explanation' AND subject_type = 'authored_document') "
    "OR (job_type = 'criteria_composition' AND subject_type = 'authored_document') "
    "OR (job_type = 'criteria_scope_marking' "
    "AND subject_type = 'authored_document') "
)
_SUBJECT_TYPE_CONDITION_NEW = (
    f"{_SUBJECT_PAIRS_OLD}"
    "OR (job_type = 'reply_answer' AND subject_type = 'remark_comment') "
    "OR subject_type IS NULL"
)

_ITEM_SHAPE_OLD = (
    r"item_id ~ '^c[1-9][0-9]*$' OR item_id ~ '^c[1-9][0-9]*\.p[1-9][0-9]*$'"
)

_KINDS_OLD = "('review', 'processing', 'task_preparation')"
_KINDS_NEW = "('review', 'processing', 'task_preparation', 'reply_answer')"

# (constraint, table, condition before, condition after)
_CHECKS: tuple[tuple[str, str, str, str], ...] = (
    (
        "ck_jobs_job_type",
        "jobs",
        f"job_type IN ({_JOB_TYPES_OLD})",
        f"job_type IN ({_JOB_TYPE_VALUES_NEW})",
    ),
    (
        "ck_jobs_subject_type_legal",
        "jobs",
        f"{_SUBJECT_PAIRS_OLD}OR subject_type IS NULL",
        _SUBJECT_TYPE_CONDITION_NEW,
    ),
    (
        "ck_remark_comments_item_id_shape",
        _COMMENTS,
        _ITEM_SHAPE_OLD,
        f"{_ITEM_SHAPE_OLD} OR item_id = 'work'",
    ),
    (
        "ck_billing_reservations_action_kind",
        "billing_reservations",
        f"action_kind IN {_KINDS_OLD}",
        f"action_kind IN {_KINDS_NEW}",
    ),
    (
        "ck_billing_differences_action_kind",
        "billing_differences",
        f"action_kind IN {_KINDS_OLD}",
        f"action_kind IN {_KINDS_NEW}",
    ),
    (
        "ck_billing_movements_action_kind",
        "billing_movements",
        f"action_kind IS NULL OR action_kind IN {_KINDS_OLD}",
        f"action_kind IS NULL OR action_kind IN {_KINDS_NEW}",
    ),
)

_ITEM_COMMENT_OLD = (
    "The criterion ('c3') or the mandatory point ('c3.p2') whose "
    "remark the comment is on: the item_id of the submission's verdict on it."
)
_KIND_COMMENT_OLD = "review | processing | task_preparation."
_KIND_COMMENT_NEW = "review | processing | task_preparation | reply_answer."
_SUBJECT_COMMENT = (
    "L1b typed job subject — the entity kind this job is about: "
    "authored_document / homework_submission / course_node / project_base{more}. "
    "NULL for s3_cleanup (no natural subject, R2) and unrecoverable "
    "historical rows. Source dictionary: jobs.job_type.JOB_SUBJECT_TYPE; "
    "legal pairs enforced by ck_jobs_subject_type_legal."
)

# (table, column, comment before, comment after)
_COLUMN_COMMENTS: tuple[tuple[str, str, str, str], ...] = (
    (
        "jobs",
        "subject_type",
        _SUBJECT_COMMENT.format(more=""),
        _SUBJECT_COMMENT.format(more=" / remark_comment"),
    ),
    (
        _COMMENTS,
        "item_id",
        _ITEM_COMMENT_OLD,
        f"{_ITEM_COMMENT_OLD} 'work' — the work as a whole, not one remark (M-74).",
    ),
    (
        "billing_reservations",
        "action_kind",
        _KIND_COMMENT_OLD,
        _KIND_COMMENT_NEW,
    ),
    ("billing_differences", "action_kind", _KIND_COMMENT_OLD, _KIND_COMMENT_NEW),
    (
        "billing_movements",
        "action_kind",
        "review | processing | task_preparation; NULL when no action.",
        "review | processing | task_preparation | reply_answer; NULL when no action.",
    ),
)


def _recheck(name: str, table: str, condition: str) -> None:
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    """Add the mark of an owned mistake; admit the new kinds."""
    op.add_column(
        _COMMENTS,
        sa.Column(
            _WAS_WRONG,
            sa.Boolean(),
            nullable=True,
            comment="On the Mentor's answer given at once (M-74): true — the "
            "student's objection was right and the remark was wrong, so the next "
            "submission of the same work is checked anew; false — it was not. "
            "NULL — an answer given in a review, and always on the student's "
            "comment.",
        ),
    )
    op.create_check_constraint(
        _WAS_WRONG_CHECK, _COMMENTS, f"author = 'mentor' OR {_WAS_WRONG} IS NULL"
    )
    for name, table, _, after in _CHECKS:
        _recheck(name, table, after)
    for table, column, _, comment in _COLUMN_COMMENTS:
        op.alter_column(table, column, comment=comment)


def downgrade() -> None:
    """Restore the narrower sets; the marks of owned mistakes are lost."""
    for table, column, comment, _ in reversed(_COLUMN_COMMENTS):
        op.alter_column(table, column, comment=comment)
    for name, table, before, _ in reversed(_CHECKS):
        _recheck(name, table, before)
    op.drop_constraint(_WAS_WRONG_CHECK, _COMMENTS, type_="check")
    op.drop_column(_COMMENTS, _WAS_WRONG)
