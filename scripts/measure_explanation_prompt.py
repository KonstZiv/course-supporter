"""Measure two prompts of the Mentor on one recorded input.

Each prompt is rendered from the recorded input exactly as its stage renders
it, and sent ONCE to the stage's first rung — no retry, no fallback, no
register row. The stage is ``review_explanation``
(``config/submission_paths.yaml``; the logic is
``course_supporter.homework.explanation_measure``) or, with ``--stage
criteria_decomposition``, the composition of the task's criteria
(``config/ladders_mentor.yaml``;
``course_supporter.homework.composition_measure``). The pairs are the prompts
before and since M-66: v6 and v7 of the explanation, v4 and v5 of the
composition.

Usage (from the repository root)::

    # what would be sent, and whether the user messages are the same: no call
    # (they differ when the record has an author's guide: the prompts before
    # M-66 never show it)
    uv run python scripts/measure_explanation_prompt.py RECORD.json --dry-run
    uv run python scripts/measure_explanation_prompt.py RECORD.json --dry-run \\
        --stage criteria_decomposition

    # one paid call per prompt; the first rung's key from the environment
    # (dashscope: ALIBABA_API_KEY, and DASHSCOPE_BASE_URL as in production)
    uv run python scripts/measure_explanation_prompt.py RECORD.json --out DIR

``RECORD.json`` is written by ``scripts/record_explanation_input.py``. ``DIR``
receives an answer per prompt (``v6.answer.json``, ``v7.answer.json``) and
``summary.json``: tokens, price from the registry
(``config/external_services.yaml``), the check of each answer as its stage
checks it, the faults of its texts by kind and number (code of the author's
guide, foreign letters: ``course_supporter.homework.explanation_text``), and
the recorder's provenance; the screen names each fault with its fragment. Take
a folder of its own for each stage: a summary replaces the one before. The
record and the answers hold a student's work and the author's guide: keep them
out of the repository.

Exit code: 0 when every prompt got an answer its stage accepts, 1 otherwise
(the summary says which and why). A dry run exits 0 once every request is
captured: whether the user messages are the same is reported, not required.

The pair of the stage with replies (``v7_with_replies``,
``v8_with_replies`` since M-66) needs the replies a record does not keep: it is
measured by ``scripts/measure_replies.py --explanation-prompt
prompts/review_explanation/v7_with_replies.md`` beside the stage's own v8.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from course_supporter.agents.criteria_decomposer import read_composition
from course_supporter.agents.review_explainer import shown_texts
from course_supporter.config import Settings, get_settings
from course_supporter.homework import composition_measure
from course_supporter.homework.explanation_measure import (
    PROMPT_REFS,
    STAGE_NAME,
    Sent,
    input_of,
    measured,
    same_user_message,
    send_once,
    write_measurement,
)
from course_supporter.homework.explanation_text import TextFault, faults_of
from course_supporter.homework.path_config import ModelStage, load_path_config
from course_supporter.homework.verdict_explanation import (
    ExplanationAnswer,
    read_explanation,
)
from course_supporter.llm.factory import create_providers
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.registry import ModelRegistryConfig, load_registry

_PAIRS = {
    STAGE_NAME: PROMPT_REFS,
    composition_measure.STAGE_NAME: composition_measure.PROMPT_REFS,
}


@dataclass(frozen=True, slots=True)
class _Measurement:
    """One stage on one record: its first rung, one call, the check of an answer."""

    provider: str
    send: Callable[..., Awaitable[Sent]]
    read: Callable[[str], object]
    text_faults: Callable[[str], tuple[TextFault, ...]] = lambda _content: ()


def _explanation(
    record: Mapping[str, Any], settings: Settings, registry: ModelRegistryConfig
) -> _Measurement:
    stage = load_path_config(settings.submission_paths_config_path).stages[STAGE_NAME]
    if not isinstance(stage, ModelStage):
        sys.exit(f"{STAGE_NAME} is not a model stage")
    shown = input_of(record)
    return _Measurement(
        provider=stage.ladder[0].provider,
        send=partial(send_once, shown, stage=stage, registry=registry),
        read=partial(read_explanation, facts=shown.facts),
        text_faults=partial(
            faults_of, form=ExplanationAnswer, shown=shown_texts(shown)
        ),
    )


def _composition(
    record: Mapping[str, Any], settings: Settings, registry: ModelRegistryConfig
) -> _Measurement:
    stage = load_ladder_config(settings.ladders_dir).get_stage(
        composition_measure.STAGE_NAME
    )
    given = composition_measure.composition_of(record)
    return _Measurement(
        provider=stage.ladder[0].provider,
        send=partial(
            composition_measure.send_once, given, stage=stage, registry=registry
        ),
        read=partial(read_composition, task_type=given.task_type),
    )


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("record", type=Path, help="the recorded input (JSON)")
    parser.add_argument("--out", type=Path, help="where to write the answers")
    parser.add_argument(
        "--stage",
        choices=sorted(_PAIRS),
        default=STAGE_NAME,
        help=f"the stage whose prompts are measured (default: {STAGE_NAME})",
    )
    parser.add_argument(
        "--prompts",
        nargs="+",
        help="prompt files to compare (default: the stage's pair)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="render and capture the requests; call nothing",
    )
    args = parser.parse_args(argv)
    if not args.dry_run and args.out is None:
        parser.error("--out is required unless --dry-run")
    args.prompts = args.prompts or list(_PAIRS[args.stage])
    return args


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    record = json.loads(args.record.read_text(encoding="utf-8"))
    registry = load_registry(settings.external_services_path)
    build = _explanation if args.stage == STAGE_NAME else _composition
    stand = build(record, settings, registry)

    provider = None
    if not args.dry_run:
        provider = create_providers(settings).get(stand.provider)
        if provider is None:
            sys.exit(f"no key for {stand.provider} in the environment")

    sent = [await stand.send(ref, provider=provider) for ref in args.prompts]
    same_user = same_user_message(sent)
    if args.dry_run:
        for item in sent:
            request = item.request
            assert request is not None  # send_once raises when nothing is captured
            print(
                f"{item.prompt_ref}: {item.provider}/{request.model}, "
                f"system {len(request.system_prompt or '')} chars, "
                f"user {len(request.prompt)} chars, hash {item.request_hash}"
            )
        print(f"user messages identical: {same_user}")
        return 0

    results = [
        measured(item, stand.read, registry=registry, text_faults=stand.text_faults)
        for item in sent
    ]
    summary = write_measurement(args.out, results, record=record, same_user=same_user)
    for result in results:
        print(
            f"{result.label}: {result.check}; tokens in {result.tokens_in}, "
            f"out {result.tokens_out}; ${result.cost_usd} ({result.cost_kind})"
        )
        for fault in result.text_faults:
            print(f"  {fault.kind} in {fault.place}: {fault.fragment}")
    print(f"summary: {summary}")
    return 0 if all(r.check == "agrees" for r in results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_arguments(None))))
