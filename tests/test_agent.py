"""Seam: ``transport_delay_agent.agent`` — the composition root and the run loop.

``build_agent`` is where every production collaborator is chosen, so these tests assert the
graph it hands the ``Scheduler`` is the real one (database, repository, pipeline, grace,
notifier, pollers). The one end-to-end tick replaces only the network edges: Google Calendar
and the Home Assistant webhook via ``httpx.MockTransport``, LDBWS via the same transport, and
the two LLM calls via fakes. No test here touches the network.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import transport_delay_agent.agent as agent
from transport_delay_agent.calendar_client import GoogleCalendarClient
from transport_delay_agent.classifier import Classification
from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import ConfigurationError, Settings
from transport_delay_agent.db import Database
from transport_delay_agent.health import HealthServer
from transport_delay_agent.models import CalendarEvent, Leg, LegDraft, Mode
from transport_delay_agent.notifier import HomeAssistantNotifier
from transport_delay_agent.pipeline import Pipeline
from transport_delay_agent.pollers import rail as rail_module
from transport_delay_agent.pollers.flight import FlightPoller
from transport_delay_agent.pollers.rail import LdbwsClient, RailPoller
from transport_delay_agent.repository import Repository
from transport_delay_agent.resolver import Resolver
from transport_delay_agent.scheduler import Scheduler

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
# Within force_commit_leadtime of NOW, so the grace machine commits on the first tick.
DEPARTURE = datetime(2025, 3, 3, 8, 30, tzinfo=UTC)
EVENT_ID = "evt-1"


def _tuned(settings: Settings, tmp_path: Path, **overrides: Any) -> Settings:
    """The shared settings fixture, pointed at a throwaway database file."""
    return settings.model_copy(update={"db_path": str(tmp_path / "agent.db"), **overrides})


def _event(event_id: str = EVENT_ID) -> CalendarEvent:
    return CalendarEvent(
        id=event_id,
        updated=NOW - timedelta(hours=1),
        summary="Train to Leeds",
        description="Take the 08:30 from London Kings Cross to Leeds",
        location="London Kings Cross",
        start=DEPARTURE,
        end=DEPARTURE + timedelta(hours=3),
        content_hash=f"hash-{event_id}",
    )


def _leg(mode: Mode) -> Leg:
    rail = mode == "rail"
    return Leg(
        event_id=EVENT_ID,
        mode=mode,
        operator="London North Eastern Railway" if rail else "British Airways",
        origin_name="London Kings Cross" if rail else "London Heathrow Airport",
        origin_station_id="KGX" if rail else None,
        origin_airport_id=None if rail else "LHR",
        dest_name="Leeds" if rail else "Edinburgh Airport",
        dest_station_id="LDS" if rail else None,
        dest_airport_id=None if rail else "EDI",
        sched_departure=DEPARTURE,
        sched_arrival=DEPARTURE + timedelta(hours=3),
        flight_number=None if rail else "BA1234",
        resolved=True,
        pollable=True,
        raw={},
    )


class FakeClassifier:
    def classify(self, event: CalendarEvent) -> Classification:
        return Classification(is_travel=True, noul=0.93, model="jev-latest")


class FakeExtractor:
    def __init__(self, departure: datetime) -> None:
        self.departure = departure

    def extract(self, event: CalendarEvent) -> list[LegDraft]:
        return [
            LegDraft(
                mode="rail",
                operator="London North Eastern Railway",
                origin_name="London Kings Cross",
                dest_name="Leeds",
                sched_departure=self.departure,
                sched_arrival=self.departure + timedelta(hours=3),
            )
        ]


def _calendar_item() -> dict[str, Any]:
    """One Calendar v3 event payload: a rail journey departing 08:30 UTC."""
    return {
        "id": EVENT_ID,
        "updated": (NOW - timedelta(hours=1)).isoformat(),
        "summary": "Train to Leeds",
        "description": "Take the 08:30 from London Kings Cross to Leeds",
        "location": "London Kings Cross",
        "start": {"dateTime": DEPARTURE.isoformat()},
        "end": {"dateTime": (DEPARTURE + timedelta(hours=3)).isoformat()},
    }


def _ldbws_delayed_board_xml() -> str:
    """LDBWS ``GetDepBoardWithDetails``: the 08:30 KGX->LDS service running 15 minutes late."""
    return """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetDepBoardWithDetailsResponse xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/">
      <GetStationBoardResult xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/types">
        <generatedAt>2025-03-03T08:05:00+00:00</generatedAt>
        <locationName>London Kings Cross</locationName>
        <crs>KGX</crs>
        <trainServices>
          <service>
            <serviceID>gr-0830-lds</serviceID>
            <std>08:30</std>
            <etd>08:45</etd>
            <platform>4</platform>
            <operator>London North Eastern Railway</operator>
            <operatorCode>GR</operatorCode>
            <origin>
              <location>
                <locationName>London Kings Cross</locationName>
                <crs>KGX</crs>
              </location>
            </origin>
            <destination>
              <location>
                <locationName>Leeds</locationName>
                <crs>LDS</crs>
              </location>
            </destination>
          </service>
        </trainServices>
      </GetStationBoardResult>
    </GetDepBoardWithDetailsResponse>
  </soap:Body>
