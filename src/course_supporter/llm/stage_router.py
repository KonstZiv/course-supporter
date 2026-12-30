"""Stage-keyed LLM router (KD16).

The single LLM routing surface: agents and ingestion route every call
through :class:`StageRouter` over the ladder configs in
``config/ladders_*.yaml``.

Per-attempt fallback policy (vision §3 KD16):

* ``INFRASTRUCTURE`` -- exponential backoff retry on the same model
  (1 + ``max_retries_infrastructure`` total attempts; default 4),
  then fallback to the next ladder entry. A client-side *timeout*
  (``LLMProvider.is_timeout``) is an infrastructure error too, but it is
  repeated at most ``max_retries_timeout`` times on the rung (default 1,
  so two attempts of it): it is already a long wait, and three more of
  it almost never succeed. The timeout count is separate from the
  general one and does not widen it: ``1 + max_retries_infrastructure``
  attempts per rung stay the ceiling however 429/503 and timeouts
  alternate. A server's own 408/504 is not a client timeout. When the
  timeout limit ends the rung, the reason names the timeout and the
  ladder goes on to the next rung, as after any exhausted retries.
* ``STRUCTURAL`` -- single instructor-style retry with the parser
  feedback appended to the user prompt, then fallback. 0.5 ships
  the plumbing; Phase 1+ tasks add response validators that raise
  :class:`StructuralRetryError` after schema checks.
* ``SEMANTIC`` (any unrecognised exception) -- immediate fallback.
* ``INPUT_OVERFLOW`` -- immediate fallback. If every ladder entry
  is exhausted, raises :class:`LadderExhaustedError` with a
  per-attempt ``(provider, model, reason)`` breakdown.

Each attempt -- successful or not -- writes an ExternalServiceCall
row via :func:`service_logging._persist` so cost reporting can
correlate fallback chains. ``strategy="default"`` per KD16; the
ESC ``strategy`` column survives only for audit.

What the register records (mentor-rebuild task 01). The ladder's
behaviour is unchanged by any of it -- these are writes, not decisions:

* Attempt rows carry ``outcome`` (:class:`CallOutcome`), the connector's
  normalised ``finish_reason``, ``prompt_ref`` with the template's
  ``prompt_hash``, and the attempt's ``input_hash``. ``output_text`` only
  on stages with ``record_output``; ``input_text`` only when the router is
  built with ``record_full_input`` (a setting production refuses).
* Trace rows record a rung the router did not call or gave up on, with
  ``success`` NULL: ``outcome='skipped'`` plus ``skip_reason`` before a
  call, and ``outcome='abandoned'`` after the rung's last attempt. The
  abandoned row carries no reason of its own -- the attempt row before it
  does -- so a failure is never counted twice.

A ``deterministic`` stage (2026-11-13, :mod:`~course_supporter.llm.reproducibility`)
sends temperature 0 explicitly and a fixed seed to every rung whose connector
can send one; a stage without the flag sends exactly what it sent before. Each
attempt of a deterministic stage also logs ``stage_router_reproducibility``,
with the attempt's ``input_hash``. The seed is part of that hash
(``llm/input_hash.py``).

Since 2026-11-16 every attempt row also says what the request was, so variants
of a stage (a cheaper model, another prompt, fewer repeats) are compared from
the register alone:

* ``request_kind`` (:class:`RequestKind`) -- the first request on a rung, an
  item repeat (a caller's ``repeat_on_rung``), a structural retry, or an
  infrastructure retry; ``NULL`` on trace rows;
* ``seed`` and ``temperature`` -- what the request carried to the provider;
* ``rung_index`` -- the rung's position on the stage's ladder, from 1, on
  attempt and trace rows alike.

:class:`StageResult` carries ``call_id``, the id of the attempt row whose
answer it returns, so a stage can name the call its result stands on.

Limitations carried forward to Phase 1+:

* The legacy :class:`LLMRequest` shape collapses prompts to a
  single ``system`` + single user ``prompt`` string. If a
  :class:`StagePrompt` carries a non-empty ``assistant`` body
  (few-shot seeding), 0.5 logs an INFO event
  (``stage_router_assistant_role_dropped``) and proceeds with
  ``system`` + ``user`` only. Phase 1+ tasks needing assistant-role
  context will extend the provider interface.
* An empty ``response.content`` from a successful provider call
  (DeepSeek-observed quirk per vision §3 KD7) is treated as
  ``SEMANTIC`` and triggers immediate fallback. The ESC row for
  that attempt still records ``success=True`` because the call
  succeeded in transport terms; semantic interpretation is the
  router's policy decision. Since step E the row also carries
  ``error_message='semantic: empty response'`` -- the abandonment
  is the row's own fact, and a register that cannot say it reads a
  paid dead end exactly like a normal call.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from course_supporter.call_outcome import CallOutcome, RequestKind, SkipReason
from course_supporter.llm.error_categories import (
    ErrorCategory,
    LadderExhaustedError,
    LadderStop,
    StructuralRetryError,
)
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.llm.input_hash import (
    canonical_attempt_input,
    hash_attempt_input,
)
from course_supporter.llm.ladder_config import LadderConfig, LadderEntry, StageConfig
from course_supporter.llm.pricing import PricedCall, TokenUsage, price_token_call
from course_supporter.llm.prompt_loader_md import StagePrompt, load_prompt
from course_supporter.llm.registry import Capability, ModelRegistryConfig
from course_supporter.llm.reproducibility import (
    DETERMINISTIC_TEMPERATURE,
    REPRODUCIBILITY_SEED,
)
from course_supporter.llm.schemas import LLMRequest, LLMResponse, SchemaMode
from course_supporter.llm.token_budget import (
    estimate_request_input_tokens,
    estimate_tokens,
)
from course_supporter.service_logging import _persist

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.llm.providers.base import LLMProvider

logger = structlog.get_logger()


def _utc_now() -> datetime:
    """When an attempt is sent; a seam the tests freeze (the tariff window)."""
    return datetime.now(UTC)


# Exponential-backoff schedule clamp; matches KD16 "max 30s".
_MAX_BACKOFF_SECONDS = 30


@dataclass(frozen=True, slots=True)
class StageResult:
    """Final result returned by :meth:`StageRouter.execute_for_stage`.

    Attributes:
        content: The successful provider's response text.
        provider_used: Provider name from the winning ladder entry.
        model_used: Model id from the winning ladder entry.
        attempt_count: Total LLM calls including retries across all
            ladder entries -- useful for debugging fallback chains.
            Token / cost telemetry intentionally lives in ESC rows,
            not here.
        call_id: Id of the register row of the attempt whose answer this
            is; ``None`` when no row was written (a router without a session
            factory, no job in context, a failed write).
    """

    content: str
    provider_used: str
    model_used: str
    attempt_count: int
    call_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class _StageRecord:
    """What every register row of one stage execution shares."""

    stage_name: str
    prompt_ref: str
    prompt_hash: str
    record_output: bool
    deterministic: bool = False


@dataclass(frozen=True, slots=True)
class _Attempt:
    """What one ladder entry produced, for the ladder loop to act on.

    A named structure rather than a widening tuple: ``at_ceiling`` is the
    third thing a failed attempt can say beyond "it failed" and "why", and a
    fourth positional element would be the kind of thing a later reader gets
    wrong silently.

    Attributes:
        response: The successful response, or ``None`` when the entry failed.
        attempts_used: Calls made on this entry, including retries.
        reason: Why the entry was abandoned; ``""`` on success.
        at_ceiling: The provider reported the output ceiling as spent
            (``FinishReason.OUTPUT_CEILING``) and the answer is unusable for
            that reason: it came back empty, or -- on a schema request of a
            path stage (task 09a) -- non-empty but cut off. The ladder loop
            uses it to decide whether descending is worth paying for; the
            register learns the same fact independently, through
            :func:`_attempt_outcome` and the row's ``finish_reason``.
    """

    response: LLMResponse | None
    attempts_used: int
    reason: str
    at_ceiling: bool = False
    call_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class _Answered:
    """One call's response and the id of its register row (``None``: no row)."""

    response: LLMResponse
    call_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class _Rung:
    """A ladder entry and its position on the stage's ladder, from 1.

    The position is what the register's ``rung_index`` says; on an item repeat
    it is the position of the rung the repeat is sent to, not 1 of the cut
    ladder.
    """

    entry: LadderEntry
    index: int


