# transport-delay-agent

Watches one Google Calendar for travel, splits each journey into legs, and polls the live departure status of every rail and flight leg so Home Assistant can tell you when something is late. Rail legs come from National Rail LDBWS, flight legs from AirLabs, and only free-tier APIs are used. Vocabulary is in [`GLOSSARY.md`](./GLOSSARY.md); the contested design choices (raw SQLite, the classifier/extractor split, free APIs, multi-leg events) are recorded in [`docs/adr/`](./docs/adr/), with the narrative in [`docs/shared-understanding.md`](./docs/shared-understanding.md).

Credentials are documented step by step in [`docs/runbook-credentials.md`](./docs/runbook-credentials.md).

## 1. Pipeline

```mermaid
flowchart TD
    CAL[("Google Calendar<br/>exactly one calendar")]

    subgraph LOOP["Scheduler.tick() — one process, one thread, every TICK_SECONDS (20 s)"]
        direction TD
        ING["1. Ingest<br/>GoogleCalendarClient.fetch_events<br/>now → now + LOOKAHEAD_DAYS"]
        GRACE["2. Grace<br/>GraceMachine.observe<br/>pending → committed, force-commit"]
        CLS["3. Classify<br/>JevClassifier, jev-latest<br/>(via OpenRouter) Noul >= 0.5"]
        EXT["4. Extract<br/>DeepSeekExtractor<br/>deepseek/deepseek-v4.1-flash gives legs[]"]
        RES["5. Resolve<br/>Resolver.resolve_draft<br/>place name → CRS / IATA"]
        STORE["6. Store legs<br/>and start a poller per pollable leg"]
        DUE{"7. Any poller<br/>next_due <= now?"}
        POLL["8. Poll, in leg_id order<br/>RailPoller → LDBWS<br/>FlightPoller → AirLabs"]
        NOTIFY["9. Notify<br/>HomeAssistantNotifier.observe"]
        CAD["10. Poller reschedules itself<br/>cadence tier for time-to-departure"]

        ING --> GRACE --> CLS --> EXT --> RES --> STORE --> DUE
        DUE -->|yes| POLL --> NOTIFY --> CAD --> DUE
        DUE -->|no, tick ends| DONE(["sleep TICK_SECONDS"])
    end

    CAL --> ING
    NOTIFY -->|"POST JSON"| HA[("Home Assistant<br/>webhook → TTS / notify")]
    GRACE -.-> DB[("SQLite<br/>DB_PATH")]
    STORE -.-> DB
    DUE -.-> DB
    CAD -.-> DB
```

The calendar is polled when `now >= next_calendar_due` (`CALENDAR_POLL_INTERVAL`, default 1 h); due pollers
run afterwards in `leg_id` order, and a failure in one poller is logged and the loop carries on. There is
no asyncio, no thread pool and no queue — a due poller's HTTP call blocks the tick for as long as its
`HTTP_TIMEOUT_SECONDS` allows ([ADR-0001](./docs/adr/0001-raw-sqlite-single-loop.md)).

Where state lives:

| State | Lives in |
| --- | --- |
| Calendar events, grace bookkeeping | SQLite `events`, `pending` (`DB_PATH`, local `data/transport.db`; `/data/transport.db` on the compose volume) |
| Legs, poller schedule, last-notified delay | SQLite `legs`, `pollers`, `notify_state` |
| Monthly flight call counter | SQLite `flight_budget` (key `YYYY-MM`) |
| Station / airport reference data | bundled `src/transport_delay_agent/data/*.json`, seeded into `stations` / `airports` at startup |
| Live poller objects | in memory in `Scheduler.pollers`; rebuilt at startup from the active rows in the `pollers` table, keeping each persisted `next_due` |
| Schema version | SQLite `schema_migrations` |

## 2. Quickstart

Requires **Python 3.15** (`requires-python = ">=3.15"`). `uv` can provide it: `uv python install 3.15`.
Nothing else — no Postgres, no external broker.

```bash
# 1. Dependencies (creates .venv from uv.lock)
uv sync

# 2. Configuration: copy and fill in every required value
cp .env.example .env
$EDITOR .env                     # see section 3 and docs/runbook-credentials.md

# 2b. No browser on this machine? Mint the Google Calendar refresh token headlessly:
uv run python scripts/mint_google_refresh_token.py
#     It prints a consent URL to open anywhere; paste the redirect URL back and copy the
#     GOOGLE_OAUTH_REFRESH_TOKEN line into .env. Details: runbook section 4.2.

# 3. Run it in the foreground
uv run transport-delay-agent run
```

