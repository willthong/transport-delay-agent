"""Console entrypoint: ``transport-delay-agent run``."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from .agent import run_agent
from .config import ConfigurationError, load_settings
from .logging_config import configure_logging

USAGE = "usage: transport-delay-agent run"


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if args == ["run"]:
        configure_logging()
        try:
            run_agent(load_settings())
        except ConfigurationError as exc:
            # Startup failure in a container: one line beats a traceback that hides it.
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0

    print(USAGE, file=sys.stderr)
    return 2
