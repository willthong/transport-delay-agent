"""Seam: ``should_notify`` and ``HomeAssistantNotifier.observe`` over a real migrated database.

The webhook is an ``httpx.MockTransport``: no test here may touch the network.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import Settings
from transport_delay_agent.db import to_iso
from transport_delay_agent.models import CalendarEvent, Leg, LegStatus, Status
from transport_delay_agent.notifier import HomeAssistantNotifier, should_notify
from transport_delay_agent.repository import Repository

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
DEPARTURE = datetime(2025, 3, 4, 7, 30, tzinfo=UTC)


def _at(delay_minutes: int) -> datetime:
    """Expected departure for a leg running ``delay_minutes`` late."""
    return DEPARTURE + timedelta(minutes=delay_minutes)


def _observation(
    status: Status,
    *,
    delay: int | None = None,
    platform: str | None = None,
    gate: str | None = None,
) -> LegStatus:
    return LegStatus(
        status=status,
        sched_departure=DEPARTURE,
        expected_departure=None if delay is None else _at(delay),
        delay_minutes=delay,
        platform=platform,
        gate=gate,
        observed_at=NOW,
    )


def _notify_state(
    *,
    delay: int | None,
    status: Status,
    platform: str | None = None,
    gate: str | None = None,
) -> dict[str, Any]:
    """The persisted ``notify_state`` row as ``Repository.get_notify_state`` returns it."""
    return {
        "delay_minutes": delay,
        "status": status,
        "platform": platform,
        "gate": gate,
        "notified_at": to_iso(NOW - timedelta(minutes=10)),
    }


def _event() -> CalendarEvent:
    return CalendarEvent(
        id="evt-1",
        updated=NOW,
        summary="Train to Leeds",
        description="Take the 07:30 to Leeds",
        location="King's Cross",
        start=DEPARTURE - timedelta(minutes=30),
        end=DEPARTURE + timedelta(hours=2),
        content_hash="hash-v1",
    )


def _stored_leg(repository: Repository) -> Leg:
    """A committed event plus one stored, pollable rail leg — the notifier's real input."""
    repository.upsert_event(_event())
    [stored] = repository.replace_legs(
        "evt-1",
        [
            Leg(
                event_id="evt-1",
                mode="rail",
                operator="LNER",
                origin_name="King's Cross",
                origin_station_id="KGX",
                origin_airport_id=None,
                dest_name="Leeds",
                dest_station_id="LDS",
                dest_airport_id=None,
                sched_departure=DEPARTURE,
                sched_arrival=DEPARTURE + timedelta(hours=2),
                flight_number=None,
                resolved=True,
                pollable=True,
                raw={},
            )
        ],
    )
    assert stored.id is not None
    return stored


class Webhook:
    """Scripted Home Assistant webhook: records every request, replays the response codes."""

    def __init__(self, responses: Sequence[int] = (200,)) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        code = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return httpx.Response(code, json={"ok": code < 400})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def _notifier(
    settings: Settings,
    repository: Repository,
    clock: FakeClock,
    webhook: Webhook,
) -> HomeAssistantNotifier:
    return HomeAssistantNotifier(settings, repository, clock, http_client=webhook.client())


def _seed_state(repository: Repository, leg: Leg, state: dict[str, Any]) -> None:
    assert leg.id is not None
    repository.set_notify_state(leg.id, state)


# 1. entering delay: payload shape, one POST, then dedupe


def test_should_notify_builds_payload_for_entering_delay(settings: Settings) -> None:
    notification = should_notify(None, _observation("delayed", delay=3), settings)

    assert notification is not None
    payload = notification.to_payload()
    assert payload["status"] == "delayed"
    assert payload["delay_minutes"] == 3
    assert payload["scheduled"] == to_iso(DEPARTURE)
    assert payload["observed"] == to_iso(_at(3))
    assert {"title", "leg"} <= set(payload)
    assert {"mode", "operator", "origin", "destination"} <= set(payload["leg"])
    assert isinstance(payload["title"], str)
    assert isinstance(notification.message, str)
    assert notification.message


