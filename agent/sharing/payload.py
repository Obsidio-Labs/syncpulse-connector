"""Build ``POST /v3/metrics`` bodies.

Per campaign with an effective (confirmed ∩ ticked) consent:

1. **Manifest** = the effective set, limited to what this build can share (counts +
   cost; no rates), with ``granted_at`` = the confirmation stamp. Every part carries it.
2. **Entities** = the campaign's **current** mapping (an unmapped entity is no longer
   sent). For each, only the days on which ``mapping_history`` says it was mapped, with that
   day's role; change days (add / remove / role change) are left out.
3. **Dates**: the restate range ``[account today − 7, account today]`` in the account's time
   zone, or every stored day for a first delivery of a metric (see
   :func:`load_rows`); clipped to the catalogue flight (the last known flight is
   kept for a campaign that dropped out of the catalogue) and to UTC today + 1.
4. **Row** = ``platform``, ``entity_id``, ``entity_name`` (the platform's name from the pull,
   else the mapping's; control characters stripped, ≤ 512), ``role``, ``date``,
   ``timezone`` + (manifest ∩ that platform's shareable list). ``cost`` only when ticked, and
   then always with ``currency``. Missing values are left out (never sent as 0). A row with
   no metric left is skipped. Unreadable (undecryptable) rows are skipped and counted.
5. **Split** at ≤ 1000 rows and ≤ 2 MiB, measured on the serialised body.
6. **Final assert** before serialisation (:func:`assert_row`): keys ⊆ row fields ∪
   (manifest ∩ platform list); integer counts ≤ 2^53; the cost and currency patterns. A
   failure is a bug here and refuses the whole campaign (:class:`PayloadError`).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.consent import COST, PROTOCOL_METRICS, shareable
from agent.metrics import history
from agent.metrics import store as mstore

if TYPE_CHECKING:
    from agent.db import Database

MAX_ROWS = 1000
MAX_BYTES = 2 * 1024 * 1024
RESTATE_DAYS = 7
MAX_INT = 2 ** 53
MAX_NAME = 512

ROW_FIELDS = ("platform", "entity_id", "entity_name", "role", "date", "timezone")
CURRENCY = "currency"
#: Fractional (non-integer) values among the shareable metrics (§4.3 "Value types").
FRACTIONAL = frozenset({"conversions", "all_conversions"})
ACTIONS = "actions"

COST_RE = re.compile(r"^\d{1,15}(\.\d{1,6})?$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class PayloadError(ValueError):
    """The final assert failed: a bug in this build. Nothing of the campaign is sent."""


def wire_metrics(manifest: Iterable[str], platform: str) -> tuple[str, ...]:
    """manifest ∩ what this build shares for ``platform`` (§4.3 order)."""
    wanted = set(manifest)
    return tuple(m for m in shareable(platform) if m in wanted)


def shareable_union() -> frozenset[str]:
    return frozenset(m for p in PROTOCOL_METRICS for m in shareable(p))


def wire_manifest(effective: Iterable[str]) -> list[str]:
    """The manifest sent: the effective set minus anything this build never shares."""
    union = shareable_union()
    return [m for m in dict.fromkeys(effective) if m in union]


def clean_name(*candidates: str | None) -> str | None:
    for value in candidates:
        if not value:
            continue
        text = _CONTROL_RE.sub("", str(value)).strip()[:MAX_NAME]
        if text:
            return text
    return None


# --- one row -------------------------------------------------------------------------------

def build_row(*, platform: str, entity_id: str, entity_name: str, role: str, day: str,
              timezone: str, values: dict[str, Any], currency: str | None,
              manifest: Iterable[str]) -> dict[str, Any] | None:
    """The wire row, or None when no consented metric has a value."""
    row: dict[str, Any] = {"platform": platform, "entity_id": entity_id,
                           "entity_name": entity_name, "role": role, "date": day,
                           "timezone": timezone}
    carried = 0
    for metric in wire_metrics(manifest, platform):
        value = values.get(metric)
        if value is None:
            continue
        if metric == COST:
            if not currency:
                continue  # cost never travels without its currency (§4.3)
            row[COST] = value
            row[CURRENCY] = currency
        else:
            row[metric] = value
        carried += 1
    return row if carried else None


def assert_row(row: dict[str, Any], manifest: Iterable[str]) -> None:
    """§E step 6: refuse anything the feed would refuse, before it leaves the machine."""
    platform = row.get("platform")
    if platform not in PROTOCOL_METRICS:
        raise PayloadError(f"unknown platform {platform!r}")
    allowed = set(wire_metrics(manifest, platform))
    for key in row:
        if key in ROW_FIELDS or key == CURRENCY:
            continue
        if key not in allowed:
            raise PayloadError(f"{platform} row carries {key!r} outside manifest ∩ platform list")
    missing = [k for k in ROW_FIELDS if not isinstance(row.get(k), str) or not row[k]]
    if missing:
        raise PayloadError(f"{platform} row without {', '.join(missing)}")
    if not ENTITY_ID_RE.match(row["entity_id"]):
        raise PayloadError(f"{platform} entity id does not match the §4.3 pattern")
    if len(row["entity_name"]) > MAX_NAME or _CONTROL_RE.search(row["entity_name"]):
        raise PayloadError(f"{platform} entity name too long or with control characters")
    if row["role"] not in ("triggered", "untriggered"):
        raise PayloadError(f"{platform} row with role {row['role']!r}")
    if not DATE_RE.match(row["date"]):
        raise PayloadError(f"{platform} row with a bad date")
    if (COST in row) != (CURRENCY in row):
        raise PayloadError(f"{platform} row: cost and currency must travel together")
    if CURRENCY in row and not (isinstance(row[CURRENCY], str)
                                and CURRENCY_RE.match(row[CURRENCY])):
        raise PayloadError(f"{platform} row with a bad currency")
    metrics = [k for k in row if k not in ROW_FIELDS and k != CURRENCY]
    if not metrics:
        raise PayloadError(f"{platform} row without a metric")
    for key in metrics:
        value = row[key]
        if key == COST:
            if not isinstance(value, str) or not COST_RE.match(value):
                raise PayloadError(f"{platform} cost is not a §4.3 decimal string")
        elif key == ACTIONS:
            _assert_actions(value, platform)
        elif key in FRACTIONAL:
            if (isinstance(value, bool) or not isinstance(value, int | float)
                    or not math.isfinite(value) or not 0 <= value <= MAX_INT):
                raise PayloadError(f"{platform} {key} is not a non-negative number")
        elif isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_INT:
            raise PayloadError(f"{platform} {key} is not a non-negative integer ≤ 2^53")


def _assert_actions(value: Any, platform: str) -> None:
    if not isinstance(value, list):
        raise PayloadError(f"{platform} actions is not a list")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"action_type", "value"}:
            raise PayloadError(f"{platform} action entry is not {{action_type, value}}")
        kind, count = item["action_type"], item["value"]
        if not isinstance(kind, str) or kind in seen:
            raise PayloadError(f"{platform} action type missing or repeated")
        seen.add(kind)
        if (isinstance(count, bool) or not isinstance(count, int | float)
                or not math.isfinite(count) or not 0 <= count <= MAX_INT):
            raise PayloadError(f"{platform} action value is not a non-negative number")


# --- serialising + splitting -----------------------------------------------------------------

def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def body(campaign_ref: str, manifest: Sequence[str], granted_at: str,
         rows: Sequence[dict[str, Any]]) -> bytes:
    consent = {"campaign_ref": campaign_ref, "metrics": list(manifest), "granted_at": granted_at}
    return ('{"consent":' + _dumps(consent) + ',"rows":['
            + ",".join(_dumps(r) for r in rows) + "]}").encode("utf-8")


@dataclass(frozen=True)
class Part:
    index: int  # 1-based
    count: int
    body: bytes
    rows: int


def split(campaign_ref: str, manifest: Sequence[str], granted_at: str,
          rows: Sequence[dict[str, Any]], *, max_rows: int = MAX_ROWS,
          max_bytes: int = MAX_BYTES) -> list[Part]:
    """Rows in order, cut into parts of ≤ ``max_rows`` rows and ≤ ``max_bytes`` bytes (the
    serialised body, manifest included). No rows → one row-less part."""
    for row in rows:
        assert_row(row, manifest)
    base = len(body(campaign_ref, manifest, granted_at, []))
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = base
    for row in rows:
        n = len(_dumps(row).encode("utf-8"))
        if base + n > max_bytes:
            raise PayloadError("one row is larger than the request size cap")
        extra = n + (1 if current else 0)
        if current and (len(current) >= max_rows or size + extra > max_bytes):
            groups.append(current)
            current, size, extra = [], base, n
        current.append(row)
        size += extra
    if current or not groups:
        groups.append(current)
    total = len(groups)
    parts = []
    for i, group in enumerate(groups, start=1):
        data = body(campaign_ref, manifest, granted_at, group)
        if len(data) > max_bytes:  # pragma: no cover - guarded above
            raise PayloadError("part over the size cap")
        parts.append(Part(i, total, data, len(group)))
    return parts


# --- loading from connector.db -----------------------------------------------------------------

@dataclass
class BuildStats:
    rows: int = 0
    change_days: int = 0
    unmapped_days: int = 0
    outside_flight: int = 0
    unreadable: int = 0
    no_metric: int = 0
    cost_without_currency: int = 0
    platforms: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MappedEntity:
    platform: str
    account_id: str
    entity_id: str
    role: str
    name: str | None


def current_mapping(db: Database, campaign_ref: str) -> list[MappedEntity]:
    return [MappedEntity(r["platform"], r["account_id"], r["entity_id"], r["role"],
                         r["entity_name"]) for r in db.query(
        "SELECT b.platform, b.account_id, e.entity_id, e.role, e.entity_name "
        "FROM mapping_bindings b JOIN mapping_entities e ON e.binding_id = b.id "
        "WHERE b.campaign_ref = ? ORDER BY b.platform, e.entity_id", (campaign_ref,))]


def flight(db: Database, campaign_ref: str) -> tuple[date | None, date | None, bool]:
    """(start, end, known): the catalogue flight, kept for a dropped-out campaign (§8.6)."""
    rows = db.query("SELECT flight_start, flight_end FROM catalogue WHERE campaign_ref = ?",
                    (campaign_ref,))
    if not rows:
        return None, None, False
    return _day(rows[0]["flight_start"]), _day(rows[0]["flight_end"]), True


def _day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _zone(name: str | None) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def load_rows(db: Database, cipher: mstore.MetricsCipher, campaign_ref: str,
              manifest: Sequence[str], *, now: datetime, full_history: bool = False,
              accounts: Iterable[tuple[str, str]] | None = None
              ) -> tuple[list[dict[str, Any]], BuildStats]:
    """Every wire row for the campaign (steps 2–4), and what was left out.

    ``full_history``: every stored day (a metric delivered for the first time, or again
    after a withdrawal, so the feed gets the mapped history, not only the last 8 days).
    ``accounts`` limits the rows to those (platform, account) pairs (a "Refresh now").
    """
    stats = BuildStats()
    fstart, fend, _known = flight(db, campaign_ref)
    utc_cap = now.astimezone(UTC).date() + timedelta(days=1)
    only = set(accounts) if accounts is not None else None
    by_account: dict[tuple[str, str], list[MappedEntity]] = {}
    for e in current_mapping(db, campaign_ref):
        if not wire_metrics(manifest, e.platform):
            continue
        if only is not None and (e.platform, e.account_id) not in only:
            continue
        by_account.setdefault((e.platform, e.account_id), []).append(e)
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for (platform, account), entities in sorted(by_account.items()):
        facts = mstore.get_facts(db, platform, account)
        ids = [e.entity_id for e in entities]
        names = {e.entity_id: e.name for e in entities}
        first_rows = mstore.read_rows(db, cipher, platform=platform, account_id=account,
                                      entity_ids=ids[:1]) if facts is None else []
        tz_name = (facts.timezone if facts is not None
                   else (first_rows[0].timezone if first_rows else "UTC"))
        tz = _zone(tz_name) or ZoneInfo("UTC")
        today = now.astimezone(tz).date()
        hi = min(today, utc_cap)
        lo = None if full_history else today - timedelta(days=RESTATE_DAYS)
        if fend is not None:
            hi = min(hi, fend)
        if fstart is not None:
            lo = fstart if lo is None else max(lo, fstart)
        if lo is not None and lo > hi:
            continue
        stored = mstore.read_rows(db, cipher, platform=platform, account_id=account,
                                  entity_ids=ids, date_from=lo.isoformat() if lo else None,
                                  date_to=hi.isoformat())
        # Rows outside the flight are never read; count the stored ones for the record.
        stats.outside_flight += _count_outside(db, platform, account, ids, fstart, fend)
        if not stored:
            continue
        span_from = min(date.fromisoformat(r.date) for r in stored)
        roles = history.roles_by_day(db, campaign_ref=campaign_ref, platform=platform,
                                     account_id=account, timezone=str(tz.key),
                                     date_from=span_from, date_to=hi, entity_ids=ids)
        if platform not in stats.platforms:
            stats.platforms.append(platform)
        for r in stored:
            role = roles.get((r.entity_id, date.fromisoformat(r.date)))
            if role is None:
                stats.unmapped_days += 1
                continue
            if role == history.CHANGED:
                stats.change_days += 1
                continue
            if r.unreadable or r.values is None:
                stats.unreadable += 1
                continue
            key = (platform, r.entity_id, r.date)
            if key in seen:
                continue
            if COST in wire_metrics(manifest, platform) and r.values.get(COST) is not None \
                    and not (r.currency or (facts.currency if facts else None)):
                stats.cost_without_currency += 1
            row = build_row(
                platform=platform, entity_id=r.entity_id,
                entity_name=clean_name(r.entity_name, names.get(r.entity_id)) or r.entity_id,
                role=role, day=r.date, timezone=r.timezone or str(tz.key), values=r.values,
                currency=r.currency or (facts.currency if facts else None), manifest=manifest)
            if row is None:
                stats.no_metric += 1
                continue
            seen.add(key)
            out.append(row)
    stats.rows = len(out)
    return out, stats


def _count_outside(db: Database, platform: str, account: str, ids: list[str],
                   fstart: date | None, fend: date | None) -> int:
    if not ids or (fstart is None and fend is None):
        return 0
    marks = ",".join("?" for _ in ids)
    where = []
    params: list[Any] = [platform, account, *ids]
    if fstart is not None:
        where.append("date < ?")
        params.append(fstart.isoformat())
    if fend is not None:
        where.append("date > ?")
        params.append(fend.isoformat())
    rows = db.query(
        f"SELECT COUNT(*) AS n FROM metric_rows WHERE platform = ? AND account_id = ? AND "
        f"entity_id IN ({marks}) AND ({' OR '.join(where)})", tuple(params))
    return int(rows[0]["n"]) if rows else 0


__all__ = [
    "BuildStats", "MAX_BYTES", "MAX_ROWS", "MappedEntity", "Part", "PayloadError",
    "assert_row", "body", "build_row", "clean_name", "current_mapping", "flight",
    "load_rows", "shareable_union", "split", "wire_manifest", "wire_metrics",
]