Startup is fail-fast: with a missing or invalid variable the process prints one line naming the
offenders and exits with status 2 (no traceback), e.g.

```
$ uv run transport-delay-agent run
error: missing or invalid: AIRLABS_API_KEY, GOOGLE_CALENDAR_ID, ...
$ echo $?
2
```

A first successful start migrates the database, seeds the bundled station/airport reference data, logs
`agent starting db_path=... health_port=...`, and then ticks forever. Stop with Ctrl-C or SIGTERM (what
`docker compose stop` sends): both stop the scheduler loop, stop the health server and close the database,
so SQLite checkpoints the WAL before the process exits.

Health: while the process runs, `GET http://localhost:$HEALTH_PORT/healthz` returns `200 ok` when the
database accepts a write+read round-trip, and `503` with `{"status": "unavailable", "db_writable": false, ...}`
when it does not:

```bash
curl -sS -i http://localhost:8080/healthz
```

### Docker Compose

```bash
docker compose up -d --build      # builds the image, mounts the agent-data volume at /data
docker compose logs -f agent      # follow the logs
docker compose ps                 # health status from the /healthz healthcheck
docker compose down               # stop (the named volume survives; `down -v` deletes state)
```

`docker-compose.yml` sets `DB_PATH=/data/transport.db` on the `agent-data` volume, publishes
`8080:8080`, passes `.env` via `env_file`, and polls `/healthz` every 30 s.

**Honest caveat:** the `Dockerfile` in this repo has **not been build-verified here** (no Docker daemon in
this environment). Treat the first `docker compose up -d --build` as an integration test. The layout is the
classic two-step `uv` install: dependencies are synced first with
`uv sync --frozen --no-dev --no-install-project` (hatchling is not asked to build a project whose sources
are not copied yet), then `src/` is copied and the project is installed with
`uv sync --frozen --no-dev`. The image runs as the unprivileged `agent` user (uid 10001), keeps state on the
`agent-data` volume at `/data`, and starts the console script from the pre-built virtualenv
(`/app/.venv/bin/transport-delay-agent run`), so startup does not re-sync dependencies or need the network.
The health server binds `0.0.0.0`, and both the image `HEALTHCHECK` and the compose healthcheck probe
`http://127.0.0.1:8080/healthz`. One container-only sharp edge: a named volume left behind by an older,
root-owned image keeps root ownership, so the unprivileged agent cannot write `DB_PATH` and `/healthz`
returns `503`; recreate the volume (`docker compose down -v`, which deletes state) or
`chown 10001:10001` the volume.

### Reading logs

Everything logs through the stdlib `logging` module with `%s`-style context, to stderr; `docker compose
logs` therefore shows the same stream as a foreground run. The agent configures logging itself at startup via
`configure_logging()` in [`logging_config.py`](./src/transport_delay_agent/logging_config.py): `INFO` and above
reach stderr in the format

```text
2025-03-03 08:00:00,123 INFO transport_delay_agent.agent agent starting db_path=data/transport.db health_port=8080
```

that is, `%(asctime)s %(levelname)s %(name)s %(message)s`. The `httpx` and `httpcore` loggers are pinned to
`WARNING` as part of that setup, because httpx logs every request URL at `INFO` and two of those URLs carry
secrets: the AirLabs `api_key` query parameter and the Home Assistant webhook id in `HA_WEBHOOK_URL`. Turning
httpx up to `INFO` will print both, so leave it at `WARNING`.

There is no `LOG_LEVEL` setting. To raise the agent's own verbosity for a debugging session, call
`configure_logging` with a more verbose level first — the later call inside `main` is a no-op for the level
because the root handler already exists — and remember that httpx stays suppressed:

```bash
uv run python -c "
from transport_delay_agent.logging_config import configure_logging
configure_logging('DEBUG')
from transport_delay_agent.cli import main
raise SystemExit(main(['run']))
"
```

The lines worth grepping:

