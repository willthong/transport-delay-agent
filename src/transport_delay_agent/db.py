"""Storage seam: raw sqlite3, numbered migrations in filename order, WAL on every connection."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .clock import Clock, SystemClock

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def to_iso(value: datetime) -> str:
    """Store datetimes as ISO-8601 UTC strings (``...+00:00``)."""
    return value.astimezone(UTC).isoformat()


def from_iso(value: str | None) -> datetime | None:
    """Parse a stored ISO-8601 string back to an aware UTC datetime."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _statements(script: str) -> list[str]:
    """Split a migration script into complete SQL statements (triggers included)."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    leftover = buffer.strip()
    if leftover:
        statements.append(leftover)
    return statements


class Database:
    def __init__(self, path: str | Path, clock: Clock | None = None) -> None:
        self.path = Path(path)
        self.clock = clock or SystemClock()
        self._connection: sqlite3.Connection | None = None
        self._transaction_depth = 0

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _shared(self) -> sqlite3.Connection:
        """The connection the execute/query helpers work on, so returned cursors stay usable."""
        if self._connection is None:
            self._connection = self.connect()
        return self._connection

    def migrate(self) -> None:
        connection = self.connect()
        try:
            applied = self._applied_versions(connection)
            for path in self._migration_files():
                if path.name in applied:
                    continue
                statements = _statements(path.read_text(encoding="utf-8"))
                try:
                    connection.execute("BEGIN")
                    for statement in statements:
                        connection.execute(statement)
                    connection.execute(
                        "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                        "VALUES (?, ?)",
                        (path.name, to_iso(self.clock.now())),
                    )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                logger.info("applied migration version=%s", path.name)
        finally:
            connection.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        connection = self._shared()
        cursor = connection.execute(sql, tuple(params))
        if self._transaction_depth == 0:
            connection.commit()
        return cursor

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return list(self._shared().execute(sql, tuple(params)).fetchall())

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self._shared().execute(sql, tuple(params)).fetchone()

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        connection = self._shared()
        self._transaction_depth += 1
        try:
            yield connection
        except BaseException:
            connection.rollback()
            raise
        else:
            if self._transaction_depth == 1:
                connection.commit()
        finally:
            self._transaction_depth -= 1

    def close(self) -> None:
        """Close the shared connection; the last close checkpoints the WAL. Idempotent."""
        if self._connection is None:
            return
        self._connection.close()
        self._connection = None
        logger.info("database closed path=%s", self.path)

    def is_writable(self) -> bool:
        # Its own connection: health may ask from another thread.
        connection = self.connect()
        try:
            connection.execute("CREATE TABLE IF NOT EXISTS _write_probe (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO _write_probe DEFAULT VALUES")
            connection.execute("DROP TABLE _write_probe")
            connection.commit()
        except sqlite3.Error:
            logger.warning("database is not writable path=%s", self.path, exc_info=True)
            return False
        finally:
            connection.close()
        return True

    def _applied_versions(self, connection: sqlite3.Connection) -> set[str]:
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        if table is None:
            return set()
        rows = connection.execute("SELECT version FROM schema_migrations").fetchall()
        return {row["version"] for row in rows}

    def _migration_files(self) -> list[Path]:
        if not MIGRATIONS_DIR.is_dir():
            return []
        return sorted(MIGRATIONS_DIR.glob("*.sql"))
