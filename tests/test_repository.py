"""Seam: ``Repository`` round-trips for events, legs, notify state and the flight budget."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from transport_delay_agent.models import CalendarEvent, Leg
from transport_delay_agent.repository import Repository

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
DEPARTURE = datetime(2025, 3, 4, 7, 30, tzinfo=UTC)
ARRIVAL = datetime(2025, 3, 4, 9, 45, tzinfo=UTC)


def _event(event_id: str = "evt-1", **overrides: object) -> CalendarEvent:
    fields: dict[str, object] = {
        "id": event_id,
        "updated": NOW,
        "summary": "Train to Leeds",
        "description": "Take the 07:30 to Leeds",
        "location": "King's Cross",
        "start": datetime(2025, 3, 4, 7, 0, tzinfo=UTC),
        "end": datetime(2025, 3, 4, 10, 0, tzinfo=UTC),
        "content_hash": "abc123",
    }
    fields.update(overrides)
    return CalendarEvent(**fields)  # type: ignore[arg-type]


def _leg(**overrides: object) -> Leg:
    fields: dict[str, object] = {
        "event_id": "evt-1",
        "mode": "rail",
        "operator": "LNER",
        "origin_name": "King's Cross",
        "origin_station_id": "KGX",
        "origin_airport_id": None,
        "dest_name": "Leeds",
        "dest_station_id": "LDS",
        "dest_airport_id": None,
        "sched_departure": DEPARTURE,
        "sched_arrival": ARRIVAL,
        "flight_number": None,
        "resolved": True,
        "pollable": True,
        "raw": {"source": "calendar", "confidence": 0.92, "legs": [1, 2]},
        "id": None,
    }
    fields.update(overrides)
    return Leg(**fields)  # type: ignore[arg-type]


def test_replace_legs_round_trips_every_leg_field(repository: Repository) -> None:
    repository.upsert_event(_event())
    rail = _leg()

    [stored] = repository.replace_legs("evt-1", [rail])

    assert stored.id is not None
    expected = replace(rail, id=stored.id)
    assert stored == expected

    fetched = repository.leg(stored.id)
    assert fetched is not None
    assert fetched.event_id == "evt-1"
    assert fetched.mode == "rail"
    assert fetched.operator == "LNER"
    assert fetched.origin_name == "King's Cross"
    assert fetched.origin_station_id == "KGX"
    assert fetched.origin_airport_id is None
    assert fetched.dest_name == "Leeds"
    assert fetched.dest_station_id == "LDS"
    assert fetched.dest_airport_id is None
    assert fetched.sched_departure == DEPARTURE
    assert fetched.sched_departure is not None
    assert fetched.sched_departure.tzinfo is not None
    assert fetched.sched_departure.utcoffset() == timedelta(0)
    assert fetched.sched_arrival == ARRIVAL
    assert fetched.flight_number is None
    assert fetched.resolved is True
    assert fetched.pollable is True
    assert fetched.raw == {"source": "calendar", "confidence": 0.92, "legs": [1, 2]}
    assert fetched == expected

    assert repository.legs_for_event("evt-1") == [expected]


def test_pollable_legs_returns_only_pollable_legs(repository: Repository) -> None:
    repository.upsert_event(_event())
    candidates = [
        _leg(raw={}),
        _leg(origin_station_id=None, resolved=False, pollable=False, raw={}),
        _leg(
            mode="walk",
            operator=None,
            origin_station_id=None,
            dest_station_id=None,
            sched_departure=None,
            sched_arrival=None,
            pollable=False,
            raw={},
        ),
    ]

    [pollable, _, _] = repository.replace_legs("evt-1", candidates)
    stored_legs = repository.pollable_legs()

    assert [leg.id for leg in stored_legs] == [pollable.id]


def test_upsert_event_then_get_event_round_trips(repository: Repository) -> None:
    event = _event()

    repository.upsert_event(event)

    assert repository.get_event("evt-1") == event
    assert repository.get_event("missing") is None

    edited = _event(
        summary="Train to York",
        content_hash="def456",
        updated=NOW + timedelta(minutes=5),
    )
    repository.upsert_event(edited)

    assert repository.get_event("evt-1") == edited


def test_notify_state_round_trips(repository: Repository) -> None:
    repository.upsert_event(_event())
    [leg] = repository.replace_legs("evt-1", [_leg()])
    assert leg.id is not None
    assert repository.get_notify_state(leg.id) is None
    state = {
        "delay_minutes": 7,
        "status": "delayed",
        "platform": "4",
        "gate": None,
        "notified_at": "2025-03-04T08:05:00+00:00",
    }

    repository.set_notify_state(leg.id, state)

    assert repository.get_notify_state(leg.id) == state


def test_flight_budget_counter_round_trips(repository: Repository) -> None:
    assert repository.flight_calls("2025-03") == 0

    assert repository.increment_flight_calls("2025-03") == 1
    assert repository.increment_flight_calls("2025-03") == 2

    assert repository.flight_calls("2025-03") == 2
    assert repository.flight_calls("2025-04") == 0