| Line | Means |
| --- | --- |
| `grace commit event_id=...` | event passed the grace gate and is being processed |
| `classifier result event_id=... noul=... model=... is_travel=... input_tokens=... output_tokens=...` | Jev's verdict (below 0.5 → dropped), with the model id and the token usage of the call |
| `dropped event_id=... reason=...` | not travel / classification error / extraction error / no legs |
| `stored legs event_id=... legs=N pollable=M` | legs persisted; `M` are being polled |
| `resolved leg ... resolved=... pollable=...` / `unresolved leg place ...` | reference-data matching outcome |
| `ldbws service details unavailable ...` / `airlabs flight status ...` | a poll's HTTP call failed (retried on cadence) |
| `home assistant notified title=... status=...` | webhook accepted, with delay/platform/gate |
| `flight call budget low ...` / `flight call budget exhausted ...` | budget guard kicking in |
| `retired finished poller leg_id=...` | leg departed/cancelled/landed/not found |
| `signal received signum=... stopping` / `agent stopped` | SIGTERM/SIGINT shutdown: scheduler stopped, health stopped, database closed |

Secrets are never logged. Webhook failures log the attempt number, the exception class and the HTTP status,
never the URL or `str(exception)` (which embeds it); the AirLabs request log line is suppressed wholesale by
the central `httpx`/`httpcore` `WARNING` level because its URL carries the key in the query string.

## 3. Environment variables

`Settings` in [`config.py`](./src/transport_delay_agent/config.py) is the single source of truth. Names are
case-insensitive; `.env` in the working directory is loaded automatically. `extra="ignore"`, so unrelated
variables in the environment are harmless.

### Credentials — required, no defaults

| Variable | Required | Default | What it does |
| --- | --- | --- | --- |
| `OPENROUTER_API_KEY` | yes | — | One OpenRouter key for both models: Jev (`jev-latest`) through OpenRouter's `/api/v1/systemone`, and DeepSeek Flash (`deepseek/deepseek-v4.1-flash`) for extraction. |
| `LDBWS_API_KEY` | yes | — | National Rail OpenLDBWS token, sent as the SOAP `AccessToken` for rail status. |
| `AIRLABS_API_KEY` | yes | — | AirLabs key, sent as a query parameter for flight status. |
| `GOOGLE_CALENDAR_ID` | yes | — | Calendar to watch (the `...@group.calendar.google.com` id, or `primary`). |
| `GOOGLE_OAUTH_CLIENT_ID` | yes | — | OAuth client id for the Calendar refresh-token grant. |
| `GOOGLE_OAUTH_CLIENT_SECRET` | yes | — | OAuth client secret (a `SecretStr`, never logged). |
| `GOOGLE_OAUTH_REFRESH_TOKEN` | yes | — | Refresh token; exchanged for an access token in memory, re-used until it expires. |
| `HA_WEBHOOK_URL` | yes | — | Full Home Assistant webhook URL; must be `http` or `https` (validated at startup). |

### Tunables — optional, defaults shown

| Variable | Required | Default | What it does |
| --- | --- | --- | --- |
| `CALENDAR_POLL_INTERVAL` | no | `3600` | Seconds between calendar fetches. |
| `LOOKAHEAD_DAYS` | no | `30` | How far ahead events are fetched (`now` → `now + N days`). |
| `GRACE_SECONDS` | no | `600` | How long an event must sit unedited before it is acted on. |
| `FORCE_COMMIT_LEADTIME` | no | `3600` | Commit a still-pending event once its start is this close, whatever the grace timer says. |
| `DELAY_NOTIFY_THRESHOLD_MIN` | no | `0` | A delay must exceed this many minutes to notify at all. |
| `DELAY_INCREASE_NOTIFY_DELTA_MIN` | no | `5` | Re-notify only when the delay grows by at least this many minutes. |
| `NOTIFY_ON_PLATFORM_CHANGE` | no | `false` | Also notify when the platform (rail) or gate (flight) changes. |
| `FLIGHT_MONTHLY_BUDGET` | no | `200` | Monthly AirLabs call ceiling; governs flight cadence degradation. `0` disables flight polling entirely (a startup warning says so); negative values are rejected at startup. |
| `DB_PATH` | no | `data/transport.db` | SQLite file; its parent directory is created if absent. |
| `HEALTH_PORT` | no | `8080` | Port for `GET /healthz`. |
| `TICK_SECONDS` | no | `20` | Sleep between ticks. |
| `HTTP_TIMEOUT_SECONDS` | no | `20.0` | Timeout for every outbound `httpx` call. |

