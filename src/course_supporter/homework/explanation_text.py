"""What the texts of an explanation may not hold: the guide's code, foreign letters.

Purpose:
    :mod:`~course_supporter.homework.verdict_explanation` checks that the
    model's answer agrees with the facts. This module looks at the WORDS the
    student will read, for two faults the live measurement of M-66 showed
    (2026-12-29): a ready line of code that stands only in the author's guide,
    and letters of another script in the middle of a sentence.

Interface:
    :class:`ShownTexts` — what of the request an answer is compared with
    (built by ``agents.review_explainer.shown_texts``).
    :func:`faults_of` — the faults of an answer's content; the measurement
    (``scripts/measure_explanation_prompt.py``) calls it too.
    :func:`faults_in` — the same rules over texts of another answer: the reply
    answered at once (:mod:`course_supporter.agents.reply_answerer`).
    :func:`fault_feedback` — the hint for the model, fragments in it.
    :func:`fault_counts` — the same for a log: kinds and numbers, no text.

The rules:

* **Code of the guide.** A fragment is what stands in backticks in the guide, or
  a line of a fenced block: at least :data:`MIN_CODE_CHARS` characters without
  spaces, with a quote, ``=``, ``;`` or a bracket that holds something among
  them; empty brackets at its end do not count (``math.radians()`` is a name).
  Names, paths and commands without those are no code: a paid call for nothing
  is worse than a name let through, and ``SELECT name FROM users WHERE age > 18``
  is let through with them, knowingly. It is a fault in an answer when neither
  the task, the criteria, the work nor the places of the course hold it.
  Compared without spaces and backticks, whole: a part of a line, or a line
  without its closing comment, is not recognised.
* **Foreign letters.** Chinese characters, hiragana, katakana and hangul that
  stand nowhere in the request, unless the review is in a language written with
  them. No other script is looked at.

What is done about a fault is the agent's: asked again once, never refused twice
(:class:`~course_supporter.agents.review_explainer.ReviewExplainerAgent`).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from pydantic import ValidationError

from course_supporter.homework.verdict_explanation import (
    FROM_THE_MODEL,
    ExplanationAnswer,
    ExplanationWithReplies,
)
from course_supporter.llm.prompt_json import prompt_json

MIN_CODE_CHARS: Final = 12
"""A shorter fragment of the guide's code is a name or a word, not a line."""

_IGNORED = re.compile(r"[\s`]+")
# What a line of code has and a name, a path or a command has not.
_CODE_SIGN = re.compile(r"""["'=;]|[(\[{][^)\]}]""")
# A fence may open inside a quote or a list item. The run of ``~`` gives nothing
# back (``+``): a long one with a backtick after it would take quadratic time.
_FENCE = re.compile(r"[-\s>*+\d.)]*(`{3,}|~{3,}+)([^`]*)")
# Backticks, what is between them within one paragraph, as many backticks.
_INLINE = re.compile(r"(?<!`)(`+)(?!`)((?:(?!\n\s*\n).)+?)(?<!`)\1(?!`)", re.DOTALL)
# Hangul, radicals, kana and the ideographs with their extensions.
_FOREIGN = re.compile(
    "[\u1100-\u11ff\u2e80-\u2fdf\u3005-\u3007\u3040-\u30ff\u3130-\u318f"
    "\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\ua960-\ua97f\uac00-\ud7ff"
    "\uf900-\ufaff\uff66-\uff9f\uffa0-\uffdc\U00020000-\U0003ffff]+"
)
_WRITTEN_WITH_THEM: Final = ("Chinese", "Japanese", "Korean")


class TextFaultKind(StrEnum):
    """What is wrong with a text of the answer (the value goes to the log)."""

    GUIDE_CODE = "guide_code"
    FOREIGN_LETTERS = "foreign_letters"


@dataclass(frozen=True, slots=True)
class TextFault:
    """One fault: its kind, the place in the answer, the fragment itself.

    The fragment is the author's or the review's text: for the model and the
    measurement's screen, never for a log.
    """

    kind: TextFaultKind
    place: str
    fragment: str


