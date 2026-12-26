"""Durable machine state and an append-only audit log, in one SQLite file.

Both live in one database so that a state change and its event commit together.
With a separate log file, a crash between the two writes would leave them
disagreeing.
"""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from mlo.lifecycle import Phase, Status

SCHEMA_VERSION = 2

_SCHEMA = f"""
BEGIN;
CREATE TABLE machines (
    name          TEXT PRIMARY KEY,
    phase         TEXT NOT NULL,
    failed_during TEXT,
    reason        TEXT,
    updated_at    TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    machine    TEXT NOT NULL,
    from_phase TEXT,
    to_phase   TEXT NOT NULL,
    reason     TEXT
);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""

# MIGRATIONS[n] upgrades a version-n database to version n + 1.
MIGRATIONS = {
    1: """
    BEGIN;
    ALTER TABLE machines ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    -- Every failed status must record at least one attempt.
    UPDATE machines SET attempts = 1 WHERE phase = 'failed';
    PRAGMA user_version = 2;
    COMMIT;
    """,
}


class StoreError(Exception):
    """The state database cannot be used."""


class StaleState(StoreError):
    """The stored status is not the one the caller based its change on."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Store:
    def __init__(self, path: Path, now: Callable[[], datetime] = _utc_now):
        self._now = now
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self._db.close()
            raise StoreError(
                f"{path}: schema version {version} is newer than this program"
                f" ({SCHEMA_VERSION})"
            )
        if version == 0:
            self._db.executescript(_SCHEMA)  # already the latest version
            version = SCHEMA_VERSION
        for old in range(version, SCHEMA_VERSION):
            self._db.executescript(MIGRATIONS[old])

    def close(self) -> None:
        self._db.close()

    def get(self, name: str) -> Status | None:
        """Return the machine's status, or None if it has never been seen."""
        row = self._db.execute(
            "SELECT * FROM machines WHERE name = ?", (name,)
        ).fetchone()
        return _status(row) if row else None

    def all(self) -> dict[str, Status]:
        rows = self._db.execute("SELECT * FROM machines ORDER BY name")
        return {row["name"]: _status(row) for row in rows}

    def updated_at(self) -> dict[str, datetime]:
        """When each machine's status last changed."""
        rows = self._db.execute("SELECT name, updated_at FROM machines")
        return {row["name"]: datetime.fromisoformat(row["updated_at"]) for row in rows}

    def create(self, name: str) -> Status:
        """Start tracking a machine as pending."""
        status = Status()
        at = self._now().isoformat()
        with self._db:  # commits on success, rolls back on any exception
            try:
                self._db.execute(
                    "INSERT INTO machines (name, phase, updated_at) VALUES (?, ?, ?)",
                    (name, status.phase, at),
                )
            except sqlite3.IntegrityError:
                raise StaleState(f"{name} already exists") from None
            self._append_event(at, name, None, status, None)
        return status

    def save(self, name: str, old: Status, new: Status, note: str | None = None):
        """Replace old with new, only if old is still what is stored.

        note is recorded on the event; it defaults to the new failure reason.
        """
        at = self._now().isoformat()
        with self._db:
            # IS, unlike =, treats two NULLs as equal.
            changed = self._db.execute(
                """
                UPDATE machines
                SET phase = ?, failed_during = ?, reason = ?, attempts = ?,
                    updated_at = ?
                WHERE name = ? AND phase = ? AND failed_during IS ? AND reason IS ?
                  AND attempts = ?
                """,
                (
                    *(new.phase, new.failed_during, new.reason, new.attempts, at),
                    *(name, old.phase, old.failed_during, old.reason, old.attempts),
                ),
            ).rowcount
            if changed != 1:
                raise StaleState(f"{name} is no longer {old.phase}")
            self._append_event(at, name, old, new, note)

    def events(self, machine: str | None = None) -> list[dict]:
        """Return events oldest first, optionally for one machine."""
        rows = self._db.execute(
            "SELECT * FROM events WHERE ?1 IS NULL OR machine = ?1 ORDER BY id",
            (machine,),
        )
        return [dict(row) for row in rows]

    def _append_event(self, at, name, old: Status | None, new: Status, note):
        self._db.execute(
            "INSERT INTO events (at, machine, from_phase, to_phase, reason)"
            " VALUES (?, ?, ?, ?, ?)",
            (at, name, old.phase if old else None, new.phase, note or new.reason),
        )


def _status(row: sqlite3.Row) -> Status:
    failed_during = row["failed_during"]
    return Status(
        phase=Phase(row["phase"]),
        failed_during=Phase(failed_during) if failed_during else None,
        reason=row["reason"],
        attempts=row["attempts"],
    )
