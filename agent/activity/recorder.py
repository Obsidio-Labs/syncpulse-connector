"""The activity recorder: writes the persistent, hash-chained activity log.

Two write paths, one chain:

- **In the engine's transaction** (:meth:`ActivityRecorder.add`): decision rows (a frame's
  intake decision, an action's outcome, a window closed, a pause gate held or passed, a
  restart step) are written inside the transaction that changes the engine state they
  describe, so the log can never say something happened that the state does not show, or
  the reverse. The insert runs under a SAVEPOINT: if it fails (e.g. disk full), only the log
  rows are rolled back and re-queued; the engine's own write still commits.
- **Batched** (:meth:`queue` → :meth:`flush`): platform calls made outside an engine action,
  operator actions and feed state changes are queued in memory and written by the runtime's
  flusher about once a second (and on stop), one transaction per batch. Before the runtime
  has opened ``connector.db`` (first setup, the wizard), rows wait in the queue.

Every value written is scrubbed first. Nothing in this module raises into its caller:
the log is evidence, and a failure to write it must never stop a restore.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections import deque
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from agent.activity.chain import CHAINED_COLUMNS, GENESIS, row_hash
from agent.engine.clock import ts
from agent.ui.activity_log import scrub

if TYPE_CHECKING:
    from agent.db import Database

logger = logging.getLogger(__name__)

#: ``report_query`` (migration 6): DV360 Bid Manager report-query create / run /
#: delete calls. Report objects only, never a campaign change, so never ``mutating``.
KINDS = ("frame", "call", "decision", "operator", "feed", "runtime", "report_query")
ACTORS = ("feed", "engine", "closer", "operator")

#: Queue bound before the oldest queued rows are dropped (and the drop itself logged).
MAX_PENDING = 50_000

_INSERT = (
    f"INSERT INTO activity ({', '.join((*CHAINED_COLUMNS, 'hash'))}) "
    f"VALUES ({', '.join('?' for _ in (*CHAINED_COLUMNS, 'hash'))})"
)


@dataclass(frozen=True)
class OperatorContext:
    """Who is acting in the UI: the client address and the IAP label (display only)."""

    client: str | None = None
    label: str | None = None


#: Set per request by the UI middleware; read when an operator row is built.
_operator: ContextVar[OperatorContext | None] = ContextVar("obsidio_operator", default=None)


def set_operator_context(client: str | None, label: str | None):
    return _operator.set(OperatorContext(client, label))


def reset_operator_context(token) -> None:
    _operator.reset(token)


def current_operator() -> OperatorContext | None:
    return _operator.get()


#: The feed transport (``ws`` / ``rest``) a frame arrived on; set by the feed sink.
_transport: ContextVar[str | None] = ContextVar("obsidio_frame_transport", default=None)


def set_transport(transport: str | None):
    return _transport.set(transport)


def reset_transport(token) -> None:
    _transport.reset(token)


def current_transport() -> str | None:
    return _transport.get()


class ActivityRecorder:
    """Builds, queues and writes activity rows. One per connector process."""

    def __init__(self, *, dry_run: bool, clock: Any | None = None,
                 max_pending: int = MAX_PENDING) -> None:
        self.dry_run = dry_run
        self._clock = clock
        self._db: Database | None = None
        self._pending: deque[dict[str, Any]] = deque()
        self._lock = threading.Lock()
        self._max_pending = max_pending
        self._dropped = 0
        self.write_failures = 0

    # --- lifecycle ----------------------------------------------------------------------

    @property
    def db(self) -> Database | None:
        return self._db

    def attach(self, db: Database) -> None:
        """The runtime opened ``connector.db``: write what waited in the queue."""
        self._db = db
        self.flush()

    def detach(self) -> None:
        """The runtime is about to close ``connector.db``: flush, then queue again."""
        self.flush()
        self._db = None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    # --- building rows ------------------------------------------------------------------

    def now(self) -> datetime:
        return self._clock.now() if self._clock is not None else datetime.now(UTC)

    def make(
        self,
        kind: str,
        event: str,
        *,
        actor: str,
        summary: str,
        at: datetime | None = None,
        campaign_ref: str | None = None,
        window_id: str | None = None,
        platform: str | None = None,
        account: str | None = None,
        entity: str | None = None,
        event_id: int | None = None,
        http_method: str | None = None,
        http_host: str | None = None,
        http_path: str | None = None,
        http_status: int | None = None,
        duration_ms: int | None = None,
        mutating: bool = False,
        code: str | None = None,
        result: str | None = None,
        detail: dict[str, Any] | None = None,
        actor_label: str | None = None,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        """One row, scrubbed, without ``id``/``hash`` (assigned when it is written)."""
        if kind not in KINDS:
            raise ValueError(f"unknown activity kind {kind!r}")
        if actor not in ACTORS:
            raise ValueError(f"unknown activity actor {actor!r}")
        detail = dict(detail or {})
        if actor == "operator":
            op = current_operator()
            if op is not None:
                if actor_label is None:
                    actor_label = op.label
                if op.client and "client" not in detail:
                    detail["client"] = op.client
        body = json.dumps(detail, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          default=str)
        return {
            "ts": ts(at or self.now()),
            "kind": kind,
            "event": event,
            "actor": actor,
            "actor_label": scrub(actor_label) if actor_label else None,
            "campaign_ref": campaign_ref,
            "window_id": window_id,
            "platform": platform,
            "account": None if account is None else str(account),
            "entity": None if entity is None else str(entity),
            "event_id": event_id,
            "http_method": http_method,
            "http_host": http_host,
            "http_path": scrub(http_path) if http_path else None,
            "http_status": http_status,
            "duration_ms": duration_ms,
            "mutating": 1 if mutating else 0,
            "code": code,
            "dry_run": 1 if (self.dry_run if dry_run is None else dry_run) else 0,
            "result": result,
            "summary": scrub(summary),
            "detail": scrub(body),
        }

    # --- writing ------------------------------------------------------------------------

    def add(self, conn: sqlite3.Connection, *rows: dict[str, Any]) -> None:
        """Write rows inside the caller's open transaction (decision rows). Never raises:
        a failed insert is rolled back to a savepoint, so the caller's own writes stand,
        and the rows are queued for the next flush."""
        if not rows:
            return
        try:
            conn.execute("SAVEPOINT activity_rows")
        except sqlite3.Error:
            logger.exception("activity log: could not open a savepoint; rows queued")
            self.queue(*rows)
            return
        try:
            self._insert(conn, rows)
        except Exception:  # noqa: BLE001 - the log must never break the engine
            self.write_failures += 1
            logger.exception("activity log: write failed inside an engine transaction; "
                             "%d row(s) queued", len(rows))
            try:
                conn.execute("ROLLBACK TO activity_rows")
                conn.execute("RELEASE activity_rows")
            except sqlite3.Error:  # pragma: no cover - defensive
                logger.exception("activity log: savepoint rollback failed")
            self.queue(*rows)
            return
        conn.execute("RELEASE activity_rows")

    def queue(self, *rows: dict[str, Any]) -> None:
        with self._lock:
            for row in rows:
                self._pending.append(row)
            while len(self._pending) > self._max_pending:
                self._pending.popleft()
                self._dropped += 1

    def record(self, row: dict[str, Any]) -> None:
        """Queue one row (written by the next flush)."""
        self.queue(row)

    def flush(self) -> int:
        """Write every queued row in one transaction. Returns how many were written."""
        db = self._db
        if db is None:
            return 0
        with self._lock:
            rows = list(self._pending)
            self._pending.clear()
            dropped, self._dropped = self._dropped, 0
        if dropped:
            rows.insert(0, self.make(
                "runtime", "activity_rows_dropped", actor="engine",
                summary=f"{dropped} activity row(s) were dropped: the in-memory queue was full "
                        "(connector.db could not be written for a while)",
                result="failed", detail={"dropped": dropped}))
        if not rows:
            return 0
        try:
            with db.transaction() as conn:
                self._insert(conn, rows)
        except Exception:  # noqa: BLE001 - re-queue; the flusher tries again
            self.write_failures += 1
            logger.exception("activity log: flush of %d row(s) failed; kept for the next try",
                             len(rows))
            with self._lock:
                self._pending.extendleft(reversed(rows))
            return 0
        return len(rows)

    @staticmethod
    def _insert(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> None:
        head = conn.execute("SELECT id, hash FROM activity ORDER BY id DESC LIMIT 1").fetchone()
        last_id, prev = (int(head[0]), head[1]) if head else (0, GENESIS)
        for row in rows:
            last_id += 1
            full = {**row, "id": last_id}
            digest = row_hash(prev, full)
            conn.execute(_INSERT, (*(full.get(c) for c in CHAINED_COLUMNS), digest))
            prev = digest

    # --- reading the queue (rows not written yet) ---------------------------------------

    def pending_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._pending)


__all__ = [
    "ACTORS",
    "KINDS",
    "ActivityRecorder",
    "OperatorContext",
    "current_operator",
    "current_transport",
    "reset_operator_context",
    "reset_transport",
    "set_operator_context",
    "set_transport",
]
