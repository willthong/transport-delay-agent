"""Scheduler seam: the single tick loop that owns the calendar poll and every live poller."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from .calendar_client import CalendarClient
from .clock import Clock
from .config import Settings
from .db import Database
from .models import CalendarEvent, Leg, LegStatus
from .pollers.base import TravelPoller
from .repository import Repository

logger = logging.getLogger(__name__)

#: Longest single wait inside ``run_forever``; ``stop()`` is noticed within this window.
SLEEP_SLICE_SECONDS = 0.5


class EventPipeline(Protocol):
    """The one pipeline operation the scheduler needs."""

    def process(self, event: CalendarEvent) -> list[Leg]: ...


class StatusNotifier(Protocol):
    """The one notifier operation a poller needs."""

    def observe(self, leg: Leg, status: LegStatus) -> bool: ...


class Scheduler:
    def __init__(
        self,
        *,
        db: Database,
        repository: Repository,
        settings: Settings,
        clock: Clock,
        calendar_client: CalendarClient,
        pipeline: EventPipeline,
        notifier: StatusNotifier,
        poller_factory: Callable[[Leg], TravelPoller | None],
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.db = db
        self.repository = repository
        self.settings = settings
        self.clock = clock
        self.calendar_client = calendar_client
        self.pipeline = pipeline
        self.notifier = notifier
        self.poller_factory = poller_factory
        self.pollers: dict[int | None, TravelPoller] = {}
        self._next_calendar_due = clock.now()
        self._sleep = sleep or time.sleep
        self._stopped = False

    def due_pollers(self, now: datetime) -> list[TravelPoller]:
        """Live pollers whose persisted ``next_due`` has arrived, in ``leg_id`` order."""
        due_ids = set(self.repository.due_pollers(now))
        leg_ids = sorted(leg_id for leg_id in self.pollers if leg_id is not None)
        return [self.pollers[leg_id] for leg_id in leg_ids if leg_id in due_ids]

    def next_calendar_due(self) -> datetime:
        """When the calendar should next be polled."""
        return self._next_calendar_due

    def restore(self) -> int:
        """Rebuild live pollers for every active persisted poller, keeping their ``next_due``."""
        restored = 0
        for leg_id in self.repository.active_poller_leg_ids():
            if leg_id in self.pollers:
                continue
            leg = self.repository.leg(leg_id)
            if leg is None:
                logger.warning("active poller references a missing leg leg_id=%s", leg_id)
                continue
            poller = self.poller_factory(leg)
            if poller is None:
                logger.warning("active poller has no poller for its mode leg_id=%s", leg_id)
                continue
            self.pollers[leg_id] = poller
            restored += 1
        logger.info("restored live pollers count=%s", restored)
        return restored

    def tick(self) -> None:
        """Poll the calendar when due, reconcile stale pollers, then every due poller in order."""
        now = self.clock.now()
        if now >= self._next_calendar_due:
            self._poll_calendar(now)
        self._reconcile_pollers()
        self._poll_due(now)
        self._retire_finished()

    def stop(self) -> None:
        """Ask :meth:`run_forever` to return; safe to call from a signal handler."""
        if not self._stopped:
            logger.info("scheduler stop requested")
        self._stopped = True

    def run_forever(self) -> None:
        """Tick every ``tick_seconds`` until interrupted or stopped."""
        try:
            while not self._stopped:
                self.tick()
                self._wait_between_ticks()
        except KeyboardInterrupt:
            logger.info("scheduler stopped")
        finally:
            self._stopped = True

    def _wait_between_ticks(self) -> None:
        """Wait ``tick_seconds`` in short slices so ``stop()`` lands promptly."""
        remaining = float(self.settings.tick_seconds)
        while remaining > 0 and not self._stopped:
            slice_seconds = min(remaining, SLEEP_SLICE_SECONDS)
            self._sleep(slice_seconds)
            remaining -= slice_seconds

    def _poll_calendar(self, now: datetime) -> None:
        try:
            end = now + timedelta(days=self.settings.lookahead_days)
            try:
                events = self.calendar_client.fetch_events(now, end)
            except Exception as exc:
                logger.exception("calendar poll failed error=%s", type(exc).__name__)
                return
            for event in events:
                try:
                    legs = self.pipeline.process(event)
                except Exception as exc:
                    logger.exception(
                        "calendar event failed event_id=%s error=%s",
                        event.id,
                        type(exc).__name__,
                    )
                    continue
                for leg in legs:
                    try:
                        self._start_poller(leg)
                    except Exception:
                        logger.exception("poller start failed leg_id=%s", leg.id)
        finally:
            self._next_calendar_due = now + timedelta(seconds=self.settings.calendar_poll_interval)

    def _start_poller(self, leg: Leg) -> None:
        if not leg.pollable or leg.id is None or leg.id in self.pollers:
            return
        poller = self.poller_factory(leg)
        if poller is None:
            return
        self.pollers[leg.id] = poller
        try:
            poller.start()
        except Exception:
            self.pollers.pop(leg.id, None)
            raise

    def _poll_due(self, now: datetime) -> None:
        for poller in self.due_pollers(now):
            leg = poller.leg
            try:
                poller.poll(now)
            except Exception:
                logger.exception("poller failed leg_id=%s kind=%s", leg.id, poller.kind)
            if poller.finished or leg.id is None:
                continue
            # The poller owns its cadence; a failed poll is still rescheduled.
            poller.reschedule(now)

    def _reconcile_pollers(self) -> None:
        """Retire live pollers whose leg rows (and poller rows) no longer exist."""
        active = set(self.repository.active_poller_leg_ids())
        for leg_id, poller in list(self.pollers.items()):
            if leg_id is not None and leg_id in active:
                continue
            poller.terminate()
            del self.pollers[leg_id]
            logger.info("retired stale poller leg_id=%s kind=%s", leg_id, poller.kind)

    def _retire_finished(self) -> None:
        for leg_id, poller in list(self.pollers.items()):
            if not poller.finished:
                continue
            poller.terminate()
            del self.pollers[leg_id]
            logger.info("retired finished poller leg_id=%s kind=%s", leg_id, poller.kind)