</soap:Envelope>
"""


def _ldbws_delayed_details_xml() -> str:
    """LDBWS ``GetServiceDetails`` for the same 15-minute-late KGX->LDS service."""
    return """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetServiceDetailsResponse xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/">
      <GetServiceDetailsResult xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/types">
        <generatedAt>2025-03-03T08:05:00+00:00</generatedAt>
        <locationName>London Kings Cross</locationName>
        <crs>KGX</crs>
        <operator>London North Eastern Railway</operator>
        <operatorCode>GR</operatorCode>
        <locations>
          <location>
            <locationName>London Kings Cross</locationName>
            <crs>KGX</crs>
            <std>08:30</std>
            <etd>08:45</etd>
            <platform>4</platform>
          </location>
          <location>
            <locationName>Leeds</locationName>
            <crs>LDS</crs>
            <sta>11:00</sta>
            <eta>11:15</eta>
          </location>
        </locations>
      </GetServiceDetailsResult>
    </GetServiceDetailsResponse>
  </soap:Body>
</soap:Envelope>
"""


class RecordingTransport:
    """One ``MockTransport`` handler for every outbound call the agent makes."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.webhook_payloads: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        if host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": "test-access-token", "expires_in": 3600}
            )
        if host == "www.googleapis.com":
            return httpx.Response(200, json={"items": [_calendar_item()]})
        if host == "lite.realtime.nationalrail.co.uk":
            xml = (
                _ldbws_delayed_board_xml()
                if b"GetDepBoardWithDetailsRequest" in request.content
                else _ldbws_delayed_details_xml()
            )
            return httpx.Response(200, text=xml)
        if host == "ha.test":
            self.webhook_payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected request to {request.url}")

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


# --- build_agent -----------------------------------------------------------


def test_build_agent_wires_real_collaborators_pollers_and_the_configured_database(
    settings: Settings,
    fake_clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path)
    recorder = RecordingTransport()
    constructed: list[tuple[Settings, Any]] = []

    def calendar_factory(
        settings_arg: Settings, clock_arg: Any, http_client: httpx.Client | None = None
    ) -> GoogleCalendarClient:
        constructed.append((settings_arg, clock_arg))
        return GoogleCalendarClient(
            settings_arg, clock_arg, http_client=http_client or recorder.client()
        )

    monkeypatch.setattr(agent, "GoogleCalendarClient", calendar_factory, raising=False)

    scheduler = agent.build_agent(tuned, clock=fake_clock)

    assert isinstance(scheduler, Scheduler)
    assert scheduler.settings == tuned
    assert scheduler.clock is fake_clock
    assert constructed == [(tuned, fake_clock)], "the real HTTP calendar client is constructed"

    assert isinstance(scheduler.pipeline, Pipeline)
    assert isinstance(scheduler.pipeline.resolver, Resolver)
    assert isinstance(scheduler.notifier, HomeAssistantNotifier)

    # settings.db_path is honoured: migrated and seeded, so a resolve works immediately.
    assert scheduler.db.path == Path(tuned.db_path)
    assert scheduler.db.query_one("SELECT version FROM schema_migrations LIMIT 1") is not None
    match = Resolver(scheduler.db).resolve("London Kings Cross", "rail")
    assert match is not None
    assert match.code == "KGX"

    scheduler.repository.upsert_event(_event())
    rail_leg, flight_leg = scheduler.repository.replace_legs(
        EVENT_ID, [_leg("rail"), _leg("flight")]
    )

    assert isinstance(scheduler.poller_factory(rail_leg), RailPoller)
    assert isinstance(scheduler.poller_factory(flight_leg), FlightPoller)


