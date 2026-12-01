"""Persistence seam: parameterised SQL over the schema in ``migrations/``. No ORM."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, cast

from .db import Database, from_iso, to_iso
from .models import CalendarEvent, Leg, Mode

_LEG_COLUMNS = (
    "id, event_id, mode, operator, origin_name, origin_station_id, origin_airport_id, "
    "dest_name, dest_station_id, dest_airport_id, sched_departure, sched_arrival, "
    "flight_number, resolved, pollable, raw"
)


def _event_from_row(row: sqlite3.Row) -> CalendarEvent:
    return CalendarEvent(
        id=row["id"],
        updated=_require_dt(row["updated"]),
        summary=row["summary"],
        description=row["description"],
        location=row["location"],
        start=_require_dt(row["start"]),
        end=_require_dt(row["end"]),
        content_hash=row["content_hash"],
    )


def _leg_from_row(row: sqlite3.Row) -> Leg:
    return Leg(
        id=row["id"],
        event_id=row["event_id"],
        mode=cast(Mode, row["mode"]),
        operator=row["operator"],
        origin_name=row["origin_name"],
        origin_station_id=row["origin_station_id"],
        origin_airport_id=row["origin_airport_id"],
        dest_name=row["dest_name"],
        dest_station_id=row["dest_station_id"],
        dest_airport_id=row["dest_airport_id"],
        sched_departure=from_iso(row["sched_departure"]),
        sched_arrival=from_iso(row["sched_arrival"]),
        flight_number=row["flight_number"],
        resolved=bool(row["resolved"]),
        pollable=bool(row["pollable"]),
        raw=json.loads(row["raw"]),
    )


def _require_dt(value: str) -> datetime:
    parsed = from_iso(value)
    if parsed is None:
        raise ValueError("stored event row has an empty timestamp column")
    return parsed


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # events
    def upsert_event(self, event: CalendarEvent) -> None:
        self.db.execute(
            """
            INSERT INTO events (id, updated, summary, description, location, start, end,
                                content_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                updated = excluded.updated,
                summary = excluded.summary,
                description = excluded.description,
                location = excluded.location,
                start = excluded.start,
                end = excluded.end,
                content_hash = excluded.content_hash
            """,
            (
                event.id,
                to_iso(event.updated),
                event.summary,
                event.description,
                event.location,
                to_iso(event.start),
                to_iso(event.end),
                event.content_hash,
            ),
        )

    def get_event(self, event_id: str) -> CalendarEvent | None:
        row = self.db.query_one("SELECT * FROM events WHERE id = ?", (event_id,))
        return None if row is None else _event_from_row(row)

    def event_title(self, event_id: str) -> str:
        row = self.db.query_one("SELECT summary FROM events WHERE id = ?", (event_id,))
        return "" if row is None else str(row["summary"])

    def set_event_state(self, event_id: str, state: str) -> None:
        self.db.execute("UPDATE events SET state = ? WHERE id = ?", (state, event_id))

    # legs
    def replace_legs(self, event_id: str, legs: Sequence[Leg]) -> list[Leg]:
        stored: list[Leg] = []
        with self.db.transaction() as connection:
            connection.execute("DELETE FROM legs WHERE event_id = ?", (event_id,))
            for leg in legs:
                cursor = connection.execute(
                    """
                    INSERT INTO legs (event_id, mode, operator, origin_name, origin_station_id,
                                      origin_airport_id, dest_name, dest_station_id,
                                      dest_airport_id, sched_departure, sched_arrival,
                                      flight_number, resolved, pollable, raw)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        leg.mode,
                        leg.operator,
                        leg.origin_name,
                        leg.origin_station_id,
                        leg.origin_airport_id,
                        leg.dest_name,
                        leg.dest_station_id,
                        leg.dest_airport_id,
                        None if leg.sched_departure is None else to_iso(leg.sched_departure),
                        None if leg.sched_arrival is None else to_iso(leg.sched_arrival),
                        leg.flight_number,
                        int(leg.resolved),
                        int(leg.pollable),
                        json.dumps(leg.raw),
                    ),
                )
                stored.append(replace(leg, id=cursor.lastrowid))
        return stored

    def legs_for_event(self, event_id: str) -> list[Leg]:
        rows = self.db.query(
            f"SELECT {_LEG_COLUMNS} FROM legs WHERE event_id = ? ORDER BY id", (event_id,)
        )
        return [_leg_from_row(row) for row in rows]

    def leg(self, leg_id: int) -> Leg | None:
        row = self.db.query_one(f"SELECT {_LEG_COLUMNS} FROM legs WHERE id = ?", (leg_id,))
        return None if row is None else _leg_from_row(row)

    def pollable_legs(self) -> list[Leg]:
        rows = self.db.query(
            f"SELECT {_LEG_COLUMNS} FROM legs WHERE pollable = 1 ORDER BY id",
        )
        return [_leg_from_row(row) for row in rows]

    # pollers
    def upsert_poller(self, leg_id: int, kind: str, next_due: datetime) -> None:
        self.db.execute(
            """
            INSERT INTO pollers (leg_id, kind, next_due, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT (leg_id) DO UPDATE SET
                kind = excluded.kind,
                next_due = excluded.next_due,
                active = 1
            """,
            (leg_id, kind, to_iso(next_due), to_iso(self.db.clock.now())),
        )

    def due_pollers(self, now: datetime) -> list[int]:
        rows = self.db.query(
            "SELECT leg_id FROM pollers WHERE active = 1 AND next_due <= ? ORDER BY leg_id",
            (to_iso(now),),
        )
        return [int(row["leg_id"]) for row in rows]

    def poller_next_due(self, leg_id: int) -> datetime | None:
        row = self.db.query_one("SELECT next_due FROM pollers WHERE leg_id = ?", (leg_id,))
        return None if row is None else from_iso(row["next_due"])

    def set_poller_next_due(self, leg_id: int, next_due: datetime) -> None:
        self.db.execute(
            "UPDATE pollers SET next_due = ? WHERE leg_id = ?", (to_iso(next_due), leg_id)
        )

    def deactivate_poller(self, leg_id: int) -> None:
        self.db.execute("UPDATE pollers SET active = 0 WHERE leg_id = ?", (leg_id,))

    def active_poller_leg_ids(self) -> list[int]:
        rows = self.db.query("SELECT leg_id FROM pollers WHERE active = 1 ORDER BY leg_id")
        return [int(row["leg_id"]) for row in rows]

    # notify state
    def get_notify_state(self, leg_id: int) -> dict[str, Any] | None:
        row = self.db.query_one(
            """
            SELECT delay_minutes, status, platform, gate, notified_at
            FROM notify_state WHERE leg_id = ?
            """,
            (leg_id,),
        )
        if row is None:
            return None
        return {
            "delay_minutes": row["delay_minutes"],
            "status": row["status"],
            "platform": row["platform"],
            "gate": row["gate"],
            "notified_at": row["notified_at"],
        }

    def set_notify_state(self, leg_id: int, state: dict[str, Any]) -> None:
        self.db.execute(
            """
            INSERT INTO notify_state (leg_id, delay_minutes, status, platform, gate, notified_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (leg_id) DO UPDATE SET
                delay_minutes = excluded.delay_minutes,
                status = excluded.status,
                platform = excluded.platform,
                gate = excluded.gate,
                notified_at = excluded.notified_at
            """,
            (
                leg_id,
                state.get("delay_minutes"),
                state.get("status"),
                state.get("platform"),
                state.get("gate"),
                state.get("notified_at"),
            ),
        )

    # flight budget
    def flight_calls(self, month: str) -> int:
        row = self.db.query_one("SELECT calls FROM flight_budget WHERE month = ?", (month,))
        return 0 if row is None else int(row["calls"])

    def increment_flight_calls(self, month: str) -> int:
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO flight_budget (month, calls) VALUES (?, 1)
                ON CONFLICT (month) DO UPDATE SET calls = calls + 1
                """,
                (month,),
            )
            row = connection.execute(
                "SELECT calls FROM flight_budget WHERE month = ?", (month,)
            ).fetchone()
        if row is None:
            raise RuntimeError(f"flight budget row vanished for month={month}")
        return int(row["calls"])
