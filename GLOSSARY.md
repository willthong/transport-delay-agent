# Transport Delay Agent

Monitors a Google Calendar for travel, extracts the journeys' legs, and watches each pollable leg's live departure status so the user can be told about delays.

## Language

**Event**:
A Google Calendar entry the agent monitors.
_Avoid_: appointment, meeting, item

**Journey**:
The overall travel an event describes, made up of one or more legs.
_Avoid_: trip

**Leg**:
One segment of a journey — a single train ride, flight, or other movement.
_Avoid_: hop, segment, stage

**Operator**:
The company running a leg, whether a railway operator or an airline.
_Avoid_: carrier, provider (and "airline"/"railway" when used generically)

**Pollable leg**:
A leg the agent can watch live: a rail or flight leg whose operator, origin, destination, and departure time are known.
_Avoid_: tracked leg, monitorable leg

**Station code (CRS)**:
The three-letter UK rail code identifying a station (for example `KGX`).
_Avoid_: station id

**Airport code (IATA)**:
The three-letter code identifying an airport (for example `LHR`).
_Avoid_: airport id

**Resolve**:
To match a place name in a leg against a canonical station or airport code.
_Avoid_: geocode, lookup

**Pending event**:
An event that has been seen but not yet acted on.

**Grace period**:
How long an event must remain unedited (10 minutes by default) before the agent acts on it.
_Avoid_: debounce, cooldown, waiting period

**Force-commit**:
Acting on a pending event once its start is close (1 hour by default), whatever its grace timer says.

**Scheduled departure**:
The time a leg is timetabled to leave.

**Actual departure**:
The time a leg really leaves.
_Avoid_: real departure, live departure

**Delay**:
How late a leg is running: latest expected or actual departure minus scheduled departure.
_Avoid_: lateness

**Cancellation**:
A leg that will not run.

**Poller**:
The worker that checks a single pollable leg's live departure status on a schedule.
_Avoid_: watcher, checker, monitor

**Cadence tier**:
How often a poller checks, which tightens as the departure approaches.
_Avoid_: frequency, interval, schedule

**Call budget**:
The monthly cap on flight-status lookups; nearing it, flight pollers check less often rather than stop.