# --- run_agent -------------------------------------------------------------


def test_run_agent_migrates_seeds_starts_health_then_enters_the_tick_loop(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path, health_port=0)
    started: list[str] = []

    monkeypatch.setattr(agent, "configure_logging", lambda: None)
    monkeypatch.setattr(HealthServer, "start", lambda self: started.append("health"))
    monkeypatch.setattr(HealthServer, "stop", lambda self: None)
    monkeypatch.setattr(Scheduler, "run_forever", lambda self: started.append("run_forever"))

    agent.run_agent(tuned)

    assert started == ["health", "run_forever"]

    database = Database(tuned.db_path)
    assert database.query_one("SELECT version FROM schema_migrations LIMIT 1") is not None
    assert Resolver(database).resolve("Leeds", "rail") is not None


def test_run_agent_propagates_a_configuration_error_as_a_startup_failure(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path, health_port=0)
    started: list[str] = []

    monkeypatch.setattr(agent, "configure_logging", lambda: None)
    monkeypatch.setattr(HealthServer, "start", lambda self: started.append("health"))
    monkeypatch.setattr(HealthServer, "stop", lambda self: None)
    monkeypatch.setattr(Scheduler, "run_forever", lambda self: started.append("run_forever"))

    def failing_build(settings_arg: Settings, clock: Any = None) -> Scheduler:
        raise ConfigurationError("missing or invalid: OPENROUTER_API_KEY")

    monkeypatch.setattr(agent, "build_agent", failing_build)

    with pytest.raises(ConfigurationError, match="OPENROUTER_API_KEY"):
        agent.run_agent(tuned)

    assert started == [], "a failed startup never serves health or enters the tick loop"


# --- one end-to-end tick ---------------------------------------------------


def test_a_calendar_event_becomes_a_polled_delayed_leg_with_one_webhook_and_a_reschedule(
    settings: Settings,
    fake_clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path, health_port=0)
    recorder = RecordingTransport()
    http_client = recorder.client()

    def calendar_factory(
        settings_arg: Settings, clock_arg: Any, http_client_arg: httpx.Client | None = None
    ) -> GoogleCalendarClient:
        return GoogleCalendarClient(settings_arg, clock_arg, http_client=http_client)

    def notifier_factory(
        settings_arg: Settings,
        repository_arg: Any,
        clock_arg: Any,
        http_client_arg: httpx.Client | None = None,
    ) -> HomeAssistantNotifier:
        return HomeAssistantNotifier(
            settings_arg, repository_arg, clock_arg, http_client=http_client
        )

    def ldbws_factory(
        settings_arg: Settings, http_client_arg: httpx.Client | None = None
    ) -> LdbwsClient:
        return LdbwsClient(settings_arg, http_client=http_client)

    monkeypatch.setattr(agent, "GoogleCalendarClient", calendar_factory, raising=False)
    monkeypatch.setattr(agent, "HomeAssistantNotifier", notifier_factory, raising=False)
    monkeypatch.setattr(agent, "JevClassifier", lambda settings: FakeClassifier(), raising=False)
    monkeypatch.setattr(
        agent,
        "DeepSeekExtractor",
        lambda settings, clock: FakeExtractor(DEPARTURE),
        raising=False,
    )
    monkeypatch.setattr(rail_module, "LdbwsClient", ldbws_factory)

    scheduler = agent.build_agent(tuned, clock=fake_clock)

    # First tick: calendar -> grace force-commit -> classify/extract (fakes) -> real resolver
    # -> pollable rail leg -> rail poller started.
    scheduler.tick()

    [leg] = scheduler.repository.legs_for_event(EVENT_ID)
    assert leg.pollable is True
    assert (leg.origin_station_id, leg.dest_station_id) == ("KGX", "LDS")
    assert leg.id is not None
    poller = scheduler.pollers[leg.id]
    assert isinstance(poller, RailPoller)

    next_due = scheduler.repository.poller_next_due(leg.id)
    assert next_due is not None
    assert next_due > fake_clock.now(), "the poller scheduled its first check, not polled it"

    # Second tick past next_due: LDBWS reports a 15-minute delay, the webhook fires once,
    # and the poller moves its own next_due forward.
    fake_clock.set(next_due + timedelta(seconds=1))
    scheduler.tick()

    assert len(recorder.webhook_payloads) == 1
    payload = recorder.webhook_payloads[0]
    assert payload["status"] == "delayed"
    assert payload["delay_minutes"] == 15
    assert payload["title"] == "Train to Leeds"

    polled_at = fake_clock.now()
    rescheduled = scheduler.repository.poller_next_due(leg.id)
    assert rescheduled is not None
    assert rescheduled > polled_at

    # Third tick inside the cadence: no poll, no second webhook, no reschedule.
    fake_clock.advance(1)
    scheduler.tick()

    assert len(recorder.webhook_payloads) == 1
    assert scheduler.repository.poller_next_due(leg.id) == rescheduled
    assert isinstance(scheduler.pollers.get(leg.id), RailPoller)


