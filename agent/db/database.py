"""The local engine database: ``connector.db`` in the store directory.

Durability settings, applied on every open and verified:

- ``journal_mode=WAL``: readers never block the writer, and a crash mid-transaction leaves
  the last committed state intact.
- ``synchronous=FULL``: a COMMIT returns only after the WAL is fsynced. ``NORMAL`` can lose
  the last commit on power loss, which would break "persist ``ends_at`` before acting" (§8.1).
- ``foreign_keys=ON``: SQLite's default is OFF per connection.

**Single writer.** One :class:`Database` owns one connection, and every write goes through
:meth:`Database.transaction`, which takes an in-process lock and runs ``BEGIN IMMEDIATE`` …
``COMMIT``. Another process is kept out by the agent's single-instance lock on the same store
directory (``agent/single_instance.py``); ``BEGIN IMMEDIATE`` plus a busy timeout is the
backstop if one gets through anyway.

The file holds no secrets (see ``schema.py``); it is still created owner-only
(``0600``) on POSIX, with its WAL and shared-memory side files.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent.db.schema import LATEST_VERSION, MIGRATIONS

logger = logging.getLogger(__name__)

DB_FILENAME = "connector.db"

#: How long a statement waits for a lock held by another connection before failing.
BUSY_TIMEOUT_MS = 5_000


class DatabaseError(RuntimeError):
    """Base class for local database failures."""


class DatabaseVersionError(DatabaseError):
    """The file was written by a newer build (its schema version is above ours)."""


class Database:
    """One connection to ``connector.db`` with explicit, serialised write transactions."""

    def __init__(self, path: str | Path, *, migrations=MIGRATIONS) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._in_transaction = False
        created = not self.path.exists()
        # isolation_level=None: no implicit transactions; this class issues BEGIN/COMMIT.
        self._conn = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            check_same_thread=False,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure()
            self._migrate(migrations)
        except BaseException:
            self._conn.close()
            raise
        if created:
            self._restrict_permissions()

    # --- open ---------------------------------------------------------------------------

    @classmethod
    def open_in_store(cls, store_dir: str | Path) -> Database:
        return cls(Path(store_dir) / DB_FILENAME)

    def _configure(self) -> None:
        conn = self._conn
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise DatabaseError(f"could not enable WAL journal mode (got {mode!r})")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        sync = conn.execute("PRAGMA synchronous").fetchone()[0]
        fks = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        if sync != 2 or fks != 1:
            raise DatabaseError(f"database pragmas not applied (synchronous={sync}, fk={fks})")

    def _migrate(self, migrations) -> None:
        current = self.schema_version()
        latest = migrations[-1][0] if migrations else 0
        if current > latest:
            raise DatabaseVersionError(
                f"{self.path} has schema version {current}, newer than this build "
                f"({latest}). Refusing to open it; run the matching or a newer agent."
            )
        expected = 1
        for version, _ in migrations:
            if version != expected:
                raise DatabaseError(f"migration versions must be consecutive from 1 ({version})")
            expected += 1
        for version, sql in migrations:
            if version <= current:
                continue
            # executescript() would COMMIT on its own, so run statement by statement inside
            # one explicit transaction: the schema change and the version bump land together.
            with self.transaction() as conn:
                for statement in _split_sql(sql):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")
            logger.info("connector.db migrated to schema version %d", version)

    def _restrict_permissions(self) -> None:
        if os.name == "nt":
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                if candidate.exists():
                    os.chmod(candidate, 0o600)
            except OSError:  # pragma: no cover - platform dependent
                logger.warning("could not restrict permissions on %s", candidate)

    # --- use ----------------------------------------------------------------------------

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One atomic write transaction (``BEGIN IMMEDIATE`` … ``COMMIT``).

        Everything written inside commits together or not at all: an exception rolls back
        and re-raises. Nesting is refused, because a nested "transaction" that silently
        joined the outer one would hide a partial-write bug.
        """
        with self._lock:
            if self._in_transaction:
                raise DatabaseError("nested transaction")
            self._in_transaction = True
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    yield self._conn
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise
                else:
                    self._conn.execute("COMMIT")
            finally:
                self._in_transaction = False

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        """Read-only helper (autocommit read; sees every committed write)."""
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def get_meta(self, key: str) -> str | None:
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, conn: sqlite3.Connection, key: str, value: Any) -> None:
        """Upsert one meta value. Takes the transaction's connection, so a cursor update
        can never be written outside the transaction that records its frame (§7.1)."""
        if not self._in_transaction:
            raise DatabaseError("set_meta must run inside Database.transaction()")
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, None if value is None else str(value)),
        )

    def pragma(self, name: str) -> Any:
        if not name.replace("_", "").isalpha():
            raise ValueError(f"bad pragma name {name!r}")
        with self._lock:
            return self._conn.execute(f"PRAGMA {name}").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _split_sql(script: str) -> list[str]:
    """Split a migration script into complete statements (triggers contain inner ';').

    ``sqlite3.complete_statement`` tells whether the text so far ends a statement, so a
    ``CREATE TRIGGER … BEGIN …; END;`` block is kept whole.
    """
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        if not buffer and (not line.strip() or line.lstrip().startswith("--")):
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise DatabaseError(f"incomplete SQL statement in migration: {buffer.strip()[:80]!r}")
    return statements


#: Meta keys used by the engine.
META_FEED_CURSOR = "feed_cursor"
META_LAST_HEARTBEAT_AT = "last_heartbeat_at"
META_CATALOGUE_VERSION = "catalogue_version"
#: Content hash of the stored catalogue snapshot (an identical re-send is a no-op).
META_CATALOGUE_HASH = "catalogue_hash"
#: The latest replay gap (WS ``replay_truncated`` or the REST truncation rule), JSON, kept
#: until the operator acknowledges it in the UI (§7.1 reporting-completeness warning).
META_REPLAY_GAP = "replay_gap"

__all__ = [
    "Database",
    "DatabaseError",
    "DatabaseVersionError",
    "DB_FILENAME",
    "LATEST_VERSION",
    "META_FEED_CURSOR",
    "META_LAST_HEARTBEAT_AT",
    "META_CATALOGUE_VERSION",
    "META_CATALOGUE_HASH",
    "META_REPLAY_GAP",
]
