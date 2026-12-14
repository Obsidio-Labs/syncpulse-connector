"""Local metrics storage in ``connector.db`` (migration 5).

- **Encryption.** Every metric value of a row (cost included) and the platform's entity
  name are serialised together as JSON and stored as one Fernet token in
  ``metric_rows.payload``. The key is ``EncryptedStore.derive_subkey(b"obsidio-connector/
  metrics/v1")``: HKDF-SHA256 over the store keyfile and salt, domain-separated from the
  store's own PBKDF2 key. ``key_id = "v1"`` leaves room for a later key rotation (a Secret
  Manager key on Google Cloud is deferred past the pilot).
- **Plaintext:** platform, account, entity id, date, time zone, currency, timestamps, the
  pull id and the partial flag (needed for queries and joins).
- A token that does not decrypt (wrong key, corruption) is reported as **unreadable**,
  never as zeros (:attr:`StoredRow.unreadable`).
- Nothing here deletes a metric row. Restates replace a row in place.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, InvalidToken

from agent.engine.clock import parse_ts, ts
from agent.metrics.normalize import MetricRow

if TYPE_CHECKING:
    from agent.db import Database
    from agent.storage.encrypted_store import EncryptedStore

METRICS_KEY_INFO = b"obsidio-connector/metrics/v1"
KEY_ID = "v1"

#: Account facts older than this are refreshed (a failed refresh keeps the old ones).
FACTS_TTL = timedelta(hours=24)


class UnreadableMetricRowError(Exception):
    """A stored payload could not be decrypted (wrong key or corrupted)."""


class MetricsCipher:
    """Encrypts / decrypts ``metric_rows.payload``."""

    def __init__(self, key: bytes, *, key_id: str = KEY_ID) -> None:
        self._fernet = Fernet(key)
        self.key_id = key_id

    @classmethod
    def from_store(cls, store: EncryptedStore) -> MetricsCipher:
        return cls(store.derive_subkey(METRICS_KEY_INFO))

    def encrypt(self, payload: dict[str, Any]) -> bytes:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return self._fernet.encrypt(body.encode("utf-8"))

    def decrypt(self, token: bytes) -> dict[str, Any]:
        try:
            body = self._fernet.decrypt(bytes(token))
        except InvalidToken as exc:
            raise UnreadableMetricRowError("metric row does not decrypt with this key") from exc
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise UnreadableMetricRowError("metric row payload is not an object")
        return data


@dataclass(frozen=True)
class StoredRow:
    platform: str
    account_id: str
    entity_id: str
    date: str
    timezone: str
    currency: str | None
    partial: bool
    fetched_at: str
    pull_id: int
    values: dict[str, Any] | None  # None when unreadable
    entity_name: str | None
    unreadable: bool = False


@dataclass(frozen=True)
class AccountFactsRow:
    currency: str
    timezone: str
    fetched_at: datetime


# --- metric rows -----------------------------------------------------------------------------

def upsert_rows(conn: sqlite3.Connection, cipher: MetricsCipher, *, platform: str,
                account_id: str, timezone: str, currency: str | None,
                rows: Iterable[MetricRow], pull_id: int, now: datetime,
                account_today: str) -> int:
    """Insert or replace (restate) rows inside the caller's transaction. Returns the count."""
    count = 0
    for row in rows:
        payload = {"metrics": row.values, "entity_name": row.entity_name}
        conn.execute(
            "INSERT INTO metric_rows (platform, account_id, entity_id, date, timezone, currency,"
            " payload, key_id, fetched_at, pull_id, partial) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(platform, account_id, entity_id, date) DO UPDATE SET "
            "timezone = excluded.timezone, currency = excluded.currency, "
            "payload = excluded.payload, key_id = excluded.key_id, "
            "fetched_at = excluded.fetched_at, pull_id = excluded.pull_id, "
            "partial = excluded.partial",
            (platform, account_id, row.entity_id, row.date, timezone,
             row.currency or currency, cipher.encrypt(payload), cipher.key_id, ts(now),
             pull_id, 1 if row.date == account_today else 0),
        )
        count += 1
    return count


