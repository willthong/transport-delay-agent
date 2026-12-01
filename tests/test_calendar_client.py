"""Calendar ingest seam: events.list replay, normalisation, and content hashing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from transport_delay_agent.calendar_client import (
    GoogleCalendarClient,
    event_content_hash,
    normalise_event,
)

CALENDAR_EVENTS_PATH = "/calendar/v3/calendars/primary/events"


def _raw_event(**overrides: Any) -> dict[str, Any]:
    """A Calendar v3 event payload as ``events.list`` returns it."""
    raw: dict[str, Any] = {
        "id": "evt-1",
        "updated": "2025-03-01T12:00:00.000Z",
        "summary": "Train to Cambridge",
        "description": "Kings Cross to Cambridge North",
        "location": "London Kings Cross",
        "start": {"dateTime": "2025-03-10T09:15:00+01:00", "timeZone": "Europe/London"},
        "end": {"dateTime": "2025-03-10T11:05:00+01:00", "timeZone": "Europe/London"},
    }
    raw.update(overrides)
    return raw


def test_fetch_events_replays_oauth_and_calendar_responses(vcr, settings, fake_clock):
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> None:
        request.read()  # materialise the body while the stream is still live
        sent.append(request)

    http_client = httpx.Client(event_hooks={"request": [record]})
    calendar = GoogleCalendarClient(
        settings.model_copy(update={"google_calendar_id": "primary"}),
        fake_clock,
        http_client=http_client,
    )

    now = fake_clock.now()
    events = calendar.fetch_events(now, now + timedelta(days=30))

    # Two calls, in order: refresh-token grant, then events.list.
    assert [request.method for request in sent] == ["POST", "GET"]
    token_request, events_request = sent

    assert token_request.url == httpx.URL("https://oauth2.googleapis.com/token")
    grant = parse_qs(token_request.content.decode())
    assert grant["grant_type"] == ["refresh_token"]
    assert grant["client_id"] == [settings.google_oauth_client_id]
    assert grant["client_secret"] == [settings.google_oauth_client_secret.get_secret_value()]
    assert grant["refresh_token"] == [settings.google_oauth_refresh_token.get_secret_value()]

    assert events_request.url.scheme == "https"
    assert events_request.url.host == "www.googleapis.com"
    assert events_request.url.path == CALENDAR_EVENTS_PATH
    assert dict(events_request.url.params) == {
        "timeMin": now.isoformat(),
        "timeMax": (now + timedelta(days=30)).isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    assert events_request.headers["authorization"] == "Bearer ya29.test-access-token"

    by_id = {event.id: event for event in events}
    assert set(by_id) == {"evt-rail-001", "evt-allday-002"}

    rail = by_id["evt-rail-001"]
    assert rail.updated == datetime(2025, 3, 1, 12, 34, 56, 789000, tzinfo=UTC)
    assert rail.summary == "Train to Cambridge"
    assert rail.description == "Kings Cross to Cambridge North"
    assert rail.location == "London Kings Cross"
    assert rail.start == datetime(2025, 3, 10, 8, 15, tzinfo=UTC)
    assert rail.end == datetime(2025, 3, 10, 10, 5, tzinfo=UTC)
    assert rail.start.utcoffset() == timedelta(0)
    assert rail.end.utcoffset() == timedelta(0)
    assert isinstance(rail.content_hash, str)
    assert len(rail.content_hash) == 64
    int(rail.content_hash, 16)  # sha256 hex

    all_day = by_id["evt-allday-002"]
    assert all_day.summary == "Day out in York"
    assert all_day.description == ""  # absent in the payload
    assert all_day.location == "York"
    assert all_day.start == datetime(2025, 3, 12, tzinfo=UTC)
    assert all_day.end == datetime(2025, 3, 13, tzinfo=UTC)
    assert all_day.start.utcoffset() == timedelta(0)


def test_normalise_event_converts_offset_datetimes_to_aware_utc():
    event = normalise_event(_raw_event())

    assert event.id == "evt-1"
    assert event.updated == datetime(2025, 3, 1, 12, 0, tzinfo=UTC)
    assert event.start == datetime(2025, 3, 10, 8, 15, tzinfo=UTC)
    assert event.end == datetime(2025, 3, 10, 10, 5, tzinfo=UTC)
    assert event.start.utcoffset() == timedelta(0)
    assert event.end.utcoffset() == timedelta(0)


def test_normalise_event_accepts_all_day_dates_without_crashing():
    raw = _raw_event(start={"date": "2025-03-12"}, end={"date": "2025-03-13"})

    event = normalise_event(raw)

    assert event.start == datetime(2025, 3, 12, tzinfo=UTC)
    assert event.end == datetime(2025, 3, 13, tzinfo=UTC)
    assert event.start.utcoffset() == timedelta(0)
    assert event.end.utcoffset() == timedelta(0)


def test_event_content_hash_is_stable_for_identical_input():
    fields: dict[str, Any] = {
        "summary": "Train to Cambridge",
        "description": "Kings Cross to Cambridge North",
        "location": "London Kings Cross",
        "start": datetime(2025, 3, 10, 8, 15, tzinfo=UTC),
        "end": datetime(2025, 3, 10, 10, 5, tzinfo=UTC),
    }

    first = event_content_hash(**fields)
    second = event_content_hash(**fields)

    assert first == second
    assert len(first) == 64
    int(first, 16)  # sha256 hex


def test_event_content_hash_changes_when_any_field_changes():
    fields: dict[str, Any] = {
        "summary": "Train to Cambridge",
        "description": "Kings Cross to Cambridge North",
        "location": "London Kings Cross",
        "start": datetime(2025, 3, 10, 8, 15, tzinfo=UTC),
        "end": datetime(2025, 3, 10, 10, 5, tzinfo=UTC),
    }
    edits: dict[str, Any] = {
        "summary": "Train to Cambridge (advance)",
        "description": "Kings Cross to Cambridge North via Stevenage",
        "location": "London St Pancras",
        "start": datetime(2025, 3, 10, 8, 16, tzinfo=UTC),
        "end": datetime(2025, 3, 10, 10, 6, tzinfo=UTC),
    }

    baseline = event_content_hash(**fields)
    hashes = {
        field: event_content_hash(**{**fields, field: value}) for field, value in edits.items()
    }

    assert baseline not in hashes.values()
    assert len(set(hashes.values())) == len(edits)


def test_normalise_event_raises_value_error_when_start_is_missing():
    raw = _raw_event()
    del raw["start"]

    with pytest.raises(ValueError):
        normalise_event(raw)


def test_fetch_events_skips_a_malformed_item_and_keeps_the_rest(
    settings, fake_clock, caplog: pytest.LogCaptureFixture
) -> None:
    items = [
        _raw_event(id="evt-1"),
        {"id": "evt-bad", "summary": "no start block"},
        _raw_event(id="evt-3"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": "test-access-token", "expires_in": 3600}
            )
        return httpx.Response(200, json={"items": items})

    calendar = GoogleCalendarClient(
        settings,
        fake_clock,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with caplog.at_level(logging.WARNING, logger="transport_delay_agent.calendar_client"):
        events = calendar.fetch_events(fake_clock.now(), fake_clock.now() + timedelta(days=30))

    assert [event.id for event in events] == ["evt-1", "evt-3"]
    assert any("evt-bad" in record.getMessage() for record in caplog.records)


def _token_response(token: str) -> httpx.Response:
    return httpx.Response(200, json={"access_token": token, "expires_in": 3600})


@pytest.mark.parametrize("rejected_status", [401, 403])
def test_fetch_events_refreshes_once_when_events_list_rejects_the_cached_token(
    settings, fake_clock, rejected_status
):
    calls: list[str] = []
    authorizations: list[str] = []
    tokens_issued = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tokens_issued
        if request.url.host == "oauth2.googleapis.com":
            tokens_issued += 1
            calls.append(f"token-{tokens_issued}")
            return _token_response(f"access-{tokens_issued}")
        calls.append("events")
        authorizations.append(request.headers["authorization"])
        if len(authorizations) == 1:
            return httpx.Response(rejected_status, json={"error": {"code": rejected_status}})
        return httpx.Response(200, json={"items": [_raw_event()]})

    calendar = GoogleCalendarClient(
        settings,
        fake_clock,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    events = calendar.fetch_events(fake_clock.now(), fake_clock.now() + timedelta(days=30))

    # The cached token is discarded and one fresh refresh retries the same request once.
    assert calls == ["token-1", "events", "token-2", "events"]
    assert authorizations == ["Bearer access-1", "Bearer access-2"]
    assert [event.id for event in events] == ["evt-1"]


def test_fetch_events_raises_when_the_refreshed_token_is_rejected_again(settings, fake_clock):
    calls: list[str] = []
    tokens_issued = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tokens_issued
        if request.url.host == "oauth2.googleapis.com":
            tokens_issued += 1
            calls.append(f"token-{tokens_issued}")
            return _token_response(f"access-{tokens_issued}")
        calls.append("events")
        return httpx.Response(401, json={"error": {"code": 401}})

    calendar = GoogleCalendarClient(
        settings,
        fake_clock,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(RuntimeError, match="401"):
        calendar.fetch_events(fake_clock.now(), fake_clock.now() + timedelta(days=30))

    # Exactly one retry: a second 401 is a credential problem, not something to loop on.
    assert calls == ["token-1", "events", "token-2", "events"]