### Cadence tiers — optional, JSON, defaults shown

A tier applies once the departure is within `from_seconds`; the tier with the **largest** qualifying
`from_seconds` wins. Both are overridden with a JSON array, as in `.env.example`.

| Variable | Required | Default | What it does |
| --- | --- | --- | --- |
| `RAIL_CADENCE` | no | `[{"from_seconds":21600,"interval_seconds":3600},{"from_seconds":10800,"interval_seconds":1800},{"from_seconds":3600,"interval_seconds":600},{"from_seconds":1800,"interval_seconds":300},{"from_seconds":0,"interval_seconds":120}]` | Rail poll interval by distance to departure: T−6 h → 60 min, T−3 h → 30 min, T−1 h → 10 min, T−30 min → 5 min, then 2 min. |
| `FLIGHT_CADENCE` | no | `[{"from_seconds":86400,"interval_seconds":86400},{"from_seconds":10800,"interval_seconds":3600},{"from_seconds":0,"interval_seconds":600}]` | Flight poll interval: T−24 h → 24 h, T−3 h → 60 min, then 10 min. |

## 4. Behaviour worth knowing

**Grace, then force-commit.** A new or edited event is only *pending*. It is committed once it has been
unmodified for `GRACE_SECONDS` (the calendar's `updated` timestamp and a content hash both count as
"changed"), or once its start is within `FORCE_COMMIT_LEADTIME`, whichever comes first. An event deleted
before committing is marked `dropped`; an event edited *after* committing is re-opened and re-processed
(after a fresh grace period), which replaces its legs.

**Cadence tightens as departure nears** — see the tier table above. A leg with no known departure time
falls back to the coarsest tier. Pollers stop on `departed`, `cancelled`, `landed`, or when the service
still cannot be found 30 minutes after its scheduled departure (one "Service could not be found"
notification, then retirement).

**The flight budget degrades rather than dies.** Every AirLabs call increments `flight_budget` for the
current UTC month. At or below 10 % of `FLIGHT_MONTHLY_BUDGET` remaining, flight pollers jump to the
coarsest interval (24 h, by default); at zero remaining they stop calling entirely — no error, no
notification, just a warning in the log and continued polling on the coarsest tier. Rail polling is
unaffected. The counter only goes up when a call is actually made, so a restart cannot inflate it.

**Retries and backoff are per provider.** The notifier retries the webhook 3 times with 0.05 s and 0.1 s
backoff, then logs `gave up` and leaves the state untouched (the next poll can notify again). The
extractor retries the completion once, then raises `ExtractionError` and the event is dropped for that
commit. LDBWS and AirLabs calls are **not** retried inside a tick — a failed call logs a warning and raises
`ProviderError`, the poller reports `unknown` for that observation and tries again on its next cadence tick,
so a provider outage delays the watching but never retires the leg. A classification or extraction failure
drops the event for good, though: it is already `committed`, so nothing re-processes it until the event is
edited (an edit re-opens it after a fresh grace period).

**Dedupe and restarts are quiet.** `notify_state` is written on *every* observation, not just notifications,
so after a restart the rebuilt pollers know what you were already told: entering a delay fires once,
increases fire only at `DELAY_INCREASE_NOTIFY_DELTA_MIN`, decreases and on-time recoveries are silent,
cancellation and `not_found` fire once. Note the one exception: re-committing an edited event replaces its
legs (new `leg_id`s), so those legs start with no notify history.

**Only rail and flight legs are pollable.** A leg is polled only if its mode is `rail` or `flight`, *both*
place names resolve to a CRS/IATA code from the bundled reference data, and a scheduled departure is
known. `transit`, `walk` and `other` legs are stored and ignored; `transit` is never mapped to the
Underground. TfL, buses, trams and ferries are out of scope for v1
([ADR-0004](./docs/adr/0004-multi-leg-events.md)). A single-leg event reuses the calendar event's own
start/end when the leg has no times; a leg inside a multi-leg event with no times stays unpollable rather
than guessing ([ADR-0003](./docs/adr/0003-free-only-travel-apis.md) explains why flights are coarse).

