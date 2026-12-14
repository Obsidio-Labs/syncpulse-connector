"""The engine's desired-state model on ``connector.db``. Pure DB logic, no I/O.

Every function here takes the connection of an open :meth:`Database.transaction`, so what it
reads and what it writes commit together.

**Identity.** An entity is ``(platform, account_id, entity_id)``. Its retry and result
bookkeeping lives in ``entity_state``, one row per identity, shared by every campaign that
maps it.

**Desired state** of a managed entity at time ``now`` (§8.3):

- referenced by at least one open window (``state = 'open' AND ends_at > now``):
  - triggered → ``enabled``;
  - untriggered → ``paused`` if, in at least one of those windows, the pause gate of the
    entity's platform has passed, else ``enabled`` (left running);
- otherwise its baseline: triggered → ``paused``, untriggered → ``enabled``.

**The pause gate** of platform *p* in window *w* passes when every triggered entity of *p*
captured in *w* has ``window_entities.result = 'ok'`` or is already confirmed enabled (its
last action was a successful enable, e.g. by an overlapping window: no untriggered flap). A
window with no triggered entity on *p* passes at once ("nothing to wait for"). Platforms are
independent: each has its own gate.

**Due.** An entity is acted on when ``entity_state.next_retry_at <= now``. It becomes due when
its desired state changes, when a window edge needs its action (a new window's pending row,
the window end), on restart, after a mapping save, or when a retry falls due. A confirmed
success clears ``next_retry_at``; a failure sets it per the retry policy or clears it
(in-window failures with a non-retryable code). Nothing else makes an entity due: there is
no periodic drift re-assert.

**Managed set** = every mapped entity ∪ every entity of an open window ∪ every
``entity_state`` row still owed a restore. A removed entity stays managed until its baseline is
confirmed, then its row is dropped ("no longer managed").
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agent.engine.clock import ts

logger = logging.getLogger(__name__)

TRIGGERED = "triggered"
UNTRIGGERED = "untriggered"
ENABLED = "enabled"
PAUSED = "paused"

#: Retry backoff: 10 s, doubling, capped at 5 min, for in-window actions and restores alike.
RETRY_BASE = timedelta(seconds=10)
RETRY_CAP = timedelta(minutes=5)

#: Connector codes worth retrying for an in-window action. Restores retry every code.
RETRYABLE_IN_WINDOW = frozenset({"RATE_LIMITED", "PLATFORM_ERROR", "NO_PERMISSION"})

#: last_result values that confirm the platform matches the acted state.
OK_RESULTS = frozenset({"success", "skipped", "dry_run"})


@dataclass(frozen=True, order=True)
class EntityKey:
    platform: str
    account_id: str
    entity_id: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.account_id}/{self.entity_id}"


def baseline(role: str) -> str:
    """Normal state outside any window (PLAN invariant): triggered off, untriggered on."""
    return PAUSED if role == TRIGGERED else ENABLED


def windowed(role: str) -> str:
    return ENABLED if role == TRIGGERED else PAUSED


def retry_delay(attempts: int) -> timedelta:
    """Delay before retry number ``attempts`` (1-based): 10 s, 20 s, 40 s … ≤ 5 min."""
    if attempts < 1:
        return RETRY_BASE
    return min(RETRY_CAP, RETRY_BASE * (2 ** min(attempts - 1, 16)))


def retry_allowed(*, restore: bool, code: str) -> bool:
    """A restore (an action toward baseline) retries every code, indefinitely; an
    in-window action retries only the retryable codes."""
    return True if restore else code in RETRYABLE_IN_WINDOW


@dataclass
class ManagedEntity:
    key: EntityKey
    role: str
    auth_slot_id: str
    mapped: bool
    open_windows: list[str] = field(default_factory=list)
    gate_passed: bool = False  # in at least one open window (untriggered only)
    desired: str = ""

    @property
    def is_windowed(self) -> bool:
        return self.desired != baseline(self.role)


@dataclass(frozen=True)
class DueEntity:
    key: EntityKey
    role: str
    auth_slot_id: str
    desired: str
    attempts: int

    @property
    def restore(self) -> bool:
        """True when this action brings the entity back to its baseline (retry policy)."""
        return self.desired == baseline(self.role)


def _key(row: sqlite3.Row) -> EntityKey:
    return EntityKey(row["platform"], row["account_id"], row["entity_id"])


def load_managed(conn: sqlite3.Connection, now: datetime) -> dict[EntityKey, ManagedEntity]:
    """Compute the desired state of every managed entity at ``now``."""
    now_s = ts(now)
    managed: dict[EntityKey, ManagedEntity] = {}

    # 1. Mapped entities (the binding gives slot and account; lowest binding id wins when the
    #    same entity is mapped, with the same role, by several campaigns).
    for row in conn.execute(
        "SELECT e.platform, e.account_id, e.entity_id, e.role, b.auth_slot_id "
        "FROM mapping_entities e JOIN mapping_bindings b ON b.id = e.binding_id "
        "ORDER BY b.id, e.id"
    ):
        key = _key(row)
        if key not in managed:
            managed[key] = ManagedEntity(key, row["role"], row["auth_slot_id"], mapped=True)

    # 2. Entities of open windows, with the per-window, per-platform gate.
    rows = conn.execute(
        "SELECT we.window_id, we.platform, we.account_id, we.entity_id, we.role, "
        "we.auth_slot_id, we.result "
        "FROM window_entities we JOIN windows w ON w.window_id = we.window_id "
        "WHERE w.state = 'open' AND w.ends_at > ? ORDER BY w.ends_at, we.window_id",
        (now_s,),
    ).fetchall()
    # A triggered entity already confirmed enabled (its last action was a successful enable,
    # e.g. by an overlapping or just-expired window) satisfies a new window's gate at once:
    # its enable has succeeded, and waiting for the new window's own read-then-act would
    # briefly re-enable the untriggered entities (a flap the backend does not have).
    confirmed_on = {
        _key(r)
        for r in conn.execute(
            "SELECT platform, account_id, entity_id FROM entity_state "
            "WHERE observed = 'enabled' AND desired = 'enabled' "
            "AND last_result IN ('success','skipped','dry_run')"
        )
    }
    gate: dict[tuple[str, str], bool] = {}
    for row in rows:
        gk = (row["window_id"], row["platform"])
        gate.setdefault(gk, True)
        if (
            row["role"] == TRIGGERED
            and row["result"] != "ok"
            and _key(row) not in confirmed_on
        ):
            gate[gk] = False
    for row in rows:
        key = _key(row)
        entity = managed.get(key)
        if entity is None:
            entity = managed[key] = ManagedEntity(
                key, row["role"], row["auth_slot_id"], mapped=False
            )
        elif entity.role != row["role"]:
            # The mapping rules make this impossible (both roles are refused at save, and a
            # removed entity leaves the open windows of its campaign). Log loudly; the
            # window's role wins while it is open.
            logger.error(
                "entity %s is %s in its mapping but %s in open window %s; using the window's "
                "role", key, entity.role, row["role"], row["window_id"],
            )
            entity.role = row["role"]
        entity.open_windows.append(row["window_id"])
        if row["role"] == UNTRIGGERED and gate[(row["window_id"], row["platform"])]:
            entity.gate_passed = True

    # 3. Rows still owed a restore (removed from every mapping, no open window).
    for row in conn.execute(
        "SELECT platform, account_id, entity_id, role, auth_slot_id FROM entity_state "
        "WHERE desired IS NOT NULL AND role IS NOT NULL"
    ):
        key = _key(row)
        if key not in managed:
            managed[key] = ManagedEntity(key, row["role"], row["auth_slot_id"], mapped=False)

    for entity in managed.values():
        if entity.open_windows:
            if entity.role == TRIGGERED:
                entity.desired = ENABLED
            else:
                entity.desired = PAUSED if entity.gate_passed else ENABLED
        else:
            entity.desired = baseline(entity.role)
    return managed


def sync_desired(
    conn: sqlite3.Connection, now: datetime, *, force_all: bool = False
) -> dict[EntityKey, ManagedEntity]:
    """Write the desired state of every managed entity into ``entity_state`` and mark due
    whatever needs an action now. Returns the managed set.

    - a new row, or a changed desired state → due now, attempts reset;
    - ``force_all`` (restart re-assert, §8.4) → every managed entity due now;
    - an open window's pending row (``result IS NULL``) whose action is allowed (triggered
      always; untriggered once the gate of its platform passed in that window) → due now,
      unless the entity is waiting out a backoff;
    - a row no longer managed whose baseline is confirmed → deleted.
    """
    now_s = ts(now)
    managed = load_managed(conn, now)
    stored = {
        _key(r): r for r in conn.execute("SELECT * FROM entity_state").fetchall()
    }

    for key, entity in managed.items():
        row = stored.get(key)
        if row is None:
            conn.execute(
                "INSERT INTO entity_state (platform, account_id, entity_id, auth_slot_id, "
                "desired, role, attempts, next_retry_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (key.platform, key.account_id, key.entity_id, entity.auth_slot_id,
                 entity.desired, entity.role, now_s, now_s),
            )
            continue
        if row["desired"] != entity.desired or force_all:
            conn.execute(
                "UPDATE entity_state SET desired = ?, role = ?, auth_slot_id = ?, attempts = 0, "
                "next_retry_at = ?, updated_at = ? "
                "WHERE platform = ? AND account_id = ? AND entity_id = ?",
                (entity.desired, entity.role, entity.auth_slot_id, now_s, now_s,
                 key.platform, key.account_id, key.entity_id),
            )
        elif row["role"] != entity.role or row["auth_slot_id"] != entity.auth_slot_id:
            conn.execute(
                "UPDATE entity_state SET role = ?, auth_slot_id = ?, updated_at = ? "
                "WHERE platform = ? AND account_id = ? AND entity_id = ?",
                (entity.role, entity.auth_slot_id, now_s,
                 key.platform, key.account_id, key.entity_id),
            )

    # Pending window rows: a new window's edge needs its own action even when the entity's
    # desired state did not change (e.g. a triggered entity already enabled by another
    # campaign's window). Read-then-act makes that a no-op on the platform when it already
    # matches.
    for key, entity in managed.items():
        if not entity.open_windows:
            continue
        pending = conn.execute(
            "SELECT we.role, we.window_id FROM window_entities we "
            "JOIN windows w ON w.window_id = we.window_id "
            "WHERE w.state = 'open' AND w.ends_at > ? AND we.result IS NULL "
            "AND we.platform = ? AND we.account_id = ? AND we.entity_id = ?",
            (now_s, key.platform, key.account_id, key.entity_id),
        ).fetchall()
        if not pending:
            continue
        actionable = entity.role == TRIGGERED or (
            entity.role == UNTRIGGERED and entity.desired == PAUSED
        )
        if actionable:
            conn.execute(
                "UPDATE entity_state SET next_retry_at = ?, attempts = 0, updated_at = ? "
                "WHERE platform = ? AND account_id = ? AND entity_id = ? "
                "AND next_retry_at IS NULL",
                (now_s, now_s, key.platform, key.account_id, key.entity_id),
            )

    # No longer mapped, in no open window, and its baseline is confirmed: forget it.
    for key in [k for k, e in managed.items() if not e.mapped and not e.open_windows]:
        row = conn.execute(
            "SELECT * FROM entity_state WHERE platform = ? AND account_id = ? AND entity_id = ?",
            (key.platform, key.account_id, key.entity_id),
        ).fetchone()
        if row is None:
            continue
        confirmed = (
            row["next_retry_at"] is None
            and row["last_result"] in OK_RESULTS
            and row["observed"] == row["desired"]
        )
        if confirmed:
            conn.execute(
                "DELETE FROM entity_state WHERE platform = ? AND account_id = ? AND entity_id = ?",
                (key.platform, key.account_id, key.entity_id),
            )
            del managed[key]
            logger.info("entity %s restored to baseline and no longer managed", key)
    return managed


def gate_passed(conn: sqlite3.Connection, window_id: str, platform: str) -> bool:
    """Whether the pause gate of ``platform`` in ``window_id`` has passed: every triggered
    entity of that platform in the window is ``ok`` there, or already confirmed enabled
    (the rule :func:`load_managed` applies; used for the activity log)."""
    rows = conn.execute(
        "SELECT we.account_id, we.entity_id, we.result, es.observed, es.desired, "
        "es.last_result FROM window_entities we LEFT JOIN entity_state es "
        "ON es.platform = we.platform AND es.account_id = we.account_id "
        "AND es.entity_id = we.entity_id "
        "WHERE we.window_id = ? AND we.platform = ? AND we.role = 'triggered'",
        (window_id, platform),
    ).fetchall()
    for r in rows:
        if r["result"] == "ok":
            continue
        if (r["observed"] == ENABLED and r["desired"] == ENABLED
                and r["last_result"] in OK_RESULTS):
            continue
        return False
    return True


def mark_due(conn: sqlite3.Connection, keys, now: datetime) -> None:
    """Make these entities due now (attempts reset). Rows that do not exist yet are created by
    the next :func:`sync_desired`, which makes them due anyway."""
    now_s = ts(now)
    for key in keys:
        conn.execute(
            "UPDATE entity_state SET next_retry_at = ?, attempts = 0, updated_at = ? "
            "WHERE platform = ? AND account_id = ? AND entity_id = ?",
            (now_s, now_s, key.platform, key.account_id, key.entity_id),
        )


def owe_restore(
    conn: sqlite3.Connection, key: EntityKey, *, role: str, auth_slot_id: str, now: datetime
) -> None:
    """Record that ``key`` must go back to its baseline now, even if it leaves every mapping
    in the same transaction (a removed entity goes back to baseline immediately)."""
    now_s = ts(now)
    conn.execute(
        "INSERT INTO entity_state (platform, account_id, entity_id, auth_slot_id, desired, role, "
        "attempts, next_retry_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?) "
        "ON CONFLICT(platform, account_id, entity_id) DO UPDATE SET "
        "desired = excluded.desired, role = excluded.role, auth_slot_id = excluded.auth_slot_id, "
        "attempts = 0, next_retry_at = excluded.next_retry_at, updated_at = excluded.updated_at",
        (key.platform, key.account_id, key.entity_id, auth_slot_id, baseline(role), role,
         now_s, now_s),
    )


def due_entities(conn: sqlite3.Connection, now: datetime) -> list[DueEntity]:
    """Entities to act on now: triggered before untriggered, then by identity."""
    rows = conn.execute(
        "SELECT * FROM entity_state WHERE next_retry_at IS NOT NULL AND next_retry_at <= ? "
        "AND desired IS NOT NULL AND role IS NOT NULL",
        (ts(now),),
    ).fetchall()
    due = [
        DueEntity(_key(r), r["role"], r["auth_slot_id"], r["desired"], int(r["attempts"]))
        for r in rows
    ]
    due.sort(key=lambda d: (d.role != TRIGGERED, d.key))
    return due


def next_retry_at(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT MIN(next_retry_at) AS t FROM entity_state WHERE next_retry_at IS NOT NULL"
    ).fetchone()
    return row["t"] if row else None


def next_window_end(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MIN(ends_at) AS t FROM windows WHERE state = 'open'").fetchone()
    return row["t"] if row else None


def record_success(
    conn: sqlite3.Connection, due: DueEntity, *, result: str, now: datetime
) -> None:
    """A confirmed action (``success``, ``skipped``, or ``dry_run``)."""
    now_s = ts(now)
    k = due.key
    row = conn.execute(
        "SELECT desired FROM entity_state WHERE platform = ? AND account_id = ? AND entity_id = ?",
        (k.platform, k.account_id, k.entity_id),
    ).fetchone()
    if row is None:
        return
    still_wanted = row["desired"] == due.desired
    conn.execute(
        "UPDATE entity_state SET observed = ?, last_result = ?, last_error_code = NULL, "
        "last_error_message = NULL, attempts = 0, last_attempt_at = ?, updated_at = ?"
        + (", next_retry_at = NULL" if still_wanted else "")
        + " WHERE platform = ? AND account_id = ? AND entity_id = ?",
        (due.desired, result, now_s, now_s, k.platform, k.account_id, k.entity_id),
    )
    # The pause-gate latch: this window's action for this entity has succeeded.
    role = TRIGGERED if due.desired == ENABLED else UNTRIGGERED
    if role == due.role:
        conn.execute(
            "UPDATE window_entities SET result = 'ok', result_at = ? "
            "WHERE platform = ? AND account_id = ? AND entity_id = ? AND role = ? "
            "AND (result IS NULL OR result = 'failed') "
            "AND window_id IN (SELECT window_id FROM windows WHERE state = 'open')",
            (now_s, k.platform, k.account_id, k.entity_id, role),
        )


def record_failure(
    conn: sqlite3.Connection,
    due: DueEntity,
    *,
    code: str,
    message: str,
    now: datetime,
    started_at: datetime | None = None,
) -> datetime | None:
    """A failed action. Returns when it will be retried, or None (not retried).

    Only windows opened before the attempt started are marked ``failed``: a window that
    opened while the call was in flight still gets its own attempt."""
    started_s = ts(started_at or now)
    now_s = ts(now)
    k = due.key
    row = conn.execute(
        "SELECT desired, attempts FROM entity_state "
        "WHERE platform = ? AND account_id = ? AND entity_id = ?",
        (k.platform, k.account_id, k.entity_id),
    ).fetchone()
    if row is None:
        return None
    attempts = int(row["attempts"]) + 1
    retry_at: datetime | None = None
    if retry_allowed(restore=due.restore, code=code):
        retry_at = now + retry_delay(attempts)
    still_wanted = row["desired"] == due.desired
    conn.execute(
        "UPDATE entity_state SET observed = NULL, last_result = 'failed', last_error_code = ?, "
        "last_error_message = ?, attempts = ?, last_attempt_at = ?, updated_at = ?"
        + (", next_retry_at = ?" if still_wanted else "")
        + " WHERE platform = ? AND account_id = ? AND entity_id = ?",
        (code, message[:500], attempts, now_s, now_s,
         *((ts(retry_at) if retry_at else None,) if still_wanted else ()),
         k.platform, k.account_id, k.entity_id),
    )
    role = TRIGGERED if due.desired == ENABLED else UNTRIGGERED
    if role == due.role:
        conn.execute(
            "UPDATE window_entities SET result = 'failed', result_at = ? "
            "WHERE platform = ? AND account_id = ? AND entity_id = ? AND role = ? "
            "AND result IS NULL "
            "AND window_id IN (SELECT window_id FROM windows "
            "                  WHERE state = 'open' AND created_at <= ?)",
            (now_s, k.platform, k.account_id, k.entity_id, role, started_s),
        )
    return retry_at if still_wanted else None


#: A restore (an action toward baseline) that has failed this many times in a row is
#: surfaced as a persistent UI alert. Restores keep retrying every code anyway; with
#: the 10 s / 20 s / 40 s backoff the alert appears about a minute after the first failure.
RESTORE_ALERT_ATTEMPTS = 3


def failing_restores(db, *, min_attempts: int = RESTORE_ALERT_ATTEMPTS) -> list[dict]:
    """Entities whose restore keeps failing, for the UI health view.

    A row qualifies when the engine wants its baseline, its last action failed, and it has
    failed at least ``min_attempts`` times in a row. That includes a missing connector (a
    deleted or wrong-platform auth slot, ``AWAITING_REGISTRATION`` / ``MISCONFIGURED``): an
    in-window enable is not retried for those codes, but a restore is, and keeps alerting.
    ``db`` is anything with ``query(sql, params)`` (a :class:`agent.db.Database`)."""
    rows = db.query(
        "SELECT platform, account_id, entity_id, role, desired, last_error_code, "
        "last_error_message, attempts, last_attempt_at, next_retry_at FROM entity_state "
        "WHERE last_result = 'failed' AND attempts >= ? AND role IS NOT NULL "
        "AND desired = CASE role WHEN 'triggered' THEN 'paused' ELSE 'enabled' END "
        "ORDER BY platform, account_id, entity_id",
        (min_attempts,),
    )
    return [dict(r) for r in rows]


def permission_refusals(db) -> list[dict]:
    """Entities whose last action the platform refused for missing permission
    (``NO_PERMISSION``), for the dashboard alert. Cleared by the entity's next success."""
    rows = db.query(
        "SELECT platform, account_id, entity_id, role, desired, last_error_message, attempts "
        "FROM entity_state WHERE last_result = 'failed' AND last_error_code = 'NO_PERMISSION' "
        "ORDER BY platform, account_id, entity_id",
    )
    return [dict(r) for r in rows]


__all__ = [
    "RESTORE_ALERT_ATTEMPTS",
    "failing_restores",
    "permission_refusals",
    "TRIGGERED",
    "UNTRIGGERED",
    "ENABLED",
    "PAUSED",
    "RETRY_BASE",
    "RETRY_CAP",
    "RETRYABLE_IN_WINDOW",
    "EntityKey",
    "ManagedEntity",
    "DueEntity",
    "baseline",
    "windowed",
    "retry_delay",
    "retry_allowed",
    "load_managed",
    "sync_desired",
    "gate_passed",
    "mark_due",
    "owe_restore",
    "due_entities",
    "next_retry_at",
    "next_window_end",
    "record_success",
    "record_failure",
]
