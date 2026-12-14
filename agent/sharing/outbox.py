"""The sharing tables (migration 7): ledger, withdrawal outbox, per-campaign state.

Everything here runs inside the caller's transaction (``conn``), so a consent change and its
withdrawal, or a delivery and its activity row, commit together. This module imports nothing
from :mod:`agent.consent` (consent imports it).

- **Ledger** (``metric_share_ledger``): ``held`` = 1 once a delivered manifest named the
  metric (the feed may hold its values), 0 once a delivered manifest left it out (the feed
  deleted them: the manifest applies on every request, §4.3). A withdrawal is queued
  only when a removed metric is held.
- **Outbox** (``metric_share_outbox``): one pending withdrawal per campaign. A newer
  withdrawal replaces it with the **intersection** of both manifests (never wider than either,
  so nothing the operator withdrew can come back through a replacement), stamped now.
- **State** (``metric_share_state``): last delivered manifest, last result, and a block:
  ``STALE_CONSENT`` (until the operator confirms again), ``FORBIDDEN`` and
  ``METRICS_REJECTED`` (until the next scheduled send; a success clears them).
- **Lapsed** (``metric_share_state.lapsed_at``, migration 8): the first feed ``403``
  to a row send while the campaign was no longer registered. It counts only while the
  campaign stays unregistered (:func:`lapsed_since`): row sends stop, withdrawals continue,
  and collection stops 7 days after it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agent.engine.clock import ts

BLOCK_STALE = "STALE_CONSENT"
BLOCK_FORBIDDEN = "FORBIDDEN"
BLOCK_REJECTED = "METRICS_REJECTED"


@dataclass(frozen=True)
class Withdrawal:
    campaign_ref: str
    manifest: tuple[str, ...]
    granted_at: str
    queued_at: str
    attempts: int
    next_attempt_at: str
    last_status: int | None
    last_code: str | None


# --- ledger ------------------------------------------------------------------------------------

def held_metrics(conn: sqlite3.Connection, campaign_ref: str) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT metric FROM metric_share_ledger WHERE campaign_ref = ? AND held = 1",
        (campaign_ref,))}


def ever_delivered(conn: sqlite3.Connection, campaign_ref: str) -> bool:
    return conn.execute("SELECT 1 FROM metric_share_ledger WHERE campaign_ref = ? LIMIT 1",
                        (campaign_ref,)).fetchone() is not None


def record_manifest_delivered(conn: sqlite3.Connection, campaign_ref: str,
                              manifest: Iterable[str], granted_at: str, now: datetime) -> None:
    """A request with this manifest got 204: every named metric is held, every other held
    metric of the campaign was deleted by the feed."""
    stamp = ts(now)
    names = list(dict.fromkeys(manifest))
    for m in names:
        conn.execute(
            "INSERT INTO metric_share_ledger (campaign_ref, metric, held, first_delivered_at, "
            "last_delivered_at) VALUES (?, ?, 1, ?, ?) ON CONFLICT(campaign_ref, metric) DO "
            "UPDATE SET held = 1, last_delivered_at = excluded.last_delivered_at, "
            "released_at = NULL", (campaign_ref, m, stamp, stamp))
    marks = ",".join("?" for _ in names)
    keep = f" AND metric NOT IN ({marks})" if names else ""
    conn.execute(
        "UPDATE metric_share_ledger SET held = 0, released_at = ? WHERE campaign_ref = ? "
        "AND held = 1" + keep, (stamp, campaign_ref, *names))
    conn.execute(
        "INSERT INTO metric_share_state (campaign_ref, delivered_manifest, delivered_granted_at) "
        "VALUES (?, ?, ?) ON CONFLICT(campaign_ref) DO UPDATE SET "
        "delivered_manifest = excluded.delivered_manifest, "
        "delivered_granted_at = excluded.delivered_granted_at",
        (campaign_ref, json.dumps(names), granted_at))


# --- outbox ------------------------------------------------------------------------------------

def queue_withdrawal(conn: sqlite3.Connection, campaign_ref: str, manifest: Iterable[str],
                     now: datetime) -> Withdrawal:
    """Queue (or narrow) the campaign's pending withdrawal; due at once."""
    stamp = ts(now)
    wanted = list(dict.fromkeys(manifest))
    row = conn.execute("SELECT manifest FROM metric_share_outbox WHERE campaign_ref = ?",
                       (campaign_ref,)).fetchone()
    if row is not None:
        old = json.loads(row[0])
        wanted = [m for m in wanted if m in old]
    conn.execute(
        "INSERT INTO metric_share_outbox (campaign_ref, manifest, granted_at, queued_at, "
        "attempts, next_attempt_at) VALUES (?, ?, ?, ?, 0, ?) ON CONFLICT(campaign_ref) DO "
        "UPDATE SET manifest = excluded.manifest, granted_at = excluded.granted_at, "
        "next_attempt_at = excluded.next_attempt_at",
        (campaign_ref, json.dumps(wanted), stamp, stamp, stamp))
    return get_withdrawal(conn, campaign_ref)  # type: ignore[return-value]


def get_withdrawal(conn: sqlite3.Connection, campaign_ref: str) -> Withdrawal | None:
    r = conn.execute("SELECT * FROM metric_share_outbox WHERE campaign_ref = ?",
                     (campaign_ref,)).fetchone()
    return _withdrawal(r) if r is not None else None


def pending_withdrawals(conn: sqlite3.Connection) -> list[Withdrawal]:
    return [_withdrawal(r) for r in conn.execute(
        "SELECT * FROM metric_share_outbox ORDER BY next_attempt_at, campaign_ref")]


