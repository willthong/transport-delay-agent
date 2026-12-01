"""Seam: ``Database.migrate`` (idempotent numbered migrations) and ``Database.connect`` (WAL)."""

from __future__ import annotations

from pathlib import Path

import pytest

from transport_delay_agent import db as db_module
from transport_delay_agent.db import Database

CONTRACT_TABLES = {
    "schema_migrations",
    "events",
    "pending",
    "legs",
    "pollers",
    "notify_state",
    "flight_budget",
    "stations",
    "airports",
}


def _migration_files() -> list[Path]:
    assert db_module.__file__ is not None
    return sorted((Path(db_module.__file__).parent / "migrations").glob("*.sql"))


def _table_names(db: Database) -> set[str]:
    rows = db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row["name"] for row in rows}


def test_migrate_twice_applies_each_migration_once(db: Database) -> None:
    db.migrate()
    db.migrate()

    versions = [row["version"] for row in db.query("SELECT version FROM schema_migrations")]

    assert len(versions) == len(set(versions)), "re-running migrate() must not re-apply a migration"
    assert len(versions) == len(_migration_files()), "one schema_migrations row per migration file"


def test_migrate_creates_every_contract_table(db: Database) -> None:
    db.migrate()

    missing = CONTRACT_TABLES - _table_names(db)

    assert not missing, f"missing tables: {sorted(missing)}"


def test_connect_enables_wal_and_foreign_keys(db: Database) -> None:
    connection = db.connect()
    try:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        connection.close()

    assert str(journal_mode).lower() == "wal"
    assert foreign_keys == 1


def test_migrate_recovers_from_a_half_applied_migration(db: Database) -> None:
    # Schema present, version row missing: a crash between the script and its bookkeeping.
    db.execute("DELETE FROM schema_migrations")

    db.migrate()

    versions = [row["version"] for row in db.query("SELECT version FROM schema_migrations")]
    assert versions == [path.name for path in _migration_files()]
    assert "events" in _table_names(db)


def test_rollback_inside_a_transaction_discards_an_execute_write(db: Database) -> None:
    with pytest.raises(RuntimeError), db.transaction():
        db.execute("INSERT INTO flight_budget (month, calls) VALUES (?, ?)", ("2025-03", 1))
        raise RuntimeError("abort the caller's transaction")

    row = db.query_one("SELECT calls FROM flight_budget WHERE month = ?", ("2025-03",))
    assert row is None


def test_close_checkpoints_the_wal_and_releases_the_shared_connection(db: Database) -> None:
    db.execute("INSERT INTO flight_budget (month, calls) VALUES (?, ?)", ("2025-03", 3))
    wal = Path(f"{db.path}-wal")
    assert wal.exists(), "a write on a live WAL connection leaves a -wal file behind"

    db.close()
    db.close()  # idempotent: shutdown paths may run it more than once

    assert not wal.exists(), "closing the last connection checkpoints and removes the WAL"
    reopened = Database(db.path)
    row = reopened.query_one("SELECT calls FROM flight_budget WHERE month = ?", ("2025-03",))
    assert row is not None
    assert row["calls"] == 3