**Reference data is a curated subset, and that is a hard boundary.** The bundled
[`data/stations.json`](./src/transport_delay_agent/data/stations.json) holds **227 stations** and
[`data/airports.json`](./src/transport_delay_agent/data/airports.json) holds **112 airports** — the London
terminals, the main National Rail interchanges and the airports a UK journey is likely to name, not the
whole network. Matching never leaves those two tables (exact CRS/IATA code, then exact normalised name, then
alias, then a conservative fuzzy pass at `FUZZY_THRESHOLD`). A place that is not in them stays
`resolved=0`: the leg is stored for the record but is **never polled** — no error event, no notification,
only `unresolved leg place event_id=... name=...` in the log. To extend coverage, add an entry to the
matching JSON and restart: `{"crs": "KGX", "name": "London Kings Cross", "aliases": ["Kings Cross"]}`
for a station, `{"iata": "LHR", "name": "London Heathrow Airport", "aliases": ["Heathrow"]}` for an
airport. Startup reseeds with an upsert, so no migration or manual SQL is needed. `normalise_name` lowercases,
strips accents and punctuation, and drops the generic words "station", "railway", "rail", "airport" and
"international"; aliases are the right place for how your calendar actually spells a place.

**Flights need a flight number.** An AirLabs lookup is by `flight_number` + scheduled departure; a flight
leg whose number was not extracted cannot be polled and is reported as `unknown`.

## 5. Dev workflow

```bash
uv sync
uv run ruff check .          # lint (line length 100, target py315)
uv run ruff format .         # format
uv run ty check .            # type-check
uv run pytest -q             # full suite, ~10 s, no network
```

Run one test by node id:

```bash
uv run pytest tests/test_grace.py::test_start_within_force_commit_leadtime_commits_immediately_despite_grace -q
uv run pytest tests/test_agent.py -q        # one module
```

Test data:

- `tests/conftest.py` provides `fake_clock`, `settings` (built with `_env_file=None`, so your real `.env`
  is never read), `db` (migrated SQLite on `tmp_path`), `repository`, and the `vcr` fixture.
- `tests/cassettes/` holds `vcrpy` cassettes named after the test node id (dots for `::`), e.g.
  `tests.test_calendar_client.py.test_fetch_events_replays_oauth_and_calendar_responses.yaml`.
- `tests/fixtures/airlabs/*.json` and `tests/fixtures/ldbws/*.xml` are hand-written copies of real API
  payloads, consumed as `httpx.MockTransport` responses.

**No test may touch the network.** The `vcr` fixture runs with `record_mode="none"`: a missing cassette
fails the test rather than reaching out, and HTTP clients are injected everywhere so tests pass either a
cassette or a mock transport. Recording a new cassette means adding it deliberately, not letting a test
dial out.

Conventions the suite relies on: all datetimes are timezone-aware UTC, library code takes a `Clock` instead
of calling `datetime.now()`, every HTTP client accepts an optional `http_client`, and SQL is parameterised
with append-only numbered migrations in `src/transport_delay_agent/migrations/`.

## 6. Known gaps / next steps

- **No retry for a dropped event.** A committed event whose classification or extraction failed is not
  re-processed until the calendar event is edited; there is no "reprocess" command or automatic retry.
- **Silent `unknown` legs.** A flight leg with no extracted `flight_number`, and any flight leg in a month
  whose `FLIGHT_MONTHLY_BUDGET` is exhausted, reports `unknown` on every poll: it is rescheduled on the
  coarsest tier but never notifies, so the flight can pass unwatched with only a log line
  (`flight leg is unanswerable`, `flight call budget exhausted`). Unresolved places are the rail/flight
  equivalent — stored, never polled, only logged.
- **A provider outage is retried rather than retired.** LDBWS and AirLabs failures now surface as `unknown`
  on that observation and are retried on the next cadence tick; a long outage therefore means a leg is
  watched late rather than the leg being given up, but nothing alerts on the outage itself.
- **No `retry_after` / refresh-token rotation.** A revoked or expired Google refresh token (e.g. the OAuth
  consent screen left in "Testing", where refresh tokens expire after 7 days) surfaces as a logged
  `calendar poll failed` on every tick until new credentials are supplied; there is no self-healing.
- **Exactly one calendar, one process, one instance.** Multi-calendar/multi-user and horizontal scaling are
  out of scope; SQLite with a single tick loop is the deliberate choice ([ADR-0001](./docs/adr/0001-raw-sqlite-single-loop.md)).
- **No metrics.** Observability is log lines plus `/healthz`; there is no Prometheus endpoint, no call
  counters exposed, no alerting on repeated webhook failures.
