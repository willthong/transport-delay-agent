"""Travel classifier seam: Jev answers one Noul question about a calendar event."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from typesafe_sdk import Noul, TypeSafeClient, TypeSafeError

from transport_delay_agent.config import Settings
from transport_delay_agent.models import CalendarEvent

logger = logging.getLogger(__name__)

TRAVEL_THRESHOLD = 0.5
TRAVEL_QUESTION = (
    "Does this calendar event describe the user taking a journey that includes "
    "at least one train or plane leg?"
)
_MODEL = "jev-latest"

# OpenRouter exposes TypeSafe's System One API verbatim at ``/api/v1/systemone`` (the SDK appends
# ``/v1/systemone`` to the base URL), and maps bare model ids like ``jev-latest`` into its
# ``typesafe/`` namespace. Pointing the TypeSafe SDK here means one OpenRouter key covers both the
# classifier and the extractor.
OPENROUTER_SYSTEM_ONE_BASE_URL = "https://openrouter.ai/api"


class ClassificationError(RuntimeError, TypeSafeError):
    """The classifier could not obtain an answer after retries."""


@dataclass(frozen=True)
class Classification:
    is_travel: bool
    noul: float
    model: str
    usage: dict[str, int] | None = None


class TravelClassifier(Protocol):
    def classify(self, event: CalendarEvent) -> Classification: ...


class JevClassifier:
    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client or TypeSafeClient(
            api_key=settings.openrouter_api_key.get_secret_value(),
            base_url=OPENROUTER_SYSTEM_ONE_BASE_URL,
            model=_MODEL,
        )

    def classify(self, event: CalendarEvent) -> Classification:
        state = {
            "summary": event.summary,
            "location": event.location,
            "description": event.description,
            "start": event.start.isoformat(),
            "end": event.end.isoformat(),
        }
        try:
            # 429/5xx retry with backoff is the TypeSafe SDK's job: ``TypeSafeClient`` builds a
            # ``RetryPolicy`` (two retries by default) around every ``system_one`` call. Do not
            # add a second retry loop here; configure ``retry=RetryPolicy(...)`` instead.
            response = self._client.system_one(
                state=state,
                questions={"is_travel": Noul(instructions=TRAVEL_QUESTION)},
                model=_MODEL,
            )
        except TypeSafeError as exc:
            logger.info("classifier error event_id=%s error=%s", event.id, type(exc).__name__)
            raise ClassificationError(f"classification failed: {exc}") from exc

        noul = response.nouls["is_travel"].noul
        is_travel = noul >= TRAVEL_THRESHOLD
        usage_values = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
        }
        usage = {key: value for key, value in usage_values.items() if value is not None} or None
        tokens = usage or {}
        logger.info(
            "classifier result event_id=%s noul=%s model=%s is_travel=%s "
            "input_tokens=%s output_tokens=%s",
            event.id,
            noul,
            response.model,
            is_travel,
            tokens.get("input_tokens", "-"),
            tokens.get("output_tokens", "-"),
        )
        return Classification(is_travel=is_travel, noul=noul, model=response.model, usage=usage)
