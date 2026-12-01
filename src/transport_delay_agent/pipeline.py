"""Pipeline seam: classify, extract, resolve and store one committed calendar event."""

from __future__ import annotations

import logging
from typing import Protocol

from .classifier import ClassificationError, TravelClassifier
from .extractor import ExtractionError, LegExtractor, apply_time_fallback
from .models import CalendarEvent, Leg, LegDraft
from .repository import Repository

logger = logging.getLogger(__name__)


class DraftResolver(Protocol):
    """The one resolver operation the pipeline needs."""

    def resolve_draft(self, event_id: str, draft: LegDraft) -> Leg: ...


class Pipeline:
    """Turns a committed event into stored legs, or drops it."""

    def __init__(
        self,
        repository: Repository,
        classifier: TravelClassifier,
        extractor: LegExtractor,
        resolver: DraftResolver,
    ) -> None:
        self.repository = repository
        self.classifier = classifier
        self.extractor = extractor
        self.resolver = resolver

    def process(self, event: CalendarEvent) -> list[Leg]:
        """Classify, extract, resolve and store the event's legs; ``[]`` when dropped."""
        try:
            classification = self.classifier.classify(event)
        except ClassificationError as exc:
            logger.info("dropped event_id=%s reason=classification_error error=%s", event.id, exc)
            return []

        if not classification.is_travel:
            logger.info(
                "dropped event_id=%s reason=not_travel noul=%s", event.id, classification.noul
            )
            return []

        try:
            drafts = self.extractor.extract(event)
        except ExtractionError as exc:
            logger.info("dropped event_id=%s reason=extraction_error error=%s", event.id, exc)
            return []

        drafts = apply_time_fallback(drafts, event)
        if not drafts:
            logger.info("dropped event_id=%s reason=no_legs", event.id)
            return []

        legs = [self.resolver.resolve_draft(event.id, draft) for draft in drafts]
        stored = self.repository.replace_legs(event.id, legs)
        pollable = sum(1 for leg in stored if leg.pollable)
        logger.info("stored legs event_id=%s legs=%d pollable=%d", event.id, len(stored), pollable)
        return stored
