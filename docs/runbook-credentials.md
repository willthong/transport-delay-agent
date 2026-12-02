# Runbook: getting the credentials

Eight variables are required; the agent refuses to start until all of them are present and valid
([`config.py`](../src/transport_delay_agent/config.py) → `load_settings`, which raises
`ConfigurationError: missing or invalid: ...` naming the offenders).

| Variable | Service | Section |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | OpenRouter — Jev classifier and DeepSeek Flash extractor | [1](#1-openrouter--openrouter_api_key) |
| `LDBWS_API_KEY` | National Rail OpenLDBWS (rail) | [2](#2-national-rail-openldbws--ldbws_api_key) |
| `AIRLABS_API_KEY` | AirLabs (flights) | [3](#3-airlabs--airlabs_api_key) |
| `GOOGLE_CALENDAR_ID`, `GOOGLE_OAUTH_*` | Google Calendar (ingest) | [4](#4-google-calendar--google_calendar_id-google_oauth_client_id-google_oauth_client_secret-google_oauth_refresh_token) |
| `HA_WEBHOOK_URL` | Home Assistant (notify) | [5](#5-home-assistant-webhook--ha_webhook_url) |

Notes before you start:

- Everything goes into `.env` at the repo root (`cp .env.example .env`); never commit it.
- The agent needs **all eight** values to start, so you cannot smoke-test a half-configured install
  end to end. The verification commands below therefore exercise each credential directly.
- To reuse your `.env` inside shell snippets: `set -a; . ./.env; set +a`.
- No secret is ever logged by the agent — if you see a key in a log line, that is a bug, not normal.
- `tzdata` is a declared runtime dependency (`pyproject.toml`), not ballast: the rail poller resolves the
  `HH:MM` London wall-clock times LDBWS returns with `zoneinfo.ZoneInfo("Europe/London")`, and slim
  container images ship no system timezone database. Removing it makes `ZoneInfoNotFoundError` surface
  the first time a rail leg is polled.

---

## 1. OpenRouter — `OPENROUTER_API_KEY`

One key, two models. **Jev** answers the `is_travel` Noul for the classifier and **DeepSeek Flash**
extracts legs; both are reached through OpenRouter, so there is no separate TypeSafe credential.
OpenRouter exposes TypeSafe's System One API verbatim at `https://openrouter.ai/api/v1/systemone`
(the TypeSafe SDK appends `/v1/systemone` to its base URL) and maps bare ids like `jev-latest` into
its `typesafe/` namespace, which is what
[`classifier.py`](../src/transport_delay_agent/classifier.py) does via
`OPENROUTER_SYSTEM_ONE_BASE_URL`. Extraction is a plain chat completion to
`https://openrouter.ai/api/v1/chat/completions` on `deepseek/deepseek-v4.1-flash`
([`extractor.py`](../src/transport_delay_agent/extractor.py)). The capability split between the two
steps is unchanged — Jev returns typed probabilities and cannot generate text — only the credential
is shared ([ADR-0002](./adr/0002-two-model-classifier-extractor-split.md)).

**Where to get it.** Sign in at <https://openrouter.ai>, go to **Keys**, create a key, copy it. Add credit
or check your limits on the same account — the free allowance is small and a 402 will silently drop events.
Both models are billed on that one key, so watch the shared balance: classifier failures drop events,
extractor failures drop legs.

**What to name it.** `OPENROUTER_API_KEY=` in `.env`. It is sent as `Authorization: Bearer ...` to both
`/api/v1/chat/completions` and `/api/v1/systemone`.

**Verify.** The first call reports the key's usage/limits, the second exercises extraction, and the third
exercises classification through the same key.

```bash
set -a; . ./.env; set +a
curl -sS https://openrouter.ai/api/v1/key -H "Authorization: Bearer $OPENROUTER_API_KEY" | head -c 400
curl -sS https://openrouter.ai/api/v1/chat/completions \
  -H "Authorization: Bearer $OPENROUTER_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"deepseek/deepseek-v4.1-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":8}' \
  | head -c 400
uv run python - <<'VERIFY'
import os

from typesafe_sdk import Noul, TypeSafeClient

client = TypeSafeClient(
    api_key=os.environ["OPENROUTER_API_KEY"],
    base_url="https://openrouter.ai/api",
    model="jev-latest",
)
answer = client.system_one(
    state={"summary": "Train 09:00 London Kings Cross to Cambridge North"},
    questions={
        "is_travel": Noul(
            instructions=(
                "Does this calendar event describe the user taking a journey that includes "
                "at least one train or plane leg?"
            )
        )
    },
    model="jev-latest",
)
print("noul =", answer.nouls["is_travel"].noul, "model =", answer.model)
VERIFY
```

Expect a `choices[0].message.content` from the second call, and a `noul` close to `1.0` plus a `model`
naming the Jev build from the third. The agent's own checks are
`DeepSeekExtractor.extract` (`extractor result event_id=... model=... legs=N`) and
`JevClassifier.classify` (`classifier result event_id=... noul=... is_travel=...`), which treats
`noul >= 0.5` as travel (`TRAVEL_THRESHOLD`).

**The two models fail differently, so the fixes differ.**

- `401 Missing Authentication header` / no auth credentials from `/api/v1/systemone` — the key is absent or
  wrong. Both models share one key, so if the chat call works and this one fails, the *model id* is the
  problem; use `jev-latest` (bare, not `typesafe/jev-latest`).
- `404` on `/api/v1/systemone` — OpenRouter has moved the endpoint. Check <https://openrouter.ai/docs> and
  update `OPENROUTER_SYSTEM_ONE_BASE_URL` in `classifier.py`.
- `402 Insufficient credits` — add credit. The extractor retries once, then drops the event
  (`reason=extraction_error`) until the calendar event is edited. The classifier relies on the TypeSafe
  SDK's own 429/5xx retry; once that is exhausted the event is dropped until edited, too.
- `404` / "model not found" on the chat call — the slug must be exactly `deepseek/deepseek-v4.1-flash`;
  check the model page if it has been renamed.
- `400` about `response_format` — the model does not support strict JSON-schema structured output. The
  extractor validates the response against `_LegsPayload`, so a non-conforming reply is a failed attempt.
- `429` rate limit on extraction — one retry, then dropped. Widen `CALENDAR_POLL_INTERVAL` only if this
  repeats.
- Legs come back with null times or no `flight_number` — an extraction quality problem, not a key problem.
  A null departure on a single-leg event is repaired from the event's own times
  (`apply_time_fallback`); flights without a number cannot be polled at all.

---

## 2. National Rail OpenLDBWS — `LDBWS_API_KEY`

**Where to get it.** Register on the **Rail Data Marketplace** at <https://raildata.org.uk> and subscribe to
the National Rail **OpenLDBWS** product ("Live Departure Boards Web Service"). Approval is manual; the
**access token is emailed to you** as a long GUID. The older self-service page at
<https://realtime.nationalrail.co.uk/OpenLDBWSregistration/> has historically issued the same token — which
front door you get depends on when you sign up. The token is free.

**What to name it.** `LDBWS_API_KEY=` in `.env`. It is placed in the SOAP `AccessToken` header by
`LdbwsClient.service_details` ([`pollers/rail.py`](../src/transport_delay_agent/pollers/rail.py)), which
posts twice to `https://lite.realtime.nationalrail.co.uk/OpenLDBWS/ldb12.asmx`: first
`GetDepBoardWithDetails` to find the `<serviceID>` whose destination, operator and `std` match the leg, then
`GetServiceDetails` for that id to read the origin's `etd`/`atd`/`platform`. If the second call fails the
board row is used for that poll.

**Verify.** The client makes a **two-step** lookup, so verify both steps. Step 1 is
`GetDepBoardWithDetails` — 10 rows departing `KGX`, filtered to `CBG` within the next 120 minutes — whose
`<trainServices>` rows carry the `<serviceID>`:

```bash
set -a; . ./.env; set +a
curl -sS -X POST 'https://lite.realtime.nationalrail.co.uk/OpenLDBWS/ldb12.asmx' \
  -H 'Content-Type: text/xml; charset=utf-8' \
  -H 'SOAPAction: http://thalesgroup.com/RTTI/2021-11-01/ldb/GetDepBoardWithDetails' \
  --data-binary @- <<XML | head -c 1500
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header>
    <AccessToken xmlns="http://thalesgroup.com/RTTI/2013-11-28/Token/types">
      <TokenValue>$LDBWS_API_KEY</TokenValue>
    </AccessToken>
  </soap:Header>
  <soap:Body>
    <GetDepBoardWithDetailsRequest xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/">
      <numRows>10</numRows>
      <crs>KGX</crs>
      <filterCrs>CBG</filterCrs>
      <filterType>to</filterType>
      <timeOffset>0</timeOffset>
      <timeWindow>120</timeWindow>
    </GetDepBoardWithDetailsRequest>
  </soap:Body>
</soap:Envelope>
XML
```

An HTTP 200 containing `<GetStationBoardResult>` with `<serviceID>` rows means the token works; an empty
`<trainServices>` for that hour is fine too. Step 2 is `GetServiceDetails` for the `<serviceID>` you just
read — this is the call that yields the origin's `etd`/`atd`/`platform`:

```bash
set -a; . ./.env; set +a
curl -sS -X POST 'https://lite.realtime.nationalrail.co.uk/OpenLDBWS/ldb12.asmx' \
  -H 'Content-Type: text/xml; charset=utf-8' \
  -H 'SOAPAction: http://thalesgroup.com/RTTI/2021-11-01/ldb/GetServiceDetails' \
  --data-binary @- <<XML | head -c 1500
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header>
    <AccessToken xmlns="http://thalesgroup.com/RTTI/2013-11-28/Token/types">
      <TokenValue>$LDBWS_API_KEY</TokenValue>
    </AccessToken>
  </soap:Header>
  <soap:Body>
    <GetServiceDetailsRequest xmlns="http://thalesgroup.com/RTTI/2015-05-14/ldb/">
      <serviceID>PASTE_SERVICE_ID_FROM_STEP_1</serviceID>
    </GetServiceDetailsRequest>
  </soap:Body>
</soap:Envelope>
XML
```

HTTP 200 with `<GetServiceDetailsResult>` and at least one `<location>` row means both steps work. If step 1
succeeds but step 2 does not, the agent logs `ldbws service details unavailable ... fallback=board` and uses
the board row for that poll. A SOAP fault with `Invalid AccessToken` means the token itself is bad.

**Common failures.**

- Token approved but not yet live — retry after a few hours; a `500`/fault from the service with no
  explanation is usually this.
- `403`/fault `Invalid AccessToken` — token truncated in `.env`, or a *different* product's token (the
  Rail Data Marketplace issues several).
- A fault about the request body — the namespace versions in the envelope must stay as written; `ldb12`
  expects the `2015-05-14` request namespace (used for both calls), the `2013-11-28` token namespace and the
  `2021-11-01` `SOAPAction` URIs.
- Persistent `ldbws no matching service origin=... dest=...` — not a credential problem. Either the leg's
  operator/CRS pair is wrong, or the service is not yet in LDBWS: the poller keeps trying until 30 minutes
  after scheduled departure, then sends one "Service could not be found" and retires.
- Times look off by a day — LDBWS returns `HH:MM` London wall-clock only; `LdbwsClient` resolves it with
  `zoneinfo.ZoneInfo("Europe/London")` (hence the `tzdata` dependency) against the response's `generatedAt`
  date, so lookups very close to midnight can mismatch. Nothing to configure.
- `ldbws departure board unavailable ...` in the log — step 1 failed (network, timeout,
  `HTTP_TIMEOUT_SECONDS`, parse error). The poll reports `unknown` for that observation and the next cadence
  tick retries; the leg is never retired because of a provider outage. `ldbws service details unavailable ...
  fallback=board` is step 2 failing — the poll still uses the board row.

---

## 3. AirLabs — `AIRLABS_API_KEY`

**Where to get it.** Sign up at <https://airlabs.co> and copy the API key from the dashboard. The **free-tier
monthly call quota is on the dashboard**, not in the docs at design time — read your number off the
dashboard and put it in `FLIGHT_MONTHLY_BUDGET`. The default of `200` is a conservative placeholder
([ADR-0003](./adr/0003-free-only-travel-apis.md)). Flight polling is deliberately coarse: daily, then hourly,
then every 10 minutes as departure approaches.

**What to name it.** `AIRLABS_API_KEY=` in `.env`, plus the quota as `FLIGHT_MONTHLY_BUDGET=<dashboard number>`
in the same file. The key is a query parameter (`?api_key=...`) on
`https://airlabs.co/api/v9/flights`, set by `AirLabsClient.flight_status`
([`pollers/flight.py`](../src/transport_delay_agent/pollers/flight.py)). Because the key rides in the URL,
the agent's startup logging setup pins `httpx` (and `httpcore`) to `WARNING`, and the client's error paths
log only the HTTP status and the exception class — keep it that way.

**Verify.**

```bash
set -a; . ./.env; set +a
curl -sS "https://airlabs.co/api/v9/flights?flight_number=BA123&api_key=$AIRLABS_API_KEY" | head -c 400
```

A `200` with a `response` array (possibly empty, if that flight is not airborne/known right now) means the
key authenticates. A body with an `error` object mentioning the key/quota means it does not. The agent's own
path logs `airlabs flight status http error flight_number=... status=<code>` on failure and
`... unavailable ...` on a transport error, and `parse_flight` turns `response[0]` into a `FlightStatus`.

**Common failures.**

- Quota exhausted — you will see `flight call budget exhausted budget=... month=...` and flights stop being
  polled for the rest of the UTC month. Set `FLIGHT_MONTHLY_BUDGET` to the dashboard number; at or below 10 %
  remaining the poller degrades to the coarsest (24 h) interval instead.
- `response` empty — the flight is not yet known. Up to 30 minutes after scheduled departure this is `unknown`
  and silent; after that, one "Service could not be found" notification and the poller retires. A missing
  `flight_number` on the leg produces the same outcome earlier.
- Wrong flight number format — AirLabs wants the marketing number as the airline emits it (`BA123`), which is
  what extraction records. Codeshares are not resolved.
- No `dep_gate` on the free tier — `gate` stays `null`, and gate-change notifications never fire. Platform
  changes remain rail-only.
- Calls counted in the agent, not the dashboard — `flight_budget` counts *attempted* calls in UTC months; if
  you also use the same key elsewhere, the dashboard will show more, so budget conservatively.

---

## 4. Google Calendar — `GOOGLE_CALENDAR_ID`, `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REFRESH_TOKEN`

The agent uses a **refresh token** grant directly against
`https://oauth2.googleapis.com/token` with the read-only Calendar scope
`https://www.googleapis.com/auth/calendar.readonly` — no Google SDK, no service account
([`calendar_client.py`](../src/transport_delay_agent/calendar_client.py)). It fetches with
`singleEvents=true` and `orderBy=startTime`, so recurring events arrive expanded, and caches the access
token in memory until `expires_in` runs out.

### 4.1 Create the OAuth client

1. Open <https://console.cloud.google.com>, create or pick a project.
2. **APIs & Services → Library → Google Calendar API → Enable.** Without this the events call returns `403`.
3. **APIs & Services → OAuth consent screen**: user type *External*, fill in the app name and support email,
   and **add your own Google account as a test user**. Scope: `.../auth/calendar.readonly`.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID.**
   - *Desktop app* is easiest: it permits `http://localhost` loopback redirects without extra config.
   - *Web application* also works if you add `http://localhost:8765/` as an authorised redirect URI.
5. Copy the **client id** (`...apps.googleusercontent.com`) and **client secret**.

Publishing status matters: while the consent screen is in **Testing**, Google expires refresh tokens after
**7 days**, so the agent will start failing weekly. Either publish the app (unverified is fine for personal
use; you get a warning screen at consent) or expect to re-mint the refresh token weekly.

### 4.2 Mint a refresh token once, with no browser on this machine

The agent only spends a refresh token; minting one is a one-time consent. Consent needs *a* browser, but
it does not need to be a browser on the machine running the agent — the headless host never has to open a
window. Four routes, in order of preference:

> **What no longer works, so don't try it:** Google removed the out-of-band redirect
> (`urn:ietf:wg:oauth:2.0:oob`) for new clients in 2022, and the limited-input/TV device flow does not
> cover the Calendar scope. Copy/paste of the loopback redirect (or an SSH tunnel) is the supported route.

**Route A — paste the redirect URL (works through any SSH session, no extra ports).**

The repo ships the helper; it builds the consent URL, reads the redirect you paste back, and prints the
token. It never writes the token to disk.

```bash
set -a; . ./.env; set +a            # supplies the client id/secret from .env, if already set
uv run python scripts/mint_google_refresh_token.py
```

1. It prints `https://accounts.google.com/o/oauth2/v2/auth?...`. Open that URL on **any** device with a
   browser (laptop, phone) and approve the read-only Calendar scope.
2. The browser is redirected to `http://localhost:8765/?code=...`. Nothing is listening on *that* device,
   so the page fails to load — that is expected and harmless. Copy the **whole URL from the address bar**
   (or just the `code=...` value) and paste it into the prompt.
3. It prints `GOOGLE_OAUTH_REFRESH_TOKEN=...`; put that line in `.env`.

Because the machine running the script never contacts `accounts.google.com` for the redirect, this works
from a bare container, a CI runner, or a box you only reach over SSH.

**Route B — SSH tunnel, so the loopback listener catches the redirect itself.**

If you would rather not copy URLs, forward the redirect port and let the script wait on it:

```bash
# on your laptop
ssh -N -L 8765:localhost:8765 you@headless-host

# on the headless host
uv run python scripts/mint_google_refresh_token.py --listen
```

Now open the printed URL *on your laptop*; the redirect to `http://localhost:8765/` is forwarded to the
script, which prints the token. `--listen` requires a loopback `--redirect-uri` (default
`http://localhost:8765/`) and that the port is free on the host.

**Route C — OAuth 2.0 Playground, if you already have a browser session elsewhere.**

Open <https://developers.google.com/oauthplayground>, use the gear icon to tick **Use your own OAuth
credentials**, paste your client id and secret, authorise
`https://www.googleapis.com/auth/calendar.readonly`, then **Exchange authorization code for tokens** and
copy the **Refresh token**. This is fastest when a GUI is already in front of you; the token is still bound
to *your* client id, so never mix in someone else's.

**Route D — no helper at all, just curl.** Useful for verifying by hand: take the `code` from Route A's
redirect URL and exchange it yourself. `redirect_uri` must match what you consented with, byte for byte.

```bash
set -a; . ./.env; set +a
curl -sS https://oauth2.googleapis.com/token \
  -d client_id="$GOOGLE_OAUTH_CLIENT_ID" \
  -d client_secret="$GOOGLE_OAUTH_CLIENT_SECRET" \
  -d code="PASTE_CODE" \
  -d grant_type=authorization_code \
  -d redirect_uri="http://localhost:8765/" | head -c 400
```

A successful exchange returns `access_token`, `expires_in`, `scope`, `token_type`, and `refresh_token`.
Three things bite here:

- **No `refresh_token` in the response.** Google only issues one on a *fresh* consent. Revoke the app at
  <https://myaccount.google.com/permissions> and rerun — the flow already sends `access_type=offline` and
  `prompt=consent`, which is exactly what a silent re-approval skips.
- **`redirect_uri_mismatch`.** The value must match the client's authorised redirect exactly, including the
  trailing slash. A *Desktop app* client accepts `http://localhost` on any port; a *Web application* client
  needs `http://localhost:8765/` added explicitly under **Authorised redirect URIs**.
- **The code is single-use and short-lived** (minutes). If the exchange fails, rerun the flow rather than
  retrying the same code.

### 4.3 Get the calendar id

In Google Calendar, open the target calendar's **Settings and sharing → Integrate calendar** and copy
**Calendar ID** (looks like `abc123@group.calendar.google.com`). The display name will not work. If the
calendar belongs to another account, share it with your Google user (read-only is enough).

**What to name them.**

```
GOOGLE_CALENDAR_ID=
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=
GOOGLE_OAUTH_REFRESH_TOKEN=
```

### 4.4 Verify

Refresh grant:

```bash
set -a; . ./.env; set +a
curl -sS -X POST https://oauth2.googleapis.com/token \
  -d "client_id=$GOOGLE_OAUTH_CLIENT_ID" \
  -d "client_secret=$GOOGLE_OAUTH_CLIENT_SECRET" \
  -d "refresh_token=$GOOGLE_OAUTH_REFRESH_TOKEN" \
  -d grant_type=refresh_token | head -c 300
```

Expect `{"access_token": "...", "expires_in": 3599, ...}`. Then the real path — the agent's own client,
which also proves the calendar id and scope:

```bash
set -a; . ./.env; set +a
uv run python - <<'PY'
from datetime import UTC, datetime, timedelta

from transport_delay_agent.calendar_client import GoogleCalendarClient
from transport_delay_agent.clock import SystemClock
from transport_delay_agent.config import load_settings

now = datetime.now(UTC)
events = GoogleCalendarClient(load_settings(), SystemClock()).fetch_events(
    now, now + timedelta(days=load_settings().lookahead_days)
)
for event in events[:10]:
    print(event.start.isoformat(), "|", event.summary, "|", event.location)
print(f"{len(events)} events")
PY
```

### 4.5 Common failures

- `invalid_grant` — the classic. Causes: refresh token revoked, re-minted under a different client id, the
  consent screen is in Testing so the token expired after 7 days, or the account changed its password.
  Re-run 4.2 and update `.env`.
- `invalid_client` / `unauthorized_client` — client id and secret are from different OAuth clients, or the
  client type is not one you can use with the loopback redirect you chose.
- `403 PERMISSION_DENIED` on `events.list` — Calendar API not enabled on that project, or the calendar id
  was not shared with your user.
- `404 Not Found` on `events.list` — calendar id typo; ids are case-sensitive and often end in
  `@group.calendar.google.com`.
- Empty event list — the window is `now → now + LOOKAHEAD_DAYS`, so past events never appear, and all-day
  events come back with a `date` rather than a `dateTime` (handled by `normalise_event`).
- `calendar poll failed` repeated every tick — this is the scheduler logging an exception from ingest; the
  traceback names the real cause. The tick continues and retries next interval; no state is corrupted.

---

## 5. Home Assistant webhook — `HA_WEBHOOK_URL`

**Where to get it.** In Home Assistant: **Settings → Automations & scenes → Create automation → Add
trigger → Webhook**, set a **webhook id** (e.g. `transport_delay_agent`). The URL is Home Assistant's base
URL plus `/api/webhook/<webhook_id>`, e.g. `http://homeassistant.local:8123/api/webhook/transport_delay_agent`.
No bearer token is involved: the webhook id *is* the secret, so keep it unguessable if HA is reachable from
the internet. See the full automation example at the end of [`README.md`](../README.md#7-home-assistant-consumer-example).

**What to name it.** `HA_WEBHOOK_URL=` in `.env`, as a full `http`/`https` URL — it is validated at startup
(`Settings._validate_webhook_url`). The agent POSTs JSON to it, up to `HTTP_TIMEOUT_SECONDS`, with 3
attempts and 50 ms/100 ms backoff ([`notifier.py`](../src/transport_delay_agent/notifier.py) → `_post`).

**Verify.**

```bash
set -a; . ./.env; set +a
curl -sS -i -X POST "$HA_WEBHOOK_URL" \
  -H 'Content-Type: application/json' \
  -d '{"title":"Train to Cambridge","leg":{"mode":"rail","operator":"LNER","origin":"London Kings Cross","destination":"Cambridge North"},"status":"delayed","scheduled":"2025-03-03T09:00:00+00:00","observed":"2025-03-03T09:12:00+00:00","delay_minutes":12,"platform":"4","gate":null,"message":"Delayed by 12 minutes"}'
```

A `200` means HA accepted it and the automation ran. Watch **Settings → Automations → (your automation) →
Traces** to confirm the payload arrived, and check the payload shown in the trace against
`Notification.to_payload()`.

**Common failures.**

- `404` — the webhook id is not registered. HA registers webhook triggers when the automation is *loaded*:
  the automation must exist, be enabled, and HA must have been reloaded since it was created.
- `400` — body is not JSON, or `Content-Type` is missing. The agent always sends both, so this normally
  means the URL points at something else.
- Connection refused / name not resolved from inside Docker — `homeassistant.local` and `localhost` do not
  resolve to your host from a container. Use the host's LAN IP, `host.docker.internal` (with
  `extra_hosts: ["host.docker.internal:host-gateway"]`), or `network_mode: host`.
- TLS error against a self-signed HA certificate — `httpx` verifies by default; use plain `http` on the LAN
  or terminate TLS with a trusted certificate.
- `home assistant webhook gave up title=... attempts=3` in the log — every attempt failed. Each attempt
  logs the status code and exception class only, never the URL (the webhook id is the secret). The notify
  state is left untouched on failure, so the next poll has another chance to send.
- Automation never fires but the POST returns 200 — the automation's trigger `webhook_id` differs in case, or
  the automation is in `single` mode and still running from the previous call. Use `mode: queued`.

---

## Final checklist

```bash
set -a; . ./.env; set +a

# 1. Every variable is present, and .env has no stray quotes
grep -c '^[A-Z_]*=' .env

# 2. Credentials authenticate (sections 1-5 above)

# 3. The service starts: this also migrates and seeds the database.
#    Ctrl-C after a few seconds; "agent starting" is an INFO line and the agent configures
#    INFO logging itself, so it is visible without a wrapper.
uv run transport-delay-agent run

# 4. Health and state
curl -sS -i http://localhost:8080/healthz
uv run python - <<'PY'
import sqlite3

connection = sqlite3.connect("data/transport.db")
connection.row_factory = sqlite3.Row
for label, sql in {
    "events": "select id, summary, state from events order by start limit 5",
    "legs": "select id, mode, origin_name, dest_name, pollable from legs",
    "pollers": "select leg_id, next_due, active from pollers",
    "flight_budget": "select * from flight_budget",
}.items():
    print(f"--- {label}")
    for row in connection.execute(sql):
        print(dict(row))
PY
```

If `events` stays empty, ingest is the problem (section 4). If events commit but no `legs` appear, look for
`dropped event_id=... reason=...` (sections 1-2). If legs exist with `pollable = 0`, the place names did not
resolve — check `unresolved leg place event_id=... end=... name=...` and the bundled reference data in
`src/transport_delay_agent/data/`.
