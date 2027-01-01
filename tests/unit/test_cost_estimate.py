"""Shadow price estimates (BIL-D): the arithmetic, the actions, the settings.

The estimates run against the repository's own configuration — the catalog,
the ladders, the paths and ``config/cost_estimate.yaml`` — so that a change of
any of them that moves an estimate shows up here. Two estimates are checked
against sums worked by hand (they are the examples of the pull request).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import pytest

from course_supporter.cost_estimate.actions import (
    REQUIRED_FACTORS,
    STAGES_SHOWN_THE_GUIDE,
    Catalog,
    MaterialFactors,
    estimate_processing,
    estimate_review,
    estimate_task_preparation,
    first_fitting_rung,
    missing_factors,
)
from course_supporter.cost_estimate.core import (
    ActionKind,
    EstimateError,
    expected_call_cost,
    fact_units,
    price_units,
    reserve_units,
    window_with_guard,
)
from course_supporter.cost_estimate.settings import (
    EstimateSettings,
    load_estimate_settings,
)
from course_supporter.cost_kinds import TariffWindow
from course_supporter.homework.path_config import (
    REPLY_ANSWER_STAGE,
    PathConfig,
    PathKey,
    SubmissionState,
    load_path_config,
    model_stages,
)
from course_supporter.llm.ladder_config import StageConfig, load_ladder_config
from course_supporter.llm.registry import ModelRegistryConfig, load_registry
from course_supporter.llm.token_budget import tokens_for_chars
from course_supporter.models.source import AssignmentType

CONFIG = Path("config")
MONDAY_NOON = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)  # off-peak everywhere


@pytest.fixture(scope="module")
def registry() -> ModelRegistryConfig:
    return load_registry(CONFIG / "external_services.yaml")


@pytest.fixture(scope="module")
def catalog(registry: ModelRegistryConfig) -> Catalog:
    return Catalog(
        models=registry.models,
        stt_chain=registry.get_chain("transcribe"),
        version=registry.catalog_version,
    )


@pytest.fixture(scope="module")
def settings() -> EstimateSettings:
    return load_estimate_settings(CONFIG / "cost_estimate.yaml")


@pytest.fixture(scope="module")
def paths() -> PathConfig:
    return load_path_config(CONFIG / "submission_paths.yaml")


@pytest.fixture(scope="module")
def ladders() -> dict[str, StageConfig]:
    return dict(load_ladder_config(CONFIG).stages)


def _review(
    paths: PathConfig,
    settings: EstimateSettings,
    catalog: Catalog,
    task_type: AssignmentType,
    state: SubmissionState,
    chars: int,
    at: datetime = MONDAY_NOON,
    guide: int = 0,
):
    # As the body hands it over (homework/path_runner.py): the model stages
    # of the path alone — a code stage calls no model and costs nothing.
    priced = model_stages(paths)
    stages = [s for s in paths.task_types[task_type].paths[state] if s in priced]
    return estimate_review(
        stage_names=stages,
        path_stages=priced,
        settings=settings,
        catalog=catalog,
        submission_chars=chars,
        author_guide_chars=guide,
        at=at,
        inputs={"path_key": str(PathKey(task_type, state))},
    )


# ── The author's guide (M-66) ──


class TestTheAuthorsGuide:
    """Priced on the stages that are shown it, and nowhere without one."""

    @pytest.mark.parametrize("state", list(SubmissionState))
    @pytest.mark.parametrize(
        "task_type",
        [AssignmentType.TASK, AssignmentType.SHORT_TASK, AssignmentType.PROJECT],
    )
    def test_the_explanation_alone_grows(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        task_type: AssignmentType,
        state: SubmissionState,
    ) -> None:
        bare = _review(paths, settings, catalog, task_type, state, 7_912)
        full = _review(paths, settings, catalog, task_type, state, 7_912, guide=21_600)

        grown = [
            after.step
            for before, after in zip(bare.steps, full.steps, strict=True)
            if before != after
        ]
        [stage] = [s for s in paths.task_types[task_type].paths[state] if s in grown]
        assert grown == [stage]
        assert stage in STAGES_SHOWN_THE_GUIDE
        assert full.inputs == {**bare.inputs, "author_guide_chars": 21_600}

    def test_they_are_the_stages_whose_prompt_has_the_slot(
        self, paths: PathConfig
    ) -> None:
        shown = {
            name
            for name, stage in model_stages(paths).items()
            if "<author_guide>" in Path(stage.prompt_ref).read_text("utf-8")
        }

        # The answer to one reply is on no path: its price counts the guide itself
        # (``billing/reply_answers.py``).
        assert shown == STAGES_SHOWN_THE_GUIDE | {REPLY_ANSWER_STAGE}

    # E of main (7d8c38cc) at MONDAY_NOON, before the guide was priced.
    @pytest.mark.parametrize(
        ("task_type", "state", "chars", "e_usd"),
        [
            (AssignmentType.TASK, SubmissionState.FIRST, 7_912, "0.08744429"),
            (AssignmentType.TASK, SubmissionState.FIRST, 131_072, "0.21518036"),
            (
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITH_REPLIES,
                131_072,
                "0.226929149",
            ),
            (AssignmentType.PROJECT, SubmissionState.FIRST, 7_912, "0.139870032"),
            (AssignmentType.PROJECT, SubmissionState.FIRST, 131_072, "0.267606102"),
        ],
    )
    def test_without_a_guide_nothing_moves(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        task_type: AssignmentType,
        state: SubmissionState,
        chars: int,
        e_usd: str,
    ) -> None:
        """E, so P, and the reserve ``min(2E, ceiling)`` to the unit: 2E of the
        largest work is below the ceilings, the old ones (0.84 $) as the new."""
        estimate = _review(paths, settings, catalog, task_type, state, chars)

        assert estimate.e_usd == Decimal(e_usd)
        assert "author_guide_chars" not in estimate.inputs
        assert 2 * estimate.e_usd < Decimal("0.84")

    @pytest.mark.parametrize(
        ("guide", "p_units"), [(0, 95), (12_600, 101), (21_600, 106), (30_000, 110)]
    )
    def test_what_a_guide_costs_a_typical_task(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        guide: int,
        p_units: int,
    ) -> None:
        estimate = _review(
            paths,
            settings,
            catalog,
            AssignmentType.TASK,
            SubmissionState.FIRST,
            7_912,
            guide=guide,
        )

        assert (
            price_units(
                estimate.e_usd,
                margin=settings.margin,
                units_per_usd=settings.units_per_usd,
            )
            == p_units
        )


# ── Peak hours and the guard interval ──


class TestPeakWindow:
    """DeepSeek: peak 01:00-04:00 and 06:00-10:00 UTC, Monday to Friday."""

    @pytest.mark.parametrize(
        ("at", "guard", "window"),
        [
            (datetime(2026, 11, 2, 7, 0, tzinfo=UTC), 15, TariffWindow.PEAK),
            (datetime(2026, 11, 2, 0, 50, tzinfo=UTC), 15, TariffWindow.PEAK),
            (datetime(2026, 11, 2, 0, 50, tzinfo=UTC), 5, TariffWindow.OFF_PEAK),
            (datetime(2026, 11, 2, 0, 45, tzinfo=UTC), 15, TariffWindow.PEAK),
            (datetime(2026, 11, 2, 0, 44, tzinfo=UTC), 15, TariffWindow.OFF_PEAK),
            (datetime(2026, 11, 2, 4, 0, tzinfo=UTC), 15, TariffWindow.OFF_PEAK),
            (datetime(2026, 11, 2, 5, 50, tzinfo=UTC), 15, TariffWindow.PEAK),
            (datetime(2026, 11, 7, 7, 0, tzinfo=UTC), 15, TariffWindow.OFF_PEAK),
            # DD-BIL-HOL: Chinese public holidays
            (datetime(2027, 1, 1, 2, 0, tzinfo=UTC), 15, TariffWindow.OFF_PEAK),
            (datetime(2027, 1, 1, 0, 50, tzinfo=UTC), 15, TariffWindow.OFF_PEAK),
            (datetime(2027, 1, 8, 0, 50, tzinfo=UTC), 15, TariffWindow.PEAK),
        ],
    )
    def test_window(
        self,
        registry: ModelRegistryConfig,
        at: datetime,
        guard: int,
        window: TariffWindow,
    ) -> None:
        model = registry.models["deepseek-v4-pro"]
        assert window_with_guard(model, at, guard) is window

    def test_holiday_on_weekday_is_off_peak(
        self, registry: ModelRegistryConfig
    ) -> None:
        model = registry.models["deepseek-v4-pro"]
        at = datetime(2027, 1, 1, 2, 0, tzinfo=UTC)
        assert window_with_guard(model, at, guard_minutes=15) is TariffWindow.OFF_PEAK

    def test_holiday_morning_before_peak_is_off_peak(
        self, registry: ModelRegistryConfig
    ) -> None:
        model = registry.models["deepseek-v4-pro"]
        at = datetime(2027, 1, 1, 0, 50, tzinfo=UTC)
        assert window_with_guard(model, at, guard_minutes=15) is TariffWindow.OFF_PEAK

    def test_ordinary_weekday_before_peak_is_peak(
        self, registry: ModelRegistryConfig
    ) -> None:
        model = registry.models["deepseek-v4-pro"]
        at = datetime(2027, 1, 8, 0, 50, tzinfo=UTC)
        assert window_with_guard(model, at, guard_minutes=15) is TariffWindow.PEAK

    def test_a_model_without_tariff_is_flat(
        self, registry: ModelRegistryConfig
    ) -> None:
        model = registry.models["qwen3.7-max"]
        assert window_with_guard(model, MONDAY_NOON, 15) is TariffWindow.FLAT

    def test_peak_doubles_a_deepseek_step(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        def at(moment: datetime) -> Decimal:
            return estimate_task_preparation(
                kind="criteria_decomposition",
                ladders=ladders,
                settings=settings,
                catalog=catalog,
                task_chars=7000,
                at=moment,
            ).e_usd

        off = at(MONDAY_NOON)
        peak = at(datetime(2026, 11, 2, 7, 0, tzinfo=UTC))
        assert peak == off * 2


# ── Units ──


class TestUnits:
    def test_price_rounds_up_once(self) -> None:
        e = Decimal("0.209656926")
        assert price_units(e, margin=Decimal("0.2"), units_per_usd=Decimal(100)) == 26
        assert (
            price_units(Decimal(1), margin=Decimal("0.2"), units_per_usd=Decimal(10))
            == 12
        )

    def test_reserve_is_twice_e_rounded_up(self) -> None:
        assert reserve_units(Decimal("0.209656926"), units_per_usd=Decimal(100)) == 42
        assert reserve_units(Decimal("0.5"), units_per_usd=Decimal(10)) == 10

    @pytest.mark.parametrize(
        ("usd", "units"),
        [
            (Decimal("0.0001"), 1),  # anything at all is at least one unit
            (Decimal("0.0149"), 1),
            (Decimal("0.015"), 2),  # half up
            (Decimal("0.0249"), 2),
            (Decimal("0.025"), 3),
            (Decimal(0), 0),
        ],
    )
    def test_fact_half_up_with_a_floor_of_one(self, usd: Decimal, units: int) -> None:
        assert fact_units(usd, units_per_usd=Decimal(100)) == units

    def test_the_provisional_rate(self, settings: EstimateSettings) -> None:
        """K = 900 (operator 2026-11-15, variant C of the K-decision table):
        the median fact of a `task` review on the new path, $0.109 over 17 reviews
        on production (read 2026-11-15) x 900 = 98.5 ≈ 100 units charged for a
        typical review, as the pricing page says. P (with the margin) and the
        reserve follow from E; E is to be calibrated before charging is
        switched on (DD-BIL-CAL).
        """
        fact = Decimal("0.1094")
        k = settings.units_per_usd
        assert k is not None
        assert (fact * k).quantize(Decimal("0.1")) == Decimal("98.5")
        assert fact_units(fact, units_per_usd=k) == 98

    def test_no_rate_no_units(self) -> None:
        assert (
            price_units(Decimal(1), margin=Decimal("0.2"), units_per_usd=None) is None
        )
        assert reserve_units(Decimal(1), units_per_usd=None) is None
        assert fact_units(Decimal(1), units_per_usd=None) is None


# ── Review ──


class TestReview:
    def test_a_test_costs_nothing(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        estimate = _review(
            paths, settings, catalog, AssignmentType.TEST, SubmissionState.FIRST, 5000
        )
        assert estimate.kind is ActionKind.REVIEW
        assert estimate.e_usd == 0
        assert estimate.steps == ()

    def test_first_task_submission_by_hand(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        """10 000 characters -> 2 857 tokens of work beside each prompt.

        Mistral rates: EU (api.eu.mistral.ai),
        https://docs.mistral.ai/inference/regional-inference (1.1x list),
        verified 2026-11-12 (0.000165 in / 0.00066 out per 1k).

        safety 5849 in, 64 out → 0.001007325;
        attempt_classifier 5270 in, 120 out → 0.000948750;
        criteria_evaluation 8450 in, 5963 out x 1 → 0.043465313;
        review_explanation 12793 in, 4662 out (below the cap 8192) → 0.044190012;
        total 0.089611400.

        review_explanation's 12793 = its line 9936 + the work's 2857.
        """
        estimate = _review(
            paths, settings, catalog, AssignmentType.TASK, SubmissionState.FIRST, 10_000
        )
        assert [
            (s.step, s.model, s.tokens_in, s.tokens_out) for s in estimate.steps
        ] == [
            ("safety", "mistral-small-latest", 5849, 64),
            ("attempt_classifier", "mistral-small-latest", 5270, 120),
            ("criteria_evaluation", "qwen3.7-max", 8450, 5963),
            ("review_explanation", "qwen3.7-max", 12793, 4662),
        ]
        assert estimate.e_usd == Decimal("0.089611400")
        assert not estimate.uncalibrated
        assert estimate.catalog_version == catalog.version
        assert estimate.inputs["path_key"] == "task/first"

    def test_criteria_evaluation_counts_one_request(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        """Calibration Z-3 (2026-12-18, Z3-CALIBRATION-READ-REPORT.md):
        criteria_evaluation makes one request in all 4 observed task reviews;
        the estimate prices one call."""
        estimate = _review(
            paths, settings, catalog, AssignmentType.TASK, SubmissionState.FIRST, 10_000
        )
        [crit] = [s for s in estimate.steps if s.step == "criteria_evaluation"]
        assert crit.calls == Decimal(1)
        assert crit.price_in_per_1k_usd is not None
        assert crit.price_out_per_1k_usd is not None
        assert crit.tokens_in is not None
        assert crit.tokens_out is not None
        single_call_cost = (
            crit.tokens_in * crit.price_in_per_1k_usd
            + crit.tokens_out * crit.price_out_per_1k_usd
        ) / Decimal(1000)
        assert crit.cost_usd == single_call_cost

    def test_a_project_of_76245_characters_first_by_hand(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        """M-10: the project's lines calibrated on the live measurement of
        2026-11-26 (one work, 76 245 characters = 21 784 tokens of work beside
        each prompt; max x 1.25 of two real reviews); safety uses Z-3
        (2026-12-18: prompt 2992, output 64).

        safety                       mistral-small 24776 in, 64 out   0.004130280
        attempt_classifier           mistral-small 24197 in, 120 out  0.004071705
        project_criteria_evaluation  qwen3.7-max   33126 in, 9325 out 0.100825975
        project_review_explanation   qwen3.7-max   37064 in, 8192 out 0.101714192
            (stage ceiling: the line says 10 857, the estimate cuts it)
        total: 0.210742152
        """
        estimate = _review(
            paths,
            settings,
            catalog,
            AssignmentType.PROJECT,
            SubmissionState.FIRST,
            76_245,
        )

        assert [
            (s.step, s.model, s.tokens_in, s.tokens_out, s.calls)
            for s in estimate.steps
        ] == [
            ("safety", "mistral-small-latest", 24776, 64, Decimal(1)),
            ("attempt_classifier", "mistral-small-latest", 24197, 120, Decimal(1)),
            ("project_criteria_evaluation", "qwen3.7-max", 33126, 9325, Decimal(1)),
            ("project_review_explanation", "qwen3.7-max", 37064, 8192, Decimal(1)),
        ]
        assert estimate.e_usd == Decimal("0.210742152")
        assert not estimate.uncalibrated
        k = settings.units_per_usd
        assert (
            price_units(estimate.e_usd, margin=settings.margin, units_per_usd=k) == 228
        )
        assert reserve_units(estimate.e_usd, units_per_usd=k) == 380

    def test_a_project_of_76245_characters_repeated_by_hand(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        """The same work again: no attempt classifier.

        0.210742152 - 0.004071705 = 0.206670447
        """
        estimate = _review(
            paths,
            settings,
            catalog,
            AssignmentType.PROJECT,
            SubmissionState.REPEAT_WITHOUT_REPLIES,
            76_245,
        )

        assert [s.step for s in estimate.steps] == [
            "safety",
            "project_criteria_evaluation",
            "project_review_explanation",
        ]
        assert estimate.e_usd == Decimal("0.206670447")
        k = settings.units_per_usd
        assert (
            price_units(estimate.e_usd, margin=settings.margin, units_per_usd=k) == 224
        )
        assert reserve_units(estimate.e_usd, units_per_usd=k) == 373

    @pytest.mark.parametrize(
        "state", [SubmissionState.FIRST, SubmissionState.REPEAT_WITHOUT_REPLIES]
    )
    def test_the_reserve_of_a_project_covers_a_repeated_question(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        state: SubmissionState,
    ) -> None:
        """The worst case of M-10: the criteria stage asks again. The repeat
        goes to the rung that answered first (qwen3.7-max, pinned to 16 384
        tokens out), with the same input, a full answer and 10 000 tokens of
        reasoning at the output price (the arithmetic of ``money_usd`` of the
        stage). The estimate holds one call, the reserve is twice E: the repeat
        has to fit in it."""
        estimate = _review(
            paths, settings, catalog, AssignmentType.PROJECT, state, 76_245
        )
        [crit] = [s for s in estimate.steps if s.step == "project_criteria_evaluation"]
        pin = model_stages(paths)["project_criteria_evaluation"].ladder[0]
        assert pin.max_output_tokens == 16_384
        assert crit.tokens_in is not None
        assert crit.price_in_per_1k_usd is not None
        assert crit.price_out_per_1k_usd is not None
        repeat_usd = (
            crit.tokens_in * crit.price_in_per_1k_usd
            + (pin.max_output_tokens + 10_000) * crit.price_out_per_1k_usd
        ) / Decimal(1000)

        k = settings.units_per_usd
        reserve = reserve_units(estimate.e_usd, units_per_usd=k)
        assert reserve is not None
        assert (estimate.e_usd + repeat_usd) * k <= reserve

    def test_a_repeat_skips_the_attempt_classifier(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        estimate = _review(
            paths,
            settings,
            catalog,
            AssignmentType.TASK,
            SubmissionState.REPEAT_WITHOUT_REPLIES,
            10_000,
        )
        assert [s.step for s in estimate.steps] == [
            "safety",
            "criteria_evaluation",
            "review_explanation",
        ]

    def test_every_stage_of_every_path_has_settings(
        self, paths: PathConfig, settings: EstimateSettings
    ) -> None:
        """Every model stage a path lists; a code stage has nothing to price."""
        used = {
            stage
            for declared in paths.task_types.values()
            for stages in declared.paths.values()
            for stage in stages
        }
        priced = set(model_stages(paths))
        assert used & priced <= set(settings.review)
        assert used - priced == {"course_link_lookup"}

    def test_the_course_link_lookup_is_not_priced(
        self, paths: PathConfig, settings: EstimateSettings, catalog: Catalog
    ) -> None:
        """Task 10: on the path, but no step of the estimate."""
        path = paths.task_types[AssignmentType.TASK].paths[SubmissionState.FIRST]
        assert "course_link_lookup" in path
        estimate = _review(
            paths, settings, catalog, AssignmentType.TASK, SubmissionState.FIRST, 10_000
        )
        assert "course_link_lookup" not in [s.step for s in estimate.steps]


class TestFirstFittingRung:
    def test_a_rung_too_small_for_the_input_is_skipped(
        self, paths: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """safety: 0.5 x 131 072 (mistral-small) = 65 536 tokens; the third rung
        (gemini-3.5-flash-lite) has a million."""
        stage = model_stages(paths)["safety"]
        assert first_fitting_rung("safety", stage, registry.models, 65_536).model == (
            "mistral-small-latest"
        )
        assert first_fitting_rung("safety", stage, registry.models, 100_000).model == (
            "deepseek-flash"
        )

    def test_no_rung_fits(
        self, paths: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        with pytest.raises(EstimateError, match="no rung fits"):
            first_fitting_rung(
                "safety", model_stages(paths)["safety"], registry.models, 10_000_000
            )


# ── Processing ──


class TestProcessing:
    def test_ten_minutes_of_video_by_hand(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        """600 s: 1102 words, 1879 tokens of speech, 28 998 of words JSON.

        Mistral rates: EU (api.eu.mistral.ai),
        https://docs.mistral.ai/inference/regional-inference (1.1x list),
        verified 2026-11-12 (0.000165 in / 0.00066 out per 1k).

        transcribe            scribe_v1        600 s                0.037
        safety_check_authored mistral-small    3980 in, 8192 out    0.006063420
        video_pass_1_vision   qwen3.5-flash    6583 in, 8192 out x 19 0.048298209
        video_pass_2a_mapping deepseek-v4-pro 188529 in, 21000 out  0.16600914
        video_pass_2c_denoise gemini-3.1-flash-lite 3101/3500 x 0.5 0.003012625
        """
        estimate = estimate_processing(
            kind="video",
            factors=MaterialFactors(duration_sec=600.0),
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            at=MONDAY_NOON,
        )
        by_step = {s.step: s for s in estimate.steps}
        assert by_step["transcribe"].billed_seconds == 600
        assert by_step["transcribe"].cost_usd == Decimal("0.037")
        assert by_step["video_pass_1_vision"].calls == 19
        assert by_step["video_pass_2a_mapping"].tokens_in == 188_529
        assert by_step["video_pass_2c_denoise"].calls == Decimal("0.5")
        assert estimate.e_usd == Decimal("0.260383394")
        assert estimate.kind is ActionKind.PROCESSING

    def test_peak_moves_only_deepseek(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        estimate = estimate_processing(
            kind="video",
            factors=MaterialFactors(duration_sec=600.0),
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            at=datetime(2026, 11, 2, 7, 0, tzinfo=UTC),
        )
        peak = {s.step for s in estimate.steps if s.peak}
        assert peak == {"video_pass_2a_mapping"}

    def test_audio(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        estimate = estimate_processing(
            kind="audio",
            factors=MaterialFactors(duration_sec=3600.0),
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            at=MONDAY_NOON,
        )
        steps = [s.step for s in estimate.steps]
        assert steps == [
            "transcribe",
            "safety_check_authored",
            "audio_pass_2a_mapping",
            "audio_pass_2c_denoise",
        ]
        # 60 min / 15 min a segment = 4 segments, half of them noisy.
        assert estimate.steps[-1].calls == 2

    def test_presentation_counts_the_second_safety_only_with_image_slides(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        def steps(image_only: int) -> list[str]:
            return [
                s.step
                for s in estimate_processing(
                    kind="presentation",
                    factors=MaterialFactors(
                        slides=20,
                        image_only_slides=image_only,
                        text_chars=8000,
                        safety_chars=8000,
                    ),
                    ladders=ladders,
                    settings=settings,
                    catalog=catalog,
                    at=MONDAY_NOON,
                ).steps
            ]

        assert steps(0).count("safety_check_authored") == 1
        assert steps(3).count("safety_check_authored") == 2

    @pytest.mark.parametrize("kind", ["text", "web"])
    def test_text_and_web(
        self,
        kind: str,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        estimate = estimate_processing(
            kind=kind,
            factors=MaterialFactors(text_chars=10_000, safety_chars=10_000),
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            at=MONDAY_NOON,
        )
        assert [s.step for s in estimate.steps] == [
            "safety_check_authored",
            "pass_2a_mapping",
        ]
        assert estimate.steps[1].tokens_out == 1800

    def test_code(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        estimate = estimate_processing(
            kind="code",
            factors=MaterialFactors(files=4, text_chars=20_000, safety_chars=20_000),
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            at=MONDAY_NOON,
        )
        calls = {s.step: s.calls for s in estimate.steps}
        assert calls == {
            "safety_check_authored": 1,
            "code_skeleton_extraction": 2,
            "code_segment_description": 4,
            "code_summary": 1,
        }

    def test_an_unknown_factor_is_an_error(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        with pytest.raises(EstimateError, match="duration_sec"):
            estimate_processing(
                kind="audio",
                factors=MaterialFactors(),
                ladders=ladders,
                settings=settings,
                catalog=catalog,
                at=MONDAY_NOON,
            )

    @pytest.mark.parametrize(
        ("kind", "full"),
        [
            ("audio", {"duration_sec": 600.0}),
            ("video", {"duration_sec": 600.0}),
            ("presentation", {"slides": 12, "text_chars": 4000}),
            ("text", {"text_chars": 9000}),
            ("web", {"text_chars": 9000}),
            ("code", {"files": 3, "text_chars": 9000}),
        ],
    )
    def test_the_required_factors_are_what_the_estimate_needs(
        self,
        kind: str,
        full: dict[str, Any],
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        """BIL-E3 lock: ``REQUIRED_FACTORS`` is exactly what ``_need`` asks for —
        the full set prices, dropping any one of them is an EstimateError
        naming it, and ``missing_factors`` names it too."""

        def run(factors: MaterialFactors) -> None:
            estimate_processing(
                kind=kind,
                factors=factors,
                ladders=ladders,
                settings=settings,
                catalog=catalog,
                at=MONDAY_NOON,
            )

        assert set(full) == set(REQUIRED_FACTORS[kind])
        run(MaterialFactors(**full))
        assert missing_factors(kind, MaterialFactors(**full)) == []
        for name in REQUIRED_FACTORS[kind]:
            short = MaterialFactors(**{k: v for k, v in full.items() if k != name})
            with pytest.raises(EstimateError, match=name):
                run(short)
            assert missing_factors(kind, short) == [name]

    def test_the_required_factors_are_fields_of_the_estimate_request(self) -> None:
        """The route names a missing factor by its field in the request body."""
        from typing import get_args

        from course_supporter.api.routes.billing_estimates import (
            ProcessingEstimateRequest,
        )

        kinds = get_args(ProcessingEstimateRequest.model_fields["kind"].annotation)
        assert set(kinds) == set(REQUIRED_FACTORS)
        for names in REQUIRED_FACTORS.values():
            assert set(names) <= set(ProcessingEstimateRequest.model_fields)

    def test_every_processing_step_is_a_ladder_stage(
        self, settings: EstimateSettings, ladders: dict[str, StageConfig]
    ) -> None:
        assert set(settings.processing.steps) <= set(ladders)
        assert set(settings.task_preparation) <= set(ladders)


class TestTaskPreparation:
    @pytest.mark.parametrize("kind", ["criteria_decomposition", "key_explanation"])
    def test_one_call_of_the_stage(
        self,
        kind: str,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        estimate = estimate_task_preparation(
            kind=kind,
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            task_chars=7000,
            at=MONDAY_NOON,
        )
        assert estimate.kind is ActionKind.TASK_PREPARATION
        [step] = estimate.steps
        assert (step.step, step.model) == (kind, "deepseek-v4-pro")
        assert step.tokens_in == settings.task_preparation[kind].prompt_tokens + 2000


class TestExpectedCallCost:
    def test_prices_one_attempt_at_its_moment(
        self, registry: ModelRegistryConfig
    ) -> None:
        model = registry.models["deepseek-v4-pro"]
        off = expected_call_cost(
            model, at=MONDAY_NOON, guard_minutes=0, tokens_in=1000, tokens_out=1000
        )
        peak = expected_call_cost(
            model,
            at=datetime(2026, 11, 2, 7, 0, tzinfo=UTC),
            guard_minutes=0,
            tokens_in=1000,
            tokens_out=1000,
        )
        assert off == Decimal("0.00264")
        assert peak == off * 2

    def test_no_model_or_no_size_no_number(self, registry: ModelRegistryConfig) -> None:
        assert expected_call_cost(None, at=MONDAY_NOON, guard_minutes=0) is None
        model = registry.models["deepseek-v4-pro"]
        assert expected_call_cost(model, at=MONDAY_NOON, guard_minutes=0) is None


# ── Settings ──


class TestSettings:
    def test_the_file_loads_with_its_starting_values(
        self, settings: EstimateSettings
    ) -> None:
        assert settings.margin == Decimal("0.2")
        assert settings.units_per_usd == Decimal(900)
        assert settings.guard_minutes == 15

    def test_calibration_flags(self, settings: EstimateSettings) -> None:
        """Stage 2 calibration (READING-2026-11-07.md): review stages and
        criteria_decomposition have calibrated=True; so have the stages of the
        `project` path since the live measurement of 2026-11-26 (M-10).
        key_explanation, the stages with the student's replies (task 12a, K4:
        no live data until its measurement), the reply screen's topic question
        (on no path, never priced; M-9), the answer to one reply given at once
        (M-74: twenty questions, not a calibration) and processing stages remain
        uncalibrated."""
        replies = {
            "criteria_evaluation_with_replies",
            "review_explanation_with_replies",
        }
        uncalibrated = replies | {"reply_topic", "reply_answer"}
        assert set(settings.review) >= uncalibrated
        assert not any(settings.review[name].calibrated for name in uncalibrated)
        assert all(
            s.calibrated for n, s in settings.review.items() if n not in uncalibrated
        )
        assert settings.task_preparation["criteria_decomposition"].calibrated
        assert not settings.task_preparation["key_explanation"].calibrated
        assert not any(s.calibrated for s in settings.processing.steps.values())

    @pytest.mark.parametrize(
        "change",
        [
            "margin: -0.1",
            "guard_minutes: -1",
            "units_per_usd: 0",
            "unknown_key: 1",
        ],
    )
    def test_a_bad_value_is_refused(self, tmp_path: Path, change: str) -> None:
        text = (CONFIG / "cost_estimate.yaml").read_text(encoding="utf-8")
        key = change.split(":")[0]
        lines = [ln for ln in text.splitlines() if not ln.startswith(f"{key}:")]
        bad = tmp_path / "bad.yaml"
        bad.write_text("\n".join([*lines, change]), encoding="utf-8")
        with pytest.raises(ValueError):
            load_estimate_settings(bad)

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_estimate_settings(tmp_path / "absent.yaml")


# ── Live calibrated bounds ──
# Z-3 2026-12-18 for task reviews;
# READING-2026-11-07.md for the reserve and task preparation.

# Z-3, 2026-12-18, Z3-CALIBRATION-READ-REPORT.md, section 3
# 10 241 chars, task/repeat_without_replies
FACT_TASK_01A27A49: Final = Decimal("0.063862")
FACT_TASK_01A27A51: Final = Decimal("0.078665")  # 5 582, task/repeat_without_replies
FACT_TASK_01A27A5E: Final = Decimal("0.090763")  # 5 582, task/repeat_with_replies
# 10 242 chars, task/repeat_without_replies
FACT_TASK_01A27A67: Final = Decimal("0.060503")
FACT_TASK_01A27EB1: Final = Decimal("0.081215")  # 5 582, task/first
FACT_TASK_01A27EBB: Final = Decimal("0.080363")  # 10 241, task/repeat_with_replies
# 2026-11-07, READING-2026-11-07.md: a repeated criteria question in each
FACT_TASK_1107_01A1AA2E: Final = Decimal("0.100061")  # 10 589 chars, task/first
# 12 811, task/repeat_without_replies
FACT_TASK_1107_01A1AA46: Final = Decimal("0.098725")
# 1 238, task/repeat_without_replies
FACT_TASK_1107_01A1AA80: Final = Decimal("0.134982")
# 12 838, task/repeat_without_replies
FACT_TASK_1107_01A1AD2A: Final = Decimal("0.109401")
# 12 838, task/repeat_without_replies
FACT_TASK_1107_01A1B354: Final = Decimal("0.118365")
# criteria_decomposition in job 01a1aa2e (READING-2026-11-07.md:88, 352, 378)
FACT_TASK_PREP_01A1AA2E: Final = Decimal("0.025633")


class TestCalibratedLiveBounds:
    """Table tests on live facts.

    Task reviews: the 6 reviews of 2026-12-15/16 on review rules v14
    (Z3-CALIBRATION-READ-REPORT.md), E = median x 1.25: fact < E and
    fact / E within 0.60-1.00; the reserve 2E covers the 5 reviews of
    2026-11-07 (READING-2026-11-07.md), each with a repeated criteria
    question. Task preparation: the action of 2026-11-07
    (criteria_decomposition is still max x 1.25).
    """

    @pytest.mark.parametrize(
        ("sub_id", "task_type", "state", "chars", "fact_usd"),
        [
            (
                "01a27a49",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                10_241,
                FACT_TASK_01A27A49,
            ),
            (
                "01a27a51",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                5_582,
                FACT_TASK_01A27A51,
            ),
            (
                "01a27a5e",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITH_REPLIES,
                5_582,
                FACT_TASK_01A27A5E,
            ),
            (
                "01a27a67",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                10_242,
                FACT_TASK_01A27A67,
            ),
            (
                "01a27eb1",
                AssignmentType.TASK,
                SubmissionState.FIRST,
                5_582,
                FACT_TASK_01A27EB1,
            ),
            (
                "01a27ebb",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITH_REPLIES,
                10_241,
                FACT_TASK_01A27EBB,
            ),
        ],
    )
    def test_task_review_actions_fact_over_e_bounds(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        sub_id: str,
        task_type: AssignmentType,
        state: SubmissionState,
        chars: int,
        fact_usd: Decimal,
    ) -> None:
        estimate = _review(paths, settings, catalog, task_type, state, chars)
        assert estimate.e_usd > fact_usd, (
            f"action {sub_id}: fact {fact_usd} >= E {estimate.e_usd}"
        )
        ratio = fact_usd / estimate.e_usd
        assert Decimal("0.60") <= ratio < Decimal("1.00"), (
            f"action {sub_id}: ratio {ratio} out of bounds"
        )

    @pytest.mark.parametrize(
        ("sub_id", "task_type", "state", "chars", "fact_usd"),
        [
            (
                "01a1aa2e",
                AssignmentType.TASK,
                SubmissionState.FIRST,
                10_589,
                FACT_TASK_1107_01A1AA2E,
            ),
            (
                "01a1aa46",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                12_811,
                FACT_TASK_1107_01A1AA46,
            ),
            (
                "01a1aa80",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                1_238,
                FACT_TASK_1107_01A1AA80,
            ),
            (
                "01a1ad2a",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                12_838,
                FACT_TASK_1107_01A1AD2A,
            ),
            (
                "01a1b354",
                AssignmentType.TASK,
                SubmissionState.REPEAT_WITHOUT_REPLIES,
                12_838,
                FACT_TASK_1107_01A1B354,
            ),
        ],
    )
    def test_the_reserve_of_a_task_covers_a_repeated_question(
        self,
        paths: PathConfig,
        settings: EstimateSettings,
        catalog: Catalog,
        sub_id: str,
        task_type: AssignmentType,
        state: SubmissionState,
        chars: int,
        fact_usd: Decimal,
    ) -> None:
        """The reserve 2E covers a review with a repeated criteria question:
        the 5 reviews of 2026-11-07, each with one (fact / 2E 0.54-0.84 at
        the Z-3 lines).
        """
        estimate = _review(paths, settings, catalog, task_type, state, chars)
        assert 2 * estimate.e_usd > fact_usd, (
            f"action {sub_id}: fact {fact_usd} >= 2E {2 * estimate.e_usd}"
        )

    def test_task_preparation_fact_over_e_bounds(
        self,
        settings: EstimateSettings,
        catalog: Catalog,
        ladders: dict[str, StageConfig],
    ) -> None:
        """criteria_decomposition in job 01a1aa2e (READING-2026-11-07.md:352)."""
        estimate = estimate_task_preparation(
            kind="criteria_decomposition",
            ladders=ladders,
            settings=settings,
            catalog=catalog,
            task_chars=3129,
            at=datetime(2026, 11, 5, 5, 28, tzinfo=UTC),
        )
        assert estimate.e_usd > FACT_TASK_PREP_01A1AA2E, (
            f"task_preparation: fact {FACT_TASK_PREP_01A1AA2E} >= E {estimate.e_usd}"
        )
        ratio = FACT_TASK_PREP_01A1AA2E / estimate.e_usd
        assert Decimal("0.75") <= ratio <= Decimal("0.85"), (
            f"task_preparation: ratio {ratio} out of bounds"
        )

    @pytest.mark.parametrize(
        ("stage_name", "chars", "unit_in"),
        [
            ("safety", 10_589, 5_509),
            ("attempt_classifier", 10_589, 4_955),
            ("criteria_evaluation", 10_589, 6_921),
            ("review_explanation", 1_238, 8_672),
        ],
    )
    def test_review_stage_prompt_plus_work_does_not_double_count(
        self,
        settings: EstimateSettings,
        stage_name: str,
        chars: int,
        unit_in: int,
    ) -> None:
        """Prompt tokens + work must not exceed the observed unit_in x 1.25 + 1
        on the largest inputs of 2026-11-07 (READING-2026-11-07.md): the Z-3
        report keeps no per-call pairs of characters and unit_in. Guards against
        counting the submission text twice (taking max(unit_in) x 1.25 as the
        prompt).
        """
        prompt_tokens = settings.review[stage_name].prompt_tokens
        work = tokens_for_chars(chars)
        est_in = prompt_tokens + work
        assert est_in <= unit_in * 1.25 + 1

    def test_task_preparation_prompt_plus_work_does_not_double_count(
        self,
        settings: EstimateSettings,
    ) -> None:
        """criteria_decomposition prompt + task work <= unit_in * 1.25 + 1."""
        prompt_tokens = settings.task_preparation[
            "criteria_decomposition"
        ].prompt_tokens
        work = 894  # 2602 - 1708
        unit_in = 11_148
        est_in = prompt_tokens + work
        assert est_in <= unit_in * 1.25 + 1
