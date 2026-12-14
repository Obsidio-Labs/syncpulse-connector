"""Read side of the activity log: the /activity page, the streamed export, the Live Monitor,
and disk usage. Reads only; nothing here writes ``connector.db``."""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import re
import shutil
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from agent.activity.chain import CHAINED_COLUMNS
from agent.activity.recorder import KINDS
from agent.engine.clock import ts

if TYPE_CHECKING:
    from agent.db import Database

#: Columns of a listing / an export (``prev_hash`` only in exports: it lets every exported
#: row be verified on its own, even when the export is filtered; ``omitted`` names what an
#: "omit IP addresses and emails" export blanked in that row).
COLUMNS = (*CHAINED_COLUMNS, "hash")
EXPORT_COLUMNS = (*COLUMNS, "prev_hash", "omitted")
#: What replaces an omitted IP address or e-mail address.
OMITTED = "[omitted]"
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_IPV4 = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
#: IPv6 candidates (validated with ipaddress, so "12:00:00" in a timestamp is not one).
_IPV6 = re.compile(r"(?<![0-9A-Za-z:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z:])")


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def omit_personal(text: str) -> tuple[str, set[str]]:
    """``text`` with IP addresses and e-mail addresses replaced, and which kinds were found."""
    found: set[str] = set()

    def email(m: re.Match) -> str:
        found.add("email")
        return OMITTED

    def ip(m: re.Match) -> str:
        if not _is_ip(m.group(0)):
            return m.group(0)
        found.add("ip")
        return OMITTED

    text = _EMAIL.sub(email, text)
    text = _IPV4.sub(ip, text)
    text = _IPV6.sub(ip, text)
    return text, found


def omit_personal_row(row: dict[str, Any]) -> dict[str, Any]:
    """An export row with every IP and e-mail address blanked (summary, detail, IAP label,
    path). A changed row no longer matches its hash, so ``omitted`` says what was blanked:
    the verifier skips its hash (the chain links are still checked) and verifies the rest."""
    found: set[str] = set()
    out = dict(row)
    for col in ("actor_label", "summary", "detail", "http_path", "account", "entity"):
        value = out.get(col)
        if isinstance(value, str) and value:
            out[col], kinds = omit_personal(value)
            found |= kinds
    out["omitted"] = ",".join(sorted(found))
    return out
PAGE_SIZE = 100
EXPORT_CHUNK = 1000
#: Dates typed in the UI are local days in the display zone (the UI shows Romania time).
DISPLAY_TZ = ZoneInfo("Europe/Bucharest")
#: Disk usage at or above this fraction raises the dashboard alert (no time-based deletion:
#: the operator frees or grows the disk).
DISK_ALERT_FRACTION = 0.80


@dataclass(frozen=True)
class ActivityFilter:
    since: str | None = None  # UTC text, inclusive
    until: str | None = None  # UTC text, exclusive
    campaign_ref: str | None = None
    platform: str | None = None
    kind: str | None = None
    mutating_only: bool = False
    #: Rows up to this id only: pins an export to the rows that existed when it started.
    max_id: int | None = None

    def where(self, alias: str = "") -> tuple[str, list[Any]]:
        p = f"{alias}." if alias else ""
        clauses: list[str] = []
        params: list[Any] = []
        if self.since:
            clauses.append(f"{p}ts >= ?")
            params.append(self.since)
        if self.until:
            clauses.append(f"{p}ts < ?")
            params.append(self.until)
        if self.campaign_ref:
            clauses.append(f"{p}campaign_ref = ?")
            params.append(self.campaign_ref)
        if self.platform:
            clauses.append(f"{p}platform = ?")
            params.append(self.platform)
        if self.kind:
            clauses.append(f"{p}kind = ?")
            params.append(self.kind)
        if self.mutating_only:
            clauses.append(f"{p}mutating = 1")
        if self.max_id is not None:
            clauses.append(f"{p}id <= ?")
            params.append(self.max_id)
        return (" AND ".join(clauses) or "1=1"), params


def local_day_bounds(day_from: str | None, day_to: str | None,
                     tz: ZoneInfo = DISPLAY_TZ) -> tuple[str | None, str | None]:
    """``YYYY-MM-DD`` local days (both inclusive) → UTC ``[since, until)`` text bounds.
    A malformed date raises ValueError."""
    since = until = None
    if day_from:
        start = datetime.combine(date.fromisoformat(day_from), time.min, tzinfo=tz)
        since = ts(start)
    if day_to:
        end = datetime.combine(date.fromisoformat(day_to) + timedelta(days=1), time.min,
                               tzinfo=tz)
        until = ts(end)
    return since, until


