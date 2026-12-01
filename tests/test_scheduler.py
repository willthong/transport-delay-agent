"""Seam: ``Scheduler`` — due selection, the single tick loop, and poller lifecycle.

The calendar double returns events that are already committed (production owns that through the
grace machine), so ``tick`` feeds them straight to the ``Pipeline``. The ``pollers`` table is
arranged with SQL because the scheduler's own ``next_due`` mirror is what the test observes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import Settings
from transport_delay_agent.db import Database, to_iso
from transport_delay_agent.models import CalendarEvent, Leg, LegStatus, Mode
from transport_delay_agent.pollers.base import TravelPoller
from transport_delay_agent.repository import Repository
from transport_delay_agent.scheduler import Scheduler

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)


def _event(event_id: str = "evt-1", start: datetime | None = None) -> CalendarEvent:
    departure = start or NOW + timedelta(hours=2)
    return CalendarEvent(
        id=event_id,
        updated=NOW,
        summary="Train to Leeds",
        description="Take the 10:00 to Leeds",
        location="London Kings Cross",
        start=departure,
        end=departure + timedelta(hours=3),
        content_hash=f"hash-{event_id}",
    )


def _leg(
    event_id: str,
    *,
    mode: Mode = "rail",
    pollable: bool = True,
    departure: datetime | None = None,
) -> Leg:
    rail = mode == "rail"
    return Leg(
        event_id=event_id,
        mode=mode,
        operator="LNER" if rail else None,
        origin_name="London Kings Cross",
        origin_station_id="KGX" if rail else None,
        origin_airport_id=None,
        dest_name="Leeds",
        dest_station_id="LDS" if rail else None,
        dest_airport_id=None,
        sched_departure=departure,
        sched_arrival=None,
        flight_number=None,
        resolved=True,
        pollable=pollable,
        raw={},
    )


def _store(repository: Repository, event: CalendarEvent, legs: list[Leg]) -> list[Leg]:
    repository.upsert_event(event)
    return repository.replace_legs(event.id, legs)


def _persisted(repository: Repository, leg_id: int, next_due: datetime) -> None:
    """Arrange a persisted poller row: the ``pollers`` mirror the scheduler reads."""
    repository.db.execute(
        """
        INSERT INTO pollers (leg_id, kind, next_due, active, created_at)
        VALUES (?, ?, ?, 1, ?)
        ON CONFLICT (leg_id) DO UPDATE SET next_due = excluded.next_due, active = 1
        """,
        (leg_id, "rail", to_iso(next_due), to_iso(NOW)),
    )


class FakePoller(TravelPoller):
    """A poller double: records its lifecycle in a shared log the test asserts on."""

    def __init__(
        self,
        leg: Leg,
        log: list[tuple[str, int | None]],
        *,
        error: Exception | None = None,
        finish_on_poll: bool = False,
        repository: Repository | None = None,
    ) -> None:
        self.leg = leg
        self._log = log
        self._error = error
        self._finish_on_poll = finish_on_poll
        self._repository = repository
        self._finished = False
        self.starts = 0
        self.polls = 0
        self.terminations = 0
        self.reschedules: list[datetime] = []

    @property
    def finished(self) -> bool:
        return self._finished

    def start(self) -> None:
        self.starts += 1
        self._log.append(("start", self.leg.id))
        if self._repository is not None and self.leg.id is not None:
            self._repository.upsert_poller(
                self.leg.id,
                self.kind,
                self._repository.db.clock.now() + timedelta(hours=1),
            )

    def poll(self, now: datetime) -> LegStatus:
        self.polls += 1
        self._log.append(("poll", self.leg.id))
        if self._error is not None:
            raise self._error
        if self._finish_on_poll:
            self._finished = True
        return LegStatus(
            status="on_time", sched_departure=self.leg.sched_departure, observed_at=now
        )

    def reschedule(self, now: datetime) -> None:
        self.reschedules.append(now)
        if self._repository is not None and self.leg.id is not None:
            self._repository.set_poller_next_due(self.leg.id, now + timedelta(hours=1))

    def terminate(self) -> None:
        self.terminations += 1
        self._finished = True
        self._log.append(("terminate", self.leg.id))


class FakeCalendar:
    def __init__(self, events: list[CalendarEvent]) -> None:
        self.events = events
        self.windows: list[tuple[datetime, datetime]] = []

    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        self.windows.append((start, end))
        return list(self.events)


class FakePipeline:
    """Pipeline double: stores the legs each event should produce, then returns them."""

    def __init__(
        self,
        repository: Repository,
        legs_by_event: dict[str, list[Leg]],
        fail_on: set[str] | None = None,
    ) -> None:
        self.repository = repository
        self.legs_by_event = legs_by_event
        self.fail_on = fail_on or set()
        self.processed: list[str] = []

    def process(self, event: CalendarEvent) -> list[Leg]:
        self.processed.append(event.id)
        if event.id in self.fail_on:
            raise RuntimeError(f"pipeline failed for {event.id}")
        legs = self.legs_by_event.get(event.id, [])
        if not legs:
            return []
        self.repository.upsert_event(event)
        return self.repository.replace_legs(event.id, legs)


class FakeNotifier:
    def __init__(self) -> None:
        self.observed: list[tuple[int | None, str]] = []

    def observe(self, leg: Leg, status: LegStatus) -> bool:
        self.observed.append((leg.id, status.status))
        return False


class FakePollerFactory:
    def __init__(
        self, log: list[tuple[str, int | None]], repository: Repository | None = None
    ) -> None:
        self._log = log
        self._repository = repository
        self.created: list[int | None] = []

    def __call__(self, leg: Leg) -> TravelPoller:
        self.created.append(leg.id)
        return FakePoller(leg, self._log, repository=self._repository)


def _scheduler(
    *,
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    calendar: FakeCalendar,
    pipeline: FakePipeline,
    log: list[tuple[str, int | None]],
    factory: Callable[[Leg], TravelPoller] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Scheduler:
    return Scheduler(
        db=db,
        repository=repository,
        settings=settings,
        clock=fake_clock,
        calendar_client=calendar,
        pipeline=pipeline,
        notifier=FakeNotifier(),
        poller_factory=factory or FakePollerFactory(log),
        sleep=sleep,
    )


def test_due_pollers_returns_pollers_whose_next_due_has_arrived_in_leg_id_order(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    event = _event()
    first, second, third = _store(repository, event, [_leg(event.id) for _ in range(3)])
    log: list[tuple[str, int | None]] = []
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([]),
        pipeline=FakePipeline(repository, {}),
        log=log,
    )
    assert first.id is not None
    assert second.id is not None
    assert third.id is not None
    scheduler.pollers = {
        first.id: FakePoller(first, log),
        second.id: FakePoller(second, log),
        third.id: FakePoller(third, log),
    }
    _persisted(repository, second.id, NOW - timedelta(minutes=1))
    _persisted(repository, third.id, NOW)
    _persisted(repository, first.id, NOW + timedelta(minutes=1))

    due = scheduler.due_pollers(NOW)

    assert [poller.leg.id for poller in due] == [second.id, third.id]


def test_first_tick_polls_the_calendar_processes_events_and_starts_a_poller_per_pollable_leg(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    event = _event(start=NOW + timedelta(hours=2))
    rail = _leg(event.id, mode="rail", pollable=True, departure=NOW + timedelta(hours=2))
    walk = _leg(event.id, mode="walk", pollable=False, departure=None)
    log: list[tuple[str, int | None]] = []
    calendar = FakeCalendar([event])
    pipeline = FakePipeline(repository, {event.id: [rail, walk]})
    factory = FakePollerFactory(log, repository)
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=pipeline,
        log=log,
        factory=factory,
    )

    scheduler.tick()

    assert calendar.windows == [(NOW, NOW + timedelta(days=settings.lookahead_days))]
    assert pipeline.processed == [event.id]
    stored_rail, _stored_walk = repository.legs_for_event(event.id)
    assert stored_rail.pollable is True
    assert factory.created == [stored_rail.id]
    assert scheduler.pollers.keys() == {stored_rail.id}
    assert scheduler.pollers[stored_rail.id].starts == 1
    assert ("start", stored_rail.id) in log


def test_next_calendar_due_starts_due_and_moves_forward_after_the_poll(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    log: list[tuple[str, int | None]] = []
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([]),
        pipeline=FakePipeline(repository, {}),
        log=log,
    )

    assert scheduler.next_calendar_due() <= fake_clock.now()

    scheduler.tick()

    assert scheduler.next_calendar_due() == NOW + timedelta(seconds=settings.calendar_poll_interval)


def test_tick_before_the_calendar_interval_fires_only_due_pollers_in_leg_id_order(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    event = _event()
    first, second, third = _store(repository, event, [_leg(event.id) for _ in range(3)])
    assert first.id is not None
    assert second.id is not None
    assert third.id is not None
    log: list[tuple[str, int | None]] = []
    calendar = FakeCalendar([])
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=FakePipeline(repository, {}),
        log=log,
    )
    scheduler.tick()
    assert len(calendar.windows) == 1

    scheduler.pollers = {
        first.id: FakePoller(first, log),
        second.id: FakePoller(second, log),
        third.id: FakePoller(third, log),
    }
    _persisted(repository, third.id, NOW - timedelta(minutes=2))
    _persisted(repository, second.id, NOW - timedelta(seconds=1))
    _persisted(repository, first.id, NOW + timedelta(hours=1))
    log.clear()
    fake_clock.advance(settings.tick_seconds)

    scheduler.tick()

    assert len(calendar.windows) == 1, "calendar interval has not elapsed yet"
    assert log == [("poll", second.id), ("poll", third.id)]


def test_finished_poller_is_terminated_and_removed_from_the_live_pollers(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    event = _event()
    finished_leg, running_leg = _store(repository, event, [_leg(event.id), _leg(event.id)])
    assert finished_leg.id is not None
    assert running_leg.id is not None
    log: list[tuple[str, int | None]] = []
    finisher = FakePoller(finished_leg, log, finish_on_poll=True)
    runner = FakePoller(running_leg, log)
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([]),
        pipeline=FakePipeline(repository, {}),
        log=log,
    )
    scheduler.pollers = {finished_leg.id: finisher, running_leg.id: runner}
    _persisted(repository, finished_leg.id, NOW)
    _persisted(repository, running_leg.id, NOW)

    scheduler.tick()

    assert finisher.polls == 1
    assert finisher.terminations == 1
    assert finished_leg.id not in scheduler.pollers
    assert runner.polls == 1
    assert running_leg.id in scheduler.pollers


def test_calendar_is_polled_again_once_the_interval_elapses(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    log: list[tuple[str, int | None]] = []
    calendar = FakeCalendar([])
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=FakePipeline(repository, {}),
        log=log,
    )

    scheduler.tick()
    fake_clock.advance(settings.calendar_poll_interval - 1)
    scheduler.tick()
    assert len(calendar.windows) == 1

    fake_clock.advance(1)
    scheduler.tick()
    assert len(calendar.windows) == 2


def test_a_failing_poller_is_logged_rescheduled_and_does_not_stop_the_others(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    event = _event()
    broken_leg, healthy_leg = _store(repository, event, [_leg(event.id), _leg(event.id)])
    assert broken_leg.id is not None
    assert healthy_leg.id is not None
    log: list[tuple[str, int | None]] = []
    broken = FakePoller(broken_leg, log, error=RuntimeError("ldbws timeout"), repository=repository)
    healthy = FakePoller(healthy_leg, log, repository=repository)
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([]),
        pipeline=FakePipeline(repository, {}),
        log=log,
    )
    scheduler.pollers = {broken_leg.id: broken, healthy_leg.id: healthy}
    _persisted(repository, broken_leg.id, NOW)
    _persisted(repository, healthy_leg.id, NOW)

    with caplog.at_level(logging.INFO, logger="transport_delay_agent.scheduler"):
        scheduler.tick()

    assert broken.polls == 1
    assert healthy.polls == 1, "a failing poller must not stop the rest of the tick"
    assert [record for record in caplog.records if record.name == "transport_delay_agent.scheduler"]

    # Rescheduled rather than retired: the next tick does not hammer it again.
    log.clear()
    fake_clock.advance(settings.tick_seconds)
    scheduler.tick()

    assert broken.polls == 1
    assert broken.leg.id in scheduler.pollers
    assert log == []

    # The failed poll was rescheduled through the poller's own cadence seam.
    assert broken.reschedules == [NOW]
    assert healthy.reschedules == [NOW]


def test_restore_rebuilds_live_pollers_from_the_pollers_table_without_overwriting_next_due(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
) -> None:
    event = _event(start=NOW + timedelta(hours=2))
    calendar = FakeCalendar([event])
    pipeline = FakePipeline(
        repository, {event.id: [_leg(event.id, departure=NOW + timedelta(hours=2))]}
    )
    log: list[tuple[str, int | None]] = []
    first = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=pipeline,
        log=log,
        factory=FakePollerFactory(log, repository),
    )
    first.tick()
    [stored] = repository.legs_for_event(event.id)
    assert stored.id is not None
    assert stored.id in first.pollers

    persisted_next_due = NOW - timedelta(minutes=5)
    _persisted(repository, stored.id, persisted_next_due)

    reopened = Database(db.path, clock=fake_clock)
    reopened_repository = Repository(reopened)
    factory = FakePollerFactory(log)
    restored = _scheduler(
        db=reopened,
        repository=reopened_repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([]),
        pipeline=FakePipeline(reopened_repository, {}),
        log=log,
        factory=factory,
    )

    count = restored.restore()

    assert count == 1
    assert set(restored.pollers) == {stored.id}
    assert factory.created == [stored.id]
    assert [poller.leg.id for poller in restored.due_pollers(NOW)] == [stored.id]
    assert reopened_repository.poller_next_due(stored.id) == persisted_next_due
    assert restored.pollers[stored.id].starts == 0, "restore must not call start()"


def test_calendar_poll_isolates_a_failing_event_and_still_processes_the_rest(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = _event("evt-first")
    broken = _event("evt-broken")
    last = _event("evt-last")
    log: list[tuple[str, int | None]] = []
    pipeline = FakePipeline(
        repository,
        {
            first.id: [_leg(first.id)],
            broken.id: [_leg(broken.id)],
            last.id: [_leg(last.id)],
        },
        fail_on={broken.id},
    )
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([first, broken, last]),
        pipeline=pipeline,
        log=log,
        factory=FakePollerFactory(log, repository),
    )

    with caplog.at_level(logging.ERROR, logger="transport_delay_agent.scheduler"):
        scheduler.tick()

    assert pipeline.processed == [first.id, broken.id, last.id]
    [first_leg] = repository.legs_for_event(first.id)
    [last_leg] = repository.legs_for_event(last.id)
    assert set(scheduler.pollers) == {first_leg.id, last_leg.id}
    assert repository.legs_for_event(broken.id) == []
    messages = [record.getMessage() for record in caplog.records]
    assert any("evt-broken" in message for message in messages)
    assert any("RuntimeError" in message for message in messages)


def test_calendar_poll_isolates_a_failing_poller_start_and_still_starts_the_rest(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    event = _event()
    log: list[tuple[str, int | None]] = []
    pipeline = FakePipeline(repository, {event.id: [_leg(event.id), _leg(event.id)]})

    class FlakyFactory:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, leg: Leg) -> TravelPoller:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("client construction failed")
            return FakePoller(leg, log, repository=repository)

    factory = FlakyFactory()
    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FakeCalendar([event]),
        pipeline=pipeline,
        log=log,
        factory=factory,
    )

    with caplog.at_level(logging.ERROR, logger="transport_delay_agent.scheduler"):
        scheduler.tick()

    [failed_leg, started_leg] = repository.legs_for_event(event.id)
    assert factory.calls == 2
    assert set(scheduler.pollers) == {started_leg.id}
    assert failed_leg.id not in scheduler.pollers
    assert any("poller start failed" in record.getMessage() for record in caplog.records)


def test_tick_reconciles_pollers_after_a_post_commit_leg_replacement(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
) -> None:
    edited = _event("evt-edited")
    untouched = _event("evt-untouched")
    log: list[tuple[str, int | None]] = []
    calendar = FakeCalendar([edited, untouched])
    pipeline = FakePipeline(
        repository,
        {edited.id: [_leg(edited.id)], untouched.id: [_leg(untouched.id)]},
    )

    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=pipeline,
        log=log,
        factory=FakePollerFactory(log, repository),
    )
    scheduler.tick()
    [stale_leg] = repository.legs_for_event(edited.id)
    [untouched_leg] = repository.legs_for_event(untouched.id)
    assert stale_leg.id is not None
    assert untouched_leg.id is not None
    stale_poller = scheduler.pollers[stale_leg.id]
    assert isinstance(stale_poller, FakePoller)

    # Post-commit edit: the event's legs are replaced, cascading away the poller row.
    [replacement] = repository.replace_legs(edited.id, [_leg(edited.id)])
    assert replacement.id != stale_leg.id

    pipeline.legs_by_event[edited.id] = [_leg(edited.id)]
    calendar.events = [edited]
    fake_clock.advance(settings.calendar_poll_interval)
    log.clear()

    scheduler.tick()

    assert stale_poller.terminations == 1
    assert stale_leg.id not in scheduler.pollers
    [new_leg] = repository.legs_for_event(edited.id)
    assert new_leg.id is not None
    assert new_leg.id in scheduler.pollers
    assert untouched_leg.id in scheduler.pollers


class FailingCalendar(FakeCalendar):
    """A calendar double whose fetch always raises, for the failure-logging contract."""

    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self.error = error

    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        self.windows.append((start, end))
        raise self.error


def test_calendar_poll_failure_logs_the_failure_class_and_still_reschedules(
    db: Database,
    repository: Repository,
    settings: Settings,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class CalendarUnavailable(RuntimeError):
        pass

    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=FailingCalendar(CalendarUnavailable("refresh token rejected")),
        pipeline=FakePipeline(repository, {}),
        log=[],
    )

    with caplog.at_level(logging.ERROR, logger="transport_delay_agent.scheduler"):
        scheduler.tick()

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "transport_delay_agent.scheduler"
    ]
    assert any("calendar poll failed" in message for message in messages)
    assert any("CalendarUnavailable" in message for message in messages)
    # The failed poll still sets the next attempt: one bad fetch must not wedge the loop.
    assert scheduler.next_calendar_due() == NOW + timedelta(seconds=settings.calendar_poll_interval)


def test_run_forever_returns_after_stop_without_waiting_out_another_tick(
    db: Database, repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    calendar = FakeCalendar([])
    slept: list[float] = []
    scheduler: Scheduler

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        scheduler.stop()

    scheduler = _scheduler(
        db=db,
        repository=repository,
        settings=settings,
        fake_clock=fake_clock,
        calendar=calendar,
        pipeline=FakePipeline(repository, {}),
        log=[],
        sleep=sleep,
    )

    scheduler.run_forever()

    assert len(calendar.windows) == 1, "the loop ticked once before the wait"
    assert len(slept) == 1, "stop() during the wait ends the loop instead of sleeping on"
    assert 0 < slept[0] <= settings.tick_seconds
