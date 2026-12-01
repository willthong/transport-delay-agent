"""Google Calendar ingest: OAuth refresh, ``events.list``, and event normalisation."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from transport_delay_agent.clock import Clock
from transport_delay_agent.config import Settings
from transport_delay_agent.models import CalendarEvent

TOKEN_URL = "https://oauth2.googleapis.com/token"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"

#: A rejected access token (revoked, or refreshed by another process) is worth one retry.
TOKEN_REJECTED_STATUSES = frozenset({401, 403})

logger = logging.getLogger(__name__)


class CalendarClient(Protocol):
    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]: ...


def _as_utc(moment: datetime) -> datetime:
    """Normalise any parsed datetime to timezone-aware UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _parse_iso(value: str, field_name: str) -> datetime:
    try:
        return _as_utc(datetime.fromisoformat(value))
    except ValueError as exc:
        raise ValueError(f"event has an invalid {field_name}: {value!r}") from exc


def _parse_when(block: Mapping[str, Any], field_name: str) -> datetime:
    """Read a Calendar v3 ``start``/``end`` block: ``dateTime`` first, then all-day ``date``."""
    date_time = block.get("dateTime")
    if isinstance(date_time, str) and date_time:
        return _parse_iso(date_time, f"{field_name}.dateTime")
    date = block.get("date")
    if isinstance(date, str) and date:
        return _parse_iso(date, f"{field_name}.date")
    raise ValueError(f"event is missing {field_name}")


def _text(raw: Mapping[str, Any], field_name: str) -> str:
    value = raw.get(field_name)
    return value if isinstance(value, str) else ""


def normalise_event(raw: Mapping[str, Any]) -> CalendarEvent:
    """Map a Calendar v3 event payload to the domain :class:`CalendarEvent`."""
    event_id = raw.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event is missing id")

    start_block = raw.get("start")
    if not isinstance(start_block, Mapping):
        raise ValueError("event is missing start")
    start = _parse_when(start_block, "start")

    end_block = raw.get("end")
    end = _parse_when(end_block, "end") if isinstance(end_block, Mapping) else start

    updated_raw = raw.get("updated")
    if isinstance(updated_raw, str) and updated_raw:
        updated = _parse_iso(updated_raw, "updated")
    else:
        updated = start

    summary = _text(raw, "summary")
    description = _text(raw, "description")
    location = _text(raw, "location")

    return CalendarEvent(
        id=event_id,
        updated=updated,
        summary=summary,
        description=description,
        location=location,
        start=start,
        end=end,
        content_hash=event_content_hash(
            summary=summary,
            description=description,
            location=location,
            start=start,
            end=end,
        ),
    )


def event_content_hash(
    *,
    summary: str,
    description: str,
    location: str,
    start: datetime,
    end: datetime,
) -> str:
    """sha256 hex over a canonical, order-stable serialisation of the content fields."""
    canonical = json.dumps(
        [summary, description, location, _as_utc(start).isoformat(), _as_utc(end).isoformat()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _raise_for_status(response: httpx.Response, operation: str) -> None:
    if not response.is_success:
        raise RuntimeError(
            f"Google Calendar {operation} failed: HTTP {response.status_code} {response.text[:200]}"
        )


class GoogleCalendarClient:
    """Refresh-token OAuth against Calendar v3, with the access token cached in memory."""

    def __init__(
        self,
        settings: Settings,
        clock: Clock,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._http = http_client or httpx.Client(timeout=settings.http_timeout_seconds)
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None

    def fetch_events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        url = EVENTS_URL.format(calendar_id=self._settings.google_calendar_id)
        params: dict[str, str] = {
            "timeMin": _as_utc(start).isoformat(),
            "timeMax": _as_utc(end).isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
        }

        events: list[CalendarEvent] = []
        page_token: str | None = None
        while True:
            query = dict(params)
            if page_token:
                query["pageToken"] = page_token
            payload = self._events_page(url, query)

            items = payload.get("items") if isinstance(payload, Mapping) else None
            for item in items or []:
                if not isinstance(item, Mapping):
                    logger.warning("skipping non-object calendar event item=%r", item)
                    continue
                try:
                    events.append(normalise_event(item))
                except ValueError as exc:
                    logger.warning(
                        "skipping malformed calendar event item_id=%s error=%s",
                        item.get("id"),
                        exc,
                    )

            next_page = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
            if not isinstance(next_page, str) or not next_page:
                return events
            page_token = next_page

    def _events_page(self, url: str, query: dict[str, str]) -> Mapping[str, Any]:
        """One ``events.list`` page; a rejected token is refreshed once and the page retried."""
        response = self._events_request(url, query)
        if response.status_code in TOKEN_REJECTED_STATUSES:
            logger.info(
                "calendar access token rejected status=%s refreshing once",
                response.status_code,
            )
            self._discard_access_token()
            response = self._events_request(url, query)
        _raise_for_status(response, "events.list")
        payload = response.json()
        return payload if isinstance(payload, Mapping) else {}

    def _events_request(self, url: str, query: dict[str, str]) -> httpx.Response:
        token = self._bearer_token()
        return self._http.get(url, params=query, headers={"Authorization": f"Bearer {token}"})

    def _bearer_token(self) -> str:
        now = self._clock.now()
        expired = self._token_expires_at is None or now >= self._token_expires_at
        if self._access_token is None or expired:
            self._refresh_access_token(now)
        if self._access_token is None:
            raise RuntimeError("Google Calendar OAuth refresh produced no access token")
        return self._access_token

    def _discard_access_token(self) -> None:
        """Forget the cached token so the next request performs a refresh-token grant."""
        self._access_token = None
        self._token_expires_at = None

    def _refresh_access_token(self, now: datetime) -> None:
        settings = self._settings
        response = self._http.post(
            TOKEN_URL,
            data={
                "client_id": settings.google_oauth_client_id,
                "client_secret": settings.google_oauth_client_secret.get_secret_value(),
                "refresh_token": settings.google_oauth_refresh_token.get_secret_value(),
                "grant_type": "refresh_token",
            },
        )
        _raise_for_status(response, "OAuth token refresh")
        payload = response.json()
        token = payload.get("access_token") if isinstance(payload, Mapping) else None
        if not isinstance(token, str) or not token:
            raise RuntimeError("Google Calendar OAuth refresh returned no access_token")

        expires_in = payload.get("expires_in")
        lifetime = int(expires_in) if isinstance(expires_in, int | float) else 0
        self._access_token = token
        self._token_expires_at = now + timedelta(seconds=lifetime)
