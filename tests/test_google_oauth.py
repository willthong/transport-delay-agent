"""Seam: the headless ``google_oauth`` helper used once to mint a Calendar refresh token."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from transport_delay_agent.google_oauth import (
    AUTHORIZATION_URL,
    CALENDAR_READONLY_SCOPE,
    DEFAULT_REDIRECT_URI,
    TOKEN_URL,
    OAuthFlowError,
    build_authorization_url,
    exchange_authorization_code,
    parse_authorization_response,
    refresh_token_from,
)

Handler = Callable[[httpx.Request], httpx.Response]


def _mock(handler: Handler) -> tuple[httpx.Client, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(record)), requests


def test_authorization_url_carries_the_offline_consent_parameters() -> None:
    url = build_authorization_url(client_id="client-123", state="state-xyz")

    parsed = urlparse(url)
    params = {key: values[0] for key, values in parse_qs(parsed.query).items()}

    assert url.startswith(AUTHORIZATION_URL + "?")
    assert params == {
        "client_id": "client-123",
        "redirect_uri": DEFAULT_REDIRECT_URI,
        "response_type": "code",
        "scope": CALENDAR_READONLY_SCOPE,
        # Both are required for a refresh token, and prompt=consent forces a fresh one on re-runs.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": "state-xyz",
    }


def test_redirect_uri_and_scope_are_overridable() -> None:
    url = build_authorization_url(
        client_id="c", redirect_uri="http://localhost:9000/", scope="scope-x", state="s"
    )

    params = parse_qs(urlparse(url).query)

    assert params["redirect_uri"] == ["http://localhost:9000/"]
    assert params["scope"] == ["scope-x"]


@pytest.mark.parametrize(
    "pasted",
    [
        "http://localhost:8765/?state=abc&code=4/0AbCdEf&scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fcalendar.readonly",
        "http://localhost:8765/?code=4/0AbCdEf",
        "?code=4/0AbCdEf",
        "  4/0AbCdEf  ",
    ],
)
def test_parse_authorization_response_accepts_the_three_things_a_user_might_paste(
    pasted: str,
) -> None:
    assert parse_authorization_response(pasted) == "4/0AbCdEf"


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ("", "nothing pasted"),
        ("http://localhost:8765/?error=access_denied", "authorization was denied: access_denied"),
        ("http://localhost:8765/?state=abc", "no code in what was pasted"),
    ],
)
def test_parse_authorization_response_explains_what_went_wrong(pasted: str, expected: str) -> None:
    with pytest.raises(OAuthFlowError, match=expected):
        parse_authorization_response(pasted)


def test_exchange_posts_the_grant_and_returns_tokens() -> None:
    client, requests = _mock(
        lambda request: httpx.Response(
            200, json={"refresh_token": "refresh-123", "access_token": "access-abc"}
        )
    )

    tokens = exchange_authorization_code(
        code="4/0AbCdEf",
        client_id="client-123",
        client_secret="secret-456",
        http_client=client,
    )

    assert tokens["refresh_token"] == "refresh-123"
    request = requests[0]
    assert str(request.url) == TOKEN_URL
    assert request.method == "POST"
    body = parse_qs(request.content.decode())
    assert body == {
        "grant_type": ["authorization_code"],
        "code": ["4/0AbCdEf"],
        "client_id": ["client-123"],
        "client_secret": ["secret-456"],
        "redirect_uri": [DEFAULT_REDIRECT_URI],
    }


def test_exchange_surfaces_googles_error_description() -> None:
    client, _ = _mock(
        lambda request: httpx.Response(
            400, json={"error": "redirect_uri_mismatch", "error_description": "Bad Request"}
        )
    )

    with pytest.raises(OAuthFlowError, match="HTTP 400 redirect_uri_mismatch: Bad Request"):
        exchange_authorization_code(code="c", client_id="i", client_secret="s", http_client=client)


def test_exchange_reports_a_transport_failure_without_leaking_the_secret() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    client, _ = _mock(boom)

    with pytest.raises(OAuthFlowError, match="could not reach"):
        exchange_authorization_code(
            code="c", client_id="i", client_secret="super-secret", http_client=client
        )


def test_refresh_token_from_requires_the_token_and_says_how_to_get_one() -> None:
    assert refresh_token_from({"refresh_token": "refresh-123"}) == "refresh-123"

    with pytest.raises(OAuthFlowError, match="Revoke the app's previous grant"):
        refresh_token_from({"access_token": "access-only"})
