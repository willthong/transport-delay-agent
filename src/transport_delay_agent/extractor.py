"""Leg extractor seam: DeepSeek Flash turns an event's free text into structured legs."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from transport_delay_agent.clock import Clock
from transport_delay_agent.config import Settings
from transport_delay_agent.models import CalendarEvent, LegDraft, Mode

logger = logging.getLogger(__name__)

CHAT_COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "deepseek/deepseek-v4.1-flash"
SCHEMA_NAME = "extracted_legs"
POLLABLE_MODES: frozenset[str] = frozenset({"rail", "flight"})
MAX_ATTEMPTS = 2

SYSTEM_PROMPT = (
    "You extract the transport legs of a calendar event describing the user's journey. "
    "Return every leg in order: each with a mode of flight, rail, transit, walk or other, "
    "the operator, the origin and destination place names exactly as written, the scheduled "
    "departure and arrival times as ISO-8601 with an offset, and the flight number for flights. "
    "Leave a field null when the event does not state it. Never invent times, places or "
    "numbers. Do not return a train headcode: only the operator is wanted."
)

_LEG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["flight", "rail", "transit", "walk", "other"]},
        "operator": {"type": ["string", "null"]},
        "origin_name": {"type": ["string", "null"]},
        "dest_name": {"type": ["string", "null"]},
        "sched_departure": {"type": ["string", "null"]},
        "sched_arrival": {"type": ["string", "null"]},
        "flight_number": {"type": ["string", "null"]},
    },
    "required": ["mode"],
    "additionalProperties": False,
}

_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"legs": {"type": "array", "items": _LEG_SCHEMA}},
    "required": ["legs"],
    "additionalProperties": False,
}

_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {"name": SCHEMA_NAME, "strict": True, "schema": _RESPONSE_SCHEMA},
}


class ExtractionError(RuntimeError):
    """The extractor could not obtain a schema-valid list of legs after one retry."""


class _LegPayload(BaseModel):
    """One leg as the model emitted it, validated against the schema's shape."""

    model_config = ConfigDict(extra="ignore")

    mode: Mode
    operator: str | None = None
    origin_name: str | None = None
    dest_name: str | None = None
    sched_departure: datetime | None = None
    sched_arrival: datetime | None = None
    flight_number: str | None = None

    @field_validator("sched_departure", "sched_arrival")
    @classmethod
    def _as_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class _LegsPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    legs: list[_LegPayload]


class _ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content: str


class _ChatChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: _ChatMessage


class _ChatCompletion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    choices: list[_ChatChoice] = Field(min_length=1)


def _draft_from(leg: _LegPayload) -> LegDraft:
    return LegDraft(
        mode=leg.mode,
        operator=leg.operator,
        origin_name=leg.origin_name or "",
        dest_name=leg.dest_name or "",
        sched_departure=leg.sched_departure,
        sched_arrival=leg.sched_arrival,
        flight_number=leg.flight_number,
        raw=leg.model_dump(mode="json"),
    )


class LegExtractor(Protocol):
    def extract(self, event: CalendarEvent) -> list[LegDraft]: ...


class DeepSeekExtractor:
    def __init__(
        self,
        settings: Settings,
        clock: Clock,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._http = http_client or httpx.Client(timeout=settings.http_timeout_seconds)

    def extract(self, event: CalendarEvent) -> list[LegDraft]:
        request_body = self._request_body(event)
        reason = "no attempt made"

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._http.post(
                    CHAT_COMPLETIONS_URL,
                    headers={
                        "Authorization": (
                            f"Bearer {self._settings.openrouter_api_key.get_secret_value()}"
                        )
                    },
                    json=request_body,
                )
                response.raise_for_status()
                legs = _LegsPayload.model_validate(json.loads(_assistant_content(response)))
            except (httpx.HTTPError, ValueError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
                logger.info(
                    "extractor attempt failed event_id=%s attempt=%d reason=%s",
                    event.id,
                    attempt,
                    reason,
                )
                continue

            drafts = [_draft_from(leg) for leg in legs.legs]
            logger.info(
                "extractor result event_id=%s model=%s legs=%d", event.id, MODEL, len(drafts)
            )
            return drafts

        logger.info("extractor giving up event_id=%s reason=%s", event.id, reason)
        raise ExtractionError(f"extraction failed for event {event.id}: {reason}")

    def _request_body(self, event: CalendarEvent) -> dict[str, Any]:
        state = {
            "title": event.summary,
            "location": event.location,
            "description": event.description,
            "start": event.start.isoformat(),
            "end": event.end.isoformat(),
        }
        return {
            "model": MODEL,
            "response_format": _RESPONSE_FORMAT,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        "Calendar event to extract legs from:\n"
                        f"{json.dumps(state, ensure_ascii=False)}"
                    ),
                },
            ],
        }


def _assistant_content(response: httpx.Response) -> str:
    """The assistant message text, or ``ValueError`` when the envelope is not a completion."""
    try:
        completion = _ChatCompletion.model_validate(response.json())
    except ValueError as exc:  # includes invalid JSON and pydantic validation errors
        raise ValueError(f"unusable chat completion: {exc}") from exc
    return completion.choices[0].message.content


def apply_time_fallback(drafts: Sequence[LegDraft], event: CalendarEvent) -> list[LegDraft]:
    """Give a lone pollable draft the event's start and end; never guess for a multi-leg trip."""
    result = list(drafts)
    if len(result) != 1:
        return result

    draft = result[0]
    if draft.mode not in POLLABLE_MODES or draft.sched_departure is not None:
        return result

    result[0] = replace(draft, sched_departure=event.start, sched_arrival=event.end)
    return result