def make_filter(*, day_from: str | None = None, day_to: str | None = None,
                campaign_ref: str | None = None, platform: str | None = None,
                kind: str | None = None, mutating_only: bool = False) -> ActivityFilter:
    since, until = local_day_bounds(day_from or None, day_to or None)
    if kind and kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    return ActivityFilter(since, until, campaign_ref or None, platform or None, kind or None,
                          mutating_only)


def page(db: Database, flt: ActivityFilter, *, before_id: int | None = None,
         limit: int = PAGE_SIZE) -> tuple[list[dict[str, Any]], int | None]:
    """Newest first. Returns the rows and the ``before`` id of the next (older) page."""
    where, params = flt.where()
    if before_id is not None:
        where += " AND id < ?"
        params.append(before_id)
    rows = db.query(
        f"SELECT {', '.join(COLUMNS)} FROM activity WHERE {where} ORDER BY id DESC LIMIT ?",
        (*params, limit + 1),
    )
    out = [_decoded(dict(r)) for r in rows[:limit]]
    more = len(rows) > limit
    return out, (out[-1]["id"] if more and out else None)


def count(db: Database, flt: ActivityFilter) -> int:
    where, params = flt.where()
    return int(db.query(f"SELECT COUNT(*) AS n FROM activity WHERE {where}", tuple(params))[0]["n"])


def head(db: Database) -> dict[str, Any] | None:
    rows = db.query("SELECT id, ts, hash FROM activity ORDER BY id DESC LIMIT 1")
    return dict(rows[0]) if rows else None


def _decoded(row: dict[str, Any]) -> dict[str, Any]:
    try:
        row["detail_obj"] = json.loads(row.get("detail") or "{}")
    except ValueError:
        row["detail_obj"] = {}
    return row


def iter_export(db: Database, flt: ActivityFilter, *, chunk: int = EXPORT_CHUNK
                ) -> Iterator[dict[str, Any]]:
    """Every matching row, oldest first, with the ``prev_hash`` it was chained on."""
    where, params = flt.where("a")
    cols = ", ".join(f"a.{c}" for c in COLUMNS)
    after = 0
    while True:
        rows = db.query(
            f"SELECT {cols}, COALESCE(p.hash, '{'0' * 64}') AS prev_hash FROM activity a "
            f"LEFT JOIN activity p ON p.id = a.id - 1 "
            f"WHERE {where} AND a.id > ? ORDER BY a.id LIMIT ?",
            (*params, after, chunk),
        )
        if not rows:
            return
        for r in rows:
            yield dict(r)
        after = rows[-1]["id"]


def _export_rows(db: Database, flt: ActivityFilter, omit: bool) -> Iterator[dict[str, Any]]:
    for row in iter_export(db, flt):
        yield omit_personal_row(row) if omit else {**row, "omitted": ""}


async def stream_csv(db: Database, flt: ActivityFilter, *, omit_personal: bool = False
                     ) -> AsyncIterator[str]:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(EXPORT_COLUMNS)
    n = 0
    for row in _export_rows(db, flt, omit_personal):
        writer.writerow(["" if row[c] is None else row[c] for c in EXPORT_COLUMNS])
        n += 1
        if n % EXPORT_CHUNK == 0:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


async def stream_jsonl(db: Database, flt: ActivityFilter, *, omit_personal: bool = False
                       ) -> AsyncIterator[str]:
    lines: list[str] = []
    for row in _export_rows(db, flt, omit_personal):
        lines.append(json.dumps({c: row[c] for c in EXPORT_COLUMNS}, ensure_ascii=False,
                                separators=(",", ":")))
        if len(lines) >= EXPORT_CHUNK:
            yield "\n".join(lines) + "\n"
            lines = []
    if lines:
        yield "\n".join(lines) + "\n"


# --- Live Monitor (reads the persistent log, so it survives a restart) ------------------

_WINDOW_PHASE = {"opened": "opened", "reopened": "reopened", "extended": "extended",
                 "unmapped": "unmapped"}
MONITOR_SIZE = 200
#: Row kinds shown in the dashboard's "Recent activity".
RECENT_KINDS = ("operator", "feed", "runtime")


def recent(db: Database, *, limit: int = 50) -> list[dict[str, Any]]:
    """Newest operator, feed and runtime rows (the dashboard's "Recent activity")."""
    marks = ", ".join("?" for _ in RECENT_KINDS)
    rows = db.query(f"SELECT {', '.join(COLUMNS)} FROM activity WHERE kind IN ({marks}) "
                    "ORDER BY id DESC LIMIT ?", (*RECENT_KINDS, limit))
    return [_decoded(dict(r)) for r in rows]


