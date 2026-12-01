"""Reference-data resolver: place names to CRS/IATA codes.

The bundled ``data/*.json`` files are the only source of truth. Matching never leaves the database:
exact code, exact normalised name, alias, then a conservative fuzzy pass over the same table.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from importlib.resources import files
from typing import Any, Literal

from .db import Database
from .models import Leg, LegDraft, Mode, PlaceMatch

logger = logging.getLogger(__name__)

DATA_DIR = "data"
STATIONS_FILE = "stations.json"
AIRPORTS_FILE = "airports.json"

Kind = Literal["station", "airport"]

#: Below this SequenceMatcher ratio a name is not considered a fuzzy match at all.
FUZZY_THRESHOLD = 0.85

#: Words that carry no discriminating information for place matching.
GENERIC_TOKENS = frozenset({"station", "railway", "rail", "airport", "international"})

#: Modes that are polled as rail legs; everything except flights matches the station table.
FLIGHT_MODE: Mode = "flight"
POLLABLE_MODES: frozenset[Mode] = frozenset({"rail", "flight"})


def normalise_name(name: str) -> str:
    """Lowercase, strip accents/punctuation and the words "railway"/"station"."""
    decomposed = unicodedata.normalize("NFKD", name)
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = without_accents.lower().replace("'", "").replace("\u2019", "")
    words = "".join(ch if ch.isalnum() else " " for ch in cleaned).split()
    return " ".join(word for word in words if word not in GENERIC_TOKENS)


@dataclass(frozen=True)
class _Place:
    kind: Kind
    code: str
    name: str
    keys: tuple[str, ...]

    def score(self, wanted: str) -> float:
        return max(SequenceMatcher(None, wanted, key).ratio() for key in self.keys)

    def match(self, wanted: str) -> PlaceMatch:
        return PlaceMatch(kind=self.kind, code=self.code, name=self.name)


def _keys(name: str, aliases: str) -> tuple[str, ...]:
    keys: list[str] = []
    for candidate in [name, *aliases.split("|")]:
        key = normalise_name(candidate)
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def _read_package_json(filename: str) -> list[dict[str, Any]]:
    """Read a bundled data file from the installed package (never from the cwd)."""
    resource = files("transport_delay_agent").joinpath(DATA_DIR).joinpath(filename)
    payload = json.loads(resource.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError(f"{filename} must contain a JSON array")
    return payload


def _aliases_text(entry: Mapping[str, Any]) -> str:
    aliases = entry.get("aliases", [])
    if isinstance(aliases, str):
        return aliases
    return "|".join(str(alias) for alias in aliases)


class Resolver:
    """Matches leg place names against the bundled station/airport reference data."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def seed(self) -> None:
        """Load the bundled ``data/*.json`` reference data into ``stations``/``airports``."""
        stations = [
            (str(entry["crs"]), str(entry["name"]), _aliases_text(entry))
            for entry in _read_package_json(STATIONS_FILE)
        ]
        airports = [
            (str(entry["iata"]), str(entry["name"]), _aliases_text(entry))
            for entry in _read_package_json(AIRPORTS_FILE)
        ]
        with self.db.transaction() as connection:
            connection.executemany(
                "INSERT INTO stations (crs, name, aliases) VALUES (?, ?, ?) "
                "ON CONFLICT(crs) DO UPDATE SET name = excluded.name, aliases = excluded.aliases",
                stations,
            )
            connection.executemany(
                "INSERT INTO airports (iata, name, aliases) VALUES (?, ?, ?) "
                "ON CONFLICT(iata) DO UPDATE SET name = excluded.name, aliases = excluded.aliases",
                airports,
            )
        logger.info("seeded reference data stations=%d airports=%d", len(stations), len(airports))

    def resolve(self, name: str, mode: Mode) -> PlaceMatch | None:
        """Match ``name`` against stations for rail or airports for flight."""
        wanted = normalise_name(name)
        if not wanted:
            return None
        places = self._places(mode)
        code = name.strip().upper()
        if code:
            for place in places:
                if place.code == code:
                    return place.match(wanted)
        for place in places:
            if wanted in place.keys:
                return place.match(wanted)
        return self._fuzzy(wanted, places)

    def resolve_draft(self, event_id: str, draft: LegDraft) -> Leg:
        """Resolve both ends of ``draft`` and derive ``resolved``/``pollable``."""
        origin = self.resolve(draft.origin_name, draft.mode)
        dest = self.resolve(draft.dest_name, draft.mode)
        for end, name, match in (
            ("origin", draft.origin_name, origin),
            ("destination", draft.dest_name, dest),
        ):
            if match is None:
                logger.warning(
                    "unresolved leg place event_id=%s end=%s mode=%s name=%r",
                    event_id,
                    end,
                    draft.mode,
                    name,
                )
        resolved = origin is not None and dest is not None
        pollable = resolved and draft.mode in POLLABLE_MODES and draft.sched_departure is not None
        logger.info(
            "resolved leg event_id=%s mode=%s origin=%s destination=%s resolved=%s pollable=%s",
            event_id,
            draft.mode,
            origin.code if origin else None,
            dest.code if dest else None,
            resolved,
            pollable,
        )
        return Leg(
            event_id=event_id,
            mode=draft.mode,
            operator=draft.operator,
            origin_name=draft.origin_name,
            origin_station_id=_code(origin, "station"),
            origin_airport_id=_code(origin, "airport"),
            dest_name=draft.dest_name,
            dest_station_id=_code(dest, "station"),
            dest_airport_id=_code(dest, "airport"),
            sched_departure=draft.sched_departure,
            sched_arrival=draft.sched_arrival,
            flight_number=draft.flight_number,
            resolved=resolved,
            pollable=pollable,
            raw=dict(draft.raw),
        )

    def _places(self, mode: Mode) -> list[_Place]:
        if mode == FLIGHT_MODE:
            rows = self.db.query("SELECT iata AS code, name, aliases FROM airports")
            kind: Kind = "airport"
        else:
            rows = self.db.query("SELECT crs AS code, name, aliases FROM stations")
            kind = "station"
        return [
            _Place(
                kind=kind,
                code=str(row["code"]),
                name=str(row["name"]),
                keys=_keys(str(row["name"]), str(row["aliases"])),
            )
            for row in rows
        ]

    def _fuzzy(self, wanted: str, places: Iterable[_Place]) -> PlaceMatch | None:
        best: _Place | None = None
        best_score = 0.0
        for place in places:
            score = place.score(wanted)
            if score > best_score:
                best, best_score = place, score
        if best is None or best_score < FUZZY_THRESHOLD:
            return None
        logger.info("fuzzy place match name=%r code=%s score=%.3f", wanted, best.code, best_score)
        return best.match(wanted)


def _code(match: PlaceMatch | None, kind: Kind) -> str | None:
    if match is None or match.kind != kind:
        return None
    return match.code
