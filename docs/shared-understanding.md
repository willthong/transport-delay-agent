# Shared understanding

The transport-delay-agent watches one Google Calendar for travel, extracts each journey's legs, and watches the live departure status of each rail or flight leg so a Home Assistant webhook can tell the user when something is delayed. This document records what was decided and why. Terminology lives in [`GLOSSARY.md`](../GLOSSARY.md); the contested choices live in [`docs/adr/`](./adr/).

## Stack

- Python **3.15**, packaged with **uv**, linted/formatted with **ruff**, type-checked with **ty** (`uv run ty check .`).
- **SQLite** via the stdlib `sqlite3` driver — no ORM. **pydantic** is used only for settings and LLM-output validation, not persistence.
- `httpx` for outbound HTTP.
- **Single process, single-threaded tick loop.** No asyncio, no threads, no queue, no Postgres (ADR-0001).
- **Docker Compose**: one service, a named volume for the SQLite file, `env_file: .env`, HTTP `/healthz` healthcheck.
- Runtime entrypoint is a plain `[project.scripts]` console script (`transport-delay-agent run`) — no CLI framework.

## Pipeline

1. **Ingest** — poll the configured Google Calendar hourly for events starting within the next 30 days (`lookahead_days`). Normalise each to `id`, `updated`, `summary`, `description`, `location`, `start`, `end`, `content_hash`. Identity is `id` + `updated`, so an edit is distinguishable.
2. **Grace** — an event is *pending* until it has sat unmodified for the grace period (10 minutes). Edits reset the timer; a pending event force-commits once its start is within `force_commit_leadtime` (1 hour); an event removed before committing is dropped. After commit, a further edit re-opens it.
3. **Classify** — Jev (`typesafe-sdk` pointed at OpenRouter's `/api/v1/systemone`, `model: jev-latest`) answers one Noul: does this event describe the user taking a journey with at least one train or plane leg? Below the 0.5 threshold the event is dropped; above it, extraction runs.
4. **Extract** — DeepSeek Flash (OpenRouter, JSON-schema `response_format`) returns a `legs[]`: per leg `mode` (`flight | rail | transit | walk | other`), `operator`, `origin_name`, `dest_name`, scheduled departure/arrival, and `flight_number` for flights only. No headcode. One retry, then drop on invalid.
5. **Resolve** — the place names are matched against bundled reference data to a CRS station code or IATA airport code (`Kings Cross` → `KGX`, `Cambridge North` → `CMB`). An unresolved leg is stored but not polled.
6. **Poll** — one poller per *pollable* leg (rail or flight, resolved, with a known departure time), driven by a single tick loop every ~15–30 s.
7. **Notify** — the poller emits status changes to the Home Assistant webhook.

## Cadence tables

Both start from `next_due`, computed from the distance to scheduled departure, and are config data.

| Rail (LDBWS), starts T−24 h | Interval |
| --- | --- |
| > 6 h to go | 60 min |
| 3–6 h | 30 min |
| 1–3 h | 10 min |
| 30–60 min | 5 min |
| < 30 min | 2 min |

| Flight (AirLabs), starts T−30 d | Interval |
| --- | --- |
| 30 d → 24 h before | 24 h |
| 24 h → 3 h before | 60 min |
| 3 h → departure | 10 min |

Termination: a poller stops when its leg reports departed, cancelled, or (flights) landed. No matching service found by scheduled departure + 30 minutes → one "couldn't find this service" notification, then retire.

## Notification rules

Fire the webhook on: entering delay (delay > `delay_notify_threshold_min`, default **0**), delay increasing by ≥ `delay_increase_notify_delta_min` (5 min), cancellation, and optionally platform/gate change. Never on a decrease or when on time. Each poller persists its last-notified state so restarts do not re-notify, and only *increases* are re-sent.

## Config & secrets

All API credentials use the `_API_KEY` suffix; Google-OAuth credentials are kept explicit as a distinct mechanism.

| Variable | Purpose |
| --- | --- |
| `OPENROUTER_API_KEY` | Jev classifier (via OpenRouter System One) and DeepSeek Flash extractor |
| `LDBWS_API_KEY` | National Rail live departure boards |
| `AIRLABS_API_KEY` | Flight status |
| `GOOGLE_CALENDAR_ID` | Calendar to watch |
| `GOOGLE_OAUTH_CLIENT_ID` / `_SECRET` / `_REFRESH_TOKEN` | Calendar OAuth |
| `HA_WEBHOOK_URL` | Home Assistant webhook |

Tunables (defaults): `calendar_poll_interval=3600`, `lookahead_days=30`, `grace_seconds=600`, `force_commit_leadtime=3600`, `delay_notify_threshold_min=0`, `delay_increase_notify_delta_min=5`, the cadence tiers, and `flight_monthly_budget`.

`flight_monthly_budget` is config because the AirLabs free-tier quota could not be verified against a primary source at design time; the real number is read off the dashboard after signup (ADR-0003).

## Out of scope (v1)

- TfL/Underground, bus, tram, ferry polling (ADR-0004).
- Paid travel APIs; multi-calendar/multi-user; multi-instance (Postgres, workers).

## Decisions

| ADR | Decision |
| --- | --- |
| [0001](./adr/0001-raw-sqlite-single-loop.md) | Raw SQLite, single tick loop |
| [0002](./adr/0002-two-model-classifier-extractor-split.md) | Jev classifies, DeepSeek Flash extracts |
| [0003](./adr/0003-free-only-travel-apis.md) | Free-only APIs; flights coarse |
| [0004](./adr/0004-multi-leg-events.md) | Multi-leg events; only rail/flight polled |

## Ticket map

The design is filed as issues [#1–#13](https://github.com/willthong/transport-delay-agent/issues), each with checkbox acceptance criteria and tests written first: scaffold, config, ingest, grace, storage, classifier, extractor, resolver, poller framework, rail poller, flight poller, notifier, README/runbook.
