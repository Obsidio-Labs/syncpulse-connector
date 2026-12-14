"""Mapping history: which role an entity had in a campaign on a given day.

``mapping_entities`` rows are deleted when an entity is removed, and a role or account
change is remove + add, so the current mapping cannot say what an entity was last
week. ``mapping_history`` (migration 5) keeps one row per (campaign, platform, account,
entity, role) span: ``added_at`` when the mapping was applied, ``removed_at`` when it was
removed or its role changed. The mapping store writes it in the apply transaction
(:func:`record_added` / :func:`record_removed`), so the history can never disagree with the
mapping.

:func:`roles_by_day` answers "role of each entity on each day" in the **account's** time
zone. A day on which an entity was added, removed or changed role is a *change day*: it is
reported as :data:`CHANGED` (reports show it, uplift and sharing leave it out). A day fully
inside one span has that span's role.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from agent.engine.clock import parse_ts, ts

if TYPE_CHECKING:
    from agent.db import Database

#: The role value for a day on which the entity's mapping changed.
CHANGED = "changed"


def record_added(conn: sqlite3.Connection, *, campaign_ref: str, platform: str,
                 account_id: str, entity_id: str, role: str, entity_name: str | None,
                 now: datetime) -> None:
    conn.execute(
        "INSERT INTO mapping_history (campaign_ref, platform, account_id, entity_id, role, "
        "entity_name, added_at) VALUES (?,?,?,?,?,?,?)",
        (campaign_ref, platform, account_id, entity_id, role, entity_name, ts(now)),
    )


def record_removed(conn: sqlite3.Connection, *, campaign_ref: str, platform: str,
                   account_id: str, entity_id: str, now: datetime) -> int:
    return conn.execute(
        "UPDATE mapping_history SET removed_at = ? WHERE campaign_ref = ? AND platform = ? "
        "AND account_id = ? AND entity_id = ? AND removed_at IS NULL",
        (ts(now), campaign_ref, platform, account_id, entity_id),
    ).rowcount


def spans(db: Database, *, campaign_ref: str | None = None, platform: str | None = None,
          account_id: str | None = None, entity_id: str | None = None) -> list[dict]:
    where, params = [], []
    for column, value in (("campaign_ref", campaign_ref), ("platform", platform),
                          ("account_id", account_id), ("entity_id", entity_id)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(value)
    sql = "SELECT * FROM mapping_history"
    if where:
        sql += " WHERE " + " AND ".join(where)
    return [dict(r) for r in db.query(sql + " ORDER BY id", tuple(params))]


def _local_day(value: str, tz: ZoneInfo) -> date:
    return parse_ts(value).astimezone(tz).date()


def roles_by_day(db: Database, *, campaign_ref: str, platform: str, account_id: str,
                 timezone: str, date_from: date, date_to: date,
                 entity_ids: Iterable[str] | None = None) -> dict[tuple[str, date], str]:
    """``{(entity_id, day): role | CHANGED}`` for every day an entity was mapped.

    Days the entity was not mapped at all are absent.
    """
    tz = ZoneInfo(timezone)
    wanted = set(entity_ids) if entity_ids is not None else None
    per_day: dict[tuple[str, date], set[str]] = {}
    change_days: set[tuple[str, date]] = set()
    for span in spans(db, campaign_ref=campaign_ref, platform=platform,
                      account_id=account_id):
        entity = span["entity_id"]
        if wanted is not None and entity not in wanted:
            continue
        first = _local_day(span["added_at"], tz)
        last = _local_day(span["removed_at"], tz) if span["removed_at"] else date_to
        change_days.add((entity, first))
        if span["removed_at"]:
            change_days.add((entity, last))
        day = max(first, date_from)
        while day <= min(last, date_to):
            per_day.setdefault((entity, day), set()).add(span["role"])
            day += timedelta(days=1)
    out: dict[tuple[str, date], str] = {}
    for key, roles in per_day.items():
        if len(roles) > 1 or key in change_days:
            out[key] = CHANGED
        else:
            out[key] = next(iter(roles))
    return out


def first_added(db: Database, *, campaign_ref: str, platform: str, account_id: str,
                entity_id: str) -> str | None:
    rows = db.query(
        "SELECT MIN(added_at) AS t FROM mapping_history WHERE campaign_ref = ? AND "
        "platform = ? AND account_id = ? AND entity_id = ?",
        (campaign_ref, platform, account_id, entity_id))
    return rows[0]["t"] if rows else None


__all__ = ["CHANGED", "first_added", "record_added", "record_removed", "roles_by_day", "spans"]
