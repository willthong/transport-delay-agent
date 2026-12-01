"""Seam: cadence tiers — ``interval_for`` and ``next_due`` against the ``Settings`` tiers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from transport_delay_agent.config import CadenceTier, Settings
from transport_delay_agent.pollers.cadence import interval_for, next_due

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
SECOND = 1
MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR


@pytest.mark.parametrize(
    ("remaining_seconds", "expected_interval_seconds"),
    [
        # 6 h rail tier: 60 min, until the departure is less than 6 h away
        (6 * HOUR, 60 * MINUTE),
        (6 * HOUR + SECOND, 60 * MINUTE),
        (6 * HOUR - SECOND, 30 * MINUTE),
        # 3 h rail tier: 30 min
        (3 * HOUR, 30 * MINUTE),
        (3 * HOUR + SECOND, 30 * MINUTE),
        (3 * HOUR - SECOND, 10 * MINUTE),
        # 1 h rail tier: 10 min
        (1 * HOUR, 10 * MINUTE),
        (1 * HOUR + SECOND, 10 * MINUTE),
        (1 * HOUR - SECOND, 5 * MINUTE),
        # 30 min rail tier: 5 min
        (30 * MINUTE, 5 * MINUTE),
        (30 * MINUTE + SECOND, 5 * MINUTE),
        (30 * MINUTE - SECOND, 2 * MINUTE),
        # below the smallest rail tier: the 2 min tier still wins
        (0, 2 * MINUTE),
        (-SECOND, 2 * MINUTE),
        (-2 * HOUR, 2 * MINUTE),
        # far outside the coarsest tier
        (3 * DAY, 60 * MINUTE),
    ],
)
def test_interval_for_rail_picks_the_tier_whose_floor_the_remaining_time_reaches(
    settings: Settings, remaining_seconds: float, expected_interval_seconds: int
) -> None:
    assert interval_for(settings.rail_cadence, remaining_seconds) == expected_interval_seconds


@pytest.mark.parametrize(
    ("remaining_seconds", "expected_interval_seconds"),
    [
        # 24 h flight tier: 24 h
        (24 * HOUR, 24 * HOUR),
        (24 * HOUR + SECOND, 24 * HOUR),
        (24 * HOUR - SECOND, 60 * MINUTE),
        # 3 h flight tier: 60 min
        (3 * HOUR, 60 * MINUTE),
        (3 * HOUR + SECOND, 60 * MINUTE),
        (3 * HOUR - SECOND, 10 * MINUTE),
        # below the smallest flight tier: the 10 min tier still wins
        (0, 10 * MINUTE),
        (-SECOND, 10 * MINUTE),
        (-DAY, 10 * MINUTE),
        # far outside the coarsest tier
        (10 * DAY, 24 * HOUR),
    ],
)
def test_interval_for_flight_picks_the_tier_whose_floor_the_remaining_time_reaches(
    settings: Settings, remaining_seconds: float, expected_interval_seconds: int
) -> None:
    assert interval_for(settings.flight_cadence, remaining_seconds) == expected_interval_seconds


@pytest.mark.parametrize(
    ("tier_name", "remaining", "expected_interval"),
    [
        # inside a tier: its interval
        ("rail_cadence", timedelta(hours=2), timedelta(minutes=10)),
        ("rail_cadence", timedelta(hours=6), timedelta(hours=1)),
        # a second inside a tier edge drops to the finer interval
        ("rail_cadence", timedelta(hours=3) - timedelta(seconds=1), timedelta(minutes=10)),
        # departure already passed: the finest interval
        ("rail_cadence", timedelta(minutes=-5), timedelta(minutes=2)),
        # no scheduled departure: the coarsest interval
        ("rail_cadence", None, timedelta(hours=1)),
        ("flight_cadence", timedelta(hours=5), timedelta(hours=1)),
        ("flight_cadence", timedelta(hours=3), timedelta(hours=1)),
        ("flight_cadence", timedelta(minutes=1), timedelta(minutes=10)),
        ("flight_cadence", None, timedelta(hours=24)),
    ],
)
def test_next_due_is_now_plus_the_interval_for_the_remaining_time(
    settings: Settings,
    tier_name: str,
    remaining: timedelta | None,
    expected_interval: timedelta,
) -> None:
    tiers = getattr(settings, tier_name)
    sched_departure = None if remaining is None else NOW + remaining

    assert next_due(tiers, NOW, sched_departure) == NOW + expected_interval


def test_next_due_without_a_departure_uses_the_largest_interval_not_the_first_tier() -> None:
    tiers = (
        CadenceTier(from_seconds=0, interval_seconds=2 * MINUTE),
        CadenceTier(from_seconds=6 * HOUR, interval_seconds=60 * MINUTE),
        CadenceTier(from_seconds=3 * HOUR, interval_seconds=30 * MINUTE),
    )

    assert next_due(tiers, NOW, None) == NOW + timedelta(hours=1)
