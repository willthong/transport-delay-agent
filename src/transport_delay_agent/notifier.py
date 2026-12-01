"""Notification seam: decide what to tell Home Assistant, then POST it to the webhook."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx

from .clock import Clock
from .config import Settings
from .db import to_iso
from .models import Leg, LegStatus
from .repository import Repository

logger = logging.getLogger(__name__)

ATTEMPTS = 3
BACKOFF_SECONDS = 0.05


@dataclass(frozen=True)
class Notification:
    """One webhook message: the event, the leg, and what changed about it."""

    title: str
    leg: dict[str, Any]
    status: str
    scheduled: datetime | None
    observed: datetime | None
    delay_minutes: int | None
    platform: str | None
    gate: str | None
    message: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "leg": dict(self.leg),
            "status": self.status,
            "scheduled": None if self.scheduled is None else to_iso(self.scheduled),
            "observed": None if self.observed is None else to_iso(self.observed),
            "delay_minutes": self.delay_minutes,
            "platform": self.platform,
            "gate": self.gate,
            "message": self.message,
        }


def _notification(status: LegStatus, message: str) -> Notification:
    return Notification(
        title="",
        leg={"mode": "", "operator": "", "origin": "", "destination": ""},
        status=status.status,
        scheduled=status.sched_departure,
        observed=(
            status.actual_departure
            if status.actual_departure is not None
            else status.expected_departure
        ),
        delay_minutes=status.delay_minutes,
        platform=status.platform,
        gate=status.gate,
        message=message,
    )


def _delay_increased(
    previous: dict[str, Any] | None, delay: int, threshold: int, delta: int
) -> bool:
    """True on entering delay, or on a big enough increase over the last notified delay."""
    if previous is None:
        return True
    notified = previous.get("delay_minutes")
    if not isinstance(notified, int):
        return True
    if notified <= threshold:
        return True
    return delay - notified >= delta


def _place_changed(previous: dict[str, Any] | None, status: LegStatus) -> bool:
    if previous is None:
        return False
    if status.platform is not None and status.platform != previous.get("platform"):
        return True
    return status.gate is not None and status.gate != previous.get("gate")


def should_notify(
    previous: dict[str, Any] | None, status: LegStatus, settings: Settings
) -> Notification | None:
    """Decide what, if anything, to tell Home Assistant about this observation."""
    if status.status == "cancelled":
        already_sent = previous is not None and previous.get("status") == "cancelled"
        return None if already_sent else _notification(status, "Service cancelled")

    if status.status == "not_found":
        already_sent = previous is not None and previous.get("status") == "not_found"
        return None if already_sent else _notification(status, "Service could not be found")

    delay = status.delay_minutes
    if (
        delay is not None
        and delay > settings.delay_notify_threshold_min
        and _delay_increased(
            previous,
            delay,
            settings.delay_notify_threshold_min,
            settings.delay_increase_notify_delta_min,
        )
    ):
        return _notification(status, f"Delayed by {delay} minutes")

    if settings.notify_on_platform_change and _place_changed(previous, status):
        if status.platform is not None:
            return _notification(status, f"Platform now {status.platform}")
        return _notification(status, f"Gate now {status.gate}")

    return None


def _status_code(exc: httpx.HTTPError) -> str:
    """The HTTP status of a failed call, or ``none`` when no response arrived."""
    response = getattr(exc, "response", None)
    return "none" if response is None else str(response.status_code)


def _leg_summary(leg: Leg) -> dict[str, Any]:
    return {
        "mode": leg.mode,
        "operator": leg.operator,
        "origin": leg.origin_name,
        "destination": leg.dest_name,
    }


class HomeAssistantNotifier:
    """Persists every observation per leg and fires the webhook on real changes.

    ``notify_state`` is written on every successful observation, not only when a
    notification fires, so an on-time recovery cannot leave a stale large delay behind.
    The stored ``delay_minutes`` is the anchor the next increase is measured against:
    the delay the user was last told about while a delay episode is running, reset to
    ``None`` once the leg recovers. Silent increases and decreases inside one episode
    leave that anchor alone, so a decrease never makes a later rebound look like a
    fresh increase.
    """

    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        clock: Clock,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.clock = clock
        self._http = http_client or httpx.Client(timeout=settings.http_timeout_seconds)

    def observe(self, leg: Leg, status: LegStatus) -> bool:
        previous = None if leg.id is None else self.repository.get_notify_state(leg.id)
        decided = should_notify(previous, status, self.settings)
        if decided is not None:
            notification = replace(
                decided,
                title=self.repository.event_title(leg.event_id),
                leg=_leg_summary(leg),
            )
            if not self._post(notification):
                return False

        if leg.id is not None:
            self.repository.set_notify_state(
                leg.id, self._state(previous, status, notified=decided is not None)
            )
        return decided is not None

    def _state(
        self, previous: dict[str, Any] | None, status: LegStatus, *, notified: bool
    ) -> dict[str, Any]:
        observed_at = status.observed_at if status.observed_at is not None else self.clock.now()
        return {
            "delay_minutes": self._delay_baseline(previous, status, notified=notified),
            "status": status.status,
            "platform": status.platform,
            "gate": status.gate,
            "notified_at": to_iso(observed_at),
        }

    def _delay_baseline(
        self, previous: dict[str, Any] | None, status: LegStatus, *, notified: bool
    ) -> int | None:
        """The delay the next increase is measured against, cleared on recovery."""
        if status.status != "delayed":
            return None
        if notified:
            return status.delay_minutes
        return None if previous is None else previous.get("delay_minutes")

    def _post(self, notification: Notification) -> bool:
        payload = notification.to_payload()
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = self._http.post(self.settings.ha_webhook_url, json=payload)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                # ``str(exc)`` embeds the request URL, whose webhook id is the secret.
                logger.warning(
                    "home assistant webhook failed attempt=%d/%d title=%r error=%s status=%s",
                    attempt,
                    ATTEMPTS,
                    notification.title,
                    type(exc).__name__,
                    _status_code(exc),
                )
                if attempt < ATTEMPTS:
                    time.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
                continue
            logger.info(
                "home assistant notified title=%r status=%s delay_minutes=%s platform=%s gate=%s",
                notification.title,
                notification.status,
                notification.delay_minutes,
                notification.platform,
                notification.gate,
            )
            return True
        logger.error(
            "home assistant webhook gave up title=%r attempts=%d",
            notification.title,
            ATTEMPTS,
        )
        return False