def withdrawal_delivered(conn: sqlite3.Connection, w: Withdrawal, now: datetime) -> None:
    record_manifest_delivered(conn, w.campaign_ref, w.manifest, w.granted_at, now)
    # Only the exact row that was sent: a newer (narrower) one queued meanwhile stays.
    conn.execute("DELETE FROM metric_share_outbox WHERE campaign_ref = ? AND manifest = ? AND "
                 "granted_at = ?", (w.campaign_ref, json.dumps(list(w.manifest)), w.granted_at))


def withdrawal_failed(conn: sqlite3.Connection, w: Withdrawal, *, status: int | None,
                      code: str | None, now: datetime, next_at: datetime) -> None:
    conn.execute(
        "UPDATE metric_share_outbox SET attempts = attempts + 1, last_attempt_at = ?, "
        "last_status = ?, last_code = ?, next_attempt_at = ? WHERE campaign_ref = ?",
        (ts(now), status, code, ts(next_at), w.campaign_ref))


def _withdrawal(r: sqlite3.Row | tuple) -> Withdrawal:
    d = dict(r) if isinstance(r, sqlite3.Row) else r  # type: ignore[arg-type]
    return Withdrawal(d["campaign_ref"], tuple(json.loads(d["manifest"])), d["granted_at"],
                      d["queued_at"], d["attempts"], d["next_attempt_at"], d["last_status"],
                      d["last_code"])


# --- state -------------------------------------------------------------------------------------

def record_attempt(conn: sqlite3.Connection, campaign_ref: str, *, status: int | None,
                   code: str | None, rows: int, now: datetime, ok: bool) -> None:
    stamp = ts(now)
    conn.execute(
        "INSERT INTO metric_share_state (campaign_ref, last_attempt_at, last_status, last_code, "
        "last_rows, last_ok_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(campaign_ref) DO UPDATE "
        "SET last_attempt_at = excluded.last_attempt_at, last_status = excluded.last_status, "
        "last_code = excluded.last_code, last_rows = excluded.last_rows, "
        "last_ok_at = COALESCE(excluded.last_ok_at, metric_share_state.last_ok_at)",
        (campaign_ref, stamp, status, code, rows, stamp if ok else None))


def set_block(conn: sqlite3.Connection, campaign_ref: str, block: str, message: str,
              now: datetime) -> None:
    conn.execute(
        "INSERT INTO metric_share_state (campaign_ref, blocked, blocked_at, blocked_message) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(campaign_ref) DO UPDATE SET blocked = excluded.blocked,"
        " blocked_at = excluded.blocked_at, blocked_message = excluded.blocked_message",
        (campaign_ref, block, ts(now), message[:300]))


def clear_block(conn: sqlite3.Connection, campaign_ref: str,
                only: Iterable[str] | None = None) -> None:
    sql = ("UPDATE metric_share_state SET blocked = NULL, blocked_at = NULL, "
           "blocked_message = NULL WHERE campaign_ref = ?")
    params: list[Any] = [campaign_ref]
    if only is not None:
        names = list(only)
        sql += f" AND blocked IN ({','.join('?' for _ in names)})"
        params.extend(names)
    conn.execute(sql, params)


def mark_lapsed(conn: sqlite3.Connection, campaign_ref: str, now: datetime) -> None:
    """Record the first ``403`` while unregistered; a later one keeps the first time."""
    conn.execute(
        "INSERT INTO metric_share_state (campaign_ref, lapsed_at) VALUES (?, ?) "
        "ON CONFLICT(campaign_ref) DO UPDATE SET "
        "lapsed_at = COALESCE(metric_share_state.lapsed_at, excluded.lapsed_at)",
        (campaign_ref, ts(now)))


def clear_lapsed(conn: sqlite3.Connection, campaign_ref: str) -> None:
    conn.execute("UPDATE metric_share_state SET lapsed_at = NULL WHERE campaign_ref = ?",
                 (campaign_ref,))


def no_longer_registered(conn: sqlite3.Connection, campaign_ref: str) -> bool:
    """§8.6 "no longer registered": in the stored catalogue, but not in its latest snapshot.
    A ref never seen in any catalogue is not flagged (as ``unregistered_mapped_campaigns``)."""
    row = conn.execute("SELECT registered FROM catalogue WHERE campaign_ref = ?",
                       (campaign_ref,)).fetchone()
    return row is not None and not row[0]


def lapsed_since(conn: sqlite3.Connection, campaign_ref: str) -> str | None:
    """The lapsed time while it applies (set, and the campaign still no longer registered)."""
    row = conn.execute(
        "SELECT s.lapsed_at FROM metric_share_state s JOIN catalogue c "
        "ON c.campaign_ref = s.campaign_ref WHERE s.campaign_ref = ? "
        "AND s.lapsed_at IS NOT NULL AND c.registered = 0", (campaign_ref,)).fetchone()
    return row[0] if row is not None else None


def get_state(conn: sqlite3.Connection, campaign_ref: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM metric_share_state WHERE campaign_ref = ?",
                     (campaign_ref,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["delivered_manifest"] = (json.loads(d["delivered_manifest"])
                               if d["delivered_manifest"] else None)
    return d


def all_states(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [get_state(conn, r[0]) for r in conn.execute(  # type: ignore[misc]
        "SELECT campaign_ref FROM metric_share_state ORDER BY campaign_ref")]


__all__ = [
    "BLOCK_FORBIDDEN", "BLOCK_REJECTED", "BLOCK_STALE", "Withdrawal", "all_states",
    "clear_block", "clear_lapsed", "ever_delivered", "get_state", "get_withdrawal",
    "held_metrics", "lapsed_since", "mark_lapsed", "no_longer_registered",
    "pending_withdrawals", "queue_withdrawal", "record_attempt", "record_manifest_delivered",
    "set_block", "withdrawal_delivered", "withdrawal_failed",
]
