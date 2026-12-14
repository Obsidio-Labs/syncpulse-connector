"""Read-only views over ``connector.db`` for the local UI. No writes, no I/O.

Everything the dashboard and the campaign pages show about windows, entities and mappings is
read from the engine database, which is the durable record: these views survive a restart.
The Live Monitor reads the persistent activity log (agent/activity/query.py).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from agent.engine.clock import parse_ts, ts

if TYPE_CHECKING:
    from agent.db import Database

#: A restore whose entity was in a window that closed this recently belongs to that window
#: (Live Monitor attribution); an older one is a baseline action (mapping save or removal).
RESTORE_ATTRIBUTION = timedelta(minutes=15)


def campaign_names(db: Database) -> dict[str, dict[str, str]]:
    return {
        r["campaign_ref"]: {"campaign_name": r["campaign_name"],
                            "advertiser_name": r["advertiser_name"]}
        for r in db.query("SELECT campaign_ref, campaign_name, advertiser_name FROM catalogue")
    }


def _entity_names(db: Database) -> dict[tuple[str, str, str], str | None]:
    return {
        (r["platform"], r["account_id"], r["entity_id"]): r["entity_name"]
        for r in db.query("SELECT platform, account_id, entity_id, entity_name "
                          "FROM mapping_entities")
    }


def open_windows(db: Database, now: datetime) -> list[dict[str, Any]]:
    """Open windows with their captured entities and each entity's engine state."""
    names = campaign_names(db)
    entity_names = _entity_names(db)
    states = {
        (r["platform"], r["account_id"], r["entity_id"]): r
        for r in db.query("SELECT * FROM entity_state")
    }
    ents: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in db.query(
        "SELECT we.* FROM window_entities we JOIN windows w ON w.window_id = we.window_id "
        "WHERE w.state = 'open' ORDER BY we.platform, we.role, we.entity_id"
    ):
        key = (r["platform"], r["account_id"], r["entity_id"])
        st = states.get(key)
        ents[r["window_id"]].append({
            "platform": r["platform"], "account_id": r["account_id"],
            "entity_id": r["entity_id"], "role": r["role"],
            "name": entity_names.get(key),
            "window_result": r["result"] if "result" in r.keys() else None,
            "desired": st["desired"] if st else None,
            "observed": st["observed"] if st else None,
            "last_result": st["last_result"] if st else None,
            "last_error_code": st["last_error_code"] if st else None,
        })
    out = []
    for w in db.query("SELECT * FROM windows WHERE state = 'open' ORDER BY ends_at"):
        ends_at = parse_ts(w["ends_at"])
        meta = names.get(w["campaign_ref"], {})
        out.append({
            "window_id": w["window_id"], "campaign_ref": w["campaign_ref"],
            "campaign_name": meta.get("campaign_name"),
            "advertiser_name": meta.get("advertiser_name"),
            "channel": w["channel"], "detected_at": w["detected_at"],
            "last_detected_at": w["last_detected_at"], "ends_at": w["ends_at"],
            "clamped": w["ends_at"] != w["ends_at_raw"],
            "ends_in_s": max(0, int((ends_at - now).total_seconds())),
            "entities": ents.get(w["window_id"], []),
        })
    return out


def recent_windows(db: Database, limit: int = 10) -> list[dict[str, Any]]:
    names = campaign_names(db)
    out = []
    for w in db.query(
        "SELECT w.*, (SELECT COUNT(*) FROM window_entities we WHERE we.window_id = w.window_id) "
        "AS n FROM windows w WHERE state = 'closed' ORDER BY closed_at DESC LIMIT ?", (limit,)
    ):
        meta = names.get(w["campaign_ref"], {})
        out.append({
            "window_id": w["window_id"], "campaign_ref": w["campaign_ref"],
            "campaign_name": meta.get("campaign_name"), "channel": w["channel"],
            "detected_at": w["detected_at"], "ends_at": w["ends_at"],
            "closed_at": w["closed_at"], "entities": w["n"],
        })
    return out


