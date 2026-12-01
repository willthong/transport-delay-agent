"""Flight poller seam: AirLabs flight status in, ``LegStatus`` out."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from ..clock import Clock, SystemClock
from ..config import Settings
from ..models import Leg, LegStatus, Status
from ..notifier import HomeAssistantNotifier
from ..repository import Repository
from .base import ProviderError, TravelPoller
from .cadence import tiers_for

logger = logging.getLogger(__name__)

AIRLABS_ENDPOINT = "https://airlabs.co/api/v9/flights"

NOT_FOUND_GRACE = timedelta(minutes=30)
# Remaining calls at or below this fraction of the monthly budget degrade the cadence.
BUDGET_DEGRADE_FRACTION = 0.10

_TERMINAL = frozenset({"landed", "cancelled", "departed"})
_DEPARTED_STATUSES = frozenset({"departed", "en-route", "en route"})


@dataclass(frozen=True)
class FlightStatus:
    """One flight: what it is scheduled to do and what AirLabs says it is doing."""

    status: Status
    scheduled_departure: datetime | None
    expected_departure: datetime | None
    actual_departure: datetime | None
    delay_minutes: int | None
    gate: str | None
    landed: bool


def _month_key(when: datetime) -> str:
    """The budget bucket for a moment in time: ``YYYY-MM`` in UTC."""
    return when.astimezone(UTC).strftime("%Y-%m")


def _to_utc(value: Any) -> datetime | None:
    """Parse an AirLabs timestamp to aware UTC; naive values are already UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _first_utc(entry: Mapping[str, Any], *keys: str) -> datetime | None:
    """The first ``*_utc`` field wins; the local field is a converted fallback."""
    for key in keys:
        parsed = _to_utc(entry.get(key))
        if parsed is not None:
            return parsed
    return None


