"""Seam under test: ``transport_delay_agent.config.load_settings`` and ``Settings``.

The contract (contract.md "config.py") freezes the field names and default values asserted here.
Every test passes ``env_file=None`` so a developer's real ``.env`` can never influence the result.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from transport_delay_agent.config import (
    CadenceTier,
    ConfigurationError,
    Settings,
    load_settings,
)

# Required by the contract: the only keys with no default.
REQUIRED_ENV = {
    "TYPESAFE_API_KEY": "test-typesafe-api-key",
    "OPENROUTER_API_KEY": "test-openrouter-api-key",
    "LDBWS_API_KEY": "test-ldbws-api-key",
    "AIRLABS_API_KEY": "test-airlabs-api-key",
    "GOOGLE_CALENDAR_ID": "test-calendar@example.com",
    "GOOGLE_OAUTH_CLIENT_ID": "test-client-id.apps.googleusercontent.com",
    "GOOGLE_OAUTH_CLIENT_SECRET": "test-client-secret",
    "GOOGLE_OAUTH_REFRESH_TOKEN": "test-refresh-token",
    "HA_WEBHOOK_URL": "https://ha.test/api/webhook/test",
}

# Tunables that have contract defaults; cleared so the defaults tests start from a clean shell.
TUNABLE_ENV = (
    "CALENDAR_POLL_INTERVAL",
    "LOOKAHEAD_DAYS",
    "GRACE_SECONDS",
    "FORCE_COMMIT_LEADTIME",
    "DELAY_NOTIFY_THRESHOLD_MIN",
    "DELAY_INCREASE_NOTIFY_DELTA_MIN",
    "NOTIFY_ON_PLATFORM_CHANGE",
    "FLIGHT_MONTHLY_BUDGET",
    "DB_PATH",
    "HEALTH_PORT",
    "TICK_SECONDS",
    "HTTP_TIMEOUT_SECONDS",
)

# Expected cadence tiers, independently transcribed from the contract:
#   rail   = ((6h, 60m), (3h, 30m), (1h, 10m), (30m, 5m), (0, 2m))
#   flight = ((24h, 24h), (3h, 60m), (0, 10m))
RAIL_CADENCE_DEFAULTS = (
    (6 * 3600, 60 * 60),
    (3 * 3600, 30 * 60),
    (1 * 3600, 10 * 60),
    (30 * 60, 5 * 60),
    (0, 2 * 60),
)
FLIGHT_CADENCE_DEFAULTS = (
    (24 * 3600, 24 * 3600),
    (3 * 3600, 60 * 60),
    (0, 10 * 60),
)


def _set_required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the process environment in the "only required keys set" state."""
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    for name in TUNABLE_ENV:
        monkeypatch.delenv(name, raising=False)


def _tiers(tiers: tuple[CadenceTier, ...]) -> tuple[tuple[int, int], ...]:
    return tuple((tier.from_seconds, tier.interval_seconds) for tier in tiers)


def test_load_settings_reads_required_values_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_required_env(monkeypatch)

    settings = load_settings(env_file=None)

    assert isinstance(settings, Settings)
    assert settings.typesafe_api_key.get_secret_value() == REQUIRED_ENV["TYPESAFE_API_KEY"]
    assert settings.openrouter_api_key.get_secret_value() == REQUIRED_ENV["OPENROUTER_API_KEY"]
    assert settings.ldbws_api_key.get_secret_value() == REQUIRED_ENV["LDBWS_API_KEY"]
    assert settings.airlabs_api_key.get_secret_value() == REQUIRED_ENV["AIRLABS_API_KEY"]
    assert settings.google_calendar_id == REQUIRED_ENV["GOOGLE_CALENDAR_ID"]
    assert settings.google_oauth_client_id == REQUIRED_ENV["GOOGLE_OAUTH_CLIENT_ID"]
    assert (
        settings.google_oauth_client_secret.get_secret_value()
        == REQUIRED_ENV["GOOGLE_OAUTH_CLIENT_SECRET"]
    )
    assert (
        settings.google_oauth_refresh_token.get_secret_value()
        == REQUIRED_ENV["GOOGLE_OAUTH_REFRESH_TOKEN"]
    )
    assert settings.ha_webhook_url == REQUIRED_ENV["HA_WEBHOOK_URL"]