# Register text of an attempt cut off at the output ceiling under a schema.
_TRUNCATED_MESSAGE = "output ceiling: truncated response"


def _cached_within_input(response: LLMResponse | None) -> int | None:
    """The cached-input count the register can store: part of a reported input.

    A cached count without an input count, or above it, is not a usage report
    the register can hold (``ck_esc_cached_within_input``); the pricing already
    clamps it the same way.
    """
    if response is None or response.tokens_in is None:
        return None
    if response.tokens_in_cached is None:
        return None
    return max(0, min(response.tokens_in_cached, response.tokens_in))


def _truncated_under_schema(
    request: LLMRequest, response: LLMResponse, stop_on_output_ceiling: bool
) -> bool:
    """A schema answer of a path stage that the output ceiling cut off (09a).

    Under a schema the answer is one JSON document, so a non-empty body that
    stopped at the ceiling is a cut document: it cannot be accepted, and a
    structural retry would ask the same rung the same question under the same
    ceiling -- a second payment for a second cut. It is treated like an empty
    answer at the ceiling instead. Only where the caller asked for that stop
    (``stop_on_output_ceiling``, the path stages); requests without a schema
    and the by-name entry keep validating what came back.
    """
    return (
        stop_on_output_ceiling
        and request.response_schema is not None
        and bool(response.content)
        and response.finish_reason is FinishReason.OUTPUT_CEILING
    )


def _attempt_outcome(
    provider: LLMProvider,
    response: LLMResponse | None,
    raised: Exception | None,
    *,
    truncated: bool = False,
) -> CallOutcome:
    """Classify one attempt for the register. Mirrors, never drives, the ladder.

    The mapping follows the branches ``_attempt_entry`` takes on the same
    facts, so the register says what the router saw:

    * a :class:`StructuralRetryError`, or a response the validator raised
      on -> ``INVALID_CONTENT`` (the router's structural-retry branch);
    * no response + infrastructure error -> ``TRANSPORT_ERROR`` (retried);
    * no response + input overflow -> ``INPUT_OVERFLOW``;
    * no response + anything else -> ``PROVIDER_REFUSAL`` (not retried);
    * an empty response -> ``EMPTY_AT_OUTPUT_CEILING`` when the provider
      reported the ceiling, ``EMPTY`` otherwise;
    * a schema answer cut off at the ceiling (``truncated``) ->
      ``INVALID_CONTENT``: content the stage cannot accept. No value of its
      own and no migration -- the same row's ``finish_reason`` is
      ``output_ceiling``, which tells the cut apart from an off-schema answer;
    * otherwise ``SUCCESS``.
    """
    if isinstance(raised, StructuralRetryError):
        return CallOutcome.INVALID_CONTENT
    if response is None:
        if raised is None:
            # Interrupted before any response (e.g. task cancellation escapes
            # ``except Exception``): not a refusal and not an overflow — the
            # call simply never came back, which is what transport failure is.
            return CallOutcome.TRANSPORT_ERROR
        category = provider.classify_error(raised)
        if category is ErrorCategory.INFRASTRUCTURE:
            return CallOutcome.TRANSPORT_ERROR
        if category is ErrorCategory.INPUT_OVERFLOW:
            return CallOutcome.INPUT_OVERFLOW
        return CallOutcome.PROVIDER_REFUSAL
    if raised is not None or truncated:
        return CallOutcome.INVALID_CONTENT
    if not response.content:
        if response.finish_reason is FinishReason.OUTPUT_CEILING:
            return CallOutcome.EMPTY_AT_OUTPUT_CEILING
        return CallOutcome.EMPTY
    return CallOutcome.SUCCESS


