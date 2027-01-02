"""Tests for application configuration."""

from datetime import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from course_supporter.config import Environment, Settings


class TestSettings:
    """Test Settings model validation and computed fields."""

    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Settings loads with all defaults (no env vars needed)."""
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        s = Settings(
            _env_file=None,
        )
        assert s.environment == Environment.DEVELOPMENT
        assert s.postgres_user == "course_supporter"
        assert s.is_dev is True
        assert s.is_prod is False

    def test_billing_terms_version_is_the_sites_revision(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The revision of the terms on the site (operator, BIL-B part 2)."""
        monkeypatch.delenv("BILLING_TERMS_VERSION", raising=False)
        assert Settings(_env_file=None).billing_terms_version == "2026-11-13"

    def test_public_numbers_min_sample_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Public numbers require at least 10 finished reviews with a fact."""
        monkeypatch.delenv("PUBLIC_NUMBERS_MIN_SAMPLE", raising=False)
        assert Settings(_env_file=None).public_numbers_min_sample == 10

    def test_database_url_assembly(self) -> None:
        """Database URL is correctly assembled from components."""
        s = Settings(
            postgres_user="user",
            postgres_password="pass",  # type: ignore[arg-type]
            postgres_host="db.example.com",
            postgres_port=5433,
            postgres_db="mydb",
            _env_file=None,
        )
        assert s.database_url == (
            "postgresql+psycopg://user:pass@db.example.com:5433/mydb"
        )

    def test_secret_str_not_exposed(self) -> None:
        """API keys are not exposed in repr or string conversion."""
        s = Settings(
            gemini_api_key="super-secret-key",  # type: ignore[arg-type]
            _env_file=None,
        )
        repr_str = repr(s)
        assert "super-secret-key" not in repr_str
        assert s.gemini_api_key is not None
        assert s.gemini_api_key.get_secret_value() == "super-secret-key"

    def test_api_keys_optional(self) -> None:
        """All API keys are optional by default."""
        s = Settings(_env_file=None)
        assert s.gemini_api_key is None
        assert s.anthropic_api_key is None
        assert s.openai_api_key is None
        assert s.deepseek_api_key is None

    def test_environment_enum(self) -> None:
        """Environment accepts valid values."""
        s = Settings(
            environment="production",  # type: ignore[arg-type]
            portal_session_secret="prod-secret-override",  # type: ignore[arg-type]
            smtp_host="smtp.example.com",
            smtp_from="noreply@example.com",
            _env_file=None,
        )
        assert s.is_prod is True
        assert s.is_dev is False

    def test_portal_secret_default_rejected_in_prod(self) -> None:
        """Production + the dev portal-session secret default → fail fast."""
        with pytest.raises(ValidationError, match="portal_session_secret"):
            Settings(
                environment="production",  # type: ignore[arg-type]
                smtp_host="smtp.example.com",
                smtp_from="noreply@example.com",
                _env_file=None,
            )

    def test_portal_secret_override_ok_in_prod(self) -> None:
        """Production + an overridden portal-session secret loads fine."""
        s = Settings(
            environment="production",  # type: ignore[arg-type]
            portal_session_secret="a-strong-prod-secret",  # type: ignore[arg-type]
            smtp_host="smtp.example.com",
            smtp_from="noreply@example.com",
            _env_file=None,
        )
        assert s.is_prod is True

    def test_smtp_default_rejected_in_prod(self) -> None:
        """Production + the dev SMTP defaults (localhost) → fail fast."""
        with pytest.raises(ValidationError, match="SMTP must be configured"):
            Settings(
                environment="production",  # type: ignore[arg-type]
                portal_session_secret="a-strong-prod-secret",  # type: ignore[arg-type]
                _env_file=None,
            )

    def test_full_input_register_switch_refuses_to_boot_in_prod(self) -> None:
        """Production + CALL_REGISTER_FULL_INPUT raised → fail fast (student data)."""
        with pytest.raises(ValidationError, match="call_register_full_input"):
            Settings(
                environment="production",  # type: ignore[arg-type]
                portal_session_secret="a-strong-prod-secret",  # type: ignore[arg-type]
                smtp_host="smtp.example.com",
                smtp_from="noreply@example.com",
                call_register_full_input=True,
                _env_file=None,
            )

    @pytest.mark.parametrize("environment", ["development", "testing", "staging"])
    def test_full_input_register_switch_allowed_outside_prod(
        self, environment: str
    ) -> None:
        s = Settings(
            environment=environment,  # type: ignore[arg-type]
            call_register_full_input=True,
            _env_file=None,
        )
        assert s.call_register_full_input is True

    def test_full_input_register_switch_is_lowered_by_default(self) -> None:
        assert Settings(_env_file=None).call_register_full_input is False

    def test_smtp_override_ok_in_prod(self) -> None:
        """Production + a configured SMTP host + from loads fine."""
        s = Settings(
            environment="production",  # type: ignore[arg-type]
            portal_session_secret="a-strong-prod-secret",  # type: ignore[arg-type]
            smtp_host="smtp.resend.com",
            smtp_from="platform@mail.example.com",
            _env_file=None,
        )
        assert s.is_prod is True

    def test_portal_secret_default_ok_in_dev(self) -> None:
        """Development tolerates the dev default (no override required)."""
        s = Settings(environment="development", _env_file=None)  # type: ignore[arg-type]
        assert s.is_dev is True

    def test_invalid_environment(self) -> None:
        """Invalid environment value raises ValidationError."""
        with pytest.raises(ValidationError):
            Settings(environment="invalid", _env_file=None)  # type: ignore[arg-type]

    def test_invalid_port(self) -> None:
        """Non-integer port raises ValidationError."""
        with pytest.raises(ValidationError):
            Settings(postgres_port="not-a-number", _env_file=None)  # type: ignore[arg-type]

    def test_deepseek_base_url_default(self) -> None:
        """DeepSeek base URL has correct default."""
        s = Settings(_env_file=None)
        assert s.deepseek_base_url == "https://api.deepseek.com"

    def test_testing_environment(self) -> None:
        """Testing environment flag works."""
        s = Settings(environment="testing", _env_file=None)  # type: ignore[arg-type]
        assert s.is_testing is True
        assert s.is_dev is False


class TestRemovedProviderKeyInEnvironment:
    """A key of a removed provider does not stop the boot (DEEPGRAM-REMOVE-1).

    The Deepgram provider is gone, but production's ``.env.prod`` keeps
    ``DEEPGRAM_API_KEY`` until the owner removes it. Compose hands that file to
    the containers as environment variables (``env_file:``); a local checkout
    reads its ``.env`` file. Settings must load in both cases, and the leftover
    key must not bring a speech-to-text provider back.
    """

    _LEFTOVER = "DEEPGRAM_API_KEY"

    def test_leftover_key_in_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.stt.factory import create_stt_providers

        monkeypatch.setenv(self._LEFTOVER, "leftover-key")
        monkeypatch.setenv("ELEVENLABS_API_KEY", "el-key")

        s = Settings(_env_file=None)

        assert s.key_pool_for("deepgram") is None
        assert set(create_stt_providers(s)) == {"elevenlabs"}

    def test_leftover_key_in_env_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from course_supporter.stt.factory import create_stt_providers

        monkeypatch.delenv(self._LEFTOVER, raising=False)
        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            f"{self._LEFTOVER}=leftover-key\nELEVENLABS_API_KEY=el-key\n",
            encoding="utf-8",
        )

        s = Settings(_env_file=env_file)

        assert s.key_pool_for("deepgram") is None
        assert set(create_stt_providers(s)) == {"elevenlabs"}


class TestWorkerSettings:
    """Test worker-related settings fields."""

    def test_worker_defaults(self) -> None:
        s = Settings(_env_file=None)
        assert s.worker_max_jobs == 1
        assert s.worker_job_timeout == 21600
        assert s.worker_max_tries == 3

    def test_homework_worker_has_its_own_numbers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("WORKER_MAX_JOBS", "1")
        monkeypatch.setenv("WORKER_JOB_TIMEOUT", "21600")
        s = Settings(_env_file=None)
        assert s.homework_worker_max_jobs == 8
        assert s.homework_worker_job_timeout == 3600
        assert s.homework_review_term_s == 3480

        monkeypatch.setenv("HOMEWORK_WORKER_MAX_JOBS", "10")
        monkeypatch.setenv("HOMEWORK_WORKER_JOB_TIMEOUT", "121")
        s = Settings(_env_file=None)
        assert (s.homework_worker_max_jobs, s.homework_review_term_s) == (10, 1)
        assert (s.worker_max_jobs, s.worker_job_timeout) == (1, 21600)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("HOMEWORK_WORKER_MAX_JOBS", "0"),
            ("HOMEWORK_WORKER_MAX_JOBS", "11"),
            ("HOMEWORK_WORKER_JOB_TIMEOUT", "119"),
            ("HOMEWORK_WORKER_JOB_TIMEOUT", "120"),
        ],
    )
    def test_homework_worker_number_out_of_bounds_stops_the_start(
        self, monkeypatch: pytest.MonkeyPatch, name: str, value: str
    ) -> None:
        monkeypatch.setenv(name, value)
        with pytest.raises(ValidationError, match=name.lower()):
            Settings(_env_file=None)

    def test_worker_window_defaults(self) -> None:
        s = Settings(_env_file=None)
        assert s.worker_heavy_window_start == time(2, 0)
        assert s.worker_heavy_window_end == time(6, 30)
        assert s.worker_heavy_window_enabled is False
        assert s.worker_heavy_window_tz == "UTC"
        assert s.worker_immediate_override is True

    def test_worker_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WORKER_MAX_JOBS", "5")
        monkeypatch.setenv("WORKER_JOB_TIMEOUT", "600")
        monkeypatch.setenv("WORKER_MAX_TRIES", "1")
        monkeypatch.setenv("WORKER_HEAVY_WINDOW_START", "01:00")
        monkeypatch.setenv("WORKER_HEAVY_WINDOW_END", "05:00")
        monkeypatch.setenv("WORKER_HEAVY_WINDOW_ENABLED", "true")
        monkeypatch.setenv("WORKER_HEAVY_WINDOW_TZ", "Europe/Kyiv")
        monkeypatch.setenv("WORKER_IMMEDIATE_OVERRIDE", "false")
        s = Settings(_env_file=None)
        assert s.worker_max_jobs == 5
        assert s.worker_job_timeout == 600
        assert s.worker_max_tries == 1
        assert s.worker_heavy_window_start == time(1, 0)
        assert s.worker_heavy_window_end == time(5, 0)
        assert s.worker_heavy_window_enabled is True
        assert s.worker_heavy_window_tz == "Europe/Kyiv"
        assert s.worker_immediate_override is False

    def test_invalid_timezone_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Invalid timezone"):
            Settings(
                worker_heavy_window_tz="Not/A/Timezone",
                _env_file=None,
            )

    def test_redis_url_default(self) -> None:
        s = Settings(_env_file=None)
        assert s.redis_url == "redis://localhost:6379/0"

    def test_redis_url_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("REDIS_URL", "redis://redis:6379/1")
        s = Settings(_env_file=None)
        assert s.redis_url == "redis://redis:6379/1"


class TestIntakeSettings:
    """Intake admission / queue-lifetime knobs (DD-3.3c-I)."""

    def test_intake_defaults(self) -> None:
        """All five intake knobs default to the 2-vCPU profile values."""
        s = Settings(_env_file=None)
        assert s.intake_admission_max_pending_video_hours == 60.0
        assert s.intake_drain_coefficient == 1.4
        assert s.intake_job_expires_hours == 96.0
        assert s.intake_hint_max_hours == 84.0
        assert s.intake_hint_check_after_hours == 12.0

    def test_intake_knobs_are_float(self) -> None:
        """Intake knobs are floats so capacity tuning needs no code change."""
        s = Settings(_env_file=None)
        assert isinstance(s.intake_admission_max_pending_video_hours, float)
        assert isinstance(s.intake_drain_coefficient, float)
        assert isinstance(s.intake_job_expires_hours, float)
        assert isinstance(s.intake_hint_max_hours, float)
        assert isinstance(s.intake_hint_check_after_hours, float)

    def test_expires_extra_ms_conversion(self) -> None:
        """Default expiry converts to the ARQ expires_extra_ms (ms) we wire."""
        s = Settings(_env_file=None)
        assert s.intake_job_expires_ms == 345_600_000
        assert s.intake_job_expires_ms == int(s.intake_job_expires_hours * 3_600_000)

    def test_invariant_passes_with_defaults(self) -> None:
        """Defaults satisfy expires (96) >= admission (60) x drain (1.4) = 84."""
        s = Settings(_env_file=None)
        worst_case = (
            s.intake_admission_max_pending_video_hours * s.intake_drain_coefficient
        )
        assert s.intake_job_expires_hours >= worst_case

    def test_invariant_violation_raises_at_load(self) -> None:
        """expires below admission x drain fails fast at settings load."""
        with pytest.raises(ValidationError, match="intake_job_expires_hours"):
            Settings(
                intake_admission_max_pending_video_hours=60.0,
                intake_drain_coefficient=1.4,
                intake_job_expires_hours=10.0,  # 10 < 60 * 1.4 = 84
                _env_file=None,
            )

    def test_invariant_error_names_both_numbers(self) -> None:
        """The fail-fast message names both knobs so the operator knows them."""
        with pytest.raises(ValidationError) as exc_info:
            Settings(
                intake_admission_max_pending_video_hours=100.0,
                intake_drain_coefficient=1.4,
                intake_job_expires_hours=96.0,  # 96 < 100 * 1.4 = 140
                _env_file=None,
            )
        message = str(exc_info.value)
        assert "intake_job_expires_hours" in message
        assert "intake_admission_max_pending_video_hours" in message
        assert "intake_drain_coefficient" in message

    def test_invariant_boundary_equal_passes(self) -> None:
        """Exactly meeting the bound (expires == admission x drain) is valid."""
        s = Settings(
            intake_admission_max_pending_video_hours=60.0,
            intake_drain_coefficient=1.4,
            intake_job_expires_hours=84.0,  # 84 == 60 * 1.4
            _env_file=None,
        )
        assert s.intake_job_expires_hours == 84.0
