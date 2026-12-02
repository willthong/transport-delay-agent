"""Mint a Google Calendar refresh token on a machine with no browser.

Run once, then paste the token into ``.env`` as ``GOOGLE_OAUTH_REFRESH_TOKEN``:

    uv run python scripts/mint_google_refresh_token.py

Two modes:

* default (paste): the script prints a consent URL. Open it on any device with a browser, approve,
  and paste the ``http://localhost:8765/?code=...`` URL the browser ends up on back into the prompt.
* ``--listen``: for ``ssh -L 8765:localhost:8765 <host>``. The script waits on the loopback port
  instead of prompting, so the redirected browser on your machine completes the flow directly.

The token is only printed - never written to disk. See docs/runbook-credentials.md section 4.
"""

from __future__ import annotations

import argparse
import getpass
import http.server
import os
import sys
import urllib.parse
from collections.abc import Sequence

from transport_delay_agent.google_oauth import (
    CALENDAR_READONLY_SCOPE,
    DEFAULT_REDIRECT_URI,
    OAuthFlowError,
    build_authorization_url,
    exchange_authorization_code,
    parse_authorization_response,
    refresh_token_from,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--client-id", default=os.environ.get("GOOGLE_OAUTH_CLIENT_ID", ""))
    parser.add_argument("--client-secret", default=os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", ""))
    parser.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI)
    parser.add_argument("--scope", default=CALENDAR_READONLY_SCOPE)
    parser.add_argument(
        "--listen",
        action="store_true",
        help="wait on the loopback port (use with an ssh -L tunnel) instead of pasting a URL",
    )
    return parser


def _capture_redirect(redirect_uri: str) -> str:
    """Serve exactly one GET on the redirect URI's loopback port and return its query string."""
    parsed = urllib.parse.urlparse(redirect_uri)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or not parsed.port:
        raise OAuthFlowError(f"--listen needs a loopback redirect URI, got {redirect_uri}")
    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured["query"] = urllib.parse.urlparse(self.path).query
            body = b"Authorization captured - close this tab and return to the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # Name/signature must match BaseHTTPRequestHandler.log_message, hence ``format``.
        def log_message(self, format: str, *args: object) -> None:
            """Silence the default per-request stderr noise."""

    with http.server.HTTPServer((parsed.hostname, parsed.port), Handler) as server:
        print(f"Waiting for the redirect on {redirect_uri} ...", flush=True)
        server.handle_request()
    return captured.get("query", "")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    client_id = args.client_id or input("OAuth client id: ").strip()
    client_secret = args.client_secret or getpass.getpass("OAuth client secret (hidden): ").strip()
    if not client_id or not client_secret:
        print("error: client id and secret are both required", file=sys.stderr)
        return 2

    url = build_authorization_url(
        client_id=client_id, redirect_uri=args.redirect_uri, scope=args.scope
    )
    print(
        "\nOpen this URL on any device with a browser and approve the read-only Calendar scope:\n"
        f"\n  {url}\n"
    )

    try:
        if args.listen:
            pasted = _capture_redirect(args.redirect_uri)
        else:
            print(
                "The browser will end on a page that cannot load. Copy the whole "
                f"{args.redirect_uri}?code=... URL from its address bar and paste it here.\n"
            )
            pasted = input("Redirect URL (or bare code): ")
        code = parse_authorization_response(pasted)
        tokens = exchange_authorization_code(
            code=code,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=args.redirect_uri,
        )
        token = refresh_token_from(tokens)
    except OAuthFlowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except EOFError, KeyboardInterrupt:
        print("\naborted", file=sys.stderr)
        return 130

    print("\nAdd this line to .env (it is not saved anywhere else):\n")
    print(f"GOOGLE_OAUTH_REFRESH_TOKEN={token}\n")
    print("Then verify with the command in docs/runbook-credentials.md section 4.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
