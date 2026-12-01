"""Logging seam: one process-wide policy, applied once at startup.

Two secrets travel in request URLs: the AirLabs ``api_key`` query parameter and the Home
Assistant webhook id. ``httpx`` logs ``HTTP Request: <method> <url>`` at INFO, so the central
configuration keeps the ``httpx``/``httpcore`` loggers at WARNING. No client may mutate the
process loggers around individual calls: this module owns that decision.
"""

from __future__ import annotations

import logging

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

# Loggers whose INFO records embed a full request URL.
URL_LOGGERS = ("httpx", "httpcore")


def configure_logging(level: str = "INFO") -> None:
    """Configure stderr logging and keep secret-bearing request URLs out of it.

    ``logging.basicConfig`` is a no-op when the root logger already has a handler, so an
    embedding process (or the ``python -c`` wrapper in the README) can raise the level by
    calling this first with a more verbose ``level``; the URL loggers stay at WARNING either way.
    """
    logging.basicConfig(level=level, format=LOG_FORMAT)
    for name in URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
