"""Report engine, overlay, loader and CSV export.

Golden vectors are worked BY HAND from SyncPulse's own reporting formulas (nothing from
SyncPulse is imported): ctr, cpc, cpm, cpv, cpe, engagement rate and view rate with their
roundings, cost rounded to 2 places, uplift on the unrounded rates; Google's per-day exact
denominators ``round(numerator / rate)`` (a day with 0 impressions and 0 numerator is a known
0; a zero-numerator day with impressions counts as 0); Meta post engagements and ThruPlays
over all impressions; TikTok engagements and 6-second views over impressions; DV360 view rate
over all impressions, DV360 engagement on the legacy definition.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet

from agent.db import Database
from agent.engine.clock import ts
from agent.metrics import history
from agent.metrics import store as mstore
from agent.metrics.normalize import MetricRow
from agent.reports import data as report_data
from agent.reports import engine as rep
from agent.reports import export as rexport
from agent.reports import overlay as ov
from tests.engine_support import CREF_A, CREF_B, GOOGLE_ACCT, META_ACCT, SPOT_1, SPOT_2, Engine

D = Decimal
T, U = rep.TRIGGERED, rep.UNTRIGGERED


def _rows(entity: str, account: str, currency: str | None, days: list[dict],
          start: str = "2026-11-20") -> list[rep.ReportRow]:
    first = date.fromisoformat(start)
    return [rep.ReportRow(entity, account, (first + timedelta(days=i)).isoformat(), currency,
                          values) for i, values in enumerate(days)]


def _roles(rows: list[rep.ReportRow], role: str) -> dict:
    return {(r.account_id, r.entity_id, r.date): role for r in rows}


def _report(platform, t_rows, u_rows, mode="exact", **kw) -> rep.PlatformReport:
    roles = {**_roles(t_rows, T), **_roles(u_rows, U)}
    return rep.build_platform_report(platform, t_rows + u_rows, roles, mode=mode, **kw)


def shown(fig: rep.Figures, name: str) -> Decimal | None:
    return fig.shown(name)


# --- golden vector 1: Meta, exact ---------------------------------------------------------

META_T = _rows("T1", META_ACCT, "EUR", [
    {"impressions": 1000, "clicks": 25, "cost": "12.50", "post_engagement": 40,
     "video_thruplay_watched_actions": 100, "inline_post_engagement": 10},
    {"impressions": 3000, "clicks": 45, "cost": "37.55", "post_engagement": 80,
     "video_thruplay_watched_actions": 0, "inline_post_engagement": 20},
])
META_U = _rows("U1", META_ACCT, "EUR", [
    {"impressions": 2000, "clicks": 20, "cost": "10.00", "post_engagement": 30,
     "video_thruplay_watched_actions": 20, "inline_post_engagement": 5},
    {"impressions": 2000, "clicks": 30, "cost": "10.00", "post_engagement": 50,
     "video_thruplay_watched_actions": 60, "inline_post_engagement": 5},
])


def test_golden_meta_exact():
    r = _report("meta", META_T, META_U)
    t, u = r.totals[T].all, r.totals[U].all
    assert (t.impressions, t.clicks, t.engagements, t.video_views) == (4000, 70, 120, 100)
    assert t.cost == D("50.05") and shown(t, "cost") == D("50.05")
    assert shown(t, "ctr") == D("1.750")       # 70/4000×100 = 1.75
    assert shown(t, "cpc") == D("0.7150")      # 50.05/70 = 0.715
    assert shown(t, "cpm") == D("12.5125")     # 50.05/4000×1000
    assert shown(t, "cpv") == D("0.500500")    # 50.05/100 ThruPlays
    assert shown(t, "cpe") == D("0.417083")    # 50.05/120 = 0.41708333…
    # 120/4000×100
    assert shown(t, "engagement_rate") == D("3.000")
    # 100/4000×100 (all impressions)
    assert shown(t, "view_rate") == D("2.50")
    assert shown(u, "ctr") == D("1.250") and shown(u, "engagement_rate") == D("2.000")
    assert shown(u, "view_rate") == D("2.00") and shown(u, "cpc") == D("0.4000")
    assert shown(u, "cpm") == D("5.0000") and shown(u, "cpv") == D("0.250000")
    assert shown(u, "cpe") == D("0.250000")
    # uplift (t − u)/u×100 on unrounded rates
    assert r.uplift == {"ctr": D(40), "engagement_rate": D(50), "view_rate": D(25)}


def test_golden_meta_legacy_view_rate_uses_days_with_views():
    r = _report("meta", META_T, META_U, mode="legacy")
    t = r.totals[T].all
    # legacy: video views / impressions of the rows with views
    assert shown(t, "view_rate") == D("10.00")          # 100 / 1000 × 100
    # legacy Meta engagements = inline_post_engagement (30 / 4000 × 100)
    assert shown(t, "engagement_rate") == D("0.750") and t.engagements == 30


# --- golden vector 2: Google Ads, exact (rebuilt denominators) ----------------------------
# Stored rates are percent: 0.37 % = Google's fraction 0.0037.

GOOGLE_T = _rows("21", GOOGLE_ACCT, "RON", [
    {"impressions": 1500, "clicks": 30, "cost": "4.5", "engagements": 5,
     "engagement_rate": 0.37, "video_trueview_views": 3, "video_trueview_view_rate": 7.0},
    {"impressions": 800, "clicks": 8, "cost": "1.5", "engagements": 0,
     "engagement_rate": 0.0, "video_trueview_views": 0, "video_trueview_view_rate": 0.0},
    {"impressions": 0, "clicks": 0, "cost": "0", "engagements": 0,
     "engagement_rate": 0.0, "video_trueview_views": 0, "video_trueview_view_rate": 0.0},
])
GOOGLE_U = _rows("22", GOOGLE_ACCT, "RON", [
    {"impressions": 1000, "clicks": 10, "cost": "2", "engagements": 4,
     "engagement_rate": 0.5, "video_trueview_views": 2, "video_trueview_view_rate": 4.0},
])


def test_golden_google_exact():
    r = _report("google_ads", GOOGLE_T, GOOGLE_U)
    t, u = r.totals[T].all, r.totals[U].all
    assert (t.impressions, t.clicks, t.engagements, t.video_views) == (2300, 38, 5, 3)
    assert shown(t, "cost") == D("6.00")
    assert shown(t, "ctr") == D("1.652")    # 38/2300×100 = 1.65217…
    assert shown(t, "cpc") == D("0.1579")   # 6/38 = 0.157894…
    assert shown(t, "cpm") == D("2.6087")   # 6/2300×1000 = 2.608695…
    assert shown(t, "cpv") == D("2.000000")  # 6/3
    assert shown(t, "cpe") == D("1.200000")  # 6/5
    # day 1 den = round(5 / 0.0037) = round(1351.35) = 1351
    # day 2 (0 engagements, 800 impr.) = 0 eligible, counted
    # day 3 (0 impr., 0 engagements) = known 0
    assert shown(t, "engagement_rate") == D("0.370")   # 5/1351×100 = 0.37009…
    # view den = round(3 / 0.07) = round(42.857) = 43 → 3/43×100 = 6.9767… (7.00 unrounded den)
    assert shown(t, "view_rate") == D("6.98")
    assert (t.engagement_unknown_days, t.view_unknown_days) == (1, 1)
    # untriggered: den 4/0.005 = 800, 2/0.04 = 50
    assert shown(u, "ctr") == D("1.000") and shown(u, "engagement_rate") == D("0.500")
    assert shown(u, "view_rate") == D("4.00")

    assert rep.rounded("uplift", r.uplift["ctr"]) == D("65.22")              # 65.2173…
    assert rep.rounded("uplift", r.uplift["engagement_rate"]) == D("-25.98")  # −25.9807…
    assert rep.rounded("uplift", r.uplift["view_rate"]) == D("74.42")        # 74.4186…


# --- golden vector 3: TikTok, exact and legacy --------------------------------------------

TIKTOK_T = _rows("31", "adv", "USD", [{"impressions": 5000, "clicks": 60, "cost": "30",
                                        "engagements": 150, "video_watched_6s": 500,
                                        "video_play_actions": 900}])
TIKTOK_U = _rows("32", "adv", "USD", [{"impressions": 5000, "clicks": 40, "cost": "25",
                                        "engagements": 100, "video_watched_6s": 400,
                                        "video_play_actions": 800}])


def test_golden_tiktok_exact():
    r = _report("tiktok", TIKTOK_T, TIKTOK_U)
    t, u = r.totals[T].all, r.totals[U].all
    # engagements / impressions; 6-second views / impressions
    assert shown(t, "engagement_rate") == D("3.000") and shown(u, "engagement_rate") == D("2.000")
    assert shown(t, "view_rate") == D("10.00") and shown(u, "view_rate") == D("8.00")
    assert shown(t, "cpv") == D("0.060000")  # 30/500
    assert shown(t, "cpe") == D("0.200000")  # 30/150
    assert shown(u, "cpm") == D("5.0000")    # 25/5000×1000
    assert r.uplift == {"ctr": D(50), "engagement_rate": D(50), "view_rate": D(25)}


def test_golden_tiktok_legacy_zero_untriggered_rate_has_no_uplift():
    r = _report("tiktok", TIKTOK_T, TIKTOK_U, mode="legacy")
    # legacy TikTok has no engagements: rate 0 over a real denominator, so u = 0 and
    # uplift is none
    assert shown(r.totals[U].all, "engagement_rate") == D("0.000")
    assert r.uplift["engagement_rate"] is None
    assert shown(r.totals[T].all, "cpe") is None  # 0 engagements: none (backend shows 0)
    # legacy views = video plays / impressions of the rows with views
    assert shown(r.totals[T].all, "view_rate") == D("18.00")


# --- golden vector 4: DV360 view rate ----------------------------------------------------

def test_golden_dv360_view_rate_over_all_impressions():
    t = _rows("41", "900000746", "EUR", [
        {"impressions": 10000, "clicks": 5, "cost": "100", "view_rate_views": 2500,
         "complete_views_video": 2000, "engagements": 0},
        {"impressions": 10000, "clicks": 5, "cost": "100", "view_rate_views": 0,
         "complete_views_video": 0, "engagements": 0},
    ])
    exact = _report("dv360", t, []).totals[T].all
    assert shown(exact, "view_rate") == D("12.50")   # 2500/20000×100
    assert shown(exact, "cpv") == D("0.080000")      # 200/2500
    legacy = _report("dv360", t, [], mode="legacy").totals[T].all
    assert shown(legacy, "view_rate") == D("20.00")  # 2000/10000 (days with views)


# --- uplift, zero denominators, empty ----------------------------------------------------

@pytest.mark.parametrize("t, u, expected", [
    (D("1.5"), D("1"), D(50)), (D("0"), D("2"), D(-100)), (D("2"), D("0"), None),
    (None, D("1"), None), (D("1"), None, None),
])
def test_uplift_formula(t, u, expected):
    assert rep.uplift(t, u) == expected  # none when either side has no denominator


def test_zero_denominators_are_none_never_zero():
    rows = _rows("T1", META_ACCT, "EUR", [{"impressions": 0, "clicks": 0, "cost": "0",
                                           "post_engagement": 0,
                                           "video_thruplay_watched_actions": 0}])
    r = _report("meta", rows, [])
    t = r.totals[T].all
    for name in ("ctr", "cpc", "cpm", "cpv", "cpe", "engagement_rate", "view_rate"):
        assert getattr(t, name) is None, name
    assert t.cost == D(0) and t.entity_days == 1
    assert r.uplift == {"ctr": None, "engagement_rate": None, "view_rate": None}


def test_empty_campaign_report():
    r = rep.build_platform_report("meta", [], {})
    assert not r.has_data and r.entities == [] and r.days == []
    assert r.totals[T].all.entity_days == 0 and r.totals[T].all.cost is None
    assert set(r.uplift.values()) == {None}


# --- currencies ---------------------------------------------------------------------------

def test_cost_is_never_summed_across_currencies():
    eur = _rows("T1", "A1", "EUR", [{"impressions": 1000, "clicks": 10, "cost": "10"}])
    usd = _rows("T2", "A2", "USD", [{"impressions": 1000, "clicks": 40, "cost": "30"}])
    unknown = _rows("T3", "A3", None, [{"impressions": 1000, "clicks": 50, "cost": "5"}])
    r = _report("meta", eur + usd + unknown, [])
    g = r.totals[T]
    assert g.mixed_currency and g.all.cost is None and g.all.cpc is None
    assert g.all.currencies == ("EUR", "USD", None)
    assert g.all.impressions == 3000 and shown(g.all, "ctr") == D("3.333")  # counts do add
    assert {c: f.cost for c, f in g.by_currency.items()} == {
        "EUR": D(10), "USD": D(30), None: D(5)}
    assert shown(g.by_currency["USD"], "cpc") == D("0.7500")
    assert r.currencies == ("EUR", "USD", None)
    rows = rexport._group_rows(g)
    assert [(x["currency"], x["cost"]) for x in rows] == [
        ("EUR", "10"), ("USD", "30"), ("", "5"), ("ALL", "")]


def test_single_currency_with_a_missing_cost_value():
    rows = _rows("T1", "A1", "EUR", [{"impressions": 100, "clicks": 1, "cost": "2"},
                                     {"impressions": 100, "clicks": 1}])
    t = _report("meta", rows, []).totals[T].all
    assert t.cost == D(2) and t.cost_missing_days == 1


# --- change days, outside mapping, unreadable ---------------------------------------------

def test_change_days_and_unmapped_days_are_left_out_and_counted():
    rows = _rows("T1", META_ACCT, "EUR", [{"impressions": 100, "clicks": 1, "cost": "1"}] * 4)
    roles = {(META_ACCT, "T1", "2026-11-20"): history.CHANGED,
             (META_ACCT, "T1", "2026-11-21"): T, (META_ACCT, "T1", "2026-11-22"): T}
    r = rep.build_platform_report("meta", rows, roles)
    assert r.totals[T].all.entity_days == 2 and r.totals[T].all.cost == D(2)
    assert r.changed_entity_days == 1 and r.outside_mapping_entity_days == 1
    assert [(d.date, d.changed) for d in r.days] == [
        ("2026-11-20", 1), ("2026-11-21", 0), ("2026-11-22", 0)]
    assert r.days[0].roles[T].all.entity_days == 0  # shown, not counted


def test_unreadable_rows_are_reported_never_zero():
    rows = _rows("T1", META_ACCT, "EUR", [{"impressions": 100, "clicks": 4, "cost": "1"}, None])
    r = _report("meta", rows, [])
    assert r.unreadable_entity_days == 1 and r.totals[T].unreadable == 1
    assert r.totals[T].all.entity_days == 1 and shown(r.totals[T].all, "ctr") == D("4.000")
    assert r.days[1].unreadable == 1 and r.days[1].roles[T].all.entity_days == 0


def test_date_range_filter_is_inclusive():
    rows = _rows("T1", META_ACCT, "EUR", [{"impressions": 10, "clicks": 1}] * 5)
    r = _report("meta", rows, [], date_from="2026-11-21", date_to="2026-11-23")
    assert [d.date for d in r.days] == ["2026-11-21", "2026-11-22", "2026-11-23"]
    assert r.totals[T].all.impressions == 30


# --- overlay ------------------------------------------------------------------------------

def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_overlay_days_union_and_open_window_clip():
    tz = "Europe/Bucharest"  # UTC+2 in November
    windows = [
        # crosses local midnight
        ov.WindowSpan(_utc("2026-11-20T21:50:00"), _utc("2026-11-20T22:10:00")),
        ov.WindowSpan(_utc("2026-11-21T08:00:00"), _utc("2026-11-21T08:10:00")),
        ov.WindowSpan(_utc("2026-11-21T08:05:00"), _utc("2026-11-21T08:20:00")),  # overlaps
        ov.WindowSpan(_utc("2026-11-21T09:00:00"), _utc("2026-11-21T09:10:00")),  # still open
    ]
    events = [ov.Detection(_utc("2026-11-20T21:50:00"), SPOT_1, "Pro TV"),
              ov.Detection(_utc("2026-11-21T08:00:00"), SPOT_1, "Pro TV"),
              ov.Detection(_utc("2026-11-21T08:05:00"), SPOT_2, "Antena 1"),
              ov.Detection(_utc("2026-11-21T09:00:00"), SPOT_1, "Pro TV")]
    got = ov.overlay_by_day(events, windows, timezone=tz, now=_utc("2026-11-21T09:04:00"))
    assert got["2026-11-20"] == ov.DayOverlay("2026-11-20", 1, 1, 10.0)  # 23:50-24:00
    assert got["2026-11-21"] == ov.DayOverlay("2026-11-21", 3, 3, 34.0)  # 10 + 20 + 4
    spots = ov.detections_by_spot(events, timezone=tz)
    assert spots == [(SPOT_1, "Pro TV", 3), (SPOT_2, "Antena 1", 1)]
    only = ov.overlay_by_day(events, windows, timezone=tz, now=_utc("2026-11-22T00:00:00"),
                             date_from="2026-11-21", date_to="2026-11-21")
    assert list(only) == ["2026-11-21"] and only["2026-11-21"].window_minutes == 40.0


# --- the loader on a real connector.db ------------------------------------------------------

def _cipher() -> mstore.MetricsCipher:
    return mstore.MetricsCipher(Fernet.generate_key())


def _store(db, cipher, platform, account, entity, values_by_day: dict[str, dict], *,
           currency="EUR", tz="Europe/Bucharest"):
    with db.transaction() as conn:
        mstore.upsert_rows(conn, cipher, platform=platform, account_id=account, timezone=tz,
                           currency=currency, rows=[MetricRow(entity, d, f"name {entity}",
                                                              currency, v)
                                                    for d, v in values_by_day.items()],
                           pull_id=1, now=datetime(2026, 11, 27, tzinfo=UTC),
                           account_today="2026-11-27")
        mstore.put_facts(conn, platform, account, currency=currency, timezone=tz,
                         now=datetime(2026, 11, 27, tzinfo=UTC))


def _event(db, event_id, detected, *, campaign=CREF_A, spot=SPOT_1, channel="Pro TV"):
    payload = {"type": "event", "event_id": event_id, "campaign_ref": campaign,
               "spot_ref": spot, "channel": channel, "detected_at": ts(detected)}
    with db.transaction() as conn:
        conn.execute("INSERT INTO feed_frames (event_id, type, payload, received_at, decision) "
                     "VALUES (?, 'event', ?, ?, 'recorded')",
                     (event_id, json.dumps(payload), ts(detected)))


async def _mapped_engine(tmp_path) -> Engine:
    eng = Engine(tmp_path / "connector.db")  # clock 2026-11-17 12:00 UTC
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    eng.clock.advance(days=3)  # 2026-11-20: swap roles (a change day for both)
    await eng.map(CREF_A, "meta", triggered=["U1"], untriggered=["T1"])
    eng.clock.advance(days=5)
    return eng


DAY = {"impressions": 1000, "clicks": 10, "cost": "1.5", "post_engagement": 20,
       "video_thruplay_watched_actions": 50}


async def test_loader_uses_history_roles_and_excludes_change_days(tmp_path):
    eng = await _mapped_engine(tmp_path)
    cipher = _cipher()
    days = {f"2026-11-{d}": dict(DAY, clicks=10 + d) for d in range(16, 24)}
    _store(eng.db, cipher, "meta", META_ACCT, "T1", days)
    _store(eng.db, cipher, "meta", META_ACCT, "U1", days)
    rep_ = report_data.campaign_report(eng.db, cipher, CREF_A, mode="exact",
                                       now=eng.clock.now())
    (section,) = rep_.sections
    r = section.report
    # 16th: before the mapping (outside). 17th and 20th: change days. T1 triggered 18-19,
    # untriggered 21-23; U1 the reverse.
    assert r.outside_mapping_entity_days == 2 and r.changed_entity_days == 4
    assert r.totals[T].all.entity_days == 5 and r.totals[U].all.entity_days == 5
    roles = {(e.entity_id, e.role): e.group.all.entity_days for e in r.entities}
    assert roles == {("T1", T): 2, ("T1", U): 3, ("U1", T): 3, ("U1", U): 2}
    # T clicks: T1 18,19 → 28+29; U1 21..23 → 31+32+33
    assert r.totals[T].all.clicks == 28 + 29 + 31 + 32 + 33
    assert section.accounts[0].timezone == "Europe/Bucharest"
    assert section.accounts[0].timezone_source == "account"
    eng.close()


async def test_loader_unreadable_rows_from_another_key(tmp_path):
    eng = await _mapped_engine(tmp_path)
    good, other = _cipher(), _cipher()
    _store(eng.db, good, "meta", META_ACCT, "T1", {"2026-11-18": DAY})
    _store(eng.db, other, "meta", META_ACCT, "U1", {"2026-11-18": DAY})
    (section,) = report_data.campaign_report(eng.db, good, CREF_A, mode="exact",
                                             now=eng.clock.now()).sections
    assert section.report.unreadable_entity_days == 1
    assert section.report.totals[U].unreadable == 1
    assert section.report.totals[U].all.entity_days == 0
    assert section.report.totals[U].all.impressions == 0  # nothing added, and flagged
    eng.close()


async def test_loader_multi_platform_and_empty_campaigns(tmp_path):
    eng = await _mapped_engine(tmp_path)
    await eng.map(CREF_A, "google_ads", triggered=["21"], untriggered=["22"])  # 11-25
    eng.clock.advance(days=2)
    cipher = _cipher()
    _store(eng.db, cipher, "meta", META_ACCT, "T1", {"2026-11-23": DAY})
    _store(eng.db, cipher, "google_ads", GOOGLE_ACCT, "21",
           {"2026-11-26": {"impressions": 10, "clicks": 1, "cost": "9"}}, currency="RON",
           tz="America/New_York")
    rep_ = report_data.campaign_report(eng.db, cipher, CREF_A, mode="exact",
                                       now=eng.clock.now())
    assert [s.platform for s in rep_.sections] == ["google_ads", "meta"]
    g, m = rep_.sections
    assert g.timezone == "America/New_York" and g.report.currencies == ("RON",)
    assert m.report.currencies == ("EUR",)
    # Google's 21 was mapped on the 25th (a change day), so the 26th is a triggered day
    assert g.report.totals[T].all.cost == D(9)
    one = report_data.campaign_report(eng.db, cipher, CREF_A, mode="exact",
                                      now=eng.clock.now(), platform="meta")
    assert [s.platform for s in one.sections] == ["meta"]
    empty = report_data.campaign_report(eng.db, cipher, CREF_B, mode="exact",
                                        now=eng.clock.now())
    assert empty.sections == [] and empty.all_platforms == []
    eng.close()


async def test_loader_overlay_from_feed_frames_and_windows(tmp_path):
    eng = await _mapped_engine(tmp_path)  # now 2026-11-25 12:00 UTC
    t = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
    _event(eng.db, 900, t)
    _event(eng.db, 901, t + timedelta(minutes=1), spot=SPOT_2, channel="Antena 1")
    _event(eng.db, 902, t, campaign=CREF_B)  # another campaign: not counted
    eng.clock.set(t)
    await eng.open(1000, detected_at=t, minutes=10)
    eng.clock.set(datetime(2026, 11, 25, 12, 0, tzinfo=UTC))
    cipher = _cipher()
    (section,) = report_data.campaign_report(eng.db, cipher, CREF_A, mode="exact",
                                             now=eng.clock.now()).sections
    (line,) = [d for d in section.days if d.overlay]
    assert line.date == "2026-11-25" and line.metrics is None
    assert (line.overlay.detections, line.overlay.windows_opened,
            line.overlay.window_minutes) == (2, 1, 10.0)
    assert [s["channel"] for s in section.spots] == ["Pro TV", "Antena 1"] or \
        [s["channel"] for s in section.spots] == ["Antena 1", "Pro TV"]
    eng.close()


# --- export round trip ---------------------------------------------------------------------

async def test_export_round_trip(tmp_path):
    eng = await _mapped_engine(tmp_path)
    cipher = _cipher()
    _store(eng.db, cipher, "meta", META_ACCT, "T1",
           {"2026-11-18": dict(DAY, cost="1.234567"), "2026-11-22": DAY})
    _store(eng.db, cipher, "meta", META_ACCT, "U1",
           {"2026-11-18": dict(DAY, clicks=7), "2026-11-22": dict(DAY, clicks=3)})
    report = report_data.campaign_report(eng.db, cipher, CREF_A, mode="exact",
                                         now=eng.clock.now())
    rows = rexport.report_rows(report)
    text = "".join(rexport.to_csv(rows))
    parsed = list(csv.DictReader(io.StringIO(text)))
    assert tuple(parsed[0]) == rexport.COLUMNS and len(parsed) == len(rows)
    r = report.sections[0].report
    total = {p["role"]: p for p in parsed if p["section"] == "total"}
    for role in rep.ROLES:
        f = r.totals[role].all
        assert int(total[role]["impressions"]) == f.impressions
        assert int(total[role]["clicks"]) == f.clicks
        assert D(total[role]["cost"]) == f.cost  # exact, not rounded
        assert D(total[role]["ctr"]) == f.shown("ctr")
        assert D(total[role]["cpm"]) == f.shown("cpm")
        assert total[role]["currency"] == "EUR"
    assert D(total[T]["cost"]) == D("1.234567") + D("1.5")
    (lift,) = [p for p in parsed if p["section"] == "uplift"]
    assert D(lift["uplift_ctr"]) == rep.rounded("uplift", r.uplift["ctr"])
    day_rows = [p for p in parsed if p["section"] == "day"]
    assert {(p["date"], p["role"]) for p in day_rows} == {
        ("2026-11-18", T), ("2026-11-18", U), ("2026-11-22", T), ("2026-11-22", U)}
    eng.close()


def test_export_writes_none_as_empty_never_zero():
    rows = _rows("T1", META_ACCT, "EUR", [{"impressions": 0, "clicks": 0, "cost": "0"}])
    g = _report("meta", rows, []).totals[T]
    (row,) = rexport._group_rows(g)
    assert row["ctr"] == "" and row["cpc"] == "" and row["cost"] == "0"


def test_no_report_module_writes_the_db():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for path in (root / "agent" / "reports").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "transaction(" not in text and "INSERT" not in text and "UPDATE " not in text, path


def test_db_is_unchanged_by_a_report(tmp_path):
    db = Database(tmp_path / "c.db")
    before = db.query("SELECT COUNT(*) AS n FROM activity")[0]["n"]
    report_data.campaign_report(db, _cipher(), CREF_A, mode="exact",
                                now=datetime(2026, 11, 27, tzinfo=UTC))
    assert db.query("SELECT COUNT(*) AS n FROM activity")[0]["n"] == before
