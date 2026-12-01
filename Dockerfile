# syntax=docker/dockerfile:1

FROM python:3.15-slim

# uv, pinned so the image builds reproducibly.
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    DB_PATH=/data/transport.db \
    HEALTH_PORT=8080

WORKDIR /app

# Dependencies first: this layer only changes when the lockfile changes. The project itself is
# skipped here because hatchling needs ``src/``, which is not copied until the next step.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# The project itself (hatchling builds it from ``src/``) into the same virtualenv.
COPY src/ ./src/
RUN uv sync --frozen --no-dev

# SQLite volume mount point (compose mounts a named volume here); the agent runs unprivileged.
RUN mkdir -p /data \
    && useradd --create-home --uid 10001 agent \
    && chown agent:agent /data
USER agent

EXPOSE 8080

# The health server binds 0.0.0.0, so the published port and this probe both reach it.
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5)"

# The console script from the pre-built virtualenv: no ``uv`` re-sync, no network at startup.
CMD ["/app/.venv/bin/transport-delay-agent", "run"]