def monitor_events(db: Database, *, limit: int = MONITOR_SIZE,
                   names: dict[str, dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """Window events (from frame rows and ``window_closed`` decisions) and platform actions
    (``enable``/``pause`` decisions), newest first, in the Live Monitor's shape.

    Frames refused as already ended (``refused_expired``, e.g. a first sync's replay) are not
    shown here; they stay on /activity.

    Legibility dedupe as before: a repeat of the same outcome class for the same window +
    entity + phase + action (success / skipped / dry_run read "ok"; a failure keeps its code)
    is shown once; a recovery or a different code shows again."""
    rows = db.query(
        f"SELECT {', '.join(COLUMNS)} FROM activity WHERE "
        "(kind = 'frame' AND result IN ('opened','reopened','extended','unmapped')) "
        "OR (kind = 'decision' AND event IN ('window_closed','enable','pause')) "
        "ORDER BY id DESC LIMIT ?",
        (limit * 3,),
    )
    names = names or {}
    last: dict[tuple, tuple] = {}
    events: list[dict[str, Any]] = []
    for r in reversed(rows):
        row = _decoded(dict(r))
        d = row["detail_obj"]
        ref = row["campaign_ref"]
        base = {
            "id": row["id"], "timestamp": row["ts"], "window_id": row["window_id"],
            "campaign_ref": ref, "campaign_name": names.get(ref or "", {}).get("campaign_name"),
            "ends_at": d.get("ends_at"), "channel": d.get("channel"), "platform": None,
            "account_id": None, "entity_id": None, "role": None, "action": None,
            "result": None, "error": None, "simulated": False, "note": "",
        }
        if row["kind"] == "frame":
            phase = _WINDOW_PHASE[row["result"]]
            notes = []
            if d.get("clamped"):
                notes.append(f"clamped to the local maximum ({d.get('max_window_minutes')} min)")
            if phase in ("opened", "reopened"):
                n = d.get("entities", 0)
                notes.append(f"{n} entit{'y' if n == 1 else 'ies'}")
            if phase == "unmapped":
                notes.append("campaign not mapped: recorded only, nothing switched")
            events.append({**base, "kind": "window", "phase": phase, "note": "; ".join(notes)})
        elif row["event"] == "window_closed":
            events.append({**base, "kind": "window", "phase": "closed"})
        else:
            phase = d.get("phase", "baseline")
            error = (f"{row['code']}: {d.get('message', '')}".rstrip(": ")
                     if row["code"] else None)
            outcome = "failed:" + (row["code"] or "") if row["result"] == "failed" else "ok"
            key = (row["window_id"], row["platform"], row["account"], row["entity"])
            value = (phase, row["event"], outcome)
            if last.get(key) == value:
                continue
            last[key] = value
            events.append({**base, "kind": "action", "phase": phase,
                           "platform": row["platform"], "account_id": row["account"],
                           "entity_id": row["entity"], "role": d.get("role"),
                           "action": row["event"], "result": row["result"], "error": error,
                           "simulated": row["result"] == "dry_run"})
    events.reverse()
    return events[:limit]


# --- disk usage --------------------------------------------------------------------------

def disk_usage(store_dir: str | Path, db_path: str | Path | None = None) -> dict[str, Any]:
    """``connector.db`` size (with its WAL and shm files) and the store disk's usage."""
    store = Path(store_dir)
    db_file = Path(db_path) if db_path else store / "connector.db"
    db_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_file) + suffix)
        try:
            db_bytes += candidate.stat().st_size
        except OSError:
            pass
    try:
        total, used, free = shutil.disk_usage(store if store.exists() else store.parent)
    except OSError:
        total = used = free = 0
    fraction = (used / total) if total else 0.0
    return {"db_bytes": db_bytes, "disk_total": total, "disk_used": used, "disk_free": free,
            "used_fraction": round(fraction, 4), "alert": fraction >= DISK_ALERT_FRACTION}


def human_bytes(n: int | float | None) -> str:
    if n is None:
        return "—"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover


__all__ = [
    "COLUMNS",
    "DISK_ALERT_FRACTION",
    "EXPORT_COLUMNS",
    "ActivityFilter",
    "count",
    "disk_usage",
    "head",
    "human_bytes",
    "iter_export",
    "local_day_bounds",
    "make_filter",
    "monitor_events",
    "omit_personal",
    "omit_personal_row",
    "recent",
    "page",
    "stream_csv",
    "stream_jsonl",
]
