"""Classifier seam: the Jev Noul gate, its threshold, retries, logging, and request payload."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from typesafe_sdk import RetryPolicy, TypeSafeClient, TypeSafeError

from transport_delay_agent.classifier import (
    TRAVEL_QUESTION,
    Classification,
    JevClassifier,
)
from transport_delay_agent.models import CalendarEvent

MODEL = "jev-latest"

Handler = Callable[[httpx2.Request], httpx2.Response]


def _event(**overrides: Any) -> CalendarEvent:
    values: dict[str, Any] = {
        "id": "evt-rail-001",
        "updated": datetime(2025, 3, 1, 12, 0, tzinfo=UTC),
        "summary": "Train to Cambridge",
        "description": "Kings Cross to Cambridge North",
        "location": "London Kings Cross",
        "start": datetime(2025, 3, 10, 9, 15, tzinfo=UTC),
        "end": datetime(2025, 3, 10, 11, 5, tzinfo=UTC),
        "content_hash": "hash-rail-001",
    }
    values.update(overrides)
    return CalendarEvent(**values)


def _system_one_response(noul: float) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "model": MODEL,
            "usage": {"input_tokens": 41, "output_tokens": 2},
            "answers": {"is_travel": {"type": "noul", "noul": noul}},
        },
    )


def _client(handler: Handler) -> tuple[TypeSafeClient, list[httpx2.Request]]:
    """A real SDK client over a mock transport, so request building and retries stay in the loop."""
    requests: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return handler(request)

    client = TypeSafeClient(
        api_key="test-openrouter-api-key",
        model=MODEL,
        transport=httpx2.MockTransport(record),
        # Zero backoff keeps the retry tests fast while still exercising the SDK's retry loop.
        retry=RetryPolicy(backoff_initial=0, backoff_max=0),
    )
    return client, requests


def _body(request: httpx2.Request) -> dict[str, Any]:
    return json.loads(request.content)


@pytest.mark.parametrize(("noul", "expected"), [(0.9, True), (0.49, False), (0.5, True)])
def test_classify_branches_at_the_travel_threshold(settings, noul, expected):
    client, requests = _client(lambda request: _system_one_response(noul))

    result = JevClassifier(settings, client=client).classify(_event())

    assert isinstance(result, Classification)
    assert result.is_travel is expected
    assert result.noul == pytest.approx(noul)
    assert result.model == MODEL

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/systemone"
    body = _body(request)
    assert body["model"] == MODEL
    assert body["questions"]["is_travel"]["type"] == "noul"
    assert body["questions"]["is_travel"]["instructions"] == TRAVEL_QUESTION


def test_classify_sends_the_event_as_state(settings):
    client, requests = _client(lambda request: _system_one_response(0.9))
    event = _event()

    JevClassifier(settings, client=client).classify(event)

    state = _body(requests[0])["state"]
    assert isinstance(state, dict)
    rendered = json.dumps(state)
    for value in (
        event.summary,
        event.location,
        event.description,
        event.start.isoformat(),
        event.end.isoformat(),
    ):
        assert value in rendered


def test_classify_retries_a_rate_limited_request(settings):
    attempts: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx2.Response(429, json={"error": "rate limited"})
        return _system_one_response(0.9)

    client, requests = _client(handler)

    result = JevClassifier(settings, client=client).classify(_event())

    assert result.is_travel is True
    assert len(requests) == 2


def test_classify_raises_after_server_errors_are_retried(settings):
    client, requests = _client(lambda request: httpx2.Response(500, json={"error": "boom"}))
    result = None

    with pytest.raises(TypeSafeError) as excinfo:
        result = JevClassifier(settings, client=client).classify(_event())

    assert result is None
    assert len(requests) == 3  # the initial attempt plus the SDK's two default retries
    assert "500" in str(excinfo.value)


@pytest.mark.parametrize(("noul", "expected"), [(0.9, True), (0.49, False)])
def test_classify_logs_event_noul_model_and_usage_on_both_paths(settings, caplog, noul, expected):
    caplog.set_level(logging.INFO)
    client, _ = _client(lambda request: _system_one_response(noul))
    event = _event()

    result = JevClassifier(settings, client=client).classify(event)

    assert result.is_travel is expected
    assert result.usage == {"input_tokens": 41, "output_tokens": 2}
    logged = caplog.text
    assert event.id in logged
    assert str(noul) in logged
    assert MODEL in logged
    assert "input_tokens=41" in logged
    assert "output_tokens=2" in logged


def test_classifier_builds_its_client_against_openrouter_with_the_shared_key(settings, monkeypatch):
    """One OpenRouter key fronts Jev too: the SDK is pointed at OpenRouter's System One endpoint."""
    captured: dict[str, Any] = {}

    class RecordingClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("transport_delay_agent.classifier.TypeSafeClient", RecordingClient)

    JevClassifier(settings)

    assert captured["base_url"] == "https://openrouter.ai/api"
    assert captured["api_key"] == settings.openrouter_api_key.get_secret_value()
    assert captured["model"] == MODEL
