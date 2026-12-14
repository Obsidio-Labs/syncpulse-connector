"""CSV export of a campaign report. Values are decrypted on the way out.

One CSV row per (section, platform, date, role, currency):

- ``total``: the range totals of each role; ``uplift``: one row per platform;
  ``day``: each day of each role (a day with only overlay data has one row, role empty).
- A group with one currency has one row with that code. A group with several currencies
  (or an unknown one next to a known one) has one row **per currency** plus a row with
  currency ``ALL`` that carries the counts and rates but **no cost** (never summed across
  currencies). An unknown currency is written as an empty cell.
- ``cost`` is the exact Decimal sum; ratios and rates are rounded as the page shows them
  (:data:`agent.reports.engine.PLACES`); an empty cell means "none" (no denominator), never 0.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from decimal import Decimal

from agent.reports.data import CampaignReport
from agent.reports.engine import RATES, ROLES, Figures, Group, rounded

COLUMNS = (
    "section", "platform", "date", "role", "currency", "entity_days", "impressions", "clicks",
    "video_views", "engagements", "cost", "ctr", "cpc", "cpm", "cpv", "cpe",
    "engagement_rate", "view_rate", "engagement_unknown_days", "view_unknown_days",
    "unreadable_entity_days", "changed_entity_days", "partial", "detections",
    "windows_opened", "window_minutes", "uplift_ctr", "uplift_engagement_rate",
    "uplift_view_rate", "rate_definitions",
)
ALL_CURRENCIES = "ALL"


def _dec(value: Decimal | None) -> str:
    return "" if value is None else format(value, "f")


def _figures(f: Figures, *, cost: bool = True) -> dict[str, str]:
    out = {
        "entity_days": str(f.entity_days), "impressions": str(f.impressions),
        "clicks": str(f.clicks), "video_views": str(f.video_views),
        "engagements": str(f.engagements),
        "cost": _dec(f.cost) if cost else "",
        "engagement_unknown_days": str(f.engagement_unknown_days),
        "view_unknown_days": str(f.view_unknown_days),
    }
    for name in ("ctr", "engagement_rate", "view_rate"):
        out[name] = _dec(rounded(name, getattr(f, name)))
    for name in ("cpc", "cpm", "cpv", "cpe"):
        out[name] = _dec(rounded(name, getattr(f, name))) if cost else ""
    return out


def _group_rows(group: Group) -> list[dict[str, str]]:
    if not group.all.entity_days:
        return [{"currency": "", **_figures(group.all), "unreadable_entity_days":
                 str(group.unreadable)}] if group.unreadable else []
    if not group.mixed_currency:
        return [{"currency": group.all.currency or "", **_figures(group.all),
                 "unreadable_entity_days": str(group.unreadable)}]
    rows = [{"currency": c or "", **_figures(f)}
            for c, f in sorted(group.by_currency.items(),
                               key=lambda kv: (kv[0] is None, kv[0] or ""))]
    rows.append({"currency": ALL_CURRENCIES, **_figures(group.all, cost=False),
                 "unreadable_entity_days": str(group.unreadable)})
    return rows


def report_rows(report: CampaignReport) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for section in report.sections:
        rep = section.report
        base = {"platform": section.platform,
                "rate_definitions": rep.mode}
        for role in ROLES:
            for row in _group_rows(rep.totals[role]):
                out.append({**base, "section": "total", "role": role, **row})
        out.append({**base, "section": "uplift",
                    **{f"uplift_{n}": _dec(rounded("uplift", rep.uplift[n])) for n in RATES},
                    "unreadable_entity_days": str(rep.unreadable_entity_days),
                    "changed_entity_days": str(rep.changed_entity_days)})
        for line in section.days:
            o = line.overlay
            overlay = {"detections": str(o.detections) if o else "0",
                       "windows_opened": str(o.windows_opened) if o else "0",
                       "window_minutes": f"{o.window_minutes:.1f}" if o else "0.0"}
            day = {**base, "section": "day", "date": line.date, **overlay}
            m = line.metrics
            if m is None:
                out.append({**day, "role": ""})
                continue
            extra = {"partial": "1" if m.partial else "0",
                     "changed_entity_days": str(m.changed)}
            rows = [(role, r) for role in ROLES for r in _group_rows(m.roles[role])]
            if not rows:
                out.append({**day, **extra, "role": "",
                            "unreadable_entity_days": str(m.unreadable)})
            for role, r in rows:
                out.append({**day, **extra, "role": role, **r})
    return [{c: row.get(c, "") for c in COLUMNS} for row in out]


def to_csv(rows: list[dict[str, str]]) -> Iterator[str]:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\r\n")
    writer.writeheader()
    yield buf.getvalue()
    for row in rows:
        buf.seek(0)
        buf.truncate()
        writer.writerow(row)
        yield buf.getvalue()


__all__ = ["ALL_CURRENCIES", "COLUMNS", "report_rows", "to_csv"]
