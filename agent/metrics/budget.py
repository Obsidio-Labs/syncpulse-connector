"""Google Ads daily operations guard for metrics pulls.

Google's Explorer access allows 2,880 production operations a day per developer project,
on Google's quota day (midnight to midnight, America/Los_Angeles). Every Google Ads call
the connector makes is already in the activity log (``kind = 'call'``, one row per RPC:
switching, validation, pickers and metrics alike), so the guard counts those rows for the
current quota day.

Metrics pulls stop at **2,000** (:data:`METRICS_CUTOFF`): a pull that would take the day
past it is skipped until the next quota day (``QUOTA_GUARD``, logged and shown). **Window
switching is never gated**: nothing in the engine reads this module, and its reads and
mutations keep the remaining ≥ 880 operations.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from agent.engine.clock import ts

if TYPE_CHECKING:
    from agent.db import Database

GOOGLE_ADS_DAILY_OPERATIONS = 2880
METRICS_CUTOFF = 2000
QUOTA_TZ = ZoneInfo("America/Los_Angeles")
QUOTA_GUARD = "QUOTA_GUARD"


def quota_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """The current Google quota day as UTC ``[start, end)`` (DST-correct)."""
    local = now.astimezone(QUOTA_TZ)
    start = datetime.combine(local.date(), time(0), tzinfo=QUOTA_TZ)
    end = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=QUOTA_TZ)
    return start, end


def google_ads_operations_today(db: Database, now: datetime) -> int:
    start, end = quota_day_bounds(now)
    rows = db.query(
        "SELECT COUNT(*) AS n FROM activity WHERE kind = 'call' AND platform = 'google_ads' "
        "AND ts >= ? AND ts < ?", (ts(start), ts(end)))
    return int(rows[0]["n"]) if rows else 0


def metrics_pull_allowed(db: Database, now: datetime, *, operations: int = 1,
                         cutoff: int = METRICS_CUTOFF) -> tuple[bool, int]:
    """(allowed, used today). Allowed while ``used + operations <= cutoff``."""
    used = google_ads_operations_today(db, now)
    return used + operations <= cutoff, used


__all__ = [
    "GOOGLE_ADS_DAILY_OPERATIONS", "METRICS_CUTOFF", "QUOTA_GUARD", "QUOTA_TZ",
    "google_ads_operations_today", "metrics_pull_allowed", "quota_day_bounds",
]
