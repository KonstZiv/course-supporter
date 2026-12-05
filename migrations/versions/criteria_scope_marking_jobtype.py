"""Task 13b, step 1: admit the job that marks a stored criteria list with scopes.

Revision ID: criteria_scope_marking_jobtype
Revises: task12b_hint_rung
Create Date: 2026-12-05

Form 3 of the criteria list puts ``scope`` (``place`` / ``work``) on every
item that gets a verdict. The lists stored before it are marked once by the
administrator's command ``scripts/criteria_admin.py mark-scope``: one model
call per list, through the router. Every call needs its register row, and the
register's ``job_id`` is mandatory (KD5) — so each list's call runs under a
``Job`` of its own, of a type no other work has: the spend is the platform's,
not an author's preparation nor a student's review, and the cost reports must
be able to tell it apart.

Two CHECKs widen together, by the pattern of ``criteria_composition_jobtype``
(a Postgres CHECK cannot be altered in place, so each is a drop + re-add with
the widened set):

1. ``ck_jobs_job_type`` — the value set gains ``criteria_scope_marking``.
2. ``ck_jobs_subject_type_legal`` — the legal-pair set gains
   ``(criteria_scope_marking, authored_document)``.

The subject is the task whose list is marked: while another job of the task
is in flight (its processing, a composition, a key's explanations) the
database refuses the marking's job, and the command leaves that list for its
next run.

Frozen SQL, no interpolation from application code. The ORM mirror
(``storage.orm.Job.__table_args__``) and ``jobs.job_type`` carry the same sets;
``test_l1b_invariants`` asserts the code, the ORM and THIS migration's frozen
SQL agree — this migration is now the authority for
``ck_jobs_subject_type_legal`` (it supersedes ``criteria_composition_jobtype``).

Hand-written (``DD-L4-A``); ``--autogenerate`` is not used on this database.
Widening validates every existing row against a SUPERSET, so no row can fail
the re-add. Downgrade restores the eight-type / seven-pair sets and is
lossless ONLY on a database carrying no ``criteria_scope_marking`` rows: with
one, the re-added CHECK refuses it and the downgrade fails whole (Postgres DDL
is transactional), the condition the earlier widenings carry.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "criteria_scope_marking_jobtype"
down_revision: str | Sequence[str] | None = "task12b_hint_rung"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JOBS = "jobs"
_JOB_TYPE_CHECK = "ck_jobs_job_type"
_SUBJECT_TYPE_CHECK = "ck_jobs_subject_type_legal"

# Frozen value sets — explicit, no interpolation from application code.
_JOB_TYPE_VALUES_NEW = (
    "'document_processing', 'node_summary_regeneration', "
    "'homework_processing', 's3_cleanup', 'base_normalize', "
    "'document_preparation', 'key_explanation', 'criteria_composition', "
    "'criteria_scope_marking'"
)
_JOB_TYPE_VALUES_OLD = (
    "'document_processing', 'node_summary_regeneration', "
    "'homework_processing', 's3_cleanup', 'base_normalize', "
    "'document_preparation', 'key_explanation', 'criteria_composition'"
)

# Legal (job_type, subject_type) pairs + the NULL branch. SQL twin of
# jobs.job_type.JOB_SUBJECT_TYPE_PAIRS (test-lock asserts they agree). The NEW
# set adds the criteria_scope_marking ↔ authored_document pair; the OLD set is
# the exact criteria_composition_jobtype condition restored on downgrade.
_SUBJECT_TYPE_CONDITION_NEW = (
    "(job_type = 'document_processing' AND subject_type = 'authored_document') "
    "OR (job_type = 'document_preparation' AND subject_type = 'authored_document') "
    "OR (job_type = 'homework_processing' AND subject_type = 'homework_submission') "
    "OR (job_type = 'node_summary_regeneration' AND subject_type = 'course_node') "
    "OR (job_type = 'base_normalize' AND subject_type = 'project_base') "
    "OR (job_type = 'key_explanation' AND subject_type = 'authored_document') "
    "OR (job_type = 'criteria_composition' AND subject_type = 'authored_document') "
    "OR (job_type = 'criteria_scope_marking' "
    "AND subject_type = 'authored_document') "
    "OR subject_type IS NULL"
)
_SUBJECT_TYPE_CONDITION_OLD = (
    "(job_type = 'document_processing' AND subject_type = 'authored_document') "
    "OR (job_type = 'document_preparation' AND subject_type = 'authored_document') "
    "OR (job_type = 'homework_processing' AND subject_type = 'homework_submission') "
    "OR (job_type = 'node_summary_regeneration' AND subject_type = 'course_node') "
    "OR (job_type = 'base_normalize' AND subject_type = 'project_base') "
    "OR (job_type = 'key_explanation' AND subject_type = 'authored_document') "
    "OR (job_type = 'criteria_composition' AND subject_type = 'authored_document') "
    "OR subject_type IS NULL"
)


def upgrade() -> None:
    """Widen both jobs vocabulary CHECKs with ``criteria_scope_marking``."""
    op.drop_constraint(_JOB_TYPE_CHECK, _JOBS, type_="check")
    op.create_check_constraint(
        _JOB_TYPE_CHECK, _JOBS, f"job_type IN ({_JOB_TYPE_VALUES_NEW})"
    )
    op.drop_constraint(_SUBJECT_TYPE_CHECK, _JOBS, type_="check")
    op.create_check_constraint(_SUBJECT_TYPE_CHECK, _JOBS, _SUBJECT_TYPE_CONDITION_NEW)


def downgrade() -> None:
    """Restore the eight-type / seven-pair sets (lossless iff no marking rows)."""
    op.drop_constraint(_SUBJECT_TYPE_CHECK, _JOBS, type_="check")
    op.create_check_constraint(_SUBJECT_TYPE_CHECK, _JOBS, _SUBJECT_TYPE_CONDITION_OLD)
    op.drop_constraint(_JOB_TYPE_CHECK, _JOBS, type_="check")
    op.create_check_constraint(
        _JOB_TYPE_CHECK, _JOBS, f"job_type IN ({_JOB_TYPE_VALUES_OLD})"
    )
