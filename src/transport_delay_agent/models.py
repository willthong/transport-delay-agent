"""Domain models. Frozen dataclasses: the shapes are contract, behaviour lives elsewhere."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

Mode = Literal["flight", "rail", "transit", "walk", "other"]
Status = Literal[
    "scheduled",
    "on_time",
    "delayed",
    "cancelled",
    "departed",
    "landed",
    "not_found",
    "unknown",
]


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    updated: datetime
    summary: str
    description: str
    location: str
    start: datetime
    end: datetime
    content_hash: str


@dataclass(frozen=True)
class LegDraft:
    """Extractor output, before resolution."""

    mode: Mode
    operator: str | None = None
    origin_name: str = ""
    dest_name: str = ""
    sched_departure: datetime | None = None
    sched_arrival: datetime | None = None
    flight_number: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlaceMatch:
    kind: Literal["station", "airport"]
    code: str
    name: str


@dataclass(frozen=True)
class Leg:
    """A stored leg row."""

    event_id: str
    mode: Mode
    operator: str | None
    origin_name: str
    origin_station_id: str | None
    origin_airport_id: str | None
    dest_name: str
    dest_station_id: str | None
    dest_airport_id: str | None
    sched_departure: datetime | None
    sched_arrival: datetime | None
    flight_number: str | None
    resolved: bool
    pollable: bool
    raw: dict[str, Any]
    id: int | None = None


@dataclass(frozen=True)
class LegStatus:
    """A poller's observation of a leg."""

    status: Status
    sched_departure: datetime | None = None
    expected_departure: datetime | None = None
    actual_departure: datetime | None = None
    delay_minutes: int | None = None
    platform: str | None = None
    gate: str | None = None
    observed_at: datetime | None = None