def test_build_agent_restores_live_pollers_for_active_legs(
    settings: Settings, fake_clock: FakeClock, tmp_path: Path
) -> None:
    tuned = _tuned(settings, tmp_path)
    database = Database(tuned.db_path, clock=fake_clock)
    database.migrate()
    repository = Repository(database)
    repository.upsert_event(_event())
    [leg] = repository.replace_legs(EVENT_ID, [_leg("rail")])
    assert leg.id is not None
    persisted_next_due = fake_clock.now() - timedelta(minutes=5)
    repository.upsert_poller(leg.id, "rail", persisted_next_due)

    scheduler = agent.build_agent(tuned, clock=fake_clock)

    assert set(scheduler.pollers) == {leg.id}
    assert [poller.leg.id for poller in scheduler.due_pollers(fake_clock.now())] == [leg.id]
    assert scheduler.repository.poller_next_due(leg.id) == persisted_next_due


def test_run_agent_stops_health_and_closes_the_database_when_the_loop_is_interrupted(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path, health_port=0)
    events: list[str] = []

    monkeypatch.setattr(agent, "configure_logging", lambda: None)
    monkeypatch.setattr(HealthServer, "start", lambda self: events.append("health.start"))
    monkeypatch.setattr(HealthServer, "stop", lambda self: events.append("health.stop"))

    original_close = Database.close

    def close(self: Database) -> None:
        events.append("db.close")
        original_close(self)

    monkeypatch.setattr(Database, "close", close)

    def interrupted(self: Scheduler) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(Scheduler, "run_forever", interrupted)

    agent.run_agent(tuned)  # a KeyboardInterrupt is a clean shutdown, not a crash

    assert events == ["health.start", "health.stop", "db.close"]


# --- startup logging and the flight budget switch --------------------------


def test_run_agent_configures_logging_before_serving_health_or_ticking(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuned = _tuned(settings, tmp_path, health_port=0)
    events: list[str] = []

    monkeypatch.setattr(agent, "configure_logging", lambda: events.append("configure_logging"))
    monkeypatch.setattr(HealthServer, "start", lambda self: events.append("health"))
    monkeypatch.setattr(HealthServer, "stop", lambda self: None)
    monkeypatch.setattr(Scheduler, "run_forever", lambda self: events.append("run_forever"))

    agent.run_agent(tuned)

    assert events == ["configure_logging", "health", "run_forever"]


def test_build_agent_warns_at_startup_when_the_flight_budget_is_zero(
    settings: Settings,
    fake_clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tuned = _tuned(settings, tmp_path, flight_monthly_budget=0)

    with caplog.at_level(logging.WARNING, logger="transport_delay_agent.agent"):
        agent.build_agent(tuned, clock=fake_clock)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "transport_delay_agent.agent" and record.levelno >= logging.WARNING
    ]
    assert any("flight_monthly_budget=0" in message for message in warnings)
    assert any("flight legs will not be watched" in message for message in warnings)


def test_build_agent_is_silent_about_the_flight_budget_when_some_calls_are_allowed(
    settings: Settings,
    fake_clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tuned = _tuned(settings, tmp_path)

    with caplog.at_level(logging.WARNING, logger="transport_delay_agent.agent"):
        agent.build_agent(tuned, clock=fake_clock)

    assert not [
        record
        for record in caplog.records
        if record.name == "transport_delay_agent.agent" and "budget" in record.getMessage()
    ]