def _delay_minutes(
    entry: Mapping[str, Any], expected: datetime | None, sched: datetime | None
) -> int | None:
    reported = entry.get("dep_delayed")
    if isinstance(reported, int) and not isinstance(reported, bool):
        return reported
    if expected is not None and sched is not None:
        return int((expected - sched).total_seconds() // 60)
    return None


class AirLabsClient:
    def __init__(
        self,
        settings: Settings,
        *,
        repository: Repository | None = None,
        clock: Clock | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.clock = clock or SystemClock()
        self._http = http_client or httpx.Client(timeout=settings.http_timeout_seconds)

    def flight_status(self, flight_number: str, sched_departure: datetime) -> FlightStatus | None:
        if self.repository is not None:
            self.repository.increment_flight_calls(_month_key(self.clock.now()))
        params = {
            "flight_number": flight_number,
            "api_key": self.settings.airlabs_api_key.get_secret_value(),
        }
        try:
            # The URL carries the API key; ``logging_config`` keeps httpx's request line at
            # WARNING, and the error paths below log only the status/exception class.
            response = self._http.get(AIRLABS_ENDPOINT, params=params)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            # Never log the request URL: its query string carries the API key.
            logger.warning(
                "airlabs flight status http error flight_number=%s scheduled=%s status=%s",
                flight_number,
                sched_departure,
                exc.response.status_code,
            )
            raise ProviderError(
                f"airlabs http {exc.response.status_code} flight_number={flight_number}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "airlabs flight status unavailable flight_number=%s scheduled=%s error=%s",
                flight_number,
                sched_departure,
                type(exc).__name__,
            )
            raise ProviderError(
                f"airlabs unavailable flight_number={flight_number}: {type(exc).__name__}"
            ) from exc
        if not isinstance(payload, Mapping):
            logger.warning(
                "airlabs flight status malformed payload flight_number=%s scheduled=%s type=%s",
                flight_number,
                sched_departure,
                type(payload).__name__,
            )
            raise ProviderError(f"airlabs malformed payload flight_number={flight_number}")
        return self.parse_flight(payload)

    def parse_flight(self, payload: Mapping[str, Any]) -> FlightStatus | None:
        flights = payload.get("response")
        if not isinstance(flights, list) or not flights:
            return None
        entry = flights[0]
        if not isinstance(entry, Mapping):
            return None

        scheduled = _first_utc(entry, "dep_time_utc", "dep_time")
        actual = _first_utc(entry, "dep_actual_utc", "dep_actual")
        expected = _first_utc(entry, "dep_estimated_utc", "dep_estimated")
        if actual is not None:
            expected = actual

        raw_status = str(entry.get("status") or "").strip().lower()
        landed = raw_status == "landed"
        delay: int | None = _delay_minutes(entry, expected, scheduled)

        if raw_status == "cancelled":
            status: Status = "cancelled"
            expected = None
            delay = None
        elif landed:
            status = "landed"
        elif raw_status in _DEPARTED_STATUSES or actual is not None:
            status = "departed"
        elif delay:
            status = "delayed"
        else:
            status = "on_time"

        gate = entry.get("dep_gate")
        return FlightStatus(
            status=status,
            scheduled_departure=scheduled,
            expected_departure=expected,
            actual_departure=actual,
            delay_minutes=delay,
            gate=gate if isinstance(gate, str) and gate else None,
            landed=landed,
        )


class FlightStatusClient(Protocol):
    """The one AirLabs operation the poller needs; ``AirLabsClient`` satisfies it."""

    def flight_status(
        self, flight_number: str, sched_departure: datetime
    ) -> FlightStatus | None: ...


class FlightPoller(TravelPoller):
    def __init__(
        self,
        leg: Leg,
        *,
        repository: Repository,
        notifier: HomeAssistantNotifier,
        settings: Settings,
        clock: Clock,
        client: FlightStatusClient | None = None,
    ) -> None:
        super().__init__(
            leg,
            repository=repository,
            notifier=notifier,
            settings=settings,
            clock=clock,
        )
        self.client = client or AirLabsClient(settings, repository=repository, clock=clock)

    def start(self) -> None:
        """Schedule the first check, applying the budget policy straight away."""
        super().start()
        self.reschedule(self.clock.now())

    def poll(self, now: datetime) -> LegStatus:
        if self._finished:
            return LegStatus(
                status="unknown", sched_departure=self.leg.sched_departure, observed_at=now
            )

        flight_number = self.leg.flight_number
        sched = self.leg.sched_departure
        if not flight_number or sched is None:
            logger.info("flight leg is unanswerable leg_id=%s", self.leg.id)
            return LegStatus(status="unknown", sched_departure=sched, observed_at=now)

        if self._remaining_budget() <= 0:
            logger.warning(
                "flight call budget exhausted budget=%s month=%s leg_id=%s",
                self.settings.flight_monthly_budget,
                _month_key(self.clock.now()),
                self.leg.id,
            )
            return LegStatus(status="unknown", sched_departure=sched, observed_at=now)

        try:
            flight = self.client.flight_status(flight_number, sched)
        except ProviderError as exc:
            logger.warning(
                "flight provider error leg_id=%s flight_number=%s error=%s",
                self.leg.id,
                flight_number,
                exc,
            )
            return LegStatus(status="unknown", sched_departure=sched, observed_at=now)
        if flight is None:
            status = self._report_missing(now)
        else:
            status = self._leg_status(flight, now)
            self.notifier.observe(self.leg, status)
            if status.status in _TERMINAL:
                self.terminate()
        return status

    def reschedule(self, now: datetime) -> None:
        """Degrade to the coarsest interval as the monthly call budget runs out."""
        if self._finished or self.leg.id is None:
            return
        remaining = self._remaining_budget()
        threshold = self.settings.flight_monthly_budget * BUDGET_DEGRADE_FRACTION
        if remaining > threshold:
            super().reschedule(now)
            return
        interval = max(tier.interval_seconds for tier in tiers_for(self.settings, "flight"))
        logger.warning(
            "flight call budget low budget=%s remaining=%s interval_seconds=%s leg_id=%s",
            self.settings.flight_monthly_budget,
            remaining,
            interval,
            self.leg.id,
        )
        self.repository.set_poller_next_due(self.leg.id, now + timedelta(seconds=interval))

    def _remaining_budget(self) -> int:
        spent = self.repository.flight_calls(_month_key(self.clock.now()))
        return self.settings.flight_monthly_budget - spent

    def _leg_status(self, flight: FlightStatus, now: datetime) -> LegStatus:
        return LegStatus(
            status=flight.status,
            sched_departure=flight.scheduled_departure or self.leg.sched_departure,
            expected_departure=flight.expected_departure,
            actual_departure=flight.actual_departure,
            delay_minutes=flight.delay_minutes,
            gate=flight.gate,
            observed_at=now,
        )

    def _report_missing(self, now: datetime) -> LegStatus:
        sched = self.leg.sched_departure
        if sched is not None and now < sched + NOT_FOUND_GRACE:
            logger.info("flight not found yet leg_id=%s scheduled=%s", self.leg.id, sched)
            return LegStatus(status="unknown", sched_departure=sched, observed_at=now)

        logger.info(
            "flight still not found after grace leg_id=%s scheduled=%s retiring",
            self.leg.id,
            sched,
        )
        status = LegStatus(status="not_found", sched_departure=sched, observed_at=now)
        self.notifier.observe(self.leg, status)
        self.terminate()
        return status