@dataclass(frozen=True, slots=True)
class StageExecution:
    """How a caller wants a stage executed, when it is not a ladder stage.

    One value instead of four parameters, so a function that today calls the
    router by name grows exactly ONE optional argument to serve the rebuilt
    Mentor's path as well — and its existing callers see no change at all.

    ``None`` in that argument keeps a function on its own ladder stage; a
    :class:`StageExecution` sends the same work through
    :meth:`StageRouter.execute_stage` with the path's stage description, its
    name, and its two limits.

    Attributes:
        stage: The stage definition to execute.
        stage_name: The name the call is recorded under.
        stop_on_output_ceiling: See :meth:`StageRouter.execute_stage`.
        money_ceiling_usd: See :meth:`StageRouter.execute_stage`.
        repeat_on_rung: See :meth:`StageRouter.execute_stage`.
    """

    stage: StageConfig
    stage_name: str
    stop_on_output_ceiling: bool = False
    money_ceiling_usd: float | None = None
    repeat_on_rung: int | None = None

    async def run(
        self,
        router: StageRouter,
        *,
        response_validator: Callable[[str], None] | None = None,
        contents: list[bytes] | None = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        **render_context: Any,
    ) -> StageResult:
        """Execute this stage on ``router``, passing the caller's own arguments."""
        return await router.execute_stage(
            self.stage,
            self.stage_name,
            response_validator=response_validator,
            contents=contents,
            expects_json=expects_json,
            response_schema=response_schema,
            stop_on_output_ceiling=self.stop_on_output_ceiling,
            money_ceiling_usd=self.money_ceiling_usd,
            repeat_on_rung=self.repeat_on_rung,
            **render_context,
        )


