"""The schema of task 12a, K1, where no database is needed.

* The student's three kinds of comment are the review's own kinds of reply:
  the review answers a comment in its replies (``ReplyKind``).
* K1 lands a table and a column that nothing writes or reads yet: the
  evaluator of the reviews is the one main had before it.

The database side is ``tests/integration/test_remark_comment_schema_db.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import get_args

from course_supporter.homework import criteria_verdicts
from course_supporter.homework.evaluator_version import evaluator_version
from course_supporter.homework.path_config import load_path_config
from course_supporter.models.review_structure import ReplyKind
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import CommentKind

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_the_students_kinds_are_the_reviews_reply_kinds() -> None:
    students = {kind.value for kind in CommentKind if kind is not CommentKind.ANSWER}

    assert students == set(get_args(ReplyKind))


def test_the_evaluator_is_where_it_was() -> None:
    """Lock (task 12a, K1): no prompt, first rung or verdict rule moved.

    The value on main before K1. A later change that moves the evaluator on
    purpose writes the new value here — and with it every earlier review
    stops being given again by the dedup.

    Moved on purpose by task 12a, K2: the states of the remarks between
    attempts change what a review says — verdict rules 6 -> 7, the version
    ``ev1:3cddefc447c114ed`` -> ``ev1:985d508925abb6c7``. K1 itself moved
    nothing. Moved on purpose on 2026-11-17: the strict branch of the pass by
    the author's own "must" criteria alone — verdict rules 7 -> 8, the version
    ``ev1:985d508925abb6c7`` -> ``ev1:575ab64bf49dbf71``.

    Moved on purpose by task 12a, K4 (merged after the strict branch on
    2026-11-22): the two stages of ``repeat_with_replies`` and the answers to
    the replies — verdict rules 8 -> 9, the version ``ev1:575ab64bf49dbf71``
    -> ``ev1:e054de5f5bc7b612``.

    Moved on purpose by task 13 (explanation side, 2026-11-23): prompts v4 and
    v4_with_replies, the earlier remark on a criterion still open and the
    code's limits of examples — verdict rules 9 -> 10, the version
    ``ev1:e054de5f5bc7b612`` -> ``ev1:b7d174917a859921``.

    Moved on purpose by task 13, K4 (2026-11-23), rules 10 -> 11: prompts v2
    and v2_with_replies of the evaluation, whose first request about a
    repeated attempt sees the difference from the earlier attempt and its
    earlier verdicts — the version ``ev1:b7d174917a859921`` ->
    ``ev1:f260114be44c51bd``.

    Moved on purpose by DD-SP-DQ (the operator's decision of 2026-11-27), rules
    11 -> 12: a "may" the work does not have no longer lowers the score and
    gets no remark — the version ``ev1:f260114be44c51bd`` ->
    ``ev1:3c4b6b79794ffb49``; no prompt moved.

    Moved on purpose by task 12b (the ladder of hints, 2026-12-03): prompts v5
    and v5_with_replies of the explanation, which read the rung of each
    criterion the code counts — the version ``ev1:3c4b6b79794ffb49`` ->
    ``ev1:a79785195f8f5b00`` by the prompts' hash alone; the verdict rules
    stay 12.

    Moved on purpose by DD-SP-DS (the operator's decision of 2026-11-20 and
    2026-12-02): prompt v5_with_replies, the answer by the rule without a joke
    to a grade asked for without the work and to a hostile reply with no
    category — the version ``ev1:3c4b6b79794ffb49`` ->
    ``ev1:36b5bd063cebd059``; the verdict rules stay 12.

    The two of 2026-12-03 in one file (v5_with_replies holds the rung and the
    rule): ``ev1:ed285d5e6c8d586e``; the verdict rules stay 12.

    Moved on purpose the same day: the rungs 2 and 3 of both v5 prompts
    sharpened after the paid measurement of v4 against v5 —
    ``ev1:ed285d5e6c8d586e`` -> ``ev1:c569339282d42941``; the verdict rules
    stay 12.

    Moved on purpose by task 13b, step 2 (2026-12-07): the resubmission
    safeguard by the blocks of the work since the origin — verdict rules
    12 -> 13 — and prompts v6 and v6_with_replies of the explanation, one
    cause, one remark: ``ev1:c569339282d42941`` -> ``ev1:94c535e75d56ec32``.

    Moved on purpose by task 13b, step 3 (2026-12-09): the author's mark read
    as set, only a model's through the net — verdict rules 13 -> 14:
    ``ev1:94c535e75d56ec32`` -> ``ev1:a0de748a01ae8ed7``.

    Moved on purpose by Z-5, the decision of 2026-12-19: the new prompt of the
    reply stage (``v7_with_replies.md`` — the remark the student answered is
    judged first on its merit then, on the work it was given to, and only then
    on how things stand now). The prompt's hash is the only thing that moved:
    the verdict rules stay 14 and the project's version stays
    ``ev1:b543b4bd3cfb5c3b`` (no reply stage of its own). ``ev1:a0de748a01ae8ed7``
    -> ``ev1:21ff3034ba6b3e4c``: the first identical resubmission of a task or a
    short task after the roll-out is reviewed anew.

    Moved again before the roll-out by the acceptance of #784 (M-53): the
    prompt gained the line of a cut list of changes — a list cut short proves
    nothing about a place missing from it, so "the remark was not right" is
    said only from a whole list. ``ev1:21ff3034ba6b3e4c`` (the head
    ``653568f``, never rolled out) -> ``ev1:6ec81b4d766d9b36``; the rest is as
    above: rules 14, the project's version stays.

    Moved on purpose by xm6 (2026-12-25), rules 14 -> 15: the wider net of the
    whole work and the author's ``place`` left on a sign. The rules alone, no
    prompt: ``ev1:6ec81b4d766d9b36`` -> ``ev1:5a48cf54eb7127a7``.

    Moved on purpose by M-61 (2026-12-28), rules 15 -> 16: the kind of a
    student's reply is the model's and the answer on the work opens with how
    it was understood. The rules alone, no prompt of a path's stage:
    ``ev1:5a48cf54eb7127a7`` -> ``ev1:c0f0abf1f6a48a2d``.

    Moved on purpose by M-66 (2026-12-28): prompts v7 and v8_with_replies of
    the explanation, which show the author's guide; the verdict rules stay 16:
    ``ev1:c0f0abf1f6a48a2d`` -> ``ev1:d2bd41373ae2598d``.

    Moved on purpose by M-71 (2026-12-31), rules 16 -> 17: the memory of the
    attempts goes on when the author kept the criteria of the text before. The
    rules alone, no prompt: ``ev1:d2bd41373ae2598d`` -> ``ev1:e25292e5a96fcbd6``.
    """
    shipped = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")

    for task_type in (AssignmentType.TASK, AssignmentType.SHORT_TASK):
        version = evaluator_version(task_type, shipped, prompt_base_path=_REPO_ROOT)
        assert version == "ev1:e25292e5a96fcbd6", task_type
    assert criteria_verdicts.VERDICT_RULES_VERSION == 17