- **The Docker image is unverified.** `Dockerfile`/`docker-compose.yml` are in place but were not built or
  run in this environment (no Docker daemon here); the first `docker compose up -d --build` is still the
  integration test (see the caveat in Quickstart).
- **Logging is plain stderr.** `INFO` is configured by the agent, `httpx`/`httpcore` request lines are
  pinned to `WARNING` to protect the AirLabs key and the webhook id, and there is no log rotation, JSON
  formatting, or `LOG_LEVEL` setting (raising verbosity needs the wrapper in "Reading logs").

## 7. Home Assistant consumer example

The webhook body is exactly `Notification.to_payload()` from
[`notifier.py`](./src/transport_delay_agent/notifier.py):

```json
{
  "title": "Train to Cambridge",
  "leg": {"mode": "rail", "operator": "LNER", "origin": "London Kings Cross", "destination": "Cambridge North"},
  "status": "delayed",
  "scheduled": "2025-03-03T09:00:00+00:00",
  "observed": "2025-03-03T09:12:00+00:00",
  "delay_minutes": 12,
  "platform": "4",
  "gate": null,
  "message": "Delayed by 12 minutes"
}
```

Keys: `title`, `leg.mode`, `leg.operator`, `leg.origin`, `leg.destination`, `status`, `scheduled`,
`observed`, `delay_minutes`, `platform`, `gate`, `message`. `scheduled`/`observed` are ISO-8601 UTC strings
or `null`; `delay_minutes`, `platform` and `gate` may be `null`. `status` is one of `on_time`, `delayed`,
`cancelled`, `departed`, `landed`, `not_found`, `unknown`.

Add the webhook trigger in the UI (**Settings → Automations → Create → Trigger: Webhook**, id
`transport_delay_agent`), paste `http://<ha-host>:8123/api/webhook/transport_delay_agent` into
`HA_WEBHOOK_URL`, then use this as the automation's YAML:

```yaml
alias: "Transport delay → announce"
description: "Speaks rail/flight delay notifications posted by transport-delay-agent."
id: transport_delay_agent_announce
mode: queued
max: 10
trigger:
  - platform: webhook
    webhook_id: transport_delay_agent
    allowed_methods:
      - POST
    local_only: true
variables:
  leg_mode: "{{ trigger.json.leg.mode | default('') }}"
  operator: "{{ trigger.json.leg.operator | default('') }}"
  origin: "{{ trigger.json.leg.origin | default('') }}"
  destination: "{{ trigger.json.leg.destination | default('') }}"
  delay: "{{ trigger.json.delay_minutes | default(0) }}"
  platform: "{{ trigger.json.platform | default('') }}"
  gate: "{{ trigger.json.gate | default('') }}"
  place: "{{ trigger.json.platform or trigger.json.gate or '' }}"
  spoken: >-
    {{ trigger.json.message }}.
    {{ operator }} {{ origin }} to {{ destination }}.
    {% if place %}Now expected from {{ 'platform' if leg_mode == 'rail' else 'gate' }} {{ place }}.{% endif %}
action:
  - action: notify.mobile_app_phone
    data:
      title: "{{ trigger.json.title }}"
      message: >-
        {{ trigger.json.message }}
        ({{ operator }} {{ origin }} → {{ destination }}{% if place %}, {{ 'platform' if leg_mode == 'rail' else 'gate' }} {{ place }}{% endif %})
  - action: tts.speak
    target:
      entity_id: tts.piper
    data:
      cache: true
      media_player_entity_id: media_player.kitchen
      message: "{{ spoken }}"
  # Optional: a persistent notification so nothing is missed while out.
  - action: persistent_notification.create
    data:
      title: "{{ trigger.json.title }}"
      message: >-
        {{ trigger.json.message }} — scheduled {{ trigger.json.scheduled | default('unknown') }},
        observed {{ trigger.json.observed | default('unknown') }}
        {%- if delay %} ({{ delay }} min late){% endif %}.
```

Notes: replace `notify.mobile_app_phone`, `tts.piper` and `media_player.kitchen` with your own
entities. `local_only: true` accepts requests from your LAN only — relax it if the agent runs elsewhere.
On older Home Assistant releases, write `service:` instead of `action:` and `data_template:` instead of
`data:`; `action:`/`data:` has been the current spelling since 2024.8.
