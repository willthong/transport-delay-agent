"""Extractor seam: DeepSeek Flash legs, one retry, and the single-vs-multi-leg time fallback."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from transport_delay_agent.config import Settings
from transport_delay_agent.extractor import (
    DeepSeekExtractor,
    ExtractionError,
    apply_time_fallback,
)
from transport_delay_agent.models import CalendarEvent, LegDraft

CHAT_COMPLETIONS_URL = httpx.URL("https://openrouter.ai/api/v1/chat/completions")
MODEL = "deepseek/deepseek-v4.1-flash"

Handler = Callable[[httpx.Request], httpx.Response]


def _event(**overrides: Any) -> CalendarEvent:
    values: dict[str, Any] = {
        "id": "evt-journey-001",
        "updated": datetime(2025, 3, 1, 12, 0, tzinfo=UTC),
        "summary": "Cambridge then Edinburgh",
        "description": "Kings Cross to Cambridge North, then Heathrow to Edinburgh",
        "location": "London Kings Cross",
        "start": datetime(2025, 3, 10, 8, 15, tzinfo=UTC),
        "end": datetime(2025, 3, 10, 15, 20, tzinfo=UTC),
        "content_hash": "hash-journey-001",
    }
    values.update(overrides)
    return CalendarEvent(**values)


# A schema-valid ``legs[]`` payload: one rail leg with an offset timestamp, one flight leg in UTC.
LEGS_PAYLOAD: list[dict[str, Any]] = [
    {
        "mode": "rail",
        "operator": "GTR",
        "origin_name": "London Kings Cross",
        "dest_name": "Cambridge North",
        "sched_departure": "2025-03-10T09:15:00+01:00",
        "sched_arrival": "2025-03-10T11:05:00+01:00",
        "flight_number": None,
    },
    {
        "mode": "flight",
        "operator": "British Airways",
        "origin_name": "London Heathrow",
        "dest_name": "Edinburgh",
        "sched_departure": "2025-03-10T14:00:00Z",
        "sched_arrival": "2025-03-10T15:20:00Z",
        "flight_number": "BA1442",
    },
]


def _chat_completion(content: str) -> httpx.Response:
    """An OpenRouter chat-completions response whose assistant message carries ``content``."""
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
        },
    )


def _legs_response(legs: list[dict[str, Any]]) -> httpx.Response:
    return _chat_completion(json.dumps({"legs": legs}))


def _client(handler: Handler) -> tuple[httpx.Client, list[httpx.Request]]:
    """A client over a mock transport, so no request can leave the process."""
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(record)), requests


def _extractor(settings: Settings, clock: Any, handler: Handler):
    http_client, requests = _client(handler)
    extractor = DeepSeekExtractor(settings, clock, http_client=http_client)
    return extractor, requests


def _body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


def test_extract_returns_leg_drafts_from_a_schema_valid_response(settings, fake_clock):
    extractor, requests = _extractor(
        settings, fake_clock, lambda request: _legs_response(LEGS_PAYLOAD)
    )
    event = _event()

    drafts = extractor.extract(event)

    assert [draft.mode for draft in drafts] == ["rail", "flight"]
    rail, flight = drafts

    # Names survive exactly as the model emitted them; times are aware UTC, whatever the offset.
    assert rail.operator == "GTR"
    assert rail.origin_name == "London Kings Cross"
    assert rail.dest_name == "Cambridge North"
    assert rail.sched_departure == datetime(2025, 3, 10, 8, 15, tzinfo=UTC)
    assert rail.sched_arrival == datetime(2025, 3, 10, 10, 5, tzinfo=UTC)
    assert rail.sched_departure.utcoffset() == timedelta(0)
    assert rail.sched_arrival.utcoffset() == timedelta(0)
    assert rail.flight_number is None

    assert flight.operator == "British Airways"
    assert flight.origin_name == "London Heathrow"
    assert flight.dest_name == "Edinburgh"
    assert flight.sched_departure == datetime(2025, 3, 10, 14, 0, tzinfo=UTC)
    assert flight.sched_arrival == datetime(2025, 3, 10, 15, 20, tzinfo=UTC)
    assert flight.sched_departure.utcoffset() == timedelta(0)
    assert flight.flight_number == "BA1442"

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url == CHAT_COMPLETIONS_URL
    assert request.headers["authorization"] == (
        f"Bearer {settings.openrouter_api_key.get_secret_value()}"
    )

    body = _body(request)
    assert body["model"] == MODEL

    # The event's own text goes to the model, so extraction never has to guess what it saw.
    rendered = json.dumps(body["messages"])
    assert event.summary in rendered
    assert event.location in rendered
    assert event.description in rendered

    response_format = body["response_format"]
    assert response_format["type"] == "json_schema"
    envelope = response_format["json_schema"]
    assert isinstance(envelope["name"], str)
    assert envelope["name"]

    legs_schema = envelope["schema"]["properties"]["legs"]
    assert legs_schema["type"] == "array"
    item = legs_schema["items"]
    assert set(item["properties"]) >= {
        "mode",
        "operator",
        "origin_name",
        "dest_name",
        "sched_departure",
        "sched_arrival",
        "flight_number",
    }
    assert set(item["properties"]["mode"]["enum"]) == {
        "flight",
        "rail",
        "transit",
        "walk",
        "other",
    }


def test_extract_rejects_an_unknown_mode(settings, fake_clock):
    legs = [dict(LEGS_PAYLOAD[0], mode="boat")]
    extractor, _ = _extractor(settings, fake_clock, lambda request: _legs_response(legs))

    with pytest.raises(ExtractionError):
        extractor.extract(_event())


def test_extract_retries_malformed_json_once_and_accepts_the_second_answer(settings, fake_clock):
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            # Truncated JSON: the retry must come from a fresh request, not a repaired string.
            return _chat_completion('{"legs": [{"mode": "rail", "origin_name": "London Kin')
        return _legs_response(LEGS_PAYLOAD)

    extractor, requests = _extractor(settings, fake_clock, handler)

    drafts = extractor.extract(_event())

    assert [draft.mode for draft in drafts] == ["rail", "flight"]
    assert len(requests) == 2


INVALID_PAYLOADS: dict[str, str] = {
    "malformed_json": '{"legs": [{"mode": "rail",',
    "missing_mode": json.dumps({"legs": [{"origin_name": "London Kings Cross"}]}),
    "bad_iso_time": json.dumps({"legs": [{"mode": "rail", "sched_departure": "10/03/2025 09:15"}]}),
}


@pytest.mark.parametrize("payload", INVALID_PAYLOADS.values(), ids=INVALID_PAYLOADS.keys())
def test_extract_raises_after_two_invalid_answers(settings, fake_clock, payload):
    extractor, requests = _extractor(
        settings, fake_clock, lambda request: _chat_completion(payload)
    )
    result: list[LegDraft] | None = None

    with pytest.raises(ExtractionError):
        result = extractor.extract(_event())

    # Nothing half-parsed escapes: the caller gets an exception, never a partial leg list.
    assert result is None
    assert len(requests) == 2


def test_extract_retries_a_server_error_and_accepts_the_second_answer(settings, fake_clock):
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            return httpx.Response(500, json={"error": {"message": "internal error"}})
        return _legs_response(LEGS_PAYLOAD)

    extractor, requests = _extractor(settings, fake_clock, handler)

    drafts = extractor.extract(_event())

    assert [draft.mode for draft in drafts] == ["rail", "flight"]
    assert len(requests) == 2


@pytest.mark.parametrize("mode", ["rail", "flight"])
def test_time_fallback_gives_a_lone_pollable_draft_the_event_times(mode):
    event = _event()
    draft = LegDraft(mode=mode, origin_name="London Kings Cross", dest_name="Cambridge North")

    result = apply_time_fallback([draft], event)

    assert len(result) == 1
    assert result[0].sched_departure == event.start
    assert result[0].sched_arrival == event.end
    assert result[0].mode == mode


def test_time_fallback_leaves_a_lone_draft_with_known_times_unchanged():
    event = _event()
    departure = datetime(2025, 3, 10, 9, 15, tzinfo=UTC)
    arrival = datetime(2025, 3, 10, 11, 5, tzinfo=UTC)
    draft = LegDraft(
        mode="rail",
        origin_name="London Kings Cross",
        dest_name="Cambridge North",
        sched_departure=departure,
        sched_arrival=arrival,
    )

    result = apply_time_fallback([draft], event)

    assert len(result) == 1
    assert result[0].sched_departure == departure
    assert result[0].sched_arrival == arrival


def test_time_fallback_leaves_a_timeless_draft_in_a_multi_leg_journey_unpollable():
    event = _event()
    timed = LegDraft(
        mode="flight",
        origin_name="London Heathrow",
        dest_name="Edinburgh",
        sched_departure=datetime(2025, 3, 10, 14, 0, tzinfo=UTC),
    )
    timeless = LegDraft(mode="rail", origin_name="London Kings Cross", dest_name="Cambridge North")

    result = apply_time_fallback([timed, timeless], event)

    assert len(result) == 2
    assert result[0].sched_departure == datetime(2025, 3, 10, 14, 0, tzinfo=UTC)
    # Two legs means the calendar's span is the whole journey, not this leg: stay unpollable.
    assert result[1].sched_departure is None
    assert result[1].sched_arrival is None


@pytest.mark.parametrize("mode", ["walk", "transit"])
def test_time_fallback_never_times_non_pollable_modes(mode):
    event = _event()
    draft = LegDraft(mode=mode, origin_name="Kings Cross", dest_name="St Pancras")

    result = apply_time_fallback([draft], event)

    assert len(result) == 1
    assert result[0].sched_departure is None
    assert result[0].sched_arrival is None


def test_time_fallback_does_not_mutate_the_input_sequence():
    event = _event()
    drafts = [
        LegDraft(mode="rail", origin_name="London Kings Cross", dest_name="Cambridge North"),
        LegDraft(mode="walk", origin_name="Kings Cross", dest_name="St Pancras"),
    ]
    before = list(drafts)

    result = apply_time_fallback(drafts, event)

    assert drafts == before
    assert all(actual is expected for actual, expected in zip(drafts, before, strict=True))
    assert result is not drafts
