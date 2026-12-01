"""Seam: ``logging_config.configure_logging`` — the one process-wide logging policy.

The policy exists because two secrets ride in request URLs: the AirLabs ``api_key`` query
parameter and the Home Assistant webhook id. ``httpx`` logs ``HTTP Request: ... <url>`` at
INFO, so the central configuration pins ``httpx``/``httpcore`` to WARNING rather than letting
each client mutate the process loggers around its own calls.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager

import httpx
import pytest

from transport_delay_agent.logging_config import LOG_FORMAT, configure_logging

DOCUMENTED_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
LOG_LOGGERS = ("", "httpx", "httpcore")


@contextmanager
def _fresh_root() -> Generator[None]:
    """A root logger with no handlers, then exactly the previous state back.

    ``basicConfig`` is a no-op when the root already has a handler (pytest keeps a capture
    handler there), so this is the only way to observe the handler it installs.
    """
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_levels = {name: logging.getLogger(name).level for name in LOG_LOGGERS}
    root.handlers.clear()
    try:
        yield
    finally:
        for handler in root.handlers[:]:
            if handler not in saved_handlers:
                root.removeHandler(handler)
        for handler in saved_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)


def test_configure_logging_sets_info_level_and_the_documented_format() -> None:
    with _fresh_root():
        configure_logging()

        root = logging.getLogger()
        assert LOG_FORMAT == DOCUMENTED_FORMAT
        assert root.level == logging.INFO
        [handler] = root.handlers
        formatter = handler.formatter
        assert formatter is not None
        assert formatter._fmt == DOCUMENTED_FORMAT

        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING


def test_configure_logging_accepts_a_level_argument(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A caller can raise verbosity; the URL loggers stay at WARNING either way."""
    with _fresh_root():
        configure_logging("DEBUG")

        logging.getLogger("transport_delay_agent.example").debug("verbose line")

        assert logging.getLogger().level == logging.DEBUG
        assert "verbose line" in capsys.readouterr().err
        assert logging.getLogger("httpx").level == logging.WARNING


def test_configure_logging_keeps_httpx_request_urls_out_of_the_logs(
    configured_logging: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    client.get("https://ha.test/api/webhook/8f3c-secret-webhook-id")

    assert len(seen) == 1, "the request really happened, so httpx had something to log"
    assert logging.getLogger("httpx").isEnabledFor(logging.INFO) is False
    assert [record for record in caplog.records if record.name == "httpx"] == []
    assert "8f3c-secret-webhook-id" not in caplog.text
    assert "HTTP Request" not in caplog.text