def test_observe_posts_delay_notification_and_dedupes(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("delayed", delay=3, platform="4")

    assert notifier.observe(leg, status) is True

    assert len(webhook.requests) == 1
    request = webhook.requests[0]
    assert request.method == "POST"
    assert str(request.url) == settings.ha_webhook_url
    assert request.headers["content-type"] == "application/json"
    [payload] = webhook.payloads()
    assert payload["title"] == "Train to Leeds"
    assert payload["leg"] == {
        "mode": "rail",
        "operator": "LNER",
        "origin": "King's Cross",
        "destination": "Leeds",
    }
    assert payload["status"] == "delayed"
    assert payload["delay_minutes"] == 3
    assert payload["scheduled"] == to_iso(DEPARTURE)
    assert payload["observed"] == to_iso(_at(3))

    assert notifier.observe(leg, status) is False
    assert len(webhook.requests) == 1


# 2. when the webhook stays quiet and when it fires again


def test_on_time_observations_stay_silent(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("on_time", delay=0)

    assert should_notify(None, status, settings) is None
    assert notifier.observe(leg, status) is False
    assert notifier.observe(leg, status) is False
    assert webhook.requests == []


def test_entering_delay_fires_once(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)

    assert notifier.observe(leg, _observation("on_time", delay=0)) is False
    assert notifier.observe(leg, _observation("delayed", delay=5)) is True
    assert notifier.observe(leg, _observation("delayed", delay=5)) is False

    assert len(webhook.requests) == 1
    assert webhook.payloads()[0]["delay_minutes"] == 5


def test_delay_increase_of_configured_delta_fires(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    _seed_state(repository, leg, _notify_state(delay=5, status="delayed"))
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)

    assert notifier.observe(leg, _observation("delayed", delay=12)) is True

    assert len(webhook.requests) == 1
    assert webhook.payloads()[0]["delay_minutes"] == 12


def test_small_delay_increase_is_silent(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    previous = _notify_state(delay=12, status="delayed")
    _seed_state(repository, leg, previous)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("delayed", delay=15)

    assert should_notify(previous, status, settings) is None
    assert notifier.observe(leg, status) is False
    assert webhook.requests == []


def test_delay_decrease_is_silent(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    previous = _notify_state(delay=15, status="delayed")
    _seed_state(repository, leg, previous)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("delayed", delay=12)

    assert should_notify(previous, status, settings) is None
    assert notifier.observe(leg, status) is False
    assert webhook.requests == []


def test_on_time_recovery_is_silent(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    previous = _notify_state(delay=15, status="delayed")
    _seed_state(repository, leg, previous)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("on_time", delay=0)

    assert should_notify(previous, status, settings) is None
    assert notifier.observe(leg, status) is False
    assert webhook.requests == []


def test_recovery_then_a_small_delay_fires_again(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)

    assert notifier.observe(leg, _observation("delayed", delay=20)) is True
    assert len(webhook.requests) == 1

    assert notifier.observe(leg, _observation("on_time", delay=0)) is False
    assert len(webhook.requests) == 1

    assert leg.id is not None
    recovered = repository.get_notify_state(leg.id)
    assert recovered is not None
    assert recovered["status"] == "on_time"
    assert recovered["delay_minutes"] is None
    assert recovered["notified_at"] == to_iso(NOW)

    # A fresh notifier reads the recovery from notify_state, not from memory.
    restarted = _notifier(settings, repository, fake_clock, webhook)
    assert restarted.observe(leg, _observation("delayed", delay=4)) is True

    assert len(webhook.requests) == 2
    assert webhook.payloads()[-1]["delay_minutes"] == 4
    state = repository.get_notify_state(leg.id)
    assert state is not None
    assert state["status"] == "delayed"
    assert state["delay_minutes"] == 4


# 3. cancellation


def test_cancellation_fires_once(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("cancelled")

    assert notifier.observe(leg, status) is True
    assert notifier.observe(leg, status) is False

    assert len(webhook.requests) == 1
    assert webhook.payloads()[0]["status"] == "cancelled"


def test_cancellation_after_delay_fires(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    _seed_state(repository, leg, _notify_state(delay=8, status="delayed"))
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)

    assert should_notify(
        _notify_state(delay=8, status="delayed"), _observation("cancelled"), settings
    )
    assert notifier.observe(leg, _observation("cancelled")) is True

    assert len(webhook.requests) == 1
    assert webhook.payloads()[0]["status"] == "cancelled"


# 4. platform / gate changes are opt-in


def test_platform_change_is_silent_by_default(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    previous = _notify_state(delay=0, status="on_time", platform="4")
    _seed_state(repository, leg, previous)
    webhook = Webhook()
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("on_time", delay=0, platform="6")

    assert should_notify(previous, status, settings) is None
    assert notifier.observe(leg, status) is False
    assert webhook.requests == []


def test_platform_change_fires_when_enabled(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    tuned = settings.model_copy(update={"notify_on_platform_change": True})
    leg = _stored_leg(repository)
    _seed_state(repository, leg, _notify_state(delay=0, status="on_time", platform="4"))
    webhook = Webhook()
    notifier = _notifier(tuned, repository, fake_clock, webhook)
    status = _observation("on_time", delay=0, platform="6")

    assert notifier.observe(leg, status) is True
    assert notifier.observe(leg, status) is False

    assert len(webhook.requests) == 1


def test_gate_change_follows_the_platform_change_flag(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    tuned = settings.model_copy(update={"notify_on_platform_change": True})
    leg = _stored_leg(repository)
    _seed_state(repository, leg, _notify_state(delay=0, status="on_time", gate="1"))
    webhook = Webhook()
    notifier = _notifier(tuned, repository, fake_clock, webhook)
    status = _observation("on_time", delay=0, gate="2")

    assert notifier.observe(leg, status) is True
    assert len(webhook.requests) == 1


# 5. restart safety: state comes from notify_state, not memory


def test_restart_does_not_refire_same_delay(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook()
    status = _observation("delayed", delay=5)

    assert _notifier(settings, repository, fake_clock, webhook).observe(leg, status) is True
    assert len(webhook.requests) == 1
    assert leg.id is not None
    state = repository.get_notify_state(leg.id)
    assert state is not None
    assert state["delay_minutes"] == 5

    restarted = _notifier(settings, repository, fake_clock, webhook)
    assert restarted.observe(leg, status) is False
    assert len(webhook.requests) == 1


# 6. retry and failure handling


def test_webhook_retries_until_success(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook([500, 500, 200])
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("delayed", delay=5)

    assert notifier.observe(leg, status) is True
    assert len(webhook.requests) == 3

    assert notifier.observe(leg, status) is False
    assert len(webhook.requests) == 3


def test_webhook_failure_is_logged_and_can_be_retried(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    leg = _stored_leg(repository)
    webhook = Webhook([500])
    notifier = _notifier(settings, repository, fake_clock, webhook)
    status = _observation("delayed", delay=5)

    with caplog.at_level(logging.INFO, logger="transport_delay_agent.notifier"):
        assert notifier.observe(leg, status) is False

    assert len(webhook.requests) >= 1
    assert any(record.levelno >= logging.WARNING for record in caplog.records)
    assert leg.id is not None
    assert repository.get_notify_state(leg.id) is None

    webhook.responses = [200]
    assert notifier.observe(leg, status) is True
    assert webhook.payloads()[-1]["delay_minutes"] == 5


# 7. the webhook URL is a secret and never reaches a log record

SECRET_WEBHOOK_ID = "8f3c-secret-webhook-id"
SECRET_WEBHOOK_URL = f"https://ha.test/api/webhook/{SECRET_WEBHOOK_ID}"


@pytest.mark.parametrize("status_code", [500, 404])
def test_failing_webhook_logs_the_exception_class_and_status_but_never_the_url(
    status_code: int,
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_settings = settings.model_copy(update={"ha_webhook_url": SECRET_WEBHOOK_URL})
    leg = _stored_leg(repository)
    webhook = Webhook([status_code])
    notifier = _notifier(secret_settings, repository, fake_clock, webhook)

    with caplog.at_level(logging.DEBUG, logger="transport_delay_agent.notifier"):
        assert notifier.observe(leg, _observation("delayed", delay=5)) is False

    assert len(webhook.requests) == 3, "every attempt happened"
    logger_messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "transport_delay_agent.notifier"
    ]
    assert logger_messages
    assert any(f"status={status_code}" in message for message in logger_messages)
    assert any("HTTPStatusError" in message for message in logger_messages)
    assert any("attempt=1/3" in message for message in logger_messages)
    for message in logger_messages:
        assert SECRET_WEBHOOK_URL not in message
        assert SECRET_WEBHOOK_ID not in message
        assert "ha.test" not in message


def test_transport_failure_without_a_response_still_logs_only_the_exception_class(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_settings = settings.model_copy(update={"ha_webhook_url": SECRET_WEBHOOK_URL})
    leg = _stored_leg(repository)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    notifier = HomeAssistantNotifier(
        secret_settings,
        repository,
        fake_clock,
        http_client=httpx.Client(transport=httpx.MockTransport(refuse)),
    )

    with caplog.at_level(logging.DEBUG, logger="transport_delay_agent.notifier"):
        assert notifier.observe(leg, _observation("delayed", delay=5)) is False

    logger_messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "transport_delay_agent.notifier"
    ]
    assert any("ConnectError" in message for message in logger_messages)
    for message in logger_messages:
        assert SECRET_WEBHOOK_URL not in message
        assert SECRET_WEBHOOK_ID not in message
