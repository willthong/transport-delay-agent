"""Seam: ``pollers/rail`` — LDBWS parsing, ``service_details``, and the rail poller.

LDBWS returns UK local clock times (``std``/``etd``/``atd`` as ``HH:MM``) alongside ``generatedAt``;
the fixtures below are ldb12 ``GetDepBoardWithDetailsResponse`` and ``GetServiceDetailsResponse``
envelopes in the real two-step shape. Tests never touch the network: ``service_details`` is
exercised through ``httpx.MockTransport``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from xml.etree import ElementTree

import httpx
import pytest

from transport_delay_agent.clock import FakeClock
from transport_delay_agent.config import Settings
from transport_delay_agent.models import CalendarEvent, Leg, LegStatus
from transport_delay_agent.notifier import HomeAssistantNotifier
from transport_delay_agent.pollers.base import ProviderError
from transport_delay_agent.pollers.rail import BoardService, LdbwsClient, RailPoller, RailService
from transport_delay_agent.repository import Repository

NOW = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
DEPARTURE = datetime(2025, 3, 3, 15, 0, tzinfo=UTC)
DELAYED_DEPARTURE = datetime(2025, 3, 3, 15, 12, tzinfo=UTC)
ACTUAL_DEPARTURE = datetime(2025, 3, 3, 15, 3, tzinfo=UTC)

ENDPOINT = "https://lite.realtime.nationalrail.co.uk/OpenLDBWS/ldb12.asmx"
OPERATOR = "London North Eastern Railway"
DEP_BOARD_ACTION = "http://thalesgroup.com/RTTI/2021-11-01/ldb/GetDepBoardWithDetails"
SERVICE_DETAILS_ACTION = "http://thalesgroup.com/RTTI/2021-11-01/ldb/GetServiceDetails"

FIXTURES = Path(__file__).parent / "fixtures" / "ldbws"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _request_values(request: httpx.Request) -> dict[str, str]:
    """Every leaf element of the request body, keyed by local name (namespace-agnostic)."""
    root = ElementTree.fromstring(request.content)
    return {_local_name(element.tag): element.text or "" for element in root.iter()}


def _client(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> LdbwsClient:
    return LdbwsClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _parsed(settings: Settings, fixture_name: str) -> list[RailService]:
    return LdbwsClient(settings).parse_service_details(_fixture(fixture_name))


def _board(
    settings: Settings,
    fixture_name: str,
    *,
    dest_crs: str | None = None,
    operator: str | None = None,
    sched_departure: datetime | None = None,
    reference: datetime | None = None,
) -> list[BoardService]:
    return LdbwsClient(settings).parse_departure_board(
        _fixture(fixture_name),
        dest_crs=dest_crs,
        operator=operator,
        sched_departure=sched_departure,
        reference=reference,
    )


def _is_dep_board(request: httpx.Request) -> bool:
    return b"GetDepBoardWithDetailsRequest" in request.content


def _board_then_details(
    board_fixture: str, details_fixture: str, requests: list[httpx.Request]
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        fixture = board_fixture if _is_dep_board(request) else details_fixture
        return httpx.Response(200, text=_fixture(fixture))

    return handle


# --- parsing ---------------------------------------------------------------


def test_parse_service_details_reads_an_on_time_service(settings: Settings) -> None:
    [service] = _parsed(settings, "get_service_details_on_time.xml")

    assert service.operator == OPERATOR
    assert service.origin_crs == "KGX"
    assert service.dest_crs == "LDS"
    assert service.scheduled_departure == DEPARTURE
    assert service.expected_departure == DEPARTURE
    assert service.actual_departure is None
    assert service.cancelled is False
    assert service.departed is False
    assert service.platform == "4"


def test_parse_service_details_reads_expected_departure_from_a_delayed_etd(
    settings: Settings,
) -> None:
    [service] = _parsed(settings, "get_service_details_delayed.xml")

    assert service.scheduled_departure == DEPARTURE
    assert service.expected_departure == DELAYED_DEPARTURE
    assert service.actual_departure is None
    assert service.cancelled is False
    assert service.departed is False


def test_parse_service_details_sets_actual_departure_and_departed_from_atd(
    settings: Settings,
) -> None:
    [service] = _parsed(settings, "get_service_details_departed.xml")

    assert service.scheduled_departure == DEPARTURE
    assert service.expected_departure == ACTUAL_DEPARTURE
    assert service.actual_departure == ACTUAL_DEPARTURE
    assert service.departed is True
    assert service.cancelled is False


def test_parse_service_details_marks_a_cancelled_etd(settings: Settings) -> None:
    [service] = _parsed(settings, "get_service_details_cancelled.xml")

    assert service.cancelled is True
    assert service.departed is False
    assert service.scheduled_departure == DEPARTURE
    assert service.expected_departure is None
    assert service.actual_departure is None
    assert service.platform is None


def test_parse_service_details_reads_origin_and_destination_from_their_location_rows(
    settings: Settings,
) -> None:
    [service] = _parsed(settings, "get_service_details_on_time.xml")

    # The origin is the KGX row, not the LDS destination; the Peterborough/Doncaster calling
    # points and the result-level nrccMessages must not become the destination.
    assert service.origin_crs == "KGX"
    assert service.dest_crs == "LDS"


# --- departure board parsing ----------------------------------------------


def test_parse_departure_board_reads_the_service_rows(settings: Settings) -> None:
    [row] = _board(settings, "dep_board_on_time.xml")

    assert row.service_id == "gr-1500-lds"
    assert row.service.operator == OPERATOR
    assert row.service.origin_crs == "KGX"
    assert row.service.dest_crs == "LDS"
    assert row.service.scheduled_departure == DEPARTURE
    assert row.service.expected_departure == DEPARTURE
    assert row.service.platform == "4"


def test_parse_departure_board_picks_the_destination_and_operator_match(
    settings: Settings,
) -> None:
    rows = _board(
        settings,
        "dep_board_multiple_services.xml",
        dest_crs="LDS",
        operator=OPERATOR,
        sched_departure=DEPARTURE,
    )

    # The destination is required, so Cambridge and Newcastle are ignored. The operator match
    # outranks the Hull Trains service at the same time, and the nearest scheduled time wins.
    assert {row.service.dest_crs for row in rows} == {"LDS"}
    assert rows[0].service_id == "gr-1500-lds"
    assert rows[0].service.platform == "4"
    assert rows[0].service.operator == OPERATOR


def test_parse_departure_board_returns_an_empty_list_for_an_empty_board(
    settings: Settings,
) -> None:
    assert _board(settings, "dep_board_empty.xml") == []


# --- service_details (SOAP client) ----------------------------------------


def test_service_details_posts_the_dep_board_then_service_details_with_access_token(
    settings: Settings,
) -> None:
    requests: list[httpx.Request] = []
    client = _client(
        settings,
        _board_then_details("dep_board_on_time.xml", "get_service_details_on_time.xml", requests),
    )

    service = client.service_details("KGX", "LDS", OPERATOR, DEPARTURE)

    # Step 1 searches the departure board; step 2 asks for the chosen service's details.
    assert len(requests) == 2
    board_request, details_request = requests
    assert board_request.method == "POST"
    assert str(board_request.url) == ENDPOINT
    assert board_request.headers["Content-Type"].startswith("text/xml")
    assert board_request.headers["SOAPAction"] == DEP_BOARD_ACTION
    assert b"GetDepBoardWithDetailsRequest" in board_request.content

    board_values = _request_values(board_request)
    assert board_values["TokenValue"] == "test-ldbws-api-key"
    assert board_values["crs"] == "KGX"
    assert board_values["filterCrs"] == "LDS"
    assert board_values["filterType"] == "to"
    assert board_values["timeOffset"] == "0"
    assert board_values["timeWindow"] == "120"
    assert int(board_values["numRows"]) >= 10

    assert details_request.method == "POST"
    assert details_request.headers["SOAPAction"] == SERVICE_DETAILS_ACTION
    assert b"GetServiceDetailsRequest" in details_request.content
    details_values = _request_values(details_request)
    assert details_values["TokenValue"] == "test-ldbws-api-key"
    assert details_values["serviceID"] == "gr-1500-lds"

    assert service is not None
    assert service.origin_crs == "KGX"
    assert service.dest_crs == "LDS"
    assert service.scheduled_departure == DEPARTURE
    assert service.platform == "4"


def test_service_details_selects_the_service_matching_operator_crs_and_time(
    settings: Settings,
) -> None:
    requests: list[httpx.Request] = []
    client = _client(
        settings,
        _board_then_details(
            "dep_board_multiple_services.xml", "get_service_details_on_time.xml", requests
        ),
    )

    service = client.service_details("KGX", "LDS", OPERATOR, DEPARTURE)

    assert service is not None
    assert (service.origin_crs, service.dest_crs) == ("KGX", "LDS")
    assert service.operator == OPERATOR
    assert service.scheduled_departure == DEPARTURE
    # The 15:00 Kings Cross -> Leeds service (platform 4), not the Hull Trains service at the
    # same time, the 15:30 Leeds service, the Newcastle service, or the Great Northern service.
    assert service.platform == "4"
    assert _request_values(requests[-1])["serviceID"] == "gr-1500-lds"

    assert client.service_details("KGX", "EDB", OPERATOR, DEPARTURE) is None
    # A destination with no board row is a genuine no-match: no second call is made.
    assert len(requests) == 3
    assert _is_dep_board(requests[-1])


def test_service_details_falls_back_to_the_board_row_when_details_fail(
    settings: Settings,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if _is_dep_board(request):
            return httpx.Response(200, text=_fixture("dep_board_delayed.xml"))
        return httpx.Response(500, text="upstream exploded")

    service = _client(settings, handler).service_details("KGX", "LDS", OPERATOR, DEPARTURE)

    assert len(requests) == 2
    assert service is not None
    assert service.scheduled_departure == DEPARTURE
    assert service.expected_departure == DELAYED_DEPARTURE
    assert service.platform == "4"
    assert service.cancelled is False


def test_service_details_raises_provider_error_when_the_board_is_unavailable(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream exploded")

    with pytest.raises(ProviderError):
        _client(settings, handler).service_details("KGX", "LDS", OPERATOR, DEPARTURE)


@pytest.mark.parametrize(
    ("board_fixture", "details_fixture", "scheduled", "expected"),
    [
        # 14:00 London wall-clock in BST is 13:00Z.
        (
            "dep_board_bst.xml",
            "get_service_details_bst.xml",
            datetime(2025, 6, 1, 13, 0, tzinfo=UTC),
            datetime(2025, 6, 1, 13, 0, tzinfo=UTC),
        ),
        # 14:00 London wall-clock in GMT is 14:00Z.
        (
            "dep_board_gmt.xml",
            "get_service_details_gmt.xml",
            datetime(2025, 1, 15, 14, 0, tzinfo=UTC),
            datetime(2025, 1, 15, 14, 0, tzinfo=UTC),
        ),
    ],
)
def test_service_details_resolves_hh_mm_against_europe_london(
    settings: Settings,
    board_fixture: str,
    details_fixture: str,
    scheduled: datetime,
    expected: datetime,
) -> None:
    requests: list[httpx.Request] = []
    service = _client(
        settings, _board_then_details(board_fixture, details_fixture, requests)
    ).service_details("KGX", "LDS", OPERATOR, scheduled)

    assert service is not None
    assert service.scheduled_departure == expected


@pytest.mark.parametrize(
    ("fixture_name", "expected"),
    [
        ("dep_board_bst.xml", datetime(2025, 6, 1, 13, 0, tzinfo=UTC)),
        ("dep_board_gmt.xml", datetime(2025, 1, 15, 14, 0, tzinfo=UTC)),
    ],
)
def test_parse_departure_board_falls_back_to_generated_at_for_the_london_date(
    settings: Settings, fixture_name: str, expected: datetime
) -> None:
    [row] = _board(settings, fixture_name)

    assert row.service.scheduled_departure == expected


# --- RailPoller -----------------------------------------------------------


class StubLdbwsClient:
    """Client double: returns one canned service (or None) and records the lookup."""

    def __init__(self, service: RailService | None) -> None:
        self.service = service
        self.calls: list[tuple[str, str, str | None, datetime]] = []

    def service_details(
        self,
        origin_crs: str,
        dest_crs: str,
        operator: str | None,
        sched_departure: datetime,
    ) -> RailService | None:
        self.calls.append((origin_crs, dest_crs, operator, sched_departure))
        return self.service

    def parse_service_details(self, xml: str) -> list[RailService]:
        raise NotImplementedError


class RecordingNotifier:
    """Notifier double: records every observation and whether a notification fired.

    ``observe`` returns ``False`` by default: the silent cases assert that the poller
    called it while no notification went out.
    """

    def __init__(self, *, notifies: bool = False) -> None:
        self.calls: list[tuple[Leg, LegStatus]] = []
        self.notifies = notifies
        self.notified: list[LegStatus] = []

    def observe(self, leg: Leg, status: LegStatus) -> bool:
        self.calls.append((leg, status))
        if self.notifies:
            self.notified.append(status)
            return True
        return False


def _stored_leg(repository: Repository) -> Leg:
    event = CalendarEvent(
        id="evt-rail-1",
        updated=NOW,
        summary="Train to Leeds",
        description="Take the 15:00 from London Kings Cross to Leeds",
        location="London Kings Cross",
        start=DEPARTURE,
        end=DEPARTURE + timedelta(hours=3),
        content_hash="hash-rail-1",
    )
    repository.upsert_event(event)
    [leg] = repository.replace_legs(
        event.id,
        [
            Leg(
                event_id=event.id,
                mode="rail",
                operator=OPERATOR,
                origin_name="London Kings Cross",
                origin_station_id="KGX",
                origin_airport_id=None,
                dest_name="Leeds",
                dest_station_id="LDS",
                dest_airport_id=None,
                sched_departure=DEPARTURE,
                sched_arrival=None,
                flight_number=None,
                resolved=True,
                pollable=True,
                raw={},
            )
        ],
    )
    return leg


def _poller(
    leg: Leg,
    client: StubLdbwsClient | LdbwsClient,
    *,
    repository: Repository,
    notifier: RecordingNotifier,
    settings: Settings,
    clock: FakeClock,
) -> RailPoller:
    return RailPoller(
        leg,
        repository=repository,
        notifier=cast(HomeAssistantNotifier, notifier),
        settings=settings,
        clock=clock,
        client=client,
    )


def test_poll_maps_a_delayed_service_to_delay_minutes_and_notifies_once(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    client = StubLdbwsClient(
        RailService(
            operator=OPERATOR,
            origin_crs="KGX",
            dest_crs="LDS",
            scheduled_departure=DEPARTURE,
            expected_departure=DELAYED_DEPARTURE,
            actual_departure=None,
            cancelled=False,
            departed=False,
            platform="4",
        )
    )
    notifier = RecordingNotifier()
    poller = _poller(
        leg, client, repository=repository, notifier=notifier, settings=settings, clock=fake_clock
    )
    poller.start()
    polled_at = DELAYED_DEPARTURE

    status = poller.poll(polled_at)

    assert status == LegStatus(
        status="delayed",
        sched_departure=DEPARTURE,
        expected_departure=DELAYED_DEPARTURE,
        actual_departure=None,
        delay_minutes=12,
        platform="4",
        observed_at=polled_at,
    )
    assert client.calls == [("KGX", "LDS", OPERATOR, DEPARTURE)]
    assert len(notifier.calls) == 1
    notified_leg, notified_status = notifier.calls[0]
    assert notified_leg.id == leg.id
    assert notified_status == status


def test_poll_does_not_notify_an_on_time_service(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    client = StubLdbwsClient(
        RailService(
            operator=OPERATOR,
            origin_crs="KGX",
            dest_crs="LDS",
            scheduled_departure=DEPARTURE,
            expected_departure=DEPARTURE,
            actual_departure=None,
            cancelled=False,
            departed=False,
            platform="4",
        )
    )
    notifier = RecordingNotifier()
    poller = _poller(
        leg, client, repository=repository, notifier=notifier, settings=settings, clock=fake_clock
    )
    poller.start()
    polled_at = DEPARTURE - timedelta(minutes=5)

    status = poller.poll(polled_at)

    assert status == LegStatus(
        status="on_time",
        sched_departure=DEPARTURE,
        expected_departure=DEPARTURE,
        actual_departure=None,
        delay_minutes=0,
        platform="4",
        observed_at=polled_at,
    )
    assert notifier.calls == [(leg, status)]
    assert notifier.notified == []
    assert poller.finished is False


def test_poll_maps_a_cancelled_service_notifies_once_and_finishes_the_poller(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    client = StubLdbwsClient(
        RailService(
            operator=OPERATOR,
            origin_crs="KGX",
            dest_crs="LDS",
            scheduled_departure=DEPARTURE,
            expected_departure=None,
            actual_departure=None,
            cancelled=True,
            departed=False,
            platform=None,
        )
    )
    notifier = RecordingNotifier()
    poller = _poller(
        leg, client, repository=repository, notifier=notifier, settings=settings, clock=fake_clock
    )
    poller.start()
    polled_at = DEPARTURE - timedelta(minutes=5)

    status = poller.poll(polled_at)

    assert status == LegStatus(
        status="cancelled",
        sched_departure=DEPARTURE,
        expected_departure=None,
        actual_departure=None,
        delay_minutes=None,
        platform=None,
        observed_at=polled_at,
    )
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1].status == "cancelled"
    assert poller.finished is True
    assert repository.active_poller_leg_ids() == []


def test_poll_maps_a_departed_service_notifies_once_and_finishes_the_poller(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    client = StubLdbwsClient(
        RailService(
            operator=OPERATOR,
            origin_crs="KGX",
            dest_crs="LDS",
            scheduled_departure=DEPARTURE,
            expected_departure=ACTUAL_DEPARTURE,
            actual_departure=ACTUAL_DEPARTURE,
            cancelled=False,
            departed=True,
            platform="4",
        )
    )
    notifier = RecordingNotifier()
    poller = _poller(
        leg, client, repository=repository, notifier=notifier, settings=settings, clock=fake_clock
    )
    poller.start()
    polled_at = ACTUAL_DEPARTURE + timedelta(minutes=2)

    status = poller.poll(polled_at)

    assert status == LegStatus(
        status="departed",
        sched_departure=DEPARTURE,
        expected_departure=ACTUAL_DEPARTURE,
        actual_departure=ACTUAL_DEPARTURE,
        delay_minutes=3,
        platform="4",
        observed_at=polled_at,
    )
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1].status == "departed"
    assert poller.finished is True
    assert repository.active_poller_leg_ids() == []


# --- not-found retirement -------------------------------------------------


def test_poll_before_scheduled_plus_thirty_minutes_treats_a_miss_as_transient(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    assert leg.id is not None
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        StubLdbwsClient(None),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    next_due_before = repository.poller_next_due(leg.id)
    polled_at = DEPARTURE + timedelta(minutes=10)

    status = poller.poll(polled_at)

    assert status.status == "unknown"
    assert status.delay_minutes is None
    assert status.observed_at == polled_at
    assert notifier.calls == []
    assert notifier.notified == []
    assert poller.finished is False
    assert repository.active_poller_leg_ids() == [leg.id]
    assert repository.poller_next_due(leg.id) == next_due_before


def test_poll_after_scheduled_plus_thirty_minutes_notifies_once_and_retires(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    assert leg.id is not None
    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        StubLdbwsClient(None),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    polled_at = DEPARTURE + timedelta(minutes=31)

    status = poller.poll(polled_at)

    assert status.status == "not_found"
    assert len(notifier.calls) == 1
    # The notifier owns the wording: a not_found observation becomes the
    # "couldn't find this service" notification.
    assert notifier.calls[0][1].status == "not_found"
    assert poller.finished is True
    assert repository.active_poller_leg_ids() == []

    # A second poll must not fire the notification again.
    poller.poll(polled_at + timedelta(minutes=29))
    assert len(notifier.calls) == 1


# --- provider outage -------------------------------------------------------


def test_poll_treats_a_provider_outage_as_unknown_and_keeps_the_leg(
    repository: Repository, settings: Settings, fake_clock: FakeClock
) -> None:
    leg = _stored_leg(repository)
    assert leg.id is not None
    requests: list[httpx.Request] = []
    outage = {"down": True}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if outage["down"]:
            return httpx.Response(500, text="upstream exploded")
        fixture = (
            "dep_board_on_time.xml" if _is_dep_board(request) else "get_service_details_on_time.xml"
        )
        return httpx.Response(200, text=_fixture(fixture))

    notifier = RecordingNotifier()
    poller = _poller(
        leg,
        _client(settings, handler),
        repository=repository,
        notifier=notifier,
        settings=settings,
        clock=fake_clock,
    )
    poller.start()
    polled_at = DEPARTURE + timedelta(minutes=31)

    status = poller.poll(polled_at)

    # A provider outage is not a no-match: unknown, silent, live, and retried later.
    assert status.status == "unknown"
    assert status.observed_at == polled_at
    assert notifier.calls == []
    assert poller.finished is False
    assert repository.active_poller_leg_ids() == [leg.id]

    outage["down"] = False
    recovered = poller.poll(polled_at + timedelta(minutes=5))

    assert recovered.status == "on_time"
    assert len(notifier.calls) == 1
    assert poller.finished is False
    assert repository.active_poller_leg_ids() == [leg.id]
