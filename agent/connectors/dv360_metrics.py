"""DV360 metrics through Bid Manager API v2 offline reports.

DV360 control lives in the Display & Video 360 API v4 (``dv360.py``); reporting lives in
the separate **Bid Manager API v2** and is asynchronous:

    create a query → run it (→ a report) → poll until DONE → download the CSV
    → parse it → **delete the query**.

Rules:

- **One query per advertiser per pull**, covering every mapped insertion order (one
  ``FILTER_INSERTION_ORDER`` filter per IO; filters of one type are ORed).
- **Cost = Total Media Cost (advertiser currency)**, ``METRIC_TOTAL_MEDIA_COST_ADVERTISER``.
  Revenue is never requested. A cost metric in the advertiser currency makes
  ``FILTER_ADVERTISER_CURRENCY`` a required dimension, so the report carries the currency.
- **Parsed by column header, never by position.** Every needed column is found by its
  header name (several spellings accepted); a missing column fails the pull loudly
  (``PLATFORM_ERROR``) instead of reading the wrong column or a silent 0.
- ``FILTER_LINE_ITEM_TYPE`` is a dimension so the exact view-rate numerator can be
  built per IO: TrueView views on YouTube line items + completions on every other one
  (the backend's ``dv360_rates.py``). Rows are summed back to one row per IO and day;
  ``ctr`` is recomputed from the summed counts (``clicks / impressions × 100``).
- **Every query the connector creates is deleted** (``DELETE /queries/{id}``), after
  success, a failure, a poll timeout or a cancellation. The optional tracker records each
  created id before anything else can fail, so the collector can retry a delete that did
  not go through (``report_queries``, migration 5). A query the connector did not create
  is never touched.
- The poll runs with a **15 min deadline** (the collector runs DV360 pulls in the
  background, so a slow report never holds a tick); the interval grows from 5 s to 60 s.

The CSV layout and header spellings are not live-verified (the only safe IO is past the
2-year limit, and the client advertiser is out of bounds).
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Protocol

from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.connectors.dv360 import _extract_error, map_dv360_error
from agent.net import egress

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

#: Bid Manager API v2: a different host and API from Display & Video v4.
BID_MANAGER_API_BASE = "https://doubleclickbidmanager.googleapis.com/v2"

GROUP_BYS: tuple[str, ...] = (
    "FILTER_ADVERTISER",
    "FILTER_ADVERTISER_CURRENCY",
    "FILTER_INSERTION_ORDER",
    "FILTER_LINE_ITEM_TYPE",
    "FILTER_DATE",
)
METRICS: tuple[str, ...] = (
    "METRIC_IMPRESSIONS",
    "METRIC_CLICKS",
    "METRIC_ACTIVE_VIEW_VIEWABLE_IMPRESSIONS",
    "METRIC_TRUEVIEW_VIEWS",
    "METRIC_RICH_MEDIA_VIDEO_COMPLETIONS",
    "METRIC_ENGAGEMENTS",
    "METRIC_TOTAL_MEDIA_COST_ADVERTISER",
)

#: Column → accepted header spellings (compared after :func:`_header_key`). The API names
#: are accepted too, in case a report labels columns by them.
COLUMNS: dict[str, tuple[str, ...]] = {
    "io": ("Insertion Order ID", "Insertion Order", "IO ID", "FILTER_INSERTION_ORDER"),
    "currency": ("Advertiser Currency", "FILTER_ADVERTISER_CURRENCY"),
    "line_item_type": ("Line Item Type", "FILTER_LINE_ITEM_TYPE"),
    "date": ("Date", "FILTER_DATE"),
    "impressions": ("Impressions", "METRIC_IMPRESSIONS"),
    "clicks": ("Clicks", "METRIC_CLICKS"),
    "viewable": ("Active View: Viewable Impressions", "METRIC_ACTIVE_VIEW_VIEWABLE_IMPRESSIONS"),
    "trueview_views": ("TrueView: Views", "TrueView Views", "METRIC_TRUEVIEW_VIEWS"),
    "completions": ("Complete Views (Video)", "Rich Media Video Completions",
                    "Video Completions", "METRIC_RICH_MEDIA_VIDEO_COMPLETIONS"),
    "engagements": ("Engagements", "METRIC_ENGAGEMENTS"),
    "media_cost": ("Total Media Cost (Advertiser Currency)", "Total Media Cost",
                   "METRIC_TOTAL_MEDIA_COST_ADVERTISER"),
}
#: Every column above is required.
REQUIRED_COLUMNS = tuple(COLUMNS)

DEFAULT_POLL_INTERVAL_SECONDS = 5.0
MAX_POLL_INTERVAL_SECONDS = 60.0
#: 15 min (the pull runs in the background, it never holds a tick).
DEFAULT_POLL_TIMEOUT_SECONDS = 15 * 60.0

SleepFn = Callable[[float], Awaitable[None]]
MonotonicFn = Callable[[], float]


class QueryTracker(Protocol):
    """Told about every Bid Manager query the connector creates and deletes."""

    def created(self, query_id: str) -> None: ...
    def deleted(self, query_id: str) -> None: ...
    def delete_failed(self, query_id: str, error: str) -> None: ...


# --- parse helpers ---------------------------------------------------------------------

def _header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())




def _to_dbm_date(d: date) -> dict[str, int]:
    return {"year": d.year, "month": d.month, "day": d.day}


def _parse_dbm_date(value: str) -> str | None:
    s = (value or "").strip()
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _clean(value: str) -> str:
    """``9,975`` → ``9975``; ``0.471%`` → ``0.471`` (Bid Manager cell formatting)."""
    return (value or "").replace(",", "").replace("%", "").strip()


def _count(value: str) -> int:
    text = _clean(value)
    if text in ("", "-", "--"):
        return 0
    try:
        return int(Decimal(text))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not a count: {value!r}") from exc


def _money(value: str) -> Decimal:
    text = _clean(value)
    if text in ("", "-", "--"):
        return Decimal(0)
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not an amount: {value!r}") from exc


def is_youtube(line_item_type: str | None) -> bool:
    """Bid Manager's Line Item Type display name, e.g. "YouTube & partners …"."""
    return "youtube" in (line_item_type or "").lower()


