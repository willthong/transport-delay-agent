"""Shared test harness: injected clock, offline HTTP replay, cassette directory."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import vcr as vcrpy

CASSETTE_DIR = Path(__file__).parent / "cassettes"


@pytest.fixture
def configured_logging() -> Iterator[None]:
    """Apply the production logging policy, then put the process loggers back.

    ``configure_logging`` mutates the root logger and the ``httpx``/``httpcore`` loggers, so a
    test that exercises the real policy must not leave that state behind for the next test.
    """
    from transport_delay_agent.logging_config import configure_logging

    root = logging.getLogger()
    handlers_before = root.handlers[:]
    names = ("", "httpx", "httpcore")
    levels_before = {name: logging.getLogger(name).level for name in names}

    configure_logging()
    try:
        yield
    finally:
        for handler in root.handlers[:]:
            if handler not in handlers_before:
                root.removeHandler(handler)
        for name, level in levels_before.items():
            logging.getLogger(name).setLevel(level)


@pytest.fixture
def fake_clock():
    """Deterministic Clock. Library code must never call datetime.now() itself."""
    from transport_delay_agent.clock import FakeClock

    return FakeClock(datetime(2025, 3, 3, 8, 0, tzinfo=UTC))


@pytest.fixture(scope="module")
def vcr_config() -> dict[str, object]:
    """Replay recorded cassettes only: no test may touch the network."""
    return {
        "record_mode": "none",
        "match_on": ["method", "scheme", "host", "port", "path", "query"],
    }


@pytest.fixture(scope="module")
def vcr_cassette_dir() -> str:
    return str(CASSETTE_DIR)


@pytest.fixture
def vcr(request: pytest.FixtureRequest) -> Iterator[vcrpy.VCR]:
    """Replay ``tests/cassettes/<test node id>.yaml``; a missing cassette fails the test."""
    cassette = CASSETTE_DIR / f"{request.node.nodeid.replace('::', '.').replace('/', '.')}.yaml"
    recorder = vcrpy.VCR(
        cassette_library_dir=str(CASSETTE_DIR), **request.getfixturevalue("vcr_config")
    )
    with recorder.use_cassette(str(cassette)):
        yield recorder


@pytest.fixture
def settings():
    """A fully populated ``Settings`` built from explicit values, never from ``.env``.

    ``_env_file=None`` keeps the developer's real ``.env`` (and any exported keys) out of the
    suite, so slices that need configuration do not depend on the machine they run on.
    """
    from transport_delay_agent.config import Settings

    return Settings(
        _env_file=None,
        typesafe_api_key="test-typesafe-api-key",
        openrouter_api_key="test-openrouter-api-key",
        ldbws_api_key="test-ldbws-api-key",
        airlabs_api_key="test-airlabs-api-key",
        google_calendar_id="test-calendar@example.com",
        google_oauth_client_id="test-client-id.apps.googleusercontent.com",
        google_oauth_client_secret="test-client-secret",
        google_oauth_refresh_token="test-refresh-token",
        ha_webhook_url="https://ha.test/api/webhook/test",
    )


@pytest.fixture
def db(tmp_path: Path, fake_clock):
    """A fresh, migrated database file; the clock keeps time deterministic."""
    from transport_delay_agent.db import Database

    database = Database(tmp_path / "transport.db", clock=fake_clock)
    database.migrate()
    return database


@pytest.fixture
def repository(db):
    from transport_delay_agent.repository import Repository

    return Repository(db)
