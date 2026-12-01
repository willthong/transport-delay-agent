"""Seam: ``GraceMachine.observe`` — the 10-minute debounce over a real migrated database."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import Settings
from transport_delay_agent.db import Database
from transport_delay_agent.grace import GraceMachine
from transport_delay_agent.models import CalendarEvent
from transport_delay_agent.repository import Repository

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
GRACE = timedelta(seconds=600)
FORCE_COMMIT_LEADTIME = timedelta(seconds=3600)


def _event(event_id: str = "evt-1", **overrides: object) -> CalendarEvent:
    """An event starting two days out, so force-commit only fires when a test asks for it."""
    start = NOW + timedelta(days=2)
    fields: dict[str, object] = {
        "id": event_id,
        "updated": NOW,
        "summary": "Train to Leeds",
        "description": "Take the 07:30 to Leeds",
        "location": "King's Cross",
        "start": start,
        "end": start + timedelta(hours=3),
        "content_hash": "hash-v1",
    }
    fields.update(overrides)
    return CalendarEvent(**fields)  # type: ignore[arg-type]


def _machine(
    db: Database, repository: Repository, settings: Settings, clock: FakeClock
) -> GraceMachine:
    tuned = settings.model_copy(update={"grace_seconds": 600, "force_commit_leadtime": 3600})
    return GraceMachine(db, repository, tuned, clock)


def test_event_commits_only_after_sitting_unmodified_for_the_grace_period(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    event = _event(updated=NOW)

    assert machine.observe([event], NOW) == []
    assert machine.observe([event], NOW + GRACE - timedelta(seconds=1)) == []
    assert machine.observe([event], NOW + GRACE) == [event]
    assert machine.observe([event], NOW + 2 * GRACE) == []


def test_first_seen_event_older_than_grace_commits_on_that_first_poll(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    event = _event(updated=NOW - timedelta(minutes=20))

    assert machine.observe([event], NOW) == [event]


def test_edit_while_pending_resets_the_grace_timer(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    original = _event(updated=NOW)
    assert machine.observe([original], NOW) == []

    edited = replace(
        original,
        updated=NOW + timedelta(seconds=300),
        summary="Train to Leeds (edited)",
        content_hash="hash-v2",
    )
    assert machine.observe([edited], NOW + timedelta(seconds=300)) == []

    # The original first_seen + grace deadline arrives, but the edit moved the timer on.
    assert machine.observe([edited], NOW + GRACE) == []
    assert machine.observe([edited], NOW + timedelta(seconds=899)) == []
    assert machine.observe([edited], NOW + timedelta(seconds=900)) == [edited]


def test_start_within_force_commit_leadtime_commits_immediately_despite_grace(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)

    far = _event(event_id="evt-far", updated=NOW, start=NOW + timedelta(days=2))
    near_start = NOW + FORCE_COMMIT_LEADTIME - timedelta(minutes=30)
    near = _event(
        event_id="evt-near",
        updated=NOW,
        start=near_start,
        end=near_start + timedelta(hours=3),
    )

    assert machine.observe([far, near], NOW) == [near]


def test_event_removed_before_commit_loses_its_pending_row_and_is_never_committed(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    event = _event(updated=NOW)
    assert machine.observe([event], NOW) == []

    pending_sql = "SELECT event_id FROM pending WHERE event_id = ?"
    assert db.query_one(pending_sql, (event.id,)) is not None

    assert machine.observe([], NOW + timedelta(seconds=60)) == []
    assert db.query_one(pending_sql, (event.id,)) is None

    assert machine.observe([], NOW + GRACE) == []
    assert db.query_one(pending_sql, (event.id,)) is None


def test_post_commit_edit_is_returned_again_after_a_fresh_grace_period(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    original = _event(updated=NOW - timedelta(minutes=20))
    assert machine.observe([original], NOW) == [original]

    edited = replace(
        original,
        updated=NOW + timedelta(minutes=5),
        summary="Train to Leeds (rescheduled)",
        content_hash="hash-v2",
    )
    assert machine.observe([edited], NOW + timedelta(minutes=5)) == []

    pending_row = db.query_one("SELECT content_hash FROM pending WHERE event_id = ?", (edited.id,))
    assert pending_row is not None
    assert pending_row["content_hash"] == "hash-v2"

    assert machine.observe([edited], NOW + timedelta(minutes=14, seconds=59)) == []
    assert machine.observe([edited], NOW + timedelta(minutes=15)) == [edited]


def test_first_seen_stays_stable_for_the_life_of_the_pending_episode(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    machine = _machine(db, repository, settings, fake_clock)
    original = _event(updated=NOW)
    assert machine.observe([original], NOW) == []

    first_seen = db.query_one("SELECT first_seen FROM pending WHERE event_id = ?", (original.id,))
    assert first_seen is not None

    edited = replace(
        original,
        updated=NOW + timedelta(seconds=300),
        summary="Train to Leeds (edited)",
        content_hash="hash-v2",
    )
    assert machine.observe([edited], NOW + timedelta(seconds=300)) == []

    after_edit = db.query_one("SELECT first_seen FROM pending WHERE event_id = ?", (original.id,))
    assert after_edit is not None
    assert after_edit["first_seen"] == first_seen["first_seen"]
