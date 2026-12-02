"""Headless OAuth 2.0 helper: mint a Google Calendar refresh token without a local browser.

The agent itself never runs this flow - it only ever spends the refresh token from ``.env``
(see :mod:`transport_delay_agent.calendar_client`). This module exists for the one-time setup
step, on a machine that may have no GUI: build the consent URL, print it, have the user approve
on any device that does have a browser, then exchange the pasted redirect URL for a refresh token.

Out-of-band (``urn:ietf:wg:oauth:2.0:oob``) redirects are gone for new Google clients and the
limited-input device flow does not cover the Calendar scope, so copy/paste of the redirect URL
(or an SSH tunnel) is the supported headless route.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
DEFAULT_REDIRECT_URI = "http://localhost:8765/"
DEFAULT_TIMEOUT_SECONDS = 20.0


class OAuthFlowError(RuntimeError):
    """The one-time authorization flow failed; the message says what to do next."""


def build_authorization_url(
    *,
    client_id: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    scope: str = CALENDAR_READONLY_SCOPE,
    state: str | None = None,
) -> str:
    """Build the consent URL to open on a browser-equipped device.

    ``access_type=offline`` is what gets a refresh token at all, and ``prompt=consent`` forces a
    new one when the app has already been authorised (Google omits it on a silent re-approval).
    """
    return (
        AUTHORIZATION_URL
        + "?"
        + urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": scope,
                "access_type": "offline",
                "prompt": "consent",
                "include_granted_scopes": "true",
                "state": state or secrets.token_urlsafe(16),
            }
        )
    )


def parse_authorization_response(pasted: str) -> str:
    """Extract the authorization code from a pasted redirect URL, ``?code=...`` fragment, or code.

    After approving, the browser is redirected to the loopback URI. When nothing is listening
    there the page fails to load but the address bar still holds ``?code=...``; that is what the
    user pastes back.
    """
    text = pasted.strip()
    if not text:
        raise OAuthFlowError("nothing pasted; paste the full http://localhost:8765/?code=... URL")

    query = urlparse(text).query if "?" in text else text.lstrip("?")
    params = parse_qs(query, keep_blank_values=True)

    if error := params.get("error"):
        raise OAuthFlowError(
            f"authorization was denied: {error[0]} (approve the app in the browser, then retry)"
        )
    codes = params.get("code")
    if codes and codes[0]:
        return codes[0]
    if "?" not in text and "&" not in text and "=" not in text:
        return text  # a bare code pasted on its own
    raise OAuthFlowError("no code in what was pasted; expected ...?code=<code>&scope=...")


def exchange_authorization_code(
    *,
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    http_client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Trade the one-time code for tokens; the response includes ``refresh_token``."""
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=timeout)
    try:
        response = client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
            },
        )
    except httpx.HTTPError as exc:
        raise OAuthFlowError(
            f"could not reach {TOKEN_URL} ({type(exc).__name__}); check egress and try again"
        ) from exc
    finally:
        if owns_client:
            client.close()

    if response.status_code != 200:
        raise OAuthFlowError(
            f"token exchange failed: HTTP {response.status_code} {_google_error(response)}"
        )
    tokens = response.json()
    if not isinstance(tokens, dict):
        raise OAuthFlowError("token exchange returned an unexpected body (not a JSON object)")
    return tokens


def refresh_token_from(tokens: Mapping[str, Any]) -> str:
    """Return the refresh token, or explain the usual reason it is missing."""
    token = tokens.get("refresh_token")
    if not token:
        raise OAuthFlowError(
            "Google returned no refresh_token. Revoke the app's previous grant at "
            "https://myaccount.google.com/permissions, then rerun this flow: access_type=offline "
            "and prompt=consent are both required, and a repeat approval without them is silent."
        )
    return str(token)


def _google_error(response: httpx.Response) -> str:
    """Google's ``{"error": ..., "error_description": ...}`` reduced to one readable phrase."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    error = body.get("error", "")
    description = body.get("error_description", "")
    parts = [str(part) for part in (error, description) if part]
    return ": ".join(parts)
