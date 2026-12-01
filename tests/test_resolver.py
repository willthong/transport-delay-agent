"""Resolver seam: bundled reference data, mode-scoped matching, and draft resolution."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from transport_delay_agent.db import Database
from transport_delay_agent.models import LegDraft
from transport_delay_agent.resolver import Resolver, normalise_name

DEPARTURE = datetime(2025, 3, 10, 9, 15, tzinfo=UTC)
ARRIVAL = datetime(2025, 3, 10, 11, 5, tzinfo=UTC)


def _seeded(db: Database) -> Resolver:
    """Every matching test starts from the bundled reference data, as startup does."""
    resolver = Resolver(db)
    resolver.seed()
    return resolver


def _rail_draft(**overrides: Any) -> LegDraft:
    values: dict[str, Any] = {
        "mode": "rail",
        "operator": "LNER",
        "origin_name": "London Kings Cross",
        "dest_name": "Edinburgh Waverley",
        "sched_departure": DEPARTURE,
        "sched_arrival": ARRIVAL,
        "flight_number": None,
    }
    values.update(overrides)
    return LegDraft(**values)


def _row_counts(db: Database) -> tuple[int, int]:
    stations = db.query_one("SELECT COUNT(*) AS n FROM stations")
    airports = db.query_one("SELECT COUNT(*) AS n FROM airports")
    assert stations is not None
    assert airports is not None
    return int(stations["n"]), int(airports["n"])


# --- exact, alias, and fuzzy matching -------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "mode", "code", "kind"),
    [
        ("London Kings Cross", "rail", "KGX", "station"),
        ("Cambridge North", "rail", "CMB", "station"),
        ("Edinburgh Waverley", "rail", "EDB", "station"),
        ("Heathrow Airport", "flight", "LHR", "airport"),
        ("LHR", "flight", "LHR", "airport"),
    ],
)
def test_exact_place_name_resolves_to_its_code(db, name, mode, code, kind):
    match = _seeded(db).resolve(name, mode)
    assert match is not None
    assert (match.kind, match.code) == (kind, code)


@pytest.mark.parametrize(
    ("name", "mode", "code"),
    [
        ("Édimbourg", "rail", "EDB"),
        ("edinburgh waverley", "rail", "EDB"),
        ("GLENFINNAN", "rail", "GLF"),
        ("Zürich", "flight", "ZRH"),
        ("zurich", "flight", "ZRH"),
    ],
)
def test_name_matching_ignores_case_and_accents(db, name, mode, code):
    match = _seeded(db).resolve(name, mode)
    assert match is not None
    assert match.code == code


def test_alias_resolves_to_the_canonical_station(db):
    match = _seeded(db).resolve("Kings Cross", "rail")
    assert match is not None
    assert match.code == "KGX"


@pytest.mark.parametrize(("typo", "code"), [("Kings Cros", "KGX"), ("Cambrige North", "CMB")])
def test_fuzzy_typo_resolves_to_the_right_code(db, typo, code):
    match = _seeded(db).resolve(typo, "rail")
    assert match is not None
    assert match.code == code


def test_unrelated_name_does_not_resolve(db):
    assert _seeded(db).resolve("Atlantis Central", "rail") is None


# --- mode scoping --------------------------------------------------------------------------


def test_rail_mode_resolves_against_stations_only(db):
    resolver = _seeded(db)
    match = resolver.resolve("KGX", "rail")
    assert match is not None
    assert match.kind == "station"
    assert resolver.resolve("LHR", "rail") is None


def test_flight_mode_resolves_against_airports_only(db):
    resolver = _seeded(db)
    match = resolver.resolve("LHR", "flight")
    assert match is not None
    assert match.kind == "airport"
    assert resolver.resolve("KGX", "flight") is None


def test_station_name_does_not_cross_match_a_flight(db):
    assert _seeded(db).resolve("Cambridge North", "flight") is None


def test_airport_code_does_not_cross_match_rail(db):
    assert _seeded(db).resolve("LHR", "rail") is None


# --- resolve_draft -------------------------------------------------------------------------


def test_resolve_draft_fills_station_ids_and_marks_the_leg_pollable(db):
    leg = _seeded(db).resolve_draft("evt-rail-001", _rail_draft())
    assert leg.event_id == "evt-rail-001"
    assert leg.mode == "rail"
    assert leg.resolved is True
    assert leg.pollable is True
    assert leg.origin_station_id == "KGX"
    assert leg.dest_station_id == "EDB"
    assert leg.origin_airport_id is None
    assert leg.dest_airport_id is None
    assert leg.sched_departure == DEPARTURE


def test_resolve_draft_marks_an_unresolvable_origin_unresolved_and_logs(db, caplog):
    resolver = _seeded(db)
    draft = _rail_draft(origin_name="Atlantis Central")
    with caplog.at_level(logging.INFO):
        leg = resolver.resolve_draft("evt-unresolved-001", draft)
    assert leg.resolved is False
    assert leg.pollable is False
    assert "evt-unresolved-001" in caplog.text
    assert "Atlantis Central" in caplog.text


def test_resolve_draft_without_a_departure_time_is_not_pollable(db):
    leg = _seeded(db).resolve_draft("evt-no-time-001", _rail_draft(sched_departure=None))
    assert leg.resolved is True
    assert leg.pollable is False


def test_walk_draft_resolves_places_but_is_never_pollable(db):
    draft = LegDraft(
        mode="walk",
        origin_name="Cambridge North",
        dest_name="London Kings Cross",
        sched_departure=DEPARTURE,
    )
    leg = _seeded(db).resolve_draft("evt-walk-001", draft)
    assert leg.resolved is True
    assert leg.pollable is False


# --- seed / bundled data -------------------------------------------------------------------


def test_seed_is_idempotent_and_bundles_the_reference_data(db):
    resolver = Resolver(db)
    resolver.seed()
    counts = _row_counts(db)
    resolver.seed()
    assert _row_counts(db) == counts
    assert counts[0] > 0
    assert counts[1] > 0

    station_codes = {row["crs"] for row in db.query("SELECT crs FROM stations")}
    airport_codes = {row["iata"] for row in db.query("SELECT iata FROM airports")}
    assert {"KGX", "CMB", "EDB", "GLF"} <= station_codes
    assert {"LHR", "ZRH"} <= airport_codes


# --- normalise_name ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  London Kings Cross ", "london kings cross"),
        ("Zürich", "zurich"),
        ("Édimbourg", "edimbourg"),
        ("Cambridge North Station", "cambridge north"),
        ("Glenfinnan Railway", "glenfinnan"),
    ],
)
def test_normalise_name_lowercases_strips_accents_and_place_noise(raw, expected):
    assert normalise_name(raw) == expected
