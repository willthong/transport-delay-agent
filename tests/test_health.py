"""Seam: ``transport_delay_agent.health.health_check`` and ``HealthServer`` ``/healthz``."""

from __future__ import annotations

import contextlib
import socket
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from transport_delay_agent.health import HealthServer, health_check


class FakeDB:
    """Stands in for Database; health only ever asks whether it can write."""

    def __init__(self, writable: bool) -> None:
        self.writable = writable

    def is_writable(self) -> bool:
        return self.writable


@pytest.fixture
def fake_settings() -> Any:
    return SimpleNamespace(health_port=8080, db_path="data/transport.db", tick_seconds=20)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def running_health_server(db: Any, settings: Any) -> Generator[int]:
    port = _free_port()
    server = HealthServer(port, db, settings)
    server.start()
    try:
        yield port
    finally:
        with contextlib.suppress(NotImplementedError):
            server.stop()


def _get_healthz(port: int) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=5.0)


def test_health_check_ok_when_db_is_writable(fake_settings: Any) -> None:
    ok, info = health_check(FakeDB(writable=True), fake_settings)

    assert ok is True
    assert isinstance(info, dict)


def test_health_check_fails_when_db_is_not_writable(fake_settings: Any) -> None:
    ok, info = health_check(FakeDB(writable=False), fake_settings)

    assert ok is False
    assert isinstance(info, dict)


def test_healthz_returns_200_when_db_is_writable(fake_settings: Any) -> None:
    with running_health_server(FakeDB(writable=True), fake_settings) as port:
        response = _get_healthz(port)

    assert response.status_code == 200
    assert response.text.strip() == "ok"


def test_healthz_returns_503_when_db_is_not_writable(fake_settings: Any) -> None:
    with running_health_server(FakeDB(writable=False), fake_settings) as port:
        response = _get_healthz(port)

    assert response.status_code == 503