@dataclass(frozen=True, slots=True)
class ShownTexts:
    """What of one request its answer is compared with.

    Attributes:
        guide: The author's guide; ``""`` without one.
        open_texts: What the student may be told word for word: the task, the
            criteria, the work, the places of the course.
        everything: Every variable of the request, as one text.
        language: The language of the review by name (``"Ukrainian"``).
    """

    guide: str
    open_texts: tuple[str, ...]
    everything: str
    language: str


def faults_of(
    content: str, form: type[ExplanationAnswer], shown: ShownTexts
) -> tuple[TextFault, ...]:
    """The faults of the model's response; none when it is not of ``form``.

    Whether the answer agrees with the facts is not asked here: an answer that
    does not has its texts looked at too, so one hint can name everything.
    """
    try:
        answer = form.model_validate_json(content, context={FROM_THE_MODEL: True})
    except ValidationError:
        return ()
    return faults_in(_texts(answer), shown)


def faults_in(
    texts: Iterable[tuple[str, str]], shown: ShownTexts
) -> tuple[TextFault, ...]:
    """The faults of ``texts``, each given with its place in the answer."""
    open_code = "\n".join(_bare(text) for text in shown.open_texts)
    hidden = {
        bare: code
        for bare, code in _code_of(shown.guide).items()
        if bare not in open_code
    }
    looked_for = not any(name in shown.language for name in _WRITTEN_WITH_THEM)
    faults: list[TextFault] = []
    for place, text in texts:
        said = _bare(text)
        faults += [
            TextFault(TextFaultKind.GUIDE_CODE, place, code)
            for bare, code in hidden.items()
            if bare in said
        ]
        faults += [
            TextFault(TextFaultKind.FOREIGN_LETTERS, place, run)
            for run in _FOREIGN.findall(text)
            if looked_for and any(letter not in shown.everything for letter in run)
        ]
    return tuple(faults)


def fault_counts(faults: Sequence[TextFault]) -> dict[str, int]:
    """How many faults of each kind — all a log may hold of them."""
    return dict(Counter(fault.kind.value for fault in faults))


def fault_feedback(faults: Sequence[TextFault], language: str) -> str:
    """What the model is told: every place, its fragment and what to do."""
    todo = {
        TextFaultKind.GUIDE_CODE: (
            "repeats code that only the author's guide shows: say it in words"
        ),
        TextFaultKind.FOREIGN_LETTERS: (
            f"holds letters of another script: write it in {language}"
        ),
    }
    return " ".join(
        f"{fault.place} {todo[fault.kind]} — {prompt_json(fault.fragment)}."
        for fault in faults
    )


def _texts(answer: ExplanationAnswer) -> Iterator[tuple[str, str]]:
    """Every text of the answer the student reads, with its place."""
    yield "why", answer.why
    for remark in answer.remarks:
        for part in ("what", "why", "todo"):
            yield f"remarks[{remark.id}].{part}", getattr(remark, part)
    if answer.mentor_voice is not None:
        yield "mentor_voice", answer.mentor_voice
    if isinstance(answer, ExplanationWithReplies):
        for reply in answer.replies:
            yield f"replies[{reply.comment_id}].answer", reply.answer


def _bare(text: str) -> str:
    return _IGNORED.sub("", text)


def _code_of(guide: str) -> dict[str, str]:
    """The guide's fragments of code: as compared, and as the author wrote them."""
    prose: list[str] = []
    written: list[str] = []
    fence = ""
    for line in guide.splitlines():
        mark = _FENCE.fullmatch(line)
        if fence and mark and mark[1].startswith(fence) and not mark[2].strip():
            fence = ""
        elif fence:
            written.append(line)
        else:
            fence = mark[1] if mark else ""
            prose.append("" if mark else line)
    written += [found[2] for found in _INLINE.finditer("\n".join(prose))]
    code = {_bare(text).removesuffix("()"): text.strip() for text in written}
    return {bare: text for bare, text in code.items() if _is_line(bare)}


def _is_line(bare: str) -> bool:
    return len(bare) >= MIN_CODE_CHARS and _CODE_SIGN.search(bare) is not None
