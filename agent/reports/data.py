"""Load a campaign report from ``connector.db``. Read-only.

Per platform of the campaign (every platform that ever had a mapping, so a removed
mapping's history still reports):

1. the accounts from ``mapping_history`` and each account's time zone (``account_facts``,
   else the stored rows' own, else UTC, labelled);
2. the role of every entity on every day (:func:`agent.metrics.history.roles_by_day`, in
   the account's time zone);
3. the stored rows, decrypted (an undecryptable row stays *unreadable*);
4. :func:`agent.reports.engine.build_platform_report`;
5. the overlay (detections from ``feed_frames``, windows from ``windows``) in the time
   zone of the platform's current (else latest) account.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.engine.clock import parse_ts
from agent.metrics import history
from agent.metrics import store as mstore
from agent.metrics.normalize import PLATFORMS
from agent.reports import overlay as ov
from agent.reports.engine import DayRow, PlatformReport, ReportRow, build_platform_report

if TYPE_CHECKING:
    from agent.db import Database

UTC_FALLBACK = "UTC"


@dataclass(frozen=True)
class AccountInfo:
    account_id: str
    timezone: str
    timezone_source: str  # "account" | "rows" | "unknown (UTC)"
    currency: str | None
    last_pull: dict[str, Any] | None


@dataclass(frozen=True)
class DayLine:
    date: str
    metrics: DayRow | None
    overlay: ov.DayOverlay | None


@dataclass(frozen=True)
class PlatformSection:
    platform: str
    report: PlatformReport
    timezone: str
    accounts: list[AccountInfo]
    days: list[DayLine]
    spots: list[dict[str, Any]]
    mapped_now: bool


@dataclass(frozen=True)
class CampaignReport:
    campaign_ref: str
    campaign: dict[str, Any] | None
    platform: str | None
    date_from: str | None
    date_to: str | None
    mode: str
    sections: list[PlatformSection] = field(default_factory=list)
    all_platforms: list[str] = field(default_factory=list)


def report_refs(db: Database) -> list[str]:
    """Every campaign_ref that has (or had) a mapping."""
    return [r["campaign_ref"] for r in db.query(
        "SELECT DISTINCT campaign_ref FROM mapping_history UNION "
        "SELECT DISTINCT campaign_ref FROM mapping_bindings ORDER BY campaign_ref")]


def campaign_platforms(db: Database, campaign_ref: str) -> list[str]:
    found = {r["platform"] for r in db.query(
        "SELECT platform FROM mapping_history WHERE campaign_ref = ? UNION "
        "SELECT platform FROM mapping_bindings WHERE campaign_ref = ?",
        (campaign_ref, campaign_ref))}
    return [p for p in PLATFORMS if p in found]


def _valid_tz(name: str | None) -> str | None:
    if not name:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return name


def _account_tz(db: Database, platform: str, account_id: str) -> tuple[str, str, str | None]:
    facts = mstore.get_facts(db, platform, account_id)
    if facts is not None and _valid_tz(facts.timezone):
        return facts.timezone, "account", facts.currency
    rows = db.query("SELECT timezone, currency FROM metric_rows WHERE platform = ? AND "
                    "account_id = ? ORDER BY date DESC LIMIT 1", (platform, account_id))
    if rows and _valid_tz(rows[0]["timezone"]):
        return rows[0]["timezone"], "rows", rows[0]["currency"]
    return UTC_FALLBACK, "unknown (UTC)", None


def _last_pull(db: Database, platform: str, account_id: str) -> dict[str, Any] | None:
    rows = db.query("SELECT * FROM metric_pulls WHERE platform = ? AND account_id = ? "
                    "ORDER BY id DESC LIMIT 1", (platform, account_id))
    return dict(rows[0]) if rows else None


def _detections(db: Database, campaign_ref: str) -> list[ov.Detection]:
    out = []
    for r in db.query("SELECT payload FROM feed_frames WHERE type = 'event' AND "
                      "json_extract(payload, '$.campaign_ref') = ? ORDER BY event_id",
                      (campaign_ref,)):
        p = json.loads(r["payload"])
        out.append(ov.Detection(parse_ts(p["detected_at"]), p.get("spot_ref", ""),
                                p.get("channel", "")))
    return out


def _windows(db: Database, campaign_ref: str) -> list[ov.WindowSpan]:
    return [ov.WindowSpan(parse_ts(r["detected_at"]), parse_ts(r["ends_at"]))
            for r in db.query("SELECT detected_at, ends_at FROM windows "
                              "WHERE campaign_ref = ? ORDER BY detected_at", (campaign_ref,))]


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def platform_section(db: Database, cipher: mstore.MetricsCipher, *, campaign_ref: str,
                     platform: str, mode: str, now: datetime, date_from: str | None = None,
                     date_to: str | None = None, campaign: dict[str, Any] | None = None,
                     detections: list[ov.Detection] | None = None,
                     windows: list[ov.WindowSpan] | None = None) -> PlatformSection:
    spans = history.spans(db, campaign_ref=campaign_ref, platform=platform)
    accounts: list[str] = []
    for s in spans:
        if s["account_id"] not in accounts:
            accounts.append(s["account_id"])
    bound = db.query("SELECT account_id FROM mapping_bindings WHERE campaign_ref = ? AND "
                     "platform = ?", (campaign_ref, platform))
    current = bound[0]["account_id"] if bound else (accounts[-1] if accounts else None)
    if current is not None and current not in accounts:
        accounts.append(current)
    roles: dict[tuple[str, str, str], str] = {}
    rows: list[ReportRow] = []
    infos: list[AccountInfo] = []
    overlay_tz = UTC_FALLBACK
    for account in accounts:
        tz, source, currency = _account_tz(db, platform, account)
        if account == current:
            overlay_tz = tz
        infos.append(AccountInfo(account, tz, source, currency,
                                 _last_pull(db, platform, account)))
        entity_ids = sorted({s["entity_id"] for s in spans if s["account_id"] == account})
        if not entity_ids:
            continue
        stored = mstore.read_rows(db, cipher, platform=platform, account_id=account,
                                  entity_ids=entity_ids, date_from=date_from,
                                  date_to=date_to)
        today = now.astimezone(ZoneInfo(tz)).date()
        first_added = min(parse_ts(s["added_at"]).astimezone(ZoneInfo(tz)).date()
                          for s in spans if s["account_id"] == account)
        lo = _day(date_from) or min([first_added] + [_day(r.date) for r in stored])
        hi = _day(date_to) or max([today] + [_day(r.date) for r in stored])
        for (entity, day), role in history.roles_by_day(
                db, campaign_ref=campaign_ref, platform=platform, account_id=account,
                timezone=tz, date_from=lo, date_to=hi, entity_ids=entity_ids).items():
            roles[(account, entity, day.isoformat())] = role
        rows.extend(ReportRow(entity_id=r.entity_id, account_id=r.account_id, date=r.date,
                              currency=r.currency, values=r.values, partial=r.partial,
                              entity_name=r.entity_name) for r in stored)
    report = build_platform_report(platform, rows, roles, mode=mode, date_from=date_from,
                                   date_to=date_to)
    if detections is None:
        detections = _detections(db, campaign_ref)
    if windows is None:
        windows = _windows(db, campaign_ref)
    overlay = ov.overlay_by_day(detections, windows, timezone=overlay_tz, now=now,
                                date_from=date_from, date_to=date_to)
    metric_days = {d.date: d for d in report.days}
    days = [DayLine(d, metric_days.get(d), overlay.get(d))
            for d in sorted(set(metric_days) | set(overlay))]
    ad_names = {a.get("spot_ref"): a.get("ad_name") for a in (campaign or {}).get("ads", [])}
    spots = [{"spot_ref": s, "ad_name": ad_names.get(s), "channel": c, "detections": n}
             for s, c, n in ov.detections_by_spot(detections, timezone=overlay_tz,
                                                  date_from=date_from, date_to=date_to)]
    return PlatformSection(platform=platform, report=report, timezone=overlay_tz,
                           accounts=infos, days=days, spots=spots, mapped_now=bool(bound))


def campaign_report(db: Database, cipher: mstore.MetricsCipher, campaign_ref: str, *,
                    mode: str, now: datetime, platform: str | None = None,
                    date_from: str | None = None, date_to: str | None = None,
                    campaign: dict[str, Any] | None = None) -> CampaignReport:
    platforms = campaign_platforms(db, campaign_ref)
    chosen = [p for p in platforms if platform is None or p == platform]
    detections = _detections(db, campaign_ref)
    windows = _windows(db, campaign_ref)
    sections = [platform_section(db, cipher, campaign_ref=campaign_ref, platform=p, mode=mode,
                                 now=now, date_from=date_from, date_to=date_to,
                                 campaign=campaign, detections=detections, windows=windows)
                for p in chosen]
    return CampaignReport(campaign_ref=campaign_ref, campaign=campaign, platform=platform,
                          date_from=date_from, date_to=date_to, mode=mode,
                          sections=sections, all_platforms=platforms)


__all__ = [
    "AccountInfo", "CampaignReport", "DayLine", "PlatformSection", "campaign_platforms",
    "campaign_report", "platform_section", "report_refs",
]