@pytest.mark.parametrize(
    "missing",
    ["TYPESAFE_API_KEY", "AIRLABS_API_KEY", "GOOGLE_OAUTH_REFRESH_TOKEN"],
)
def test_missing_required_key_fails_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    _set_required_env(monkeypatch)
    monkeypatch.delenv(missing)

    with pytest.raises(ConfigurationError, match=missing):
        load_settings(env_file=None)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GRACE_SECONDS", "not-a-number"),
        ("HA_WEBHOOK_URL", "not-a-url"),
    ],
)
def test_invalid_value_fails_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    _set_required_env(monkeypatch)
    monkeypatch.setenv(variable, value)

    with pytest.raises(ConfigurationError, match=variable):
        load_settings(env_file=None)


def test_defaults_apply_when_only_required_keys_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_required_env(monkeypatch)

    settings = load_settings(env_file=None)

    assert settings.calendar_poll_interval == 3600
    assert settings.lookahead_days == 30
    assert settings.grace_seconds == 600
    assert settings.force_commit_leadtime == 3600
    assert settings.delay_notify_threshold_min == 0
    assert settings.delay_increase_notify_delta_min == 5
    assert settings.notify_on_platform_change is False
    assert settings.flight_monthly_budget == 200
    assert settings.db_path == "data/transport.db"
    assert settings.health_port == 8080
    assert settings.tick_seconds == 20
    assert settings.http_timeout_seconds == 20.0

    assert _tiers(settings.rail_cadence) == RAIL_CADENCE_DEFAULTS
    assert _tiers(settings.flight_cadence) == FLIGHT_CADENCE_DEFAULTS
    assert all(isinstance(tier, CadenceTier) for tier in settings.rail_cadence)
    assert all(isinstance(tier, CadenceTier) for tier in settings.flight_cadence)


def test_settings_fixture_is_fully_populated(settings: object) -> None:
    """The shared ``settings`` fixture builds a complete Settings without reading .env."""
    assert isinstance(settings, Settings)
    assert settings.typesafe_api_key.get_secret_value()  # type: ignore[attr-defined]
    assert settings.openrouter_api_key.get_secret_value()  # type: ignore[attr-defined]
    assert settings.ldbws_api_key.get_secret_value()  # type: ignore[attr-defined]
    assert settings.airlabs_api_key.get_secret_value()  # type: ignore[attr-defined]
    assert settings.google_calendar_id  # type: ignore[attr-defined]
    assert settings.google_oauth_client_id  # type: ignore[attr-defined]
    assert settings.google_oauth_client_secret.get_secret_value()  # type: ignore[attr-defined]
    assert settings.google_oauth_refresh_token.get_secret_value()  # type: ignore[attr-defined]
    assert settings.ha_webhook_url.startswith("http")  # type: ignore[attr-defined]
    assert settings.rail_cadence  # type: ignore[attr-defined]
    assert settings.flight_cadence  # type: ignore[attr-defined]


# Flight budget floor: 0 is a deliberate "never poll flights", negatives are a typo.


def test_zero_flight_budget_is_accepted_as_a_deliberate_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_required_env(monkeypatch)
    monkeypatch.setenv("FLIGHT_MONTHLY_BUDGET", "0")

    assert load_settings(env_file=None).flight_monthly_budget == 0


def test_settings_accepts_zero_but_rejects_a_negative_flight_budget(settings: Settings) -> None:
    values = settings.model_dump()

    values["flight_monthly_budget"] = 0
    assert Settings(_env_file=None, **values).flight_monthly_budget == 0

    values["flight_monthly_budget"] = -1
    with pytest.raises(ValidationError, match="flight_monthly_budget"):
        Settings(_env_file=None, **values)


def test_negative_flight_budget_fails_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_required_env(monkeypatch)
    monkeypatch.setenv("FLIGHT_MONTHLY_BUDGET", "-5")

    with pytest.raises(ConfigurationError, match="FLIGHT_MONTHLY_BUDGET"):
        load_settings(env_file=None)