def read_rows(db: Database, cipher: MetricsCipher, *, platform: str | None = None,
              account_id: str | None = None, entity_ids: Iterable[str] | None = None,
              date_from: str | None = None, date_to: str | None = None) -> list[StoredRow]:
    where: list[str] = []
    params: list[Any] = []
    for column, value in (("platform", platform), ("account_id", account_id)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(value)
    if entity_ids is not None:
        ids = list(entity_ids)
        if not ids:
            return []
        where.append(f"entity_id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    if date_from is not None:
        where.append("date >= ?")
        params.append(date_from)
    if date_to is not None:
        where.append("date <= ?")
        params.append(date_to)
    sql = "SELECT * FROM metric_rows"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY platform, account_id, entity_id, date"
    out: list[StoredRow] = []
    for r in db.query(sql, tuple(params)):
        values: dict[str, Any] | None
        name: str | None
        try:
            payload = cipher.decrypt(r["payload"])
            values = dict(payload.get("metrics") or {})
            name = payload.get("entity_name")
            unreadable = False
        except UnreadableMetricRowError:
            values, name, unreadable = None, None, True
        out.append(StoredRow(
            platform=r["platform"], account_id=r["account_id"], entity_id=r["entity_id"],
            date=r["date"], timezone=r["timezone"], currency=r["currency"],
            partial=bool(r["partial"]), fetched_at=r["fetched_at"], pull_id=r["pull_id"],
            values=values, entity_name=name, unreadable=unreadable,
        ))
    return out


# --- pulls -----------------------------------------------------------------------------------

def start_pull(db: Database, *, platform: str, auth_slot_id: str | None, account_id: str,
               kind: str, date_from: str | None, date_to: str | None, entity_count: int,
               now: datetime) -> int:
    with db.transaction() as conn:
        return int(conn.execute(
            "INSERT INTO metric_pulls (platform, auth_slot_id, account_id, kind, date_from, "
            "date_to, started_at, result, entity_count) VALUES (?,?,?,?,?,?,?, 'running', ?)",
            (platform, auth_slot_id, account_id, kind, date_from, date_to, ts(now),
             entity_count),
        ).lastrowid)


def finish_pull(conn: sqlite3.Connection, pull_id: int, *, result: str, now: datetime,
                code: str | None = None, message: str | None = None, row_count: int = 0,
                operations: int = 0) -> None:
    conn.execute(
        "UPDATE metric_pulls SET finished_at = ?, result = ?, code = ?, message = ?, "
        "row_count = ?, operations = ? WHERE id = ?",
        (ts(now), result, code, (message or None) and message[:500], row_count, operations,
         pull_id),
    )


def record_skipped_pull(conn: sqlite3.Connection, *, platform: str,
                        auth_slot_id: str | None, account_id: str, kind: str,
                        date_from: str | None, date_to: str | None, code: str, message: str,
                        entity_count: int, now: datetime) -> int:
    return int(conn.execute(
        "INSERT INTO metric_pulls (platform, auth_slot_id, account_id, kind, date_from, "
        "date_to, started_at, finished_at, result, code, message, entity_count) "
        "VALUES (?,?,?,?,?,?,?,?, 'skipped', ?, ?, ?)",
        (platform, auth_slot_id, account_id, kind, date_from, date_to, ts(now), ts(now),
         code, message[:500], entity_count),
    ).lastrowid)


def last_pulls(db: Database, *, limit: int = 50) -> list[dict[str, Any]]:
    return [dict(r) for r in db.query(
        "SELECT * FROM metric_pulls ORDER BY id DESC LIMIT ?", (int(limit),))]


# --- account facts ---------------------------------------------------------------------------

def get_facts(db: Database, platform: str, account_id: str) -> AccountFactsRow | None:
    rows = db.query("SELECT currency, timezone, fetched_at FROM account_facts "
                    "WHERE platform = ? AND account_id = ?", (platform, account_id))
    if not rows:
        return None
    r = rows[0]
    return AccountFactsRow(r["currency"], r["timezone"], parse_ts(r["fetched_at"]))


def put_facts(conn: sqlite3.Connection, platform: str, account_id: str, *, currency: str,
              timezone: str, now: datetime) -> None:
    conn.execute(
        "INSERT INTO account_facts (platform, account_id, currency, timezone, fetched_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(platform, account_id) DO UPDATE SET "
        "currency = excluded.currency, timezone = excluded.timezone, "
        "fetched_at = excluded.fetched_at",
        (platform, account_id, currency, timezone, ts(now)),
    )


# --- platform report objects (DV360 Bid Manager queries) -------------------------------------

def report_query_created(db: Database, platform: str, account_id: str, query_id: str,
                         now: datetime) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO report_queries (platform, account_id, query_id, created_at) "
            "VALUES (?,?,?,?) ON CONFLICT(platform, query_id) DO NOTHING",
            (platform, account_id, str(query_id), ts(now)),
        )


def report_query_deleted(db: Database, platform: str, query_id: str, now: datetime) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE report_queries SET deleted_at = ?, attempts = attempts + 1, "
            "last_error = NULL WHERE platform = ? AND query_id = ? AND deleted_at IS NULL",
            (ts(now), platform, str(query_id)),
        )


def report_query_delete_failed(db: Database, platform: str, query_id: str,
                               error: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE report_queries SET attempts = attempts + 1, last_error = ? "
            "WHERE platform = ? AND query_id = ? AND deleted_at IS NULL",
            (error[:300], platform, str(query_id)),
        )


def undeleted_report_queries(db: Database) -> list[dict[str, Any]]:
    return [dict(r) for r in db.query(
        "SELECT platform, account_id, query_id, created_at, attempts FROM report_queries "
        "WHERE deleted_at IS NULL ORDER BY created_at")]


__all__ = [
    "AccountFactsRow", "FACTS_TTL", "KEY_ID", "METRICS_KEY_INFO", "MetricsCipher", "StoredRow",
    "UnreadableMetricRowError", "finish_pull", "get_facts", "last_pulls", "put_facts", "read_rows",
    "record_skipped_pull", "report_query_created", "report_query_delete_failed",
    "report_query_deleted", "start_pull", "undeleted_report_queries", "upsert_rows",
]
