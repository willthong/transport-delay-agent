"""Rail poller seam: LDBWS departure board + service details in, ``LegStatus`` out."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx

from ..clock import Clock
from ..config import Settings
from ..models import Leg, LegStatus
from ..notifier import HomeAssistantNotifier
from ..repository import Repository
from .base import ProviderError, TravelPoller

logger = logging.getLogger(__name__)

LDBWS_ENDPOINT = "https://lite.realtime.nationalrail.co.uk/OpenLDBWS/ldb12.asmx"
SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
TOKEN_NS = "http://thalesgroup.com/RTTI/2013-11-28/Token/types"
LDB_NS = "http://thalesgroup.com/RTTI/2015-05-14/ldb/"
DEP_BOARD_SOAP_ACTION = "http://thalesgroup.com/RTTI/2021-11-01/ldb/GetDepBoardWithDetails"
SERVICE_DETAILS_SOAP_ACTION = "http://thalesgroup.com/RTTI/2021-11-01/ldb/GetServiceDetails"

LONDON = ZoneInfo("Europe/London")
BOARD_ROWS = 10
BOARD_WINDOW_MINUTES = 120
NOT_FOUND_GRACE = timedelta(minutes=30)

_TERMINAL = frozenset({"cancelled", "departed"})

_BOARD_ENVELOPE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="{soap}">'
    "<soap:Header>"
    '<AccessToken xmlns="{token}"><TokenValue>{token_value}</TokenValue></AccessToken>'
    "</soap:Header>"
    "<soap:Body>"
    '<GetDepBoardWithDetailsRequest xmlns="{ldb}">'
    "<numRows>{num_rows}</numRows>"
    "<crs>{crs}</crs>"
    "<filterCrs>{filter_crs}</filterCrs>"
    "<filterType>to</filterType>"
    "<timeOffset>0</timeOffset>"
    "<timeWindow>{time_window}</timeWindow>"
    "</GetDepBoardWithDetailsRequest>"
    "</soap:Body>"
    "</soap:Envelope>"
)

_DETAILS_ENVELOPE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="{soap}">'
    "<soap:Header>"
    '<AccessToken xmlns="{token}"><TokenValue>{token_value}</TokenValue></AccessToken>'
    "</soap:Header>"
    "<soap:Body>"
    '<GetServiceDetailsRequest xmlns="{ldb}">'
    "<serviceID>{service_id}</serviceID>"
    "</GetServiceDetailsRequest>"
    "</soap:Body>"
    "</soap:Envelope>"
)


@dataclass(frozen=True)
class RailService:
    """One LDBWS service: what it is scheduled to do and what it is actually doing."""

    operator: str | None
    origin_crs: str | None
    dest_crs: str | None
    scheduled_departure: datetime | None
    expected_departure: datetime | None
    actual_departure: datetime | None
    cancelled: bool
    departed: bool
    platform: str | None


@dataclass(frozen=True)
class BoardService:
    """One departure-board row: the service id and the summary LDBWS shows for it."""

    service_id: str
    service: RailService


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ElementTree.Element | None) -> str | None:
    if element is None or element.text is None:
        return None
    value = element.text.strip()
    return value or None


def _child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    for child in element:
        if _local_name(child.tag) == name:
            return child
    return None


def _descendant(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    for descendant in element.iter():
        if _local_name(descendant.tag) == name:
            return descendant
    return None


def _london_time(reference: datetime | None, value: str | None) -> datetime | None:
    """Resolve an LDBWS ``HH:MM`` London wall-clock time on the reference day to UTC."""
    if reference is None or value is None:
        return None
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    day = reference.astimezone(LONDON).date()
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=LONDON)
    return local.astimezone(UTC)


def _generated_day(result: ElementTree.Element) -> datetime | None:
    text = _text(_child(result, "generatedAt"))
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return None


def _is_cancelled(element: ElementTree.Element) -> bool:
    return (_text(_child(element, "isCancelled")) or "").casefold() == "true"


def _location_crs(service: ElementTree.Element, wrapper: str) -> str | None:
    holder = _child(service, wrapper)
    if holder is None:
        return None
    return _text(_descendant(holder, "crs"))


def _operator_matches(expected: str | None, actual: str | None) -> bool:
    if expected is None:
        return True
    if actual is None:
        return False
    return expected.strip().casefold() == actual.strip().casefold()


def _distance(scheduled: datetime | None, wanted: datetime | None) -> float:
    if scheduled is None or wanted is None:
        return float("inf")
    return abs((scheduled - wanted).total_seconds())


def _parse_board_row(service: ElementTree.Element, day: datetime | None) -> BoardService | None:
    service_id = _text(_child(service, "serviceID"))
    if service_id is None:
        return None
    etd = _text(_child(service, "etd"))
    scheduled = _london_time(day, _text(_child(service, "std")))
    cancelled = _is_cancelled(service) or (etd or "").casefold() == "cancelled"
    expected: datetime | None = None
    if not cancelled:
        expected = _london_time(day, etd) or scheduled
    return BoardService(
        service_id=service_id,
        service=RailService(
            operator=_text(_child(service, "operator")),
            origin_crs=_location_crs(service, "origin"),
            dest_crs=_location_crs(service, "destination"),
            scheduled_departure=scheduled,
            expected_departure=expected,
            actual_departure=None,
            cancelled=cancelled,
            departed=False,
            platform=_text(_child(service, "platform")),
        ),
    )


def _location_rows(result: ElementTree.Element) -> list[ElementTree.Element]:
    locations = _child(result, "locations")
    if locations is None:
        return []
    return [row for row in locations if _local_name(row.tag) == "location"]


def _parse_origin_location(result: ElementTree.Element, day: datetime | None) -> RailService:
    rows = _location_rows(result)
    origin_crs = _text(_child(result, "crs"))
    origin = next(
        (row for row in rows if _text(_child(row, "crs")) == origin_crs),
        rows[0],
    )
    etd = _text(_child(origin, "etd"))
    scheduled = _london_time(day, _text(_child(origin, "std")))
    actual = _london_time(day, _text(_child(origin, "atd")))
    cancelled = (
        _is_cancelled(result) or _is_cancelled(origin) or (etd or "").casefold() == "cancelled"
    )

    expected: datetime | None = None
    if not cancelled:
        expected = _london_time(day, etd)
        if expected is None:
            expected = scheduled
    if actual is not None:
        expected = actual

    dest_crs = _text(_child(rows[-1], "crs")) if len(rows) > 1 else None
    return RailService(
        operator=_text(_child(result, "operator")),
        origin_crs=_text(_child(origin, "crs")),
        dest_crs=dest_crs,
        scheduled_departure=scheduled,
        expected_departure=expected,
        actual_departure=actual,
        cancelled=cancelled,
        departed=actual is not None,
        platform=_text(_child(origin, "platform")),
    )


def _merge_with_board(board: RailService, details: RailService) -> RailService:
    """Service details win; the board row fills any gap so a partial response is still useful."""
    expected = details.expected_departure
    if not details.cancelled and expected is None and not board.cancelled:
        expected = board.expected_departure
    return RailService(
        operator=details.operator or board.operator,
        origin_crs=details.origin_crs or board.origin_crs,
        dest_crs=details.dest_crs or board.dest_crs,
        scheduled_departure=details.scheduled_departure or board.scheduled_departure,
        expected_departure=expected,
        actual_departure=details.actual_departure,
        cancelled=details.cancelled,
        departed=details.departed,
        platform=details.platform or board.platform,
    )


class LdbwsClient:
    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        self.settings = settings
        self._http = http_client or httpx.Client(timeout=settings.http_timeout_seconds)

    def service_details(
        self,
        origin_crs: str,
        dest_crs: str,
        operator: str | None,
        sched_departure: datetime,
    ) -> RailService | None:
        try:
            board_xml = self._post(
                self._board_envelope(origin_crs, dest_crs),
                soap_action=DEP_BOARD_SOAP_ACTION,
            )
            candidates = self.parse_departure_board(
                board_xml,
                dest_crs=dest_crs,
                operator=operator,
                sched_departure=sched_departure,
                reference=sched_departure,
            )
        except (httpx.HTTPError, ElementTree.ParseError, ValueError) as exc:
            logger.warning(
                "ldbws departure board unavailable origin=%s dest=%s scheduled=%s error=%s",
                origin_crs,
                dest_crs,
                sched_departure,
                exc,
            )
            raise ProviderError(f"ldbws departure board unavailable: {exc}") from exc

        if not candidates:
            logger.info(
                "ldbws no matching service origin=%s dest=%s operator=%s scheduled=%s",
                origin_crs,
                dest_crs,
                operator,
                sched_departure,
            )
            return None

        board = candidates[0].service
        try:
            details_xml = self._post(
                self._details_envelope(candidates[0].service_id),
                soap_action=SERVICE_DETAILS_SOAP_ACTION,
            )
            details = self.parse_service_details(details_xml, reference=sched_departure)
        except (httpx.HTTPError, ElementTree.ParseError, ValueError) as exc:
            logger.warning(
                "ldbws service details unavailable service_id=%s fallback=board error=%s",
                candidates[0].service_id,
                exc,
            )
            return board

        if not details:
            logger.warning(
                "ldbws service details had no location rows service_id=%s fallback=board",
                candidates[0].service_id,
            )
            return board
        return _merge_with_board(board, details[0])

    def parse_departure_board(
        self,
        xml: str,
        *,
        dest_crs: str | None = None,
        operator: str | None = None,
        sched_departure: datetime | None = None,
        reference: datetime | None = None,
    ) -> list[BoardService]:
        """Parse ``GetDepBoardWithDetailsResponse`` rows, ranked when selection fields are given."""
        root = ElementTree.fromstring(xml)
        if _descendant(root, "Fault") is not None:
            raise ValueError("ldbws soap fault")
        result = _descendant(root, "GetStationBoardResult")
        if result is None:
            return []
        day = reference or _generated_day(result)
        train_services = _child(result, "trainServices")
        rows: list[BoardService] = []
        if train_services is not None:
            for service in train_services:
                if _local_name(service.tag) != "service":
                    continue
                row = _parse_board_row(service, day)
                if row is not None:
                    rows.append(row)

        if dest_crs is not None:
            rows = [row for row in rows if row.service.dest_crs == dest_crs]
        if operator is not None or sched_departure is not None:
            rows = sorted(
                rows,
                key=lambda row: (
                    0 if _operator_matches(operator, row.service.operator) else 1,
                    _distance(row.service.scheduled_departure, sched_departure),
                ),
            )
        return rows

    def parse_service_details(
        self, xml: str, *, reference: datetime | None = None
    ) -> list[RailService]:
        """Parse the origin location row from ``GetServiceDetailsResponse``."""
        root = ElementTree.fromstring(xml)
        if _descendant(root, "Fault") is not None:
            raise ValueError("ldbws soap fault")
        result = _descendant(root, "GetServiceDetailsResult")
        if result is None or not _location_rows(result):
            return []
        day = reference or _generated_day(result)
        return [_parse_origin_location(result, day)]

    def _board_envelope(self, origin_crs: str, dest_crs: str) -> str:
        return _BOARD_ENVELOPE.format(
            soap=SOAP_ENV,
            token=TOKEN_NS,
            ldb=LDB_NS,
            token_value=escape(self.settings.ldbws_api_key.get_secret_value()),
            num_rows=BOARD_ROWS,
            crs=escape(origin_crs),
            filter_crs=escape(dest_crs),
            time_window=BOARD_WINDOW_MINUTES,
        )

    def _details_envelope(self, service_id: str) -> str:
        return _DETAILS_ENVELOPE.format(
            soap=SOAP_ENV,
            token=TOKEN_NS,
            ldb=LDB_NS,
            token_value=escape(self.settings.ldbws_api_key.get_secret_value()),
            service_id=escape(service_id),
        )

    def _post(self, body: str, *, soap_action: str) -> str:
        response = self._http.post(
            LDBWS_ENDPOINT,
            content=body.encode("utf-8"),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": soap_action},
        )
        response.raise_for_status()
        return response.text


class ServiceDetailsClient(Protocol):
    """The one LDBWS operation the poller needs; ``LdbwsClient`` satisfies it."""

    def service_details(
        self,
        origin_crs: str,
        dest_crs: str,
        operator: str | None,
        sched_departure: datetime,
    ) -> RailService | None: ...


class RailPoller(TravelPoller):
    def __init__(
        self,
        leg: Leg,
        *,
        repository: Repository,
        notifier: HomeAssistantNotifier,
        settings: Settings,
        clock: Clock,
        client: ServiceDetailsClient | None = None,
    ) -> None:
        super().__init__(
            leg,
            repository=repository,
            notifier=notifier,
            settings=settings,
            clock=clock,
        )
        self.client = client or LdbwsClient(settings)

    def poll(self, now: datetime) -> LegStatus:
        if self._finished:
            return LegStatus(
                status="unknown", sched_departure=self.leg.sched_departure, observed_at=now
            )
        try:
            service = self._lookup()
        except ProviderError as exc:
            logger.warning("rail provider error leg_id=%s error=%s", self.leg.id, exc)
            return LegStatus(
                status="unknown",
                sched_departure=self.leg.sched_departure,
                observed_at=now,
            )
        if service is None:
            return self._report_missing(now)

        status = self._leg_status(service, now)
        # Every real observation is persisted, including on_time: a recovery must clear
        # the previous delay so a later small delay is treated as entering delay again.
        self.notifier.observe(self.leg, status)
        if status.status in _TERMINAL:
            self.terminate()
        return status

    def _lookup(self) -> RailService | None:
        origin = self.leg.origin_station_id
        dest = self.leg.dest_station_id
        sched = self.leg.sched_departure
        if sched is None or not origin or not dest:
            return None
        return self.client.service_details(origin, dest, self.leg.operator, sched)

    def _leg_status(self, service: RailService, now: datetime) -> LegStatus:
        sched = service.scheduled_departure or self.leg.sched_departure
        if service.cancelled:
            return LegStatus(
                status="cancelled",
                sched_departure=sched,
                observed_at=now,
            )

        expected = service.actual_departure or service.expected_departure
        delay: int | None = None
        if expected is not None and sched is not None:
            delay = max(0, int((expected - sched).total_seconds() // 60))
        if service.departed:
            status = "departed"
        elif delay:
            status = "delayed"
        else:
            status = "on_time"
        return LegStatus(
            status=status,
            sched_departure=sched,
            expected_departure=expected,
            actual_departure=service.actual_departure,
            delay_minutes=delay,
            platform=service.platform,
            observed_at=now,
        )

    def _report_missing(self, now: datetime) -> LegStatus:
        sched = self.leg.sched_departure
        if sched is not None and now < sched + NOT_FOUND_GRACE:
            logger.info("rail service not found yet leg_id=%s scheduled=%s", self.leg.id, sched)
            return LegStatus(status="unknown", sched_departure=sched, observed_at=now)

        logger.info(
            "rail service still not found after grace leg_id=%s scheduled=%s retiring",
            self.leg.id,
            sched,
        )
        status = LegStatus(status="not_found", sched_departure=sched, observed_at=now)
        self.notifier.observe(self.leg, status)
        self.terminate()
        return status
