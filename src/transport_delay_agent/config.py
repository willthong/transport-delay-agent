"""Settings seam: one validated source of truth for credentials and tunables."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigurationError(RuntimeError):
    """Required configuration is missing or invalid; the message names the env var."""


class CadenceTier(BaseModel):
    """Polling interval that applies once the departure is within ``from_seconds``."""

    model_config = ConfigDict(frozen=True)

    from_seconds: int
    interval_seconds: int


class Settings(BaseSettings):
    """Every credential and tunable, loaded from the process environment or ``.env``."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # One OpenRouter key fronts both models: Jev for classification (through OpenRouter's
    # System One endpoint) and DeepSeek Flash for extraction (chat completions).
    openrouter_api_key: SecretStr
    ldbws_api_key: SecretStr
    airlabs_api_key: SecretStr
    google_calendar_id: str
    google_oauth_client_id: str
    google_oauth_client_secret: SecretStr
    google_oauth_refresh_token: SecretStr
    ha_webhook_url: str
    calendar_poll_interval: int = 3600
    lookahead_days: int = 30
    grace_seconds: int = 600
    force_commit_leadtime: int = 3600
    delay_notify_threshold_min: int = 0
    delay_increase_notify_delta_min: int = 5
    notify_on_platform_change: bool = False
    rail_cadence: tuple[CadenceTier, ...] = (
        CadenceTier(from_seconds=6 * 3600, interval_seconds=60 * 60),
        CadenceTier(from_seconds=3 * 3600, interval_seconds=30 * 60),
        CadenceTier(from_seconds=1 * 3600, interval_seconds=10 * 60),
        CadenceTier(from_seconds=30 * 60, interval_seconds=5 * 60),
        CadenceTier(from_seconds=0, interval_seconds=2 * 60),
    )
    flight_cadence: tuple[CadenceTier, ...] = (
        CadenceTier(from_seconds=24 * 3600, interval_seconds=24 * 3600),
        CadenceTier(from_seconds=3 * 3600, interval_seconds=60 * 60),
        CadenceTier(from_seconds=0, interval_seconds=10 * 60),
    )
    flight_monthly_budget: int = 200
    db_path: str = "data/transport.db"
    health_port: int = 8080
    tick_seconds: int = 20
    http_timeout_seconds: float = 20.0

    @field_validator("ha_webhook_url")
    @classmethod
    def _validate_webhook_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("must be an http(s) URL")
        return value

    @field_validator("flight_monthly_budget")
    @classmethod
    def _validate_flight_budget(cls, value: int) -> int:
        """0 is a deliberate switch-off (warned about at startup); negatives are a typo."""
        if value < 0:
            raise ValueError("must be >= 0")
        return value


def _env_var_name(loc: tuple[int | str, ...]) -> str:
    """Map a pydantic error location to the uppercase environment variable that feeds it."""
    for part in loc:
        if isinstance(part, str):
            return part.upper()
    return "CONFIGURATION"


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load and validate :class:`Settings`, failing fast with the offending env var names."""
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        names = ", ".join(sorted({_env_var_name(error["loc"]) for error in exc.errors()}))
        raise ConfigurationError(f"missing or invalid: {names}") from exc