def managed_entities(db: Database) -> list[dict[str, Any]]:
    """Every entity the engine manages, with its mapping campaign(s) and last outcome."""
    names = campaign_names(db)
    mapped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in db.query(
        "SELECT e.platform, e.account_id, e.entity_id, e.role, e.entity_name, b.campaign_ref "
        "FROM mapping_entities e JOIN mapping_bindings b ON b.id = e.binding_id"
    ):
        key = (r["platform"], r["account_id"], r["entity_id"])
        item = mapped.setdefault(key, {"role": r["role"], "name": r["entity_name"],
                                       "campaigns": []})
        item["campaigns"].append(
            names.get(r["campaign_ref"], {}).get("campaign_name") or r["campaign_ref"]
        )
    out = []
    for r in db.query("SELECT * FROM entity_state ORDER BY platform, account_id, entity_id"):
        key = (r["platform"], r["account_id"], r["entity_id"])
        m = mapped.get(key)
        out.append({
            "platform": r["platform"], "account_id": r["account_id"],
            "entity_id": r["entity_id"],
            "role": (m or {}).get("role") or r["role"],
            "name": (m or {}).get("name"),
            "campaigns": (m or {}).get("campaigns", []),
            "mapped": m is not None,
            "desired": r["desired"], "observed": r["observed"],
            # Under DRY_RUN a "dry_run" result means `observed` is simulated:
            # what the entity would be, not what was read from the platform.
            "simulated": r["last_result"] == "dry_run",
            "last_result": r["last_result"],
            "last_error_code": r["last_error_code"],
            "last_error_message": r["last_error_message"],
            "attempts": r["attempts"], "next_retry_at": r["next_retry_at"],
            "updated_at": r["updated_at"],
        })
    return out


def window_for_action(
    db: Database, platform: str, account_id: str, entity_id: str, *, restore: bool,
    now: datetime,
) -> tuple[str | None, str | None, str]:
    """Attribute an executor action to a window for the Live Monitor.

    Returns ``(window_id, campaign_ref, phase)``. An in-window action belongs to the latest
    open window holding the entity; a restore to the window holding it that closed most
    recently (within :data:`RESTORE_ATTRIBUTION`), else it is a ``baseline`` action.
    """
    if not restore:
        rows = db.query(
            "SELECT w.window_id, w.campaign_ref FROM window_entities we "
            "JOIN windows w ON w.window_id = we.window_id WHERE w.state = 'open' "
            "AND we.platform = ? AND we.account_id = ? AND we.entity_id = ? "
            "ORDER BY w.ends_at DESC LIMIT 1", (platform, account_id, entity_id),
        )
        if rows:
            return rows[0]["window_id"], rows[0]["campaign_ref"], "in_window"
        return None, None, "in_window"
    rows = db.query(
        "SELECT w.window_id, w.campaign_ref FROM window_entities we "
        "JOIN windows w ON w.window_id = we.window_id WHERE w.state = 'closed' "
        "AND w.closed_at >= ? AND we.platform = ? AND we.account_id = ? AND we.entity_id = ? "
        "ORDER BY w.closed_at DESC LIMIT 1",
        (ts(now - RESTORE_ATTRIBUTION), platform, account_id, entity_id),
    )
    if rows:
        return rows[0]["window_id"], rows[0]["campaign_ref"], "restore"
    return None, None, "baseline"


def window_row(db: Database, window_id: str) -> dict[str, Any] | None:
    rows = db.query("SELECT * FROM windows WHERE window_id = ?", (window_id,))
    return dict(rows[0]) if rows else None


def open_window_count_by_campaign(db: Database) -> dict[str, int]:
    return {
        r["campaign_ref"]: r["n"]
        for r in db.query("SELECT campaign_ref, COUNT(*) AS n FROM windows WHERE state = 'open' "
                          "GROUP BY campaign_ref")
    }


__all__ = [
    "campaign_names",
    "managed_entities",
    "open_window_count_by_campaign",
    "open_windows",
    "recent_windows",
    "window_for_action",
    "window_row",
]
