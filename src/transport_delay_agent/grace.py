"""Grace / debounce machine: commit a calendar event only after it sits unmodified."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta

from .clock import Clock
from .config import Settings
from .db import Database, from_iso, to_iso
from .models import CalendarEvent
from .repository import Repository

logger = logging.getLogger(__name__)


def _row_datetime(row: sqlite3.Row, column: str) -> datetime:
    parsed = from_iso(row[column])
    if parsed is None:
        raise ValueError(f"stored pending row has an empty {column}")
    return parsed


class GraceMachine:
    def __init__(
        self,
        db: Database,
        repository: Repository,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self.db = db
        self.repository = repository
        self.settings = settings
        self.clock = clock

    def observe(self, events: Sequence[CalendarEvent], now: datetime) -> list[CalendarEvent]:
        """Upsert, apply pending/grace bookkeeping, return this tick's committed events."""
        present = {event.id for event in events}
        committed: list[CalendarEvent] = []

        for event in events:
            previous_state = self._state(event.id)
            previous = self.repository.get_event(event.id)
            self.repository.upsert_event(event)

            pending = self._pending_row(event.id)
            if pending is not None:
                edited = _row_datetime(pending, "updated") != event.updated or (
                    pending["content_hash"] != event.content_hash
                )
                if edited:
                    self._track(event, now)
            elif (
                previous_state != "committed"
                or previous is None
                or (previous.updated != event.updated)
            ):
                # New event, re-opened edit, or an event seen again after being dropped.
                self._track(event, now)

            pending = self._pending_row(event.id)
            if pending is None:
                continue

            updated = _row_datetime(pending, "updated")
            force_commit_at = _row_datetime(pending, "force_commit_at")
            grace = timedelta(seconds=self.settings.grace_seconds)
            if now >= force_commit_at or now - updated >= grace:
                self._commit(event)
                committed.append(event)
            else:
                self.repository.set_event_state(event.id, "pending")

        self._drop_absent(present)
        return committed

    def _state(self, event_id: str) -> str | None:
        row = self.db.query_one("SELECT state FROM events WHERE id = ?", (event_id,))
        return None if row is None else str(row["state"])

    def _pending_row(self, event_id: str) -> sqlite3.Row | None:
        return self.db.query_one("SELECT * FROM pending WHERE event_id = ?", (event_id,))

    def _track(self, event: CalendarEvent, now: datetime) -> None:
        force_commit_at = event.start - timedelta(seconds=self.settings.force_commit_leadtime)
        self.db.execute(
            """
            INSERT INTO pending (event_id, first_seen, updated, content_hash, force_commit_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (event_id) DO UPDATE SET
                updated = excluded.updated,
                content_hash = excluded.content_hash,
                force_commit_at = excluded.force_commit_at
            """,
            (
                event.id,
                to_iso(now),
                to_iso(event.updated),
                event.content_hash,
                to_iso(force_commit_at),
            ),
        )

    def _commit(self, event: CalendarEvent) -> None:
        self.db.execute("DELETE FROM pending WHERE event_id = ?", (event.id,))
        self.repository.set_event_state(event.id, "committed")
        logger.info(
            "grace commit event_id=%s title=%s", event.id, self.repository.event_title(event.id)
        )

    def _drop_absent(self, present: set[str]) -> None:
        for row in self.db.query("SELECT event_id FROM pending"):
            event_id = str(row["event_id"])
            if event_id in present:
                continue
            self.repository.set_event_state(event_id, "dropped")
            self.db.execute("DELETE FROM pending WHERE event_id = ?", (event_id,))