class StageRouter:
    """KD16 router. Resolves a stage name to a fallback ladder.

    Caller responsibilities:

    * Set ``_current_job_id`` (and optionally ``_current_tenant_id``)
      ContextVars before invoking :meth:`execute_for_stage` so ESC
      rows persist -- :func:`service_logging._persist` skips writes
      with a WARNING when ``job_id`` is missing.
    * Catch :class:`LadderExhaustedError` for terminal failure.

    See module docstring for the fallback policy.
    """

    def __init__(
        self,
        ladder_config: LadderConfig,
        providers: dict[str, LLMProvider],
        *,
        registry: ModelRegistryConfig,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        prompt_base_path: Path | None = None,
        max_retries_infrastructure: int = 3,
        max_retries_timeout: int = 1,
        max_retries_structural: int = 1,
        record_full_input: bool = False,
    ) -> None:
        self._ladder_config = ladder_config
        self._providers = providers
        # Registry is required (keyword-only, no default) so the
        # invariant "StageRouter knows pricing + per-model token caps" is
        # structural — a forgotten registry would silently revert
        # cost_usd / max_tokens fallback to NULL / None (the bug TASK-2.4.22
        # closes).
        self._registry = registry
        self._session_factory = session_factory
        self._prompt_base_path = prompt_base_path
        self._max_retries_infra = max_retries_infrastructure
        # Client timeouts only (``provider.is_timeout``); counted apart from
        # the general limit and capped by it (see ``_attempt_entry``).
        self._max_retries_timeout = max_retries_timeout
        self._max_retries_structural = max_retries_structural
        # Wired from ``Settings.call_register_full_input``, which production
        # refuses to boot with; the router itself stays settings-free.
        self._record_full_input = record_full_input

    async def execute_for_stage(
        self,
        stage_name: str,
        *,
        response_validator: Callable[[str], None] | None = None,
        contents: list[bytes] | None = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        **render_context: Any,
    ) -> StageResult:
        """Execute the LLM call ladder for a named stage.

        Args:
            stage_name: Stage name registered in ``ladders_*.yaml``.
            response_validator: Optional callable invoked on each
                non-empty ``response.content`` within the ladder
                attempt scope. Raise :class:`StructuralRetryError`
                from the validator to trigger the existing
                instructor-style retry path (one retry on the same
                model with feedback appended; on second failure
                proceeds to the next ladder rung). Default ``None``
                preserves the legacy behaviour of returning the first
                non-empty response without any router-side schema
                check.
            contents: Optional multimodal payload (raw image bytes per
                element) propagated verbatim to
                :class:`LLMRequest.contents`. Distinct from any
                ``content`` Jinja render-context variable that some
                text-only stages already use. Providers that support
                multimodal input (e.g. DashScope, Gemini) encode each
                ``bytes`` element as an inline image; text-only
                providers ignore the field.
            expects_json: Declare that the stage output must be JSON.
                Propagated to :class:`LLMRequest.expects_json` so each
                provider returns bare JSON (native JSON mode and/or
                markdown-fence stripping). Leave ``False`` for
                plain-text stages (e.g. Pass 2c denoise).
            response_schema: Optional JSON Schema of the answer, built by
                the stage with ``response_schema.strict_json_schema``;
                requires ``expects_json=True``. Per rung the router decides
                how it reaches the wire: the schema itself for a
                ``schema_strict`` model, the provider's JSON mode for a
                ``json_mode`` one, nothing for a model with neither.
                ``response_validator`` runs in every case. ``None`` (default)
                leaves every connector's wire exactly as before.
            **render_context: Variables for the prompt template's
                Jinja2 placeholders.

        Returns:
            :class:`StageResult` with the winning provider's content.

        Raises:
            KeyError: if ``stage_name`` is not registered.
            FileNotFoundError: if the stage's prompt file is missing.
            jinja2.UndefinedError: if a template variable is missing.
            LadderExhaustedError: if every ladder entry failed.
        """
        stage = self._ladder_config.get_stage(stage_name)
        return await self.execute_stage(
            stage,
            stage_name,
            response_validator=response_validator,
            contents=contents,
            expects_json=expects_json,
            response_schema=response_schema,
            **render_context,
        )

    async def execute_stage(
        self,
        stage: StageConfig,
        stage_name: str,
        /,
        *,
        response_validator: Callable[[str], None] | None = None,
        contents: list[bytes] | None = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        stop_on_output_ceiling: bool = False,
        money_ceiling_usd: float | None = None,
        repeat_on_rung: int | None = None,
        **render_context: Any,
    ) -> StageResult:
        """Execute the LLM call ladder for a stage description the caller holds.

        The ladder walk itself, with the stage handed in rather than looked up
        by name. :meth:`execute_for_stage` is the by-name entry and resolves the
        name against ``ladders_*.yaml`` before delegating here, so a caller that
        builds a :class:`StageConfig` from somewhere else — the rebuilt Mentor's
        submission paths (KD16, ``config/submission_paths.yaml``) — runs through
        exactly the same router without its stage having to live in the ladder
        files.

        ``stage_name`` is what the register rows are tagged with (
        ``ExternalServiceCall.action``) and what the observability line reports.
        Both it and ``stage`` are positional-ONLY: a prompt whose template has a
        ``stage`` or ``stage_name`` placeholder must still be able to pass it
        through ``**render_context``, and a plain positional parameter would
        collide with it by name. (The by-name entry above predates this and
        keeps ``stage_name`` as an ordinary parameter — changing it there would
        be a signature change for twenty-one call sites.)

        Args:
            stage: The stage definition to execute — prompt reference, ladder,
                capability requirements, input-budget ratio, output recording.
            stage_name: The name this execution is recorded under.
            response_validator: As on :meth:`execute_for_stage`.
            contents: As on :meth:`execute_for_stage`.
            expects_json: As on :meth:`execute_for_stage`.
            response_schema: As on :meth:`execute_for_stage`.
            stop_on_output_ceiling: Stop instead of descending when a rung
                returns nothing AND reports the output ceiling as spent. The
                next rung would be asked the same question with the same input,
                so descending pays a second time for a second empty answer;
                the ladder ends in ``LadderExhaustedError`` and the caller
                decides what an unfinished stage means. ``False`` -- the
                default, and what :meth:`execute_for_stage` always passes --
                keeps the KD16 table's behaviour: an empty response falls back
                immediately. Used by the rebuilt Mentor's path stages
                (mentor-rebuild task 03). With a ``response_schema`` it also
                stops on a NON-empty answer cut off at the ceiling (task 09a):
                the cut document is neither accepted nor retried on the rung;
                its row is ``INVALID_CONTENT`` with ``finish_reason``
                ``output_ceiling``.
            money_ceiling_usd: What the stage may spend, in dollars. A rung
                whose single attempt is estimated to cost more than what is left
                of it is skipped WITHOUT a call, with a skip trace naming the
                money ceiling — the money twin of the input-budget rule beside
                it, and applied in the same place for the same reason: a rung
                that cannot be paid for should not be discovered by paying. When
                every rung is skipped this way the ladder ends as
                ``LadderStop.MONEY_CEILING`` and NOTHING was called. ``None`` —
                the default, and what :meth:`execute_for_stage` always passes —
                means the stage has no money ceiling and no rung is judged
                against one, exactly as before this task.

                What is "left" is reduced by the ESTIMATE of each attempt the
                walk makes, not by what it turned out to cost: admission and
                spend are then judged by one yardstick, and a failed call — the
                very case that leads to a second rung — reports no cost at all.
            repeat_on_rung: This execution is an item repeat (2026-11-16): the
                stage asks once more about what an earlier execution answered,
                on the rung that answered it, and ``stage.ladder`` is already
                cut to that one rung. The number is that rung's position on
                the stage's own ladder, from 1. Its first attempt is recorded
                as ``RequestKind.ITEM_REPEAT`` and every row of it with that
                position. ``None`` — the default — a stage's own request:
                ``RequestKind.FIRST``, positions counted on ``stage.ladder``.
                Changes what is recorded, never what is sent.
            **render_context: Variables for the prompt template.

        Returns:
            :class:`StageResult` with the winning provider's content.

        Raises:
            FileNotFoundError: if the stage's prompt file is missing.
            jinja2.UndefinedError: if a template variable is missing.
            LadderExhaustedError: if every ladder entry failed.
            RequestConfigError: if a rung's connector cannot send the request
                as configured (e.g. JSON mode without the word "json"); raised
                before that rung's call, so nothing is paid for it.
            ValueError: ``repeat_on_rung`` is below 1, or given with a ladder
                of more than one rung.
        """
        if repeat_on_rung is not None and (
            repeat_on_rung < 1 or len(stage.ladder) != 1
        ):
            msg = (
                f"an item repeat goes to one rung at a position from 1; got "
                f"position {repeat_on_rung} on a ladder of {len(stage.ladder)}"
            )
            raise ValueError(msg)
        first_kind = (
            RequestKind.FIRST if repeat_on_rung is None else RequestKind.ITEM_REPEAT
        )
        # KD-1.2-H Variant A — observability log line at the start of
        # every stage execution. Correlates with caller-side logs (e.g.
        # ``homework_safety_check_executing``) via structlog's bound
        # ``job_id`` context var. Policy context (``homework`` /
        # ``authored``) is intentionally NOT emitted here — StageRouter
        # is policy-agnostic; the caller emits its own context line.
        logger.info(
            "stage_router_executing",
            stage=stage_name,
            prompt_ref=stage.prompt_ref,
        )

        template = load_prompt(
            stage.prompt_ref,
            base_path=self._prompt_base_path,
        )
        record = _StageRecord(
            stage_name=stage_name,
            prompt_ref=stage.prompt_ref,
            # Hashed before rendering: the template is the prompt version; the
            # rendered text is per-call input and lives in input_hash.
            prompt_hash=template.content_hash(),
            record_output=stage.record_output,
            deterministic=stage.deterministic,
        )
        prompt = template.render(**render_context)

        if prompt.assistant:
            logger.info(
                "stage_router_assistant_role_dropped",
                stage=stage_name,
                prompt_ref=stage.prompt_ref,
            )

        attempts: list[tuple[str, str, str]] = []
        total_attempt_count = 0
        stop = LadderStop.EXHAUSTED
        money_left = money_ceiling_usd

        for position, entry in enumerate(stage.ladder, start=1):
            rung = _Rung(entry, repeat_on_rung or position)
            provider = self._providers.get(entry.provider)
            if provider is None:
                attempts.append(
                    (entry.provider, entry.model, "provider not configured")
                )
                await self._record_trace(
                    record,
                    rung,
                    CallOutcome.SKIPPED,
                    SkipReason.PROVIDER_NOT_CONFIGURED,
                )
                continue
            if not provider.enabled:
                attempts.append((entry.provider, entry.model, "provider disabled"))
                await self._record_trace(
                    record, rung, CallOutcome.SKIPPED, SkipReason.PROVIDER_DISABLED
                )
                continue

            # Phase 3.2.3-pre — opt-in input-budget check (KD10 «Token budget
            # policy»). When the stage declares ``input_budget_ratio``, skip
            # the rung if the estimated input exceeds ``ratio * max_context``.
            # ``input_budget_ratio is None`` (default) → no estimation, no
            # skip — byte-identical to pre-3.2.3-pre behavior.
            # ``validate_ladders_against_registry`` enforces at startup that
            # ``max_context`` is set on every rung's model when the stage
            # declares the ratio, so reaching this branch with
            # ``max_context is None`` would mean the validator did not run
            # (callsite bug); the defensive skip surfaces that as a visible
            # ladder reason rather than silently passing every rung.
            if stage.input_budget_ratio is not None:
                registry_model = self._registry.models.get(entry.model)
                if registry_model is None or registry_model.max_context is None:
                    attempts.append(
                        (
                            entry.provider,
                            entry.model,
                            "input budget check requires registry model "
                            "with max_context (config-time validator skipped?)",
                        )
                    )
                    # No skip reason is invented for this branch: it is
                    # reachable only when the startup ladder check did not
                    # run, and none of the recorded reasons describes that.
                    await self._record_trace(record, rung, CallOutcome.SKIPPED)
                    continue
                estimated_input = estimate_tokens(prompt.user or "", prompt.system)
                budget = int(stage.input_budget_ratio * registry_model.max_context)
                if estimated_input > budget:
                    attempts.append(
                        (
                            entry.provider,
                            entry.model,
                            f"input budget exceeded: ~{estimated_input:,} "
                            f"tokens > {stage.input_budget_ratio} * "
                            f"{registry_model.max_context:,} = {budget:,}",
                        )
                    )
                    await self._record_trace(
                        record,
                        rung,
                        CallOutcome.SKIPPED,
                        SkipReason.INPUT_BUDGET_EXCEEDED,
                    )
                    continue

            # Money ceiling of the stage — the twin of the input-budget rule
            # above, and deliberately after it: a rung that cannot hold the
            # input is inadmissible whatever it costs, and saying so first keeps
            # the skip reasons from competing for the same rung.
            attempt_cost: float | None = None
            if money_left is not None:
                attempt_cost = self._attempt_cost_estimate(stage, entry, prompt)
                if attempt_cost is not None and attempt_cost > money_left:
                    attempts.append(
                        (
                            entry.provider,
                            entry.model,
                            f"money ceiling exceeded: one attempt is about "
                            f"${attempt_cost:.4f}, ${money_left:.4f} left of "
                            f"the stage ceiling",
                        )
                    )
                    await self._record_trace(
                        record,
                        rung,
                        CallOutcome.SKIPPED,
                        SkipReason.MONEY_CEILING_EXCEEDED,
                    )
                    stop = LadderStop.MONEY_CEILING
                    continue

            request = self._build_request(
                prompt,
                entry,
                stage_name,
                contents=contents,
                expects_json=expects_json,
                response_schema=response_schema,
                deterministic=stage.deterministic,
                provider=provider,
            )
            # Before the call, outside the attempt's ``except``: a request the
            # connector cannot send is a configuration fault, and the next
            # rung is built from the same configuration -- descending would
            # hide it behind a fallback.
            provider.check_request(request)
            attempt = await self._attempt_entry(
                provider,
                rung,
                request,
                record,
                response_validator,
                stop_on_output_ceiling,
                first_kind=first_kind,
            )
            total_attempt_count += attempt.attempts_used
            if money_left is not None and attempt_cost is not None:
                money_left -= attempt_cost
            # A rung was actually called, so "nothing was affordable" is no
            # longer what happened, whatever an earlier rung was skipped for.
            stop = LadderStop.EXHAUSTED

            if attempt.response is not None:
                return StageResult(
                    content=attempt.response.content,
                    provider_used=entry.provider,
                    model_used=entry.model,
                    attempt_count=total_attempt_count,
                    call_id=attempt.call_id,
                )

            attempts.append((entry.provider, entry.model, attempt.reason))
            await self._record_trace(record, rung, CallOutcome.ABANDONED)

            if stop_on_output_ceiling and attempt.at_ceiling:
                # The rung had room to answer and spent it all on nothing (or,
                # under a schema, on a document it could not finish). The
                # next rung would be asked the same question with the same
                # input, so descending buys a second empty answer at a second
                # price. Stop here and let the caller decide what an unfinished
                # stage means (mentor-rebuild task 03; KD16 note on path
                # stages). Off by default: every by-name caller keeps
                # descending exactly as before.
                stop = LadderStop.OUTPUT_CEILING
                break

        raise LadderExhaustedError(stage_name, attempts, stop=stop)

    # ── Private helpers ─────────────────────────────────────────

    def _attempt_cost_estimate(
        self, stage: StageConfig, entry: LadderEntry, prompt: StagePrompt
    ) -> float | None:
        """What one attempt on this rung would cost, in dollars, or ``None``.

        ``None`` means "cannot be judged" — the model is not in the registry or
        names no price — and the caller then lets the rung stand. The startup
        checks refuse both for any configured rung (a rung without a named price
        is inadmissible, mentor-rebuild task 01), so this is the
        unvalidated-config fallback rather than a path production takes; letting
        an unjudgeable rung through keeps the money rule from silently becoming
        a "skip everything" rule when the registry is incomplete.

        The output side is what the rung is allowed to produce, not what it
        will: the pin if the rung has one, else the model's own output cap from
        the registry. That is the same number :meth:`_build_request` puts on the
        wire as ``max_tokens``, so the estimate prices the request that would
        actually be sent. The router knows no stage output ceiling; a caller
        that has one pins it on the rung (the rebuilt Mentor's path stages do,
        in ``homework/path_stages.py::_execution``).
        """
        model = self._registry.models.get(entry.model)
        if model is None:
            return None
        tokens_in = estimate_tokens(prompt.user or "", prompt.system)
        tokens_out = entry.max_output_tokens or model.max_output_tokens
        if tokens_out is None:
            return None
        return model.estimate_cost(tokens_in, tokens_out)

    def _build_request(
        self,
        prompt: StagePrompt,
        entry: LadderEntry,
        stage_name: str,
        *,
        contents: list[bytes] | None = None,
        expects_json: bool = False,
        response_schema: dict[str, Any] | None = None,
        deterministic: bool = False,
        provider: LLMProvider | None = None,
    ) -> LLMRequest:
        """Map StagePrompt + LadderEntry to the legacy LLMRequest.

        Per-rung overrides on ``entry`` (``reasoning`` /
        ``max_output_tokens``) propagate into the corresponding
        :class:`LLMRequest` fields so providers receive the
        configured value. When the rung's ``max_output_tokens`` is
        ``None`` (unpinned), the H fallback (TASK-2.4.22) resolves
        the registry's per-model cap; only when the model is also
        absent from the registry does ``None`` fall through to the
        provider-side default
        (e.g. ``DashScopeProvider.default_max_output_tokens``).

        A ``deterministic`` stage (2026-11-13) gets temperature 0 set
        explicitly and, when ``provider`` says it can send one
        (:meth:`LLMProvider.seed_supported`), the fixed seed. Without the flag
        the request is built exactly as before it existed.
        """
        # H — max_tokens registry fallback. Rung pin wins (status quo);
        # unpinned rung resolves the registry's per-model cap (closes the
        # silent-truncation gap for single-string stages where a truncated
        # ``response.content`` validates as any string — e.g.
        # ``presentation_pass_1_vision`` Pass 1 had no rung pin pre-2.4.22).
        # Model not in registry → ``None`` preserves the legacy provider-
        # default (DashScopeProvider.default_max_output_tokens etc.).
        registry_model = self._registry.models.get(entry.model)
        registry_max_tokens = (
            registry_model.max_output_tokens if registry_model else None
        )
        # Task 09a — the stage hands over a schema; the rung's model decides
        # how far the provider can hold it. Strict where measured to work,
        # plain JSON mode where only that is known to work, and otherwise the
        # wire stays as it is without a schema. The registry is the one place
        # that knows, so the decision is made here and not in a connector.
        schema_mode: SchemaMode | None = None
        if response_schema is not None and registry_model is not None:
            if Capability.SCHEMA_STRICT in registry_model.capabilities:
                schema_mode = SchemaMode.STRICT
            elif Capability.JSON_MODE in registry_model.capabilities:
                schema_mode = SchemaMode.JSON
        request = LLMRequest(
            prompt=prompt.user or "",
            system_prompt=prompt.system,
            model=entry.model,
            action=stage_name,
            strategy="default",
            contents=contents,
            reasoning=entry.reasoning,
            max_tokens=entry.max_output_tokens or registry_max_tokens,
            expects_json=expects_json,
            response_schema=response_schema,
            schema_mode=schema_mode,
        )
        if not deterministic:
            return request
        reproducible: dict[str, Any] = {"temperature": DETERMINISTIC_TEMPERATURE}
        # Only where the connector can carry it: elsewhere a seed would be
        # refused before the call (``LLMProvider.check_request``), and the
        # rung is still worth asking at temperature 0.
        if provider is not None and provider.seed_supported(request):
            reproducible["seed"] = REPRODUCIBILITY_SEED
        return request.model_copy(update=reproducible)

    async def _attempt_entry(
        self,
        provider: LLMProvider,
        rung: _Rung,
        request: LLMRequest,
        record: _StageRecord,
        response_validator: Callable[[str], None] | None,
        stop_on_output_ceiling: bool = False,
        *,
        first_kind: RequestKind = RequestKind.FIRST,
    ) -> _Attempt:
        """Walk one ladder entry: initial call + INFRASTRUCTURE retries.

        An infrastructure error is retried while fewer than
        ``1 + max_retries_infrastructure`` calls were made on the entry; a
        client timeout (``provider.is_timeout``) is also counted on its own
        and ends the entry once there have been more than
        ``max_retries_timeout`` of them (the default: the second timeout).

        Returns an :class:`_Attempt`. On success its ``response`` is non-None
        and ``reason`` is ``""``; otherwise ``response`` is ``None`` and
        ``reason`` describes why the entry was abandoned. The initial call is
        recorded as ``first_kind``, each retry after an infrastructure error
        as ``RequestKind.INFRA_RETRY``.
        """
        attempts_used = 0
        timeouts = 0

        for attempt_idx in range(self._max_retries_infra + 1):
            attempts_used += 1
            try:
                answered = await self._call_with_log(
                    provider,
                    rung,
                    request,
                    record,
                    response_validator,
                    stop_on_output_ceiling,
                    kind=first_kind if attempt_idx == 0 else RequestKind.INFRA_RETRY,
                )
            except StructuralRetryError as exc:
                retry = await self._structural_retry(
                    provider,
                    rung,
                    request,
                    exc,
                    record,
                    response_validator,
                    stop_on_output_ceiling,
                )
                attempts_used += retry.attempts_used
                if retry.response is not None:
                    return _Attempt(
                        retry.response, attempts_used, "", call_id=retry.call_id
                    )
                return _Attempt(
                    None,
                    attempts_used,
                    retry.reason,
                    at_ceiling=retry.at_ceiling,
                )
            except Exception as exc:
                category = provider.classify_error(exc)
                if category is ErrorCategory.INFRASTRUCTURE:
                    timed_out = provider.is_timeout(exc)
                    if timed_out:
                        timeouts += 1
                    if timed_out and (
                        timeouts > self._max_retries_timeout
                        or attempt_idx >= self._max_retries_infra
                    ):
                        return _Attempt(
                            None,
                            attempts_used,
                            f"INFRASTRUCTURE: timeout - {timeouts} client "
                            f"timeout(s) in {attempts_used} attempt(s), no "
                            f"retries left (max_retries_timeout="
                            f"{self._max_retries_timeout}, "
                            f"max_retries_infrastructure="
                            f"{self._max_retries_infra}) - {exc}",
                        )
                    if attempt_idx >= self._max_retries_infra:
                        return _Attempt(
                            None,
                            attempts_used,
                            f"INFRASTRUCTURE: "
                            f"{self._max_retries_infra + 1} "
                            f"attempts exhausted - {exc}",
                        )
                    delay = min(2**attempt_idx, _MAX_BACKOFF_SECONDS)
                    await asyncio.sleep(delay)
                    continue
                if category is ErrorCategory.INPUT_OVERFLOW:
                    return _Attempt(None, attempts_used, f"INPUT_OVERFLOW: {exc}")
                # SEMANTIC, or STRUCTURAL classified by classifier without
                # being raised as StructuralRetryError -- nothing to retry
                # against in 0.5, so treat as immediate fallback.
                return _Attempt(None, attempts_used, f"{category.name}: {exc}")
            else:
                response = answered.response
                if not response.content:
                    return _Attempt(
                        None,
                        attempts_used,
                        "SEMANTIC: empty response",
                        at_ceiling=(
                            response.finish_reason is FinishReason.OUTPUT_CEILING
                        ),
                    )
                if _truncated_under_schema(request, response, stop_on_output_ceiling):
                    return _Attempt(
                        None,
                        attempts_used,
                        f"OUTPUT_CEILING: {_TRUNCATED_MESSAGE}",
                        at_ceiling=True,
                    )
                return _Attempt(response, attempts_used, "", call_id=answered.call_id)

        # Defensive: the loop always returns in the body above.
        return _Attempt(None, attempts_used, "INFRASTRUCTURE: retry loop exhausted")

    async def _structural_retry(
        self,
        provider: LLMProvider,
        rung: _Rung,
        original_request: LLMRequest,
        exc: StructuralRetryError,
        record: _StageRecord,
        response_validator: Callable[[str], None] | None,
        stop_on_output_ceiling: bool = False,
    ) -> _Attempt:
        """Single retry attempt with feedback appended to the user prompt."""
        retry_request = original_request.model_copy(
            update={
                "prompt": (
                    f"{original_request.prompt}\n\n"
                    f"[The previous response failed validation: "
                    f"{exc.feedback}. Please retry with a valid response.]"
                ),
            }
        )
        try:
            answered = await self._call_with_log(
                provider,
                rung,
                retry_request,
                record,
                response_validator,
                stop_on_output_ceiling,
                kind=RequestKind.STRUCTURAL_RETRY,
            )
        except Exception as retry_exc:
            return _Attempt(None, 1, f"STRUCTURAL: retry exhausted - {retry_exc}")
        response = answered.response
        if not response.content:
            return _Attempt(
                None,
                1,
                "SEMANTIC: empty response after structural retry",
                at_ceiling=(response.finish_reason is FinishReason.OUTPUT_CEILING),
            )
        if _truncated_under_schema(retry_request, response, stop_on_output_ceiling):
            return _Attempt(
                None, 1, f"OUTPUT_CEILING: {_TRUNCATED_MESSAGE}", at_ceiling=True
            )
        return _Attempt(response, 1, "", call_id=answered.call_id)

    async def _call_with_log(
        self,
        provider: LLMProvider,
        rung: _Rung,
        request: LLMRequest,
        record: _StageRecord,
        response_validator: Callable[[str], None] | None,
        stop_on_output_ceiling: bool = False,
        *,
        kind: RequestKind,
    ) -> _Answered:
        """One LLM call. Persists ESC for the attempt in ``finally``.

        Returns the response with the id of the row written for it (``None``
        when none was), so the caller can name the call an answer came from.
        The row records ``kind``, the rung's position, and the seed and the
        temperature exactly as the request carried them to the provider.

        If ``response_validator`` is non-None and the provider returns
        non-empty content, the validator runs before this function
        returns. A :class:`StructuralRetryError` raised from the
        validator propagates so :meth:`_attempt_entry` can route it
        through :meth:`_structural_retry`. The ESC row for this
        attempt records ``success=True`` (transport-level success)
        with ``error_message`` carrying the validator feedback, or what the
        error records in its place —
        truthful telemetry for "API call succeeded but content
        failed router policy". An empty body takes the same shape:
        ``success=True`` with ``error_message`` naming the SEMANTIC
        abandonment. ``outcome`` tells these cases apart without reading
        the text (:func:`_attempt_outcome`).

        A schema answer of a path stage cut off at the output ceiling
        (:func:`_truncated_under_schema`, task 09a) is NOT shown to the
        validator: whatever it said would start a structural retry under the
        same ceiling. The row says why the answer was dropped instead.
        """
        entry = rung.entry
        if record.deterministic:
            # Kept beside the register's own seed and temperature columns
            # (2026-11-16): the line carries the attempt's ``input_hash``, so
            # a log read alone still joins the register row written below.
            logger.info(
                "stage_router_reproducibility",
                stage=record.stage_name,
                provider=entry.provider,
                model=entry.model,
                seed_sent=request.seed is not None,
                seed=request.seed,
                temperature=request.temperature,
                input_hash=hash_attempt_input(request, provider=entry.provider),
            )
        started_at = _utc_now()
        start = time.perf_counter()
        response: LLMResponse | None = None
        error_message: str | None = None
        raised: Exception | None = None
        truncated = False
        call_id: uuid.UUID | None = None
        try:
            response = await provider.complete(request)
            truncated = _truncated_under_schema(
                request, response, stop_on_output_ceiling
            )
            if truncated:
                error_message = _TRUNCATED_MESSAGE
            elif response_validator is not None and response.content:
                response_validator(response.content)
            if not response.content:
                # This rung is about to be abandoned by ``_attempt_entry`` as
                # SEMANTIC. The call itself succeeded, so ``success`` stays
                # True (that field means transport, and step E's decision was
                # to keep it meaning that) -- but without a reason on the row
                # the escalation is invisible: an abandoned, paid attempt reads
                # in the register exactly like a normal one. Step E met that on
                # criteria_decomposition: two rows, one stage, no way to tell.
                error_message = f"{ErrorCategory.SEMANTIC.value}: empty response"
        except Exception as exc:
            raised = exc
            if isinstance(exc, StructuralRetryError):
                exc.answered_by = (entry.provider, entry.model)
            # Guard against exception types whose ``str(exc)`` is empty
            # (no args). Without this, ESC row degrades to "success=False,
            # error_message=NULL" — zero diagnostic surface (TASK-2.4.18).
            error_message = str(exc).strip() or f"{type(exc).__name__} (no message)"
            raise
        finally:
            if self._session_factory is not None:
                # ESC writes are telemetry; never let them mask a
                # provider exception or interrupt the router's
                # control flow. Mirrors the swallow doctrine inside
                # ``_persist`` itself (SQLAlchemyError / OSError) but
                # extends to any unexpected failure (logical bug,
                # async-context violation, etc.) so the original LLM
                # exception always wins propagation.
                fallback_latency_ms = int((time.perf_counter() - start) * 1000)
                # BIL-C: every attempt is priced — from the provider's usage
                # when a response came back, from our own input count when it
                # did not (a failed call the provider may have billed), and
                # as a known zero for a failure it does not bill. The row then
                # carries the kind of its sum and the prices it was computed
                # from (``llm/pricing.py``).
                input_estimate = estimate_request_input_tokens(request)
                priced = self._price_attempt(
                    entry,
                    response,
                    raised,
                    started_at=started_at,
                    input_estimate=input_estimate,
                )
                try:
                    call_id = await _persist(
                        self._session_factory,
                        action=record.stage_name,
                        strategy="default",
                        provider=entry.provider,
                        model_id=entry.model,
                        unit_type="tokens",
                        unit_in=response.tokens_in if response else None,
                        unit_in_cached=_cached_within_input(response),
                        unit_in_estimate=input_estimate,
                        unit_out=response.tokens_out if response else None,
                        unit_out_reasoning=(
                            response.tokens_reasoning if response else None
                        ),
                        latency_ms=(
                            response.latency_ms if response else fallback_latency_ms
                        ),
                        priced=priced,
                        success=response is not None,
                        error_message=error_message,
                        outcome=_attempt_outcome(
                            provider, response, raised, truncated=truncated
                        ),
                        finish_reason=response.finish_reason if response else None,
                        prompt_ref=record.prompt_ref,
                        prompt_hash=record.prompt_hash,
                        input_hash=hash_attempt_input(request, provider=entry.provider),
                        input_text=(
                            canonical_attempt_input(request, provider=entry.provider)
                            if self._record_full_input
                            else None
                        ),
                        output_text=(
                            response.content
                            if record.record_output and response is not None
                            else None
                        ),
                        request_kind=kind,
                        seed=request.seed,
                        temperature=request.temperature,
                        rung_index=rung.index,
                    )
                except Exception:
                    logger.exception("stage_router_esc_persist_failed")
        # Reached only when the call returned: every failure re-raised above.
        return _Answered(response, call_id)

    def _price_attempt(
        self,
        entry: LadderEntry,
        response: LLMResponse | None,
        raised: Exception | None,
        *,
        started_at: datetime,
        input_estimate: int | None,
    ) -> PricedCall:
        """The price of one attempt (``llm/pricing.py``), from what it left."""
        usage = (
            TokenUsage(
                tokens_in=response.tokens_in,
                tokens_in_cached=response.tokens_in_cached,
                tokens_out=response.tokens_out,
            )
            if response is not None
            else None
        )
        return price_token_call(
            self._registry.models.get(entry.model),
            catalog_version=self._registry.catalog_version,
            started_at=started_at,
            usage=usage,
            failure=raised,
            input_estimate=input_estimate,
            output_estimate=(
                estimate_tokens(response.content) if response is not None else None
            ),
        )

    async def _record_trace(
        self,
        record: _StageRecord,
        rung: _Rung,
        outcome: CallOutcome,
        skip_reason: SkipReason | None = None,
    ) -> None:
        """Write a no-call register row for a skipped or abandoned rung.

        ``success`` is NULL (no transport happened) and ``error_message``
        stays empty, so the row stays out of the canonical failure count
        ``NOT success OR error_message IS NOT NULL``. It names the rung's
        position and no request kind: no request was sent. Telemetry: a
        failure here is logged and never interrupts the ladder.
        """
        if self._session_factory is None:
            return
        entry = rung.entry
        try:
            await _persist(
                self._session_factory,
                action=record.stage_name,
                strategy="default",
                provider=entry.provider,
                model_id=entry.model,
                success=None,
                outcome=outcome,
                skip_reason=skip_reason,
                prompt_ref=record.prompt_ref,
                prompt_hash=record.prompt_hash,
                rung_index=rung.index,
            )
        except Exception:
            logger.exception("stage_router_esc_persist_failed")
