"""Poller framework seam: every transport poller shares this lifecycle."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from ..clock import Clock
from ..config import Settings
from ..models import Leg, LegStatus
from ..notifier import HomeAssistantNotifier
from ..repository import Repository
from .cadence import next_due, tiers_for


class ProviderError(RuntimeError):
    """A transport provider failed to answer: neither an observation nor a genuine no-match."""


class TravelPoller(ABC):
    """One live leg: scheduled by the tick loop, observed by ``poll``."""

    def __init__(
        self,
        leg: Leg,
        *,
        repository: Repository,
        notifier: HomeAssistantNotifier,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self.leg = leg
        self.repository = repository
        self.notifier = notifier
        self.settings = settings
        self.clock = clock
        self._finished = False
        self.starts = 0

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def kind(self) -> str:
        return self.leg.mode

    def start(self) -> None:
        """Schedule the first check (no network)."""
        leg_id = self.leg.id
        if leg_id is None:
            raise ValueError("cannot start a poller for an unstored leg")
        self.starts += 1
        tiers = tiers_for(self.settings, self.leg.mode)
        self.repository.upsert_poller(
            leg_id, self.kind, next_due(tiers, self.clock.now(), self.leg.sched_departure)
        )

    @abstractmethod
    def poll(self, now: datetime) -> LegStatus:
        """Observe the leg once."""

    def reschedule(self, now: datetime) -> None:
        """Move ``next_due`` forward from the cadence tiers for this leg's mode."""
        if self._finished or self.leg.id is None:
            return
        tiers = tiers_for(self.settings, self.leg.mode)
        self.repository.set_poller_next_due(
            self.leg.id, next_due(tiers, now, self.leg.sched_departure)
        )

    def terminate(self) -> None:
        self._finished = True
        if self.leg.id is not None:
            self.repository.deactivate_poller(self.leg.id)
