"""Seam: ``Pipeline.process`` — classify, extract, resolve, store; real db and repository.

The classifier/extractor/resolver are seam doubles, so no HTTP is involved and the pipeline's
orchestration and persistence are what the test observes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from transport_delay_agent.classifier import Classification
from transport_delay_agent.extractor import ExtractionError
from transport_delay_agent.models import CalendarEvent, Leg, LegDraft
from transport_delay_agent.pipeline import Pipeline
from transport_delay_agent.repository import Repository

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
DEPARTURE = datetime(2025, 3, 4, 7, 30, tzinfo=UTC)


def _event(event_id: str = "evt-1") -> CalendarEvent:
    return CalendarEvent(
        id=event_id,
        updated=NOW,
        summary="Train to Leeds then York",
        description="King's Cross to Leeds, then Leeds to York",
        location="London Kings Cross",
        start=DEPARTURE,
        end=DEPARTURE + timedelta(hours=5),
        content_hash="hash-v1",
    )


def _draft(origin_name: str, dest_name: str, departure: datetime) -> LegDraft:
    return LegDraft(
        mode="rail",
        operator="LNER",
        origin_name=origin_name,
        dest_name=dest_name,
        sched_departure=departure,
        sched_arrival=departure + timedelta(hours=2),
    )


def _two_drafts() -> list[LegDraft]:
    return [
        _draft("London Kings Cross", "Leeds", DEPARTURE),
        _draft("Leeds", "York", DEPARTURE + timedelta(hours=2)),
    ]


class FakeClassifier:
    def __init__(self, *, is_travel: bool = True, noul: float = 0.91) -> None:
        self._is_travel = is_travel
        self._noul = noul
        self.events: list[str] = []

    def classify(self, event: CalendarEvent) -> Classification:
        self.events.append(event.id)
        return Classification(is_travel=self._is_travel, noul=self._noul, model="jev-latest")


class FakeExtractor:
    def __init__(
        self, drafts: list[LegDraft] | None = None, *, error: ExtractionError | None = None
    ) -> None:
        self._drafts = list(drafts or [])
        self._error = error
        self.events: list[str] = []

    def extract(self, event: CalendarEvent) -> list[LegDraft]:
        self.events.append(event.id)
        if self._error is not None:
            raise self._error
        return list(self._drafts)


class FakeResolver:
    """Resolver double: fixed CRS codes per place name; records the drafts it was given."""

    def __init__(self, codes: dict[str, str]) -> None:
        self._codes = codes
        self.drafts: list[LegDraft] = []

    def resolve_draft(self, event_id: str, draft: LegDraft) -> Leg:
        self.drafts.append(draft)
        origin = self._codes.get(draft.origin_name)
        dest = self._codes.get(draft.dest_name)
        resolved = origin is not None and dest is not None
        return Leg(
            event_id=event_id,
            mode=draft.mode,
            operator=draft.operator,
            origin_name=draft.origin_name,
            origin_station_id=origin,
            origin_airport_id=None,
            dest_name=draft.dest_name,
            dest_station_id=dest,
            dest_airport_id=None,
            sched_departure=draft.sched_departure,
            sched_arrival=draft.sched_arrival,
            flight_number=draft.flight_number,
            resolved=resolved,
            pollable=resolved and draft.sched_departure is not None,
            raw=dict(draft.raw),
        )


_CODES = {"London Kings Cross": "KGX", "Leeds": "LDS", "York": "YRK"}


def _pipeline(
    repository: Repository,
    *,
    classifier: FakeClassifier | None = None,
    extractor: FakeExtractor | None = None,
    resolver: FakeResolver | None = None,
) -> Pipeline:
    return Pipeline(
        repository,
        classifier or FakeClassifier(),
        extractor or FakeExtractor(_two_drafts()),
        resolver or FakeResolver(_CODES),
    )


def test_rejected_event_returns_no_legs_and_never_reaches_the_extractor(
    repository: Repository,
) -> None:
    event = _event()
    repository.upsert_event(event)
    classifier = FakeClassifier(is_travel=False, noul=0.12)
    extractor = FakeExtractor(_two_drafts())
    pipeline = _pipeline(repository, classifier=classifier, extractor=extractor)

    assert pipeline.process(event) == []

    assert classifier.events == [event.id]
    assert extractor.events == []
    assert repository.legs_for_event(event.id) == []


def test_accepted_event_stores_the_resolved_legs_from_the_extractor(
    repository: Repository,
) -> None:
    event = _event()
    repository.upsert_event(event)
    drafts = _two_drafts()
    extractor = FakeExtractor(drafts)
    resolver = FakeResolver(_CODES)
    pipeline = _pipeline(repository, extractor=extractor, resolver=resolver)

    stored = pipeline.process(event)

    assert extractor.events == [event.id]
    assert resolver.drafts == drafts
    assert len(stored) == 2
    assert all(leg.id is not None for leg in stored)
    assert [(leg.origin_station_id, leg.dest_station_id) for leg in stored] == [
        ("KGX", "LDS"),
        ("LDS", "YRK"),
    ]
    assert [leg.pollable for leg in stored] == [True, True]
    assert [leg.event_id for leg in stored] == [event.id, event.id]
    assert repository.legs_for_event(event.id) == stored


def test_extraction_error_returns_no_legs_and_is_logged(
    repository: Repository, caplog: pytest.LogCaptureFixture
) -> None:
    event = _event()
    repository.upsert_event(event)
    extractor = FakeExtractor(error=ExtractionError("model returned invalid JSON"))
    pipeline = _pipeline(repository, extractor=extractor)

    with caplog.at_level(logging.INFO, logger="transport_delay_agent.pipeline"):
        assert pipeline.process(event) == []

    assert extractor.events == [event.id]
    assert repository.legs_for_event(event.id) == []
    assert [record for record in caplog.records if record.name == "transport_delay_agent.pipeline"]


def test_reprocessing_an_event_replaces_its_legs_instead_of_duplicating_them(
    repository: Repository,
) -> None:
    event = _event()
    repository.upsert_event(event)
    pipeline = _pipeline(repository)

    first = pipeline.process(event)
    second = pipeline.process(event)

    assert len(first) == 2
    assert len(second) == 2
    assert len(repository.legs_for_event(event.id)) == 2
