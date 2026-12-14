"""The ``dry_run_changed`` start-up row.

At every runtime start the connector compares its effective DRY_RUN setting with the one it
ran with last time (``meta`` key ``dry_run_last``). When they differ, or on the first start
(no value yet), it writes ONE hash-chained ``runtime`` activity row ``dry_run_changed`` and
stores the new value, in one transaction: a crash can never leave a row without the stored
value or the reverse, so every change is logged exactly once.

The mode itself comes only from the deployment (``OBSIDIO_DRY_RUN``; on Google Cloud the
``syncpulse-mode`` instance metadata rendered into the VM's start-up file by
``deploy/gcp/mode.sh``). The feed can never change it (protocol §10), and the UI has no
switch.

Going from live to DRY RUN while windows are open, or while mapped entities were last put
into their window state by a real (not simulated) action, is flagged ``result='warn'``: under
DRY RUN the restore of those entities would only be simulated.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from agent.engine.clock import ts

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database

EVENT = "dry_run_changed"
META_LAST = "dry_run_last"
META_SINCE = "dry_run_since"


def _label(value: bool | None) -> str:
    if value is None:
        return "unknown"
    return "DRY RUN" if value else "LIVE"


def _parse(raw: str | None) -> bool | None:
    if raw == "true":
        return True
    if raw == "false":
        return False
    return None


def recorded(db: Database) -> tuple[bool | None, str | None]:
    """The DRY_RUN value of the last runtime start and since when (``None`` if never)."""
    return _parse(db.get_meta(META_LAST)), db.get_meta(META_SINCE)


def _windowed_real(conn) -> int:
    """Mapped entities whose last REAL action put them into their window state."""
    (n,) = conn.execute(
        "SELECT COUNT(*) FROM entity_state WHERE role IS NOT NULL "
        "AND last_result IN ('success','skipped') "
        "AND observed = CASE role WHEN 'triggered' THEN 'enabled' ELSE 'paused' END"
    ).fetchone()
    return n


def record_mode(db: Database, recorder: ActivityRecorder | None, dry_run: bool,
                now: datetime) -> dict[str, Any] | None:
    """Write the ``dry_run_changed`` row when the mode changed (or on the first start).

    Returns the row's detail when one was written, else None. Never raises into the
    runtime start: the caller logs a failure and starts anyway.
    """
    previous = _parse(db.get_meta(META_LAST))
    if previous is dry_run:
        return None
    at = now.isoformat(timespec="seconds")
    with db.transaction() as conn:
        (open_windows,) = conn.execute(
            "SELECT COUNT(*) FROM windows WHERE state = 'open'").fetchone()
        windowed = _windowed_real(conn) if (previous is False and dry_run) else 0
        detail: dict[str, Any] = {
            "category": "runtime",
            "from": None if previous is None else ("dry_run" if previous else "live"),
            "to": "dry_run" if dry_run else "live",
            "at": at,
            "open_windows": open_windows,
            "source": "OBSIDIO_DRY_RUN",
        }
        result = "ok"
        if previous is None:
            summary = f"mode recorded at first start: {_label(dry_run)}"
        else:
            summary = f"mode changed: {_label(previous)} → {_label(dry_run)}"
        if previous is False and dry_run and (open_windows or windowed):
            result = "warn"
            detail["windowed_real_entities"] = windowed
            summary += (
                f"; WARNING: {open_windows} open window(s), {windowed} entity(ies) last "
                "switched for real into their window state. Under DRY RUN their restore is "
                "only simulated: check them on the platform")
        if recorder is not None:
            row = recorder.make("runtime", EVENT, actor="engine", at=now, result=result,
                                summary=summary, detail=detail, dry_run=dry_run)
            recorder.add(conn, row)
        db.set_meta(conn, META_LAST, "true" if dry_run else "false")
        db.set_meta(conn, META_SINCE, ts(now))
    return detail


__all__ = ["EVENT", "META_LAST", "META_SINCE", "record_mode", "recorded"]