def build_query_body(advertiser_id: str, io_ids: Sequence[str], date_from: date,
                     date_to: date, *, title_day: date | None = None) -> dict[str, Any]:
    """The Bid Manager ``queries`` body: one advertiser, every mapped IO, ONE_TIME."""
    filters = [{"type": "FILTER_ADVERTISER", "value": str(advertiser_id)}]
    filters += [{"type": "FILTER_INSERTION_ORDER", "value": str(io)} for io in io_ids]
    return {
        "metadata": {
            "title": f"Obsidio Connector metrics {(title_day or date_to).isoformat()}",
            "dataRange": {
                "range": "CUSTOM_DATES",
                "customStartDate": _to_dbm_date(date_from),
                "customEndDate": _to_dbm_date(date_to),
            },
            "format": "CSV",
        },
        "params": {
            "type": "STANDARD",
            "groupBys": list(GROUP_BYS),
            "metrics": list(METRICS),
            "filters": filters,
        },
        "schedule": {"frequency": "ONE_TIME"},
    }


def parse_report_csv(text: str, io_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Bid Manager CSV → one raw row per (IO, date) for the wanted IOs.

    Columns are found by header name (:data:`COLUMNS`); a missing one raises
    ``PLATFORM_ERROR`` naming it. The data section ends at the first blank line (the
    footer/summary follows). Rows of other IOs, and total rows (no IO id), are skipped.
    """
    wanted = {str(i) for i in io_ids}
    reader = csv.reader(io.StringIO(text or ""))
    index: dict[str, int] | None = None
    sums: dict[tuple[str, str], dict[str, Any]] = {}
    for row in reader:
        if not row or not any(cell.strip() for cell in row):
            if index is not None:
                break
            continue
        if index is None:
            keys = [_header_key(cell) for cell in row]
            index = {}
            for column, names in COLUMNS.items():
                # Spellings in priority order: "Insertion Order ID" wins over a
                # name column headed "Insertion Order".
                for name in names:
                    key = _header_key(name)
                    if key in keys:
                        index[column] = keys.index(key)
                        break
            missing = [c for c in REQUIRED_COLUMNS if c not in index]
            if missing:
                raise ConnectorError(
                    ConnectorErrorCode.PLATFORM_ERROR,
                    "DV360 report columns not recognised: "
                    + ", ".join(COLUMNS[c][0] for c in missing)
                    + "; nothing stored from this pull",
                )
            continue
        width = max(index.values())
        if len(row) <= width:
            continue
        io_id = row[index["io"]].strip()
        if io_id not in wanted:
            continue
        day = _parse_dbm_date(row[index["date"]])
        if day is None:
            continue
        try:
            impressions = _count(row[index["impressions"]])
            clicks = _count(row[index["clicks"]])
            viewable = _count(row[index["viewable"]])
            trueview = _count(row[index["trueview_views"]])
            completions = _count(row[index["completions"]])
            engagements = _count(row[index["engagements"]])
            cost = _money(row[index["media_cost"]])
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"DV360 report cell unreadable: {exc}") from exc
        youtube = is_youtube(row[index["line_item_type"]])
        currency = row[index["currency"]].strip() or None
        acc = sums.setdefault((io_id, day), {
            "entity_id": io_id, "date": day, "entity_name": None, "currency": currency,
            "impressions": 0, "clicks": 0, "active_view_viewable_impressions": 0,
            "video_views": 0, "complete_views_video": 0, "engagements": 0,
            "view_rate_views": 0, "media_cost": Decimal(0),
        })
        if currency and acc["currency"] and currency != acc["currency"]:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"DV360 report has two currencies for IO {io_id}")
        acc["impressions"] += impressions
        acc["clicks"] += clicks
        acc["active_view_viewable_impressions"] += viewable
        acc["video_views"] += trueview
        acc["complete_views_video"] += completions
        acc["engagements"] += engagements
        acc["view_rate_views"] += trueview if youtube else completions
        acc["media_cost"] += cost
    if index is None:
        return []
    out = []
    for acc in sums.values():
        acc = dict(acc)
        acc["ctr"] = (round(acc["clicks"] / acc["impressions"] * 100, 6)
                      if acc["impressions"] else 0.0)
        acc["media_cost"] = format(acc["media_cost"], "f")
        out.append(acc)
    out.sort(key=lambda r: (r["entity_id"], r["date"]))
    return out


# --- the async report flow -------------------------------------------------------------------

def _raise_if_error(response: httpx.Response) -> None:
    """A mapped §9.1 error on a non-2xx OR an error-bodied 2xx (Google APIs may put a
    top-level ``error`` in a 200)."""
    if response.is_success and _extract_error(response) is None:
        return
    raise map_dv360_error(response, None)


async def _poll_report(client, base, headers, query_id, report_id, *, poll_interval,
                       poll_timeout, sleep: SleepFn, monotonic: MonotonicFn) -> str:
    deadline = monotonic() + poll_timeout
    url = f"{base}/queries/{query_id}/reports/{report_id}"
    interval = poll_interval
    while monotonic() < deadline:
        response = await client.get(url, headers=headers)
        _raise_if_error(response)
        metadata = (response.json() or {}).get("metadata") or {}
        state = (metadata.get("status") or {}).get("state")
        if state == "DONE":
            path = metadata.get("googleCloudStoragePath")
            if not path:
                raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                     f"DV360 report DONE without a download path "
                                     f"(query {query_id})")
            return path
        if state == "FAILED":
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"DV360 report generation FAILED (query {query_id})")
        await sleep(min(interval, max(0.0, deadline - monotonic())))
        interval = min(interval * 1.5, MAX_POLL_INTERVAL_SECONDS)
    raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                         f"DV360 report poll timed out after {poll_timeout:.0f}s "
                         f"(query {query_id})")


async def delete_query(client, base: str, token: str, query_id: str) -> None:
    """``DELETE /queries/{id}``. A 404 means it is already gone (success)."""
    response = await client.delete(f"{base}/queries/{query_id}",
                                   headers={"Authorization": f"Bearer {token}"})
    if response.status_code == 404:
        return
    _raise_if_error(response)


async def fetch_advertiser_metrics(
    *,
    client: httpx.AsyncClient,
    token: str,
    advertiser_id: str,
    io_ids: Sequence[str],
    date_from: date,
    date_to: date,
    bid_manager_base: str = BID_MANAGER_API_BASE,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    poll_timeout: float = DEFAULT_POLL_TIMEOUT_SECONDS,
    sleep: SleepFn | None = None,
    monotonic: MonotonicFn | None = None,
    tracker: QueryTracker | None = None,
) -> list[dict[str, Any]]:
    """create → run → poll → download → parse, then always delete the query."""
    sleep = sleep or asyncio.sleep
    monotonic = monotonic or time.monotonic
    ids = list(dict.fromkeys(str(i).strip() for i in io_ids if str(i).strip()))
    if not ids or date_from > date_to:
        return []
    headers = {"Authorization": f"Bearer {token}"}
    body = build_query_body(advertiser_id, ids, date_from, date_to)

    response = await client.post(f"{bid_manager_base}/queries", headers=headers, json=body)
    _raise_if_error(response)
    query_id = str((response.json() or {}).get("queryId") or "")
    if not query_id:
        raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                             "DV360 create-query returned no queryId")
    if tracker is not None:
        tracker.created(query_id)
    try:
        response = await client.post(f"{bid_manager_base}/queries/{query_id}:run",
                                     headers=headers, json={})
        _raise_if_error(response)
        report_id = ((response.json() or {}).get("key") or {}).get("reportId")
        if not report_id:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 "DV360 run-query returned no reportId")
        download_url = await _poll_report(
            client, bid_manager_base, headers, query_id, report_id,
            poll_interval=poll_interval, poll_timeout=poll_timeout, sleep=sleep,
            monotonic=monotonic,
        )
        # The signed report link may only point at Cloud Storage; no auth header.
        egress.check_followed(download_url, "dv360_report", platform="dv360")
        csv_response = await client.get(download_url)
        if not csv_response.is_success:
            raise map_dv360_error(csv_response, None)
        rows = parse_report_csv(csv_response.text, ids)
    finally:
        # Always, also on failure, timeout or cancellation. A failed delete never masks
        # the pull's own outcome; the tracker keeps the id for a later retry.
        try:
            await delete_query(client, bid_manager_base, token, query_id)
        except BaseException as exc:  # noqa: BLE001 - recorded, retried by the collector
            logger.warning("DV360 query %s not deleted: %s", query_id, exc)
            if tracker is not None:
                tracker.delete_failed(query_id, f"{type(exc).__name__}: {exc}")
            if isinstance(exc, asyncio.CancelledError):
                raise
        else:
            if tracker is not None:
                tracker.deleted(query_id)
    logger.info("DV360 metrics: %d row(s) for %d IO(s) (advertiser=%s, %s → %s)",
                len(rows), len(ids), advertiser_id, date_from, date_to)
    return rows


__all__ = [
    "BID_MANAGER_API_BASE", "COLUMNS", "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_POLL_TIMEOUT_SECONDS", "GROUP_BYS", "METRICS", "QueryTracker",
    "build_query_body", "delete_query", "fetch_advertiser_metrics", "is_youtube",
    "parse_report_csv",
]
