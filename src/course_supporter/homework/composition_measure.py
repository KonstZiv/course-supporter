"""Two prompts of the criteria composition, measured on one recorded input (M-66).

Purpose:
    What ``homework/explanation_measure.py`` does for the explanation, for the
    stage that composes a task's criteria list: the prompt before and its
    successor are rendered from one recorded input and sent once each to the
    stage's first rung (``scripts/measure_explanation_prompt.py --stage
    criteria_decomposition``). No retry, no fallback, nothing stored — a list a
    measurement composes is never a task's list.

The recorded input:
    The block ``composition`` of the record
    ``scripts/record_explanation_input.py`` writes for a submission: the fields
    of :class:`~course_supporter.homework.composition_input.CompositionInput`
    for the submission's task, as the course gives them when it is recorded.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from course_supporter.agents.criteria_decomposer import STAGE_NAME
from course_supporter.homework.composition_input import CompositionInput
from course_supporter.homework.explanation_measure import Sent, send_execution_once
from course_supporter.llm.stage_router import StageExecution

if TYPE_CHECKING:
    from course_supporter.llm.ladder_config import StageConfig
    from course_supporter.llm.providers.base import LLMProvider
    from course_supporter.llm.registry import ModelRegistryConfig

PROMPT_REFS: Final = (
    "prompts/criteria_decomposition/v4.md",
    "prompts/criteria_decomposition/v5.md",
)
"""The prompt before and its successor: v5 also reads what the author gives —
the section's guide and the three fields of its description. v4 has no slot for
them, so from the same input it is rendered as its stage sent it."""


def composition_of(record: Mapping[str, Any]) -> CompositionInput:
    """The composition's input from a record.

    Raises:
        ValueError: The record holds none — it was written before M-66.
    """
    data = record.get("composition")
    if data is None:
        msg = "the record has no input of the composition; record it again"
        raise ValueError(msg)
    given: dict[str, Any] = {
        name: tuple(value) if isinstance(value, list) else value
        for name, value in data.items()
    }
    return CompositionInput(**given)


async def send_once(
    given: CompositionInput,
    prompt_ref: str,
    *,
    stage: StageConfig,
    registry: ModelRegistryConfig,
    provider: LLMProvider | None,
    prompt_base_path: Path | None = None,
) -> Sent:
    """Render ``prompt_ref`` from ``given`` and send it once to the first rung.

    The walk is the agent's (``CriteriaDecomposerAgent.compose``) cut to one
    rung. ``provider`` ``None`` sends nothing and only captures the request.

    Raises:
        RuntimeError: The router refused to send the request.
    """
    return await send_execution_once(
        StageExecution(
            stage=stage.model_copy(
                update={"prompt_ref": prompt_ref, "ladder": stage.ladder[:1]}
            ),
            stage_name=STAGE_NAME,
            stop_on_output_ceiling=True,
        ),
        asdict(given),
        registry=registry,
        provider=provider,
        prompt_base_path=prompt_base_path,
    )
