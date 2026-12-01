"""Seam: ``pollers/flight`` — AirLabs parsing, ``flight_status``, and the flight poller.

Fixtures under ``tests/fixtures/airlabs/`` are hand-written copies of the documented AirLabs v9
``GET /flights`` response (``{"response": [{...}]}``). No test touches the network: the client runs
through ``httpx.MockTransport`` and the poller through a recording client double.

Two choices are pinned here because the contract leaves them open:

* ``FlightPoller.poll`` writes the next ``next_due`` into the ``pollers`` table, so "the budget
  degradation uses the coarsest interval" is observed at the poll seam rather than by reaching into
  cadence helpers.
* A leg without a flight number is unanswerable, not exceptional: ``poll`` returns
  ``LegStatus(status="unknown")`` and spends no API call, because the contract's poll seam returns a
  ``LegStatus`` (``Status`` already has ``unknown``) and a missing number is not a network failure.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import Settings
from transport_delay_agent.models import CalendarEvent, Leg, LegStatus
from transport_delay_agent.notifier import HomeAssistantNotifier
from transport_delay_agent.pollers.base import ProviderError
from transport_delay_agent.pollers.cadence import interval_for, next_due, tiers_for
from transport_delay_agent.pollers.flight import AirLabsClient, FlightPoller, FlightStatus
from transport_delay_agent.repository import Repository
from transport_delay_agent.scheduler import Scheduler

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
DEPARTURE = datetime(2025, 3, 3, 10, 0, tzinfo=UTC)
DELAYED_DEPARTURE = datetime(2025, 3, 3, 10, 25, tzinfo=UTC)
ACTUAL_DEPARTURE = datetime(2025, 3, 3, 10, 3, tzinfo=UTC)
AIRLABS_ENDPOINT = "https://airlabs.co/api/v9/flights"
FIXTURES = Path(__file__).parent / "fixtures" / "airlabs"
MONTH = "2025-03"


def _payload(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _parse(settings: Settings, name: str) -> FlightStatus | None:
    return AirLabsClient(settings).parse_flight(_payload(name))


def _handler(
    payload_name: str, requests: list[httpx.Request]
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_payload(payload_name))

    return handle


def _client(
    settings: Settings,
    repository: Repository,
    clock: FakeClock,
    handler: Callable[[httpx.Request], httpx.Response],
) -> AirLabsClient:
    return AirLabsClient(
        settings,
        repository=repository,
        clock=clock,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _spend(repository: Repository, calls: int, month: str = MONTH) -> None:
    for _ in range(calls):
        repository.increment_flight_calls(month)


def _stored_flight_leg(
    repository: Repository,
    *,
    departure: datetime = DEPARTURE,
    flight_number: str | None = "BA123",
) -> Leg:
    event = CalendarEvent(
        id="evt-flight-1",
        updated=NOW,
        summary="Flight to New York",
        description="Take BA123 from London Heathrow to New York JFK",
        location="London Heathrow",
        start=departure,
        end=departure + timedelta(hours=8),
        content_hash="hash-flight-1",
    )
    repository.upsert_event(event)
    [leg] = repository.replace_legs(
        event.id,
        [
            Leg(
                event_id=event.id,
                mode="flight",
                operator="British Airways",
                origin_name="London Heathrow",
                origin_station_id=None,
                origin_airport_id="LHR",
                dest_name="New York JFK",
                dest_station_id=None,
                dest_airport_id="JFK",
                sched_departure=departure,
                sched_arrival=departure + timedelta(hours=8),
                flight_number=flight_number,
                resolved=True,
                pollable=True,
                raw={},
            )
        ],
    )
    return leg


class StubAirLabsClient:
    """Client double: returns one canned flight status (or ``None``) and records the lookup."""

    def __init__(self, status: FlightStatus | None) -> None:
        self.status = status
        self.calls: list[tuple[str, datetime]] = []

    def flight_status(self, flight_number: str, sched_departure: datetime) -> FlightStatus | None:
        self.calls.append((flight_number, sched_departure))
        return self.status

    def parse_flight(self, payload: Mapping[str, Any]) -> FlightStatus | None:
        raise NotImplementedError


class RecordingNotifier:
    """Notifier double: records every observation and whether a notification fired."""

    def __init__(self) -> None:
        self.calls: list[tuple[Leg, LegStatus]] = []
        self.notified: list[LegStatus] = []

    def observe(self, leg: Leg, status: LegStatus) -> bool:
        self.calls.append((leg, status))
        return False


def _poller(
    leg: Leg,
    client: StubAirLabsClient | AirLabsClient,
    *,
    repository: Repository,
    notifier: RecordingNotifier,
    settings: Settings,
    clock: FakeClock,
) -> FlightPoller:
    return FlightPoller(
        leg,
        repository=repository,
        notifier=cast(HomeAssistantNotifier, notifier),
        settings=settings,
        clock=clock,
        client=client,
    )


# --- parse_flight (status/delay mapping) -----------------------------------


def test_parse_flight_maps_a_dep_estimated_delay_to_delayed_with_delay_minutes(
    settings: Settings,
) -> None:
    status = _parse(settings, "flights_delayed.json")

    assert status == FlightStatus(
        status="delayed",
        scheduled_departure=DEPARTURE,
        expected_departure=DELAYED_DEPARTURE,
        actual_departure=None,
        delay_minutes=25,
        gate="A12",
        landed=False,
    )


def test_parse_flight_maps_a_zero_delay_to_on_time(settings: Settings) -> None:
    status = _parse(settings, "flights_on_time.json")

    assert status is not None
    assert status.status == "on_time"
    assert status.scheduled_departure == DEPARTURE
    assert status.expected_departure == DEPARTURE
    assert status.actual_departure is None
    assert status.delay_minutes == 0
    assert status.gate == "B7"
    assert status.landed is False


def test_parse_flight_maps_an_en_route_flight_with_dep_actual_to_departed(
    settings: Settings,
) -> None:
    status = _parse(settings, "flights_departed.json")

    assert status is not None
    assert status.status == "departed"
    assert status.scheduled_departure == DEPARTURE
    assert status.actual_departure == ACTUAL_DEPARTURE
    assert status.expected_departure == ACTUAL_DEPARTURE
    assert status.delay_minutes == 3
    assert status.landed is False


def test_parse_flight_maps_a_landed_flight_to_landed(settings: Settings) -> None:
    status = _parse(settings, "flights_landed.json")

    assert status is not None
    assert status.status == "landed"
    assert status.landed is True
    assert status.actual_departure == ACTUAL_DEPARTURE


def test_parse_flight_maps_a_cancelled_flight_with_no_expected_or_actual_time(
    settings: Settings,
) -> None:
    status = _parse(settings, "flights_cancelled.json")

    assert status == FlightStatus(
        status="cancelled",
        scheduled_departure=DEPARTURE,
        expected_departure=None,
        actual_departure=None,
        delay_minutes=None,
        gate=None,
        landed=False,
    )


def test_parse_flight_returns_none_for_an_empty_response(settings: Settings) -> None:
    assert _parse(settings, "flights_empty.json") is None


def test_parse_flight_prefers_the_utc_fields_over_the_local_ones(settings: Settings) -> None:
    # dep_estimated says 10:30Z once converted; dep_estimated_utc says 10:25Z.
    status = _parse(settings, "flights_utc_preferred.json")

    assert status is not None
    assert status.scheduled_departure == DEPARTURE
    assert status.expected_departure == DELAYED_DEPARTURE
    assert status.delay_minutes == 25


def test_parse_flight_converts_offset_local_times_to_utc_when_no_utc_field_exists(
    settings: Settings,
) -> None:
    status = _parse(settings, "flights_local_time_only.json")

    assert status is not None
    assert status.scheduled_departure == DEPARTURE
    assert status.expected_departure == DELAYED_DEPARTURE
    assert status.delay_minutes == 25
    assert status.expected_departure is not None
    assert status.expected_departure.utcoffset() == timedelta(0)


# --- cadence (flight tiers, selected by mode) -------------------------------


def test_flight_mode_selects_the_flight_cadence_tiers(settings: Settings) -> None:
    assert tiers_for(settings, "flight") == settings.flight_cadence
    assert tiers_for(settings, "flight") != settings.rail_cadence


@pytest.mark.parametrize(
    ("remaining_seconds", "expected_interval_seconds"),
    [
        # 30 days out: the daily tier
        (30 * 24 * 3600, 24 * 3600),
        # 5 hours out: hourly
        (5 * 3600, 3600),
        # 2 hours out: every 10 minutes
        (2 * 3600, 600),
        # 24 h tier edge: still daily, a second closer drops to hourly
        (24 * 3600, 24 * 3600),
        (24 * 3600 - 1, 3600),
        # 3 h tier edge: still hourly, a second closer drops to 10 minutes
        (3 * 3600, 3600),
        (3 * 3600 - 1, 600),
        # departure reached or passed: the finest flight tier
        (0, 600),
        (-3600, 600),
    ],
)
def test_flight_cadence_tightens_as_the_departure_approaches(
    settings: Settings, remaining_seconds: float, expected_interval_seconds: int
) -> None:
    assert interval_for(tiers_for(settings, "flight"), remaining_seconds) == (
        expected_interval_seconds
    )


@pytest.mark.parametrize(
    ("remaining", "expected_interval"),
    [
        (timedelta(days=30), timedelta(days=1)),
        (timedelta(hours=5), timedelta(hours=1)),
        (timedelta(hours=2), timedelta(minutes=10)),
    ],
)
def test_flight_next_due_is_now_plus_the_tier_interval(
    settings: Settings, remaining: timedelta, expected_interval: timedelta
) -> None:
    assert next_due(tiers_for(settings, "flight"), NOW, NOW + remaining) == (
        NOW + expected_interval
    )


# --- flight_status (HTTP client + budget counter) ---------------------------


def test_flight_status_gets_the_flights_endpoint_with_flight_number_and_api_key(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    configured_logging: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    requests: list[httpx.Request] = []
    client = _client(settings, repository, fake_clock, _handler("flights_delayed.json", requests))

    status = client.flight_status("BA123", DEPARTURE)

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == AIRLABS_ENDPOINT
    assert request.url.params.get("flight_number") == "BA123"
    assert request.url.params.get("api_key") == "test-airlabs-api-key"

    assert status is not None
    assert status.status == "delayed"
    assert status.expected_departure == DELAYED_DEPARTURE
    assert status.delay_minutes == 25

    # The key rides in the query string, so neither it nor the request URL may reach a log
    # record even with httpx at INFO: the central logging policy pins httpx to WARNING.
    assert str(request.url) not in caplog.text
    assert "test-airlabs-api-key" not in caplog.text


def test_flight_status_raises_provider_error_on_an_http_failure(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    client = _client(
        settings,
        repository,
        fake_clock,
        lambda request: httpx.Response(500, json={"error": "boom"}),
    )

    with pytest.raises(ProviderError):
        client.flight_status("BA123", DEPARTURE)


def test_polling_a_flight_increments_the_budget_for_the_current_utc_month(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    requests: list[httpx.Request] = []
    leg = _stored_flight_leg(repository, departure=NOW + timedelta(hours=5))
    assert leg.id is not None
    client = _client(settings, repository, fake_clock, _handler("flights_delayed.json", requests))
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=RecordingNotifier(),
        settings=settings,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    assert status.status == "delayed"
    assert repository.flight_calls(MONTH) == 1
    # Healthy budget: the poller reschedules on the hourly tier, 5 h before departure.
    assert repository.poller_next_due(leg.id) == NOW + timedelta(hours=1)

    poller.poll(NOW + timedelta(hours=1))

    assert repository.flight_calls(MONTH) == 2
    assert len(requests) == 2


def test_poll_degrades_to_the_coarsest_interval_when_the_budget_is_nearly_spent(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    # Remaining budget of 1 is 10% of 10, the degradation threshold.
    tight = settings.model_copy(update={"flight_monthly_budget": 10})
    _spend(repository, 9)
    requests: list[httpx.Request] = []
    leg = _stored_flight_leg(repository, departure=NOW + timedelta(hours=5))
    assert leg.id is not None
    client = _client(tight, repository, fake_clock, _handler("flights_delayed.json", requests))
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=RecordingNotifier(),
        settings=tight,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    assert status.status == "delayed"
    assert repository.flight_calls(MONTH) == 10
    # 5 h out the hourly tier would apply; degradation forces the 24 h coarsest interval.
    assert repository.poller_next_due(leg.id) == NOW + timedelta(hours=24)
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "budget" in record.getMessage().lower()
    ]
    assert warnings, "expected a budget degradation warning"


def test_poll_never_raises_and_stays_within_the_cap_when_the_budget_is_exhausted(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    tight = settings.model_copy(update={"flight_monthly_budget": 3})
    _spend(repository, 3)
    requests: list[httpx.Request] = []
    leg = _stored_flight_leg(repository, departure=NOW + timedelta(hours=5))
    assert leg.id is not None
    client = _client(tight, repository, fake_clock, _handler("flights_delayed.json", requests))
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=RecordingNotifier(),
        settings=tight,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    # An exhausted budget means "not observed", not "not found": no call, no retirement.
    assert status.status == "unknown"
    assert poller.finished is False
    assert requests == []
    assert repository.flight_calls(MONTH) == 3
    assert repository.poller_next_due(leg.id) == NOW + timedelta(hours=24)

    for offset in range(1, 5):
        assert poller.poll(NOW + timedelta(minutes=offset)).status == "unknown"

    assert requests == []
    assert repository.flight_calls(MONTH) == 3


def test_a_new_month_starts_a_fresh_flight_budget(
    settings: Settings, repository: Repository, fake_clock: FakeClock
) -> None:
    tight = settings.model_copy(update={"flight_monthly_budget": 3})
    _spend(repository, 3, month="2025-03")
    requests: list[httpx.Request] = []
    april_departure = datetime(2025, 4, 2, 10, 0, tzinfo=UTC)
    leg = _stored_flight_leg(repository, departure=april_departure)
    client = _client(tight, repository, fake_clock, _handler("flights_delayed.json", requests))
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=RecordingNotifier(),
        settings=tight,
        clock=fake_clock,
    )
    fake_clock.set(datetime(2025, 4, 1, 0, 5, tzinfo=UTC))
    poller.start()

    status = poller.poll(fake_clock.now())

    assert status.status == "delayed"
    assert len(requests) == 1
    assert repository.flight_calls("2025-04") == 1
    assert repository.flight_calls("2025-03") == 3


# --- FlightPoller.poll ------------------------------------------------------


def test_poll_forwards_the_mapped_observation_to_the_notifier_once(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_flight_leg(repository)
    client = StubAirLabsClient(
        FlightStatus(
            status="delayed",
            scheduled_departure=DEPARTURE,
            expected_departure=DELAYED_DEPARTURE,
            actual_departure=None,
            delay_minutes=25,
            gate="A12",
            landed=False,
        )
    )
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    assert status == LegStatus(
        status="delayed",
        sched_departure=DEPARTURE,
        expected_departure=DELAYED_DEPARTURE,
        actual_departure=None,
        delay_minutes=25,
        platform=None,
        gate="A12",
        observed_at=NOW,
    )
    assert client.calls == [("BA123", DEPARTURE)]
    assert notifier.calls == [(leg, status)]
    assert poller.finished is False


@pytest.mark.parametrize(
    ("flight", "expected_status"),
    [
        (
            FlightStatus(
                status="landed",
                scheduled_departure=DEPARTURE,
                expected_departure=ACTUAL_DEPARTURE,
                actual_departure=ACTUAL_DEPARTURE,
                delay_minutes=3,
                gate="A12",
                landed=True,
            ),
            "landed",
        ),
        (
            FlightStatus(
                status="departed",
                scheduled_departure=DEPARTURE,
                expected_departure=ACTUAL_DEPARTURE,
                actual_departure=ACTUAL_DEPARTURE,
                delay_minutes=3,
                gate="A12",
                landed=False,
            ),
            "departed",
        ),
        (
            FlightStatus(
                status="cancelled",
                scheduled_departure=DEPARTURE,
                expected_departure=None,
                actual_departure=None,
                delay_minutes=None,
                gate=None,
                landed=False,
            ),
            "cancelled",
        ),
    ],
)
def test_poll_notifies_once_and_finishes_on_a_terminal_flight_status(
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    flight: FlightStatus,
    expected_status: str,
) -> None:
    leg = _stored_flight_leg(repository)
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        StubAirLabsClient(flight),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    assert status.status == expected_status
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1].status == expected_status
    assert poller.finished is True
    assert repository.active_poller_leg_ids() == []


def test_poll_before_scheduled_plus_thirty_minutes_treats_a_miss_as_transient(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_flight_leg(repository)
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        StubAirLabsClient(None),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    polled_at = DEPARTURE + timedelta(minutes=10)

    status = poller.poll(polled_at)

    assert status.status == "unknown"
    assert status.delay_minutes is None
    assert status.observed_at == polled_at
    assert notifier.calls == []
    assert poller.finished is False
    assert leg.id is not None
    assert repository.active_poller_leg_ids() == [leg.id]


def test_poll_after_scheduled_plus_thirty_minutes_notifies_not_found_once_and_retires(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_flight_leg(repository)
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        StubAirLabsClient(None),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    polled_at = DEPARTURE + timedelta(minutes=31)

    status = poller.poll(polled_at)

    assert status.status == "not_found"
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1].status == "not_found"
    assert poller.finished is True
    assert repository.active_poller_leg_ids() == []

    # A second poll must not fire the notification again.
    poller.poll(polled_at + timedelta(minutes=29))
    assert len(notifier.calls) == 1


def test_poll_treats_a_provider_outage_as_unknown_and_keeps_the_leg(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_flight_leg(repository)
    assert leg.id is not None
    outage = {"down": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if outage["down"]:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json=_payload("flights_delayed.json"))

    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        _client(settings, repository, fake_clock, handler),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    polled_at = DEPARTURE + timedelta(minutes=31)

    status = poller.poll(polled_at)

    # A provider outage is not a no-match: unknown, silent, live, and retried later.
    assert status.status == "unknown"
    assert status.observed_at == polled_at
    assert notifier.calls == []
    assert poller.finished is False
    assert repository.active_poller_leg_ids() == [leg.id]

    outage["down"] = False
    recovered = poller.poll(polled_at + timedelta(minutes=5))

    assert recovered.status == "delayed"
    assert len(notifier.calls) == 1
    assert poller.finished is False
    assert repository.active_poller_leg_ids() == [leg.id]


def test_poll_never_calls_the_api_for_a_leg_without_a_flight_number(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_flight_leg(repository, flight_number=None)
    requests: list[httpx.Request] = []
    notifier = RecordingNotifier()
    client = _client(settings, repository, fake_clock, _handler("flights_on_time.json", requests))
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()

    status = poller.poll(NOW)

    # Unanswerable, not exceptional: unknown, no HTTP attempt, no call spent.
    assert status.status == "unknown"
    assert requests == []
    assert repository.flight_calls(MONTH) == 0
    assert notifier.calls == []
    assert poller.finished is False


# --- scheduler-driven cadence -------------------------------------------------


class _EmptyCalendar:
    def __init__(self, events: list[CalendarEvent] | None = None) -> None:
        self.events = events or []

    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return list(self.events)


class _FixedPollerFactory:
    def __init__(self, poller: FlightPoller) -> None:
        self.poller = poller

    def __call__(self, leg: Leg) -> FlightPoller:
        return self.poller


class _FlightPollerFactory:
    def __init__(
        self,
        client: StubAirLabsClient,
        repository: Repository,
        settings: Settings,
        clock: FakeClock,
    ) -> None:
        self.client = client
        self.repository = repository
        self.settings = settings
        self.clock = clock

    def __call__(self, leg: Leg) -> FlightPoller:
        return FlightPoller(
            leg,
            repository=self.repository,
            notifier=cast(HomeAssistantNotifier, RecordingNotifier()),
            settings=self.settings,
            clock=self.clock,
            client=self.client,
        )


def _scheduler(
    *,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    calendar: _EmptyCalendar,
    pipeline: Any,
    poller_factory: Callable[[Leg], FlightPoller],
) -> Scheduler:
    return Scheduler(
        db=repository.db,
        repository=repository,
        settings=settings,
        clock=fake_clock,
        calendar_client=calendar,
        pipeline=pipeline,
        notifier=cast(HomeAssistantNotifier, RecordingNotifier()),
        poller_factory=poller_factory,
    )


def test_scheduler_tick_reschedules_a_flight_exactly_once_per_poll(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leg = _stored_flight_leg(repository, departure=NOW + timedelta(hours=5))
    assert leg.id is not None
    client = StubAirLabsClient(
        FlightStatus(
            status="on_time",
            scheduled_departure=DEPARTURE,
            expected_departure=DEPARTURE,
            actual_departure=None,
            delay_minutes=0,
            gate="A12",
            landed=False,
        )
    )
    poller = _poller(
        leg,
        client,
        repository=repository,
        notifier=RecordingNotifier(),
        settings=settings,
        clock=fake_clock,
    )
    repository.upsert_poller(leg.id, "flight", NOW)

    calls: list[tuple[int, datetime]] = []
    original = repository.set_poller_next_due

    def recording_set_poller_next_due(leg_id: int, next_due: datetime) -> None:
        calls.append((leg_id, next_due))
        original(leg_id, next_due)

    monkeypatch.setattr(repository, "set_poller_next_due", recording_set_poller_next_due)

    scheduler = _scheduler(
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=_EmptyCalendar(),
        pipeline=_FixedPipeline(),
        poller_factory=_FixedPollerFactory(poller),
    )
    scheduler.restore()

    scheduler.tick()

    assert client.calls == [("BA123", leg.sched_departure)]
    assert calls == [(leg.id, NOW + timedelta(hours=1))]


class _FixedPipeline:
    def __init__(self, legs: list[Leg] | None = None) -> None:
        self.legs = legs or []

    def process(self, event: CalendarEvent) -> list[Leg]:
        return self.legs


class _StoringPipeline:
    def __init__(self, repository: Repository, legs: list[Leg]) -> None:
        self.repository = repository
        self.legs = legs

    def process(self, event: CalendarEvent) -> list[Leg]:
        self.repository.upsert_event(event)
        return self.repository.replace_legs(event.id, self.legs)


def test_scheduler_tick_starts_a_near_cap_flight_on_the_coarsest_interval(
    settings: Settings,
    repository: Repository,
    fake_clock: FakeClock,
) -> None:
    tight = settings.model_copy(update={"flight_monthly_budget": 10})
    _spend(repository, 9)
    stored = _stored_flight_leg(repository, departure=NOW + timedelta(hours=5))
    event = repository.get_event(stored.event_id)
    assert event is not None
    draft = replace(stored, id=None)
    client = StubAirLabsClient(
        FlightStatus(
            status="on_time",
            scheduled_departure=DEPARTURE,
            expected_departure=DEPARTURE,
            actual_departure=None,
            delay_minutes=0,
            gate="A12",
            landed=False,
        )
    )
    scheduler = _scheduler(
        repository=repository,
        settings=tight,
        fake_clock=fake_clock,
        calendar=_EmptyCalendar([event]),
        pipeline=_StoringPipeline(repository, [draft]),
        poller_factory=_FlightPollerFactory(client, repository, tight, fake_clock),
    )

    scheduler.tick()

    [leg] = repository.legs_for_event(event.id)
    assert leg.id is not None
    assert leg.id in scheduler.pollers
    # 5 h out would be the hourly tier; the near-cap budget degrades from the first check.
    assert repository.poller_next_due(leg.id) == NOW + timedelta(hours=24)
    assert client.calls == [], "the coarsest interval means no immediate poll"
