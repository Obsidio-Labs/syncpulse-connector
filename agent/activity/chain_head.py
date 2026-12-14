"""The daily chain-head line.

Once per UTC day the runtime writes the activity log's head (the last row's id and hash) to
the stderr log and as a ``chain_head`` runtime row. A copy of the head outside
``connector.db`` (the log file, a log collector, a screenshot) lets a later rewrite of the
whole chain be detected: the chain verifies on its own, but no longer contains that head.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from agent.activity.chain import GENESIS
from agent.activity.query import head
from agent.engine.clock import ts

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database

logger = logging.getLogger(__name__)

EVENT = "chain_head"


def utc_day(now: datetime) -> str:
    return ts(now)[:10]


def written_on(db: Database, day: str) -> bool:
    """Whether a chain-head row exists for this UTC day (uses the ``ts`` index)."""
    return bool(db.query(
        "SELECT 1 FROM activity WHERE ts >= ? AND ts < ? AND event = ? LIMIT 1",
        (f"{day}T00:00:00.000Z", f"{day}T99", EVENT),
    ))


def write(db: Database, recorder: ActivityRecorder, now: datetime) -> dict[str, Any]:
    """Flush the queue, then log the head to stderr and append the ``chain_head`` row."""
    recorder.flush()
    top = head(db)
    head_id = top["id"] if top else 0
    head_hash = top["hash"] if top else GENESIS
    head_ts = top["ts"] if top else None
    logger.info("activity log chain head (daily): last row id=%d hash=%s ts=%s",
                head_id, head_hash, head_ts or "-")
    row = recorder.make(
        "runtime", EVENT, actor="engine", at=now, result="ok",
        summary=f"daily chain head: last row {head_id}, hash {head_hash}",
        detail={"category": "runtime", "head_id": head_id, "head_hash": head_hash,
                "head_ts": head_ts})
    with db.transaction() as conn:
        recorder.add(conn, row)
    return {"id": head_id, "hash": head_hash, "ts": head_ts}


__all__ = ["EVENT", "utc_day", "write", "written_on"]
