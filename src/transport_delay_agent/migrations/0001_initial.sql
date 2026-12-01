-- 0001_initial: the v1 schema. Append-only: add 000N_*.sql instead of changing it.
-- Every statement is idempotent so a crash between the script and its version row
-- can safely replay the migration.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    updated TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS pending (
    event_id TEXT PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    first_seen TEXT NOT NULL,
    updated TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    force_commit_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS legs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    operator TEXT,
    origin_name TEXT NOT NULL DEFAULT '',
    origin_station_id TEXT,
    origin_airport_id TEXT,
    dest_name TEXT NOT NULL DEFAULT '',
    dest_station_id TEXT,
    dest_airport_id TEXT,
    sched_departure TEXT,
    sched_arrival TEXT,
    flight_number TEXT,
    resolved INTEGER NOT NULL DEFAULT 0,
    pollable INTEGER NOT NULL DEFAULT 0,
    raw TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS pollers (
    leg_id INTEGER PRIMARY KEY REFERENCES legs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    next_due TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notify_state (
    leg_id INTEGER PRIMARY KEY REFERENCES legs(id) ON DELETE CASCADE,
    delay_minutes INTEGER,
    status TEXT,
    platform TEXT,
    gate TEXT,
    notified_at TEXT
);

CREATE TABLE IF NOT EXISTS flight_budget (
    month TEXT PRIMARY KEY,
    calls INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crs TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS airports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    iata TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT ''
);
