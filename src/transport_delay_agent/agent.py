"""Agent composition seam: assemble the service, then run it."""

from __future__ import annotations

import logging
import signal
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from types import FrameType
from typing import Any

from .calendar_client import CalendarClient, GoogleCalendarClient
from .classifier import JevClassifier
from .clock import Clock, SystemClock
from .config import Settings
from .db import Database
from .extractor import DeepSeekExtractor
from .grace import GraceMachine
from .health import HealthServer
from .logging_config import configure_logging
from .models import CalendarEvent, Leg
from .notifier import HomeAssistantNotifier
from .pipeline import Pipeline
from .pollers import rail as rail_module
from .pollers.base import TravelPoller
from .pollers.flight import AirLabsClient, FlightPoller
from .pollers.rail import RailPoller
from .repository import Repository
from .resolver import Resolver
from .scheduler import Scheduler

logger = logging.getLogger(__name__)


class _GraceCalendarClient:
    """Calendar client whose fetched batch is gated through the grace machine."""

    def __init__(self, client: CalendarClient, grace: GraceMachine, clock: Clock) -> None:
        self._client = client
        self._grace = grace
        self._clock = clock

    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return self._grace.observe(self._client.fetch_events(start, end), self._clock.now())


def build_agent(settings: Settings, clock: Clock | None = None) -> Scheduler:
    """Construct the whole service graph around one :class:`Scheduler`."""
    resolved_clock = clock or SystemClock()

    db = Database(settings.db_path, resolved_clock)
    db.migrate()
    repository = Repository(db)

    resolver = Resolver(db)
    resolver.seed()

    calendar_client = GoogleCalendarClient(settings, resolved_clock)
    classifier = JevClassifier(settings)
    extractor = DeepSeekExtractor(settings, resolved_clock)
    pipeline = Pipeline(repository, classifier, extractor, resolver)
    grace = GraceMachine(db, repository, settings, resolved_clock)
    notifier = HomeAssistantNotifier(settings, repository, resolved_clock)

    def poller_factory(leg: Leg) -> TravelPoller | None:
        if leg.mode == "rail":
            return RailPoller(
                leg,
                repository=repository,
                notifier=notifier,
                settings=settings,
                clock=resolved_clock,
                client=rail_module.LdbwsClient(settings),
            )
        if leg.mode == "flight":
            return FlightPoller(
                leg,
                repository=repository,
                notifier=notifier,
                settings=settings,
                clock=resolved_clock,
                client=AirLabsClient(settings, repository=repository, clock=resolved_clock),
            )
        return None

    scheduler = Scheduler(
        db=db,
        repository=repository,
        settings=settings,
        clock=resolved_clock,
        calendar_client=_GraceCalendarClient(calendar_client, grace, resolved_clock),
        pipeline=pipeline,
        notifier=notifier,
        poller_factory=poller_factory,
    )
    scheduler.restore()
    if settings.flight_monthly_budget == 0:
        logger.warning(
            "flight_monthly_budget=0: flight legs will not be watched (no AirLabs calls); "
            "set FLIGHT_MONTHLY_BUDGET above 0 to poll them"
        )
    return scheduler


@contextmanager
def _termination_signals(scheduler: Scheduler) -> Generator[None]:
    """Turn SIGTERM/SIGINT into a clean stop so the WAL is checkpointed on shutdown."""

    def handle(signum: int, _frame: FrameType | None) -> None:
        logger.info("signal received signum=%s stopping", signum)
        scheduler.stop()

    previous: dict[signal.Signals, Any] = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.signal(signum, handle)
        except ValueError, OSError:
            # Not the main thread (tests, embedded use): keep whatever handler is installed.
            continue
    try:
        yield
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except ValueError, OSError:
                continue


def run_agent(settings: Settings) -> None:
    """Migrate, seed, start the health server, and tick until interrupted."""
    configure_logging()
    scheduler = build_agent(settings)
    health = HealthServer(settings.health_port, scheduler.db, settings)
    logger.info(
        "agent starting db_path=%s health_port=%s",
        settings.db_path,
        settings.health_port,
    )
    health_started = False
    try:
        with _termination_signals(scheduler):
            health.start()
            health_started = True
            scheduler.run_forever()
    except KeyboardInterrupt:
        logger.info("interrupted, shutting down")
    finally:
        if health_started:
            health.stop()
        scheduler.db.close()
        logger.info("agent stopped")
