"""Cadence seam: how often a leg is polled, given how long until it departs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from ..config import CadenceTier, Settings


def tiers_for(settings: Settings, mode: str) -> Sequence[CadenceTier]:
    """The configured cadence tiers for a leg mode: flights fly coarse, everything else rails."""
    return settings.flight_cadence if mode == "flight" else settings.rail_cadence


def interval_for(tiers: Sequence[CadenceTier], remaining_seconds: float) -> int:
    """Seconds to wait before the next poll of a leg with ``remaining_seconds`` to departure."""
    reached = [tier for tier in tiers if tier.from_seconds <= remaining_seconds]
    if reached:
        return max(reached, key=lambda tier: tier.from_seconds).interval_seconds
    return min(tiers, key=lambda tier: tier.from_seconds).interval_seconds


def next_due(
    tiers: Sequence[CadenceTier],
    now: datetime,
    sched_departure: datetime | None,
) -> datetime:
    """The next time this leg should be polled."""
    if sched_departure is None:
        interval_seconds = max(tier.interval_seconds for tier in tiers)
    else:
        remaining_seconds = (sched_departure - now).total_seconds()
        interval_seconds = interval_for(tiers, remaining_seconds)
    return now + timedelta(seconds=interval_seconds)
