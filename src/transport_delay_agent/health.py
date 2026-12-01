"""Healthcheck seam: DB writability surfaced over ``GET /healthz``."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol, cast

from .config import Settings

logger = logging.getLogger(__name__)


class WritableDB(Protocol):
    def is_writable(self) -> bool:
        """True iff a write+read round-trip against the database succeeds."""
        ...


def health_check(db: WritableDB, settings: Settings) -> tuple[bool, dict[str, Any]]:
    """Report whether the service can persist data right now."""
    try:
        writable = db.is_writable()
    except Exception:
        logger.exception("healthcheck: database writability probe raised")
        writable = False

    info: dict[str, Any] = {
        "status": "ok" if writable else "unavailable",
        "db_writable": writable,
        "db_path": getattr(settings, "db_path", ""),
    }
    return writable, info


class _HealthHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, db: WritableDB, settings: Settings) -> None:
        super().__init__(("0.0.0.0", port), _HealthRequestHandler)
        self.db = db
        self.settings = settings


class _HealthRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/healthz":
            self._respond(404, b"not found")
            return

        server = cast(_HealthHTTPServer, self.server)
        ok, info = health_check(server.db, server.settings)
        body = b"ok" if ok else json.dumps(info).encode()
        self._respond(200 if ok else 503, body)

    def _respond(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("healthz %s", format % args)


class HealthServer:
    """Daemon-threaded HTTP server answering ``GET /healthz`` for the compose healthcheck."""

    def __init__(self, port: int, db: WritableDB, settings: Settings) -> None:
        self._server = _HealthHTTPServer(port, db, settings)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="healthz", daemon=True
        )

    def start(self) -> None:
        self._thread.start()
        logger.info("health server listening on port %s", self._server.server_port)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)
        logger.info("health server stopped")
