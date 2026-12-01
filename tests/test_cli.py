"""Seam: ``transport_delay_agent.cli.main`` dispatch."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import transport_delay_agent.cli as cli


@pytest.fixture
def stub_settings(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Settings the CLI can hand around without reading .env or validating config."""
    settings = SimpleNamespace()
    for target in (
        "transport_delay_agent.cli.load_settings",
        "transport_delay_agent.config.load_settings",
    ):
        monkeypatch.setattr(target, lambda *args, **kwargs: settings, raising=False)
    return settings


@pytest.fixture
def agent_runs(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Records the settings each ``run_agent`` call receives, without running the agent."""
    calls: list[Any] = []
    monkeypatch.setattr(cli, "run_agent", lambda settings: calls.append(settings))
    return calls


def test_main_run_dispatches_to_run_agent(
    agent_runs: list[Any], stub_settings: SimpleNamespace
) -> None:
    assert cli.main(["run"]) == 0
    assert agent_runs == [stub_settings]


# Every key without a default; clearing them makes ``load_settings`` fail for real.
REQUIRED_ENV = (
    "TYPESAFE_API_KEY",
    "OPENROUTER_API_KEY",
    "LDBWS_API_KEY",
    "AIRLABS_API_KEY",
    "GOOGLE_CALENDAR_ID",
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_REFRESH_TOKEN",
    "HA_WEBHOOK_URL",
)


def test_main_run_with_missing_configuration_prints_one_error_line_and_returns_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env in sight, so the real loader must fail

    assert cli.main(["run"]) == 2

    captured = capsys.readouterr()
    assert "Traceback" not in (captured.out + captured.err)
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert "AIRLABS_API_KEY" in lines[0]
    assert captured.out == ""


def test_main_without_command_prints_usage_and_returns_2(
    agent_runs: list[Any], stub_settings: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([]) == 2

    captured = capsys.readouterr()
    assert "usage" in (captured.out + captured.err).lower()
    assert agent_runs == []
