"""Metric-sharing consent (docs/protocol.md §4.3 / §8.8).

Storage and migration 4, the offered list (union per mapped platform, uncollected metrics
hidden), the append-only change log, the activity row, and §10: nothing from the feed can
change consent.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent import consent
from agent.activity.recorder import ActivityRecorder, reset_operator_context, set_operator_context
from agent.connectors import google_ads, meta, tiktok
from agent.db import Database
from agent.db.schema import MIGRATIONS
from agent.feed.catalogue import CatalogueStore
from agent.feed.frames import parse_frame
from tests.engine_support import CREF_A, Engine

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
REF = CREF_A
META_OFFER = [o.name for o in consent.offered_metrics(["meta"])]


def _db(tmp_path: Path) -> Database:
    return Database(tmp_path / "connector.db")


# --- migration 4 ---------------------------------------------------------------------------

def test_migration_4_creates_consent_tables_and_the_log_is_append_only(tmp_path: Path):
    db = _db(tmp_path)
    assert db.schema_version() >= 4
    consent.save_consent(db, REF, ["impressions"], offered=META_OFFER, now=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as c:
        c.execute("UPDATE metric_consent_log SET after = '[]'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as c:
        c.execute("DELETE FROM metric_consent_log")
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        c.execute("UPDATE metric_consent SET metrics = '{\"a\": 1}'")  # not an array
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        c.execute("UPDATE metric_consent SET reconfirm_required = 2")


def test_a_v3_database_upgrades_to_v4_keeping_its_rows(tmp_path: Path):
    path = tmp_path / "connector.db"
    with Database(path, migrations=MIGRATIONS[:3]) as v3:
        assert v3.schema_version() == 3
        with v3.transaction() as conn:
            v3.set_meta(conn, "feed_cursor", 42)
    with Database(path, migrations=MIGRATIONS[:4]) as v4:
        assert v4.schema_version() == 4
        assert v4.get_meta("feed_cursor") == "42"
        assert v4.query("SELECT COUNT(*) AS n FROM metric_consent")[0]["n"] == 0
        assert consent.get_consent(v4, REF) is None  # default: nothing shared


# --- what is offered ---------------------------------------------------------------

def test_protocol_list_is_the_spec_table_verbatim():
    # the public edition, kept equal to the canonical copy by tests/test_protocol_public.py
    text = (ROOT / "docs/protocol.md").read_text(encoding="utf-8")
    table = {}
    for platform in consent.PROTOCOL_METRICS:
        m = re.search(rf"^\| `{platform}` \| (.+) \|$", text, re.M)
        assert m, platform
        table[platform] = tuple(re.findall(r"`(\w+)`", m.group(1)))
    assert table == consent.PROTOCOL_METRICS


def test_offered_lists_match_what_each_connector_collects():
    """Hidden = allowed by §4.3 but not collected. The collected set is the
    normaliser's (agent/metrics/normalize.py), and each connector requests every raw field
    it needs (tests/test_metrics_connectors.py, test_tiktok_metrics.py, test_dv360_metrics)."""
    from agent.connectors import dv360_metrics
    from agent.metrics import normalize

    requested = {
        "google_ads": set(google_ads._METRIC_FIELD_MAP),
        "meta": set(meta._INSIGHTS_FIELDS),
        "tiktok": set(tiktok._REPORT_METRICS),
    }
    for platform in consent.PROTOCOL_METRICS:
        assert consent.collected(platform) == normalize.collected_metrics(platform), platform
        assert "cost" in consent.collected(platform)
        if platform in requested:
            assert normalize.required_raw_fields(platform) <= requested[platform], platform
    assert "METRIC_TOTAL_MEDIA_COST_ADVERTISER" in dv360_metrics.METRICS
    assert consent.NOT_COLLECTED["tiktok"] == {"reach", "frequency"}


def test_union_is_tagged_with_platforms_and_hides_uncollected_metrics():
    assert consent.offered_metrics([]) == []
    tiktok_only = {o.name for o in consent.offered_metrics(["tiktok"])}
    assert not tiktok_only & {"reach", "frequency"}
    both = {o.name: o for o in consent.offered_metrics(["tiktok", "meta"])}
    assert both["reach"].platforms == ("meta",)  # Meta collects it, TikTok doesn't
    assert both["impressions"].platforms == ("meta", "tiktok")
    assert both["video_play_actions"].platforms == ("tiktok",)
    assert both["engagements"].platforms == ("tiktok",)  # collected
    offered = consent.offered_metrics(["google_ads", "dv360"])
    assert offered[-1].name == "cost" and offered[-1].note == "currency is sent with it"
    assert offered[-1].platforms == ("google_ads", "dv360")
    assert [o.note for o in offered[:-1]] == [None] * (len(offered) - 1)
    assert all(o.name in consent.LABELS for o in offered)


# --- storage + log ---------------------------------------------------------------------------

def test_grant_change_withdraw_are_stored_logged_and_need_reconfirmation(tmp_path: Path):
    db = _db(tmp_path)
    rec = ActivityRecorder(dry_run=True)
    rec.attach(db)
    token = set_operator_context("127.0.0.1", "agency@example.com")
    try:
        a = consent.save_consent(db, REF, ["clicks", "impressions"], offered=META_OFFER,
                                 now=NOW, activity=rec, campaign_name="Brand X")
        assert a is not None and a.change == "grant"
        assert a.after == ("impressions", "clicks")  # stored in §4.3 order
        stored = consent.get_consent(db, REF)
        assert stored.metrics == ("impressions", "clicks")
        assert stored.granted_at == "2026-11-23T10:00:00.000Z"
        assert stored.reconfirm_required is True  # a save asks once more

        assert consent.save_consent(db, REF, ["impressions", "clicks"], offered=META_OFFER,
                                    now=NOW, activity=rec) is None  # unchanged: no row

        later = datetime(2026, 11, 23, 11, 0, tzinfo=UTC)
        b = consent.save_consent(db, REF, ["impressions", "cost"], offered=META_OFFER,
                                 now=later, activity=rec)
        assert b.change == "change" and b.added == ("cost",) and b.removed == ("clicks",)
        assert consent.get_consent(db, REF).granted_at == "2026-11-23T11:00:00.000Z"
        c = consent.save_consent(db, REF, [], offered=META_OFFER, now=later, activity=rec)
        assert c.change == "withdraw" and c.after == ()
        assert consent.get_consent(db, REF).metrics == ()  # kept as []
    finally:
        reset_operator_context(token)

    log = list(reversed(consent.consent_log(db, REF)))
    assert [(r["change"], r["before"], r["after"]) for r in log] == [
        ("grant", [], ["impressions", "clicks"]),
        ("change", ["impressions", "clicks"], ["impressions", "cost"]),
        ("withdraw", ["impressions", "cost"], []),
    ]
    assert {(r["operator"], r["client"]) for r in log} == {("agency@example.com", "127.0.0.1")}

    rows = [dict(r) for r in db.query(
        "SELECT * FROM activity WHERE event = 'metric_consent_changed' ORDER BY id")]
    assert [r["result"] for r in rows] == ["grant", "change", "withdraw"]
    assert rows[0]["actor"] == "operator" and rows[0]["campaign_ref"] == REF
    assert rows[0]["actor_label"] == "agency@example.com"
    assert "not sent until confirmed" in rows[0]["summary"]
    detail = json.loads(rows[1]["detail"])
    assert detail["added"] == ["cost"] and detail["removed"] == ["clicks"]
    assert detail["category"] == "consent" and detail["client"] == "127.0.0.1"


@pytest.mark.parametrize("metrics, error", [
    (["impressions", "spend"], "unknown metric"),
    (["video_play_actions"], "not collected"),  # TikTok-only, campaign maps Meta
    (["engagements"], "not collected"),  # not in Meta's §4.3 list (only TikTok's, hidden)
])
def test_refused_sets_write_nothing(tmp_path: Path, metrics, error):
    db = _db(tmp_path)
    with pytest.raises(consent.ConsentError, match=error):
        consent.save_consent(db, REF, metrics, offered=META_OFFER, now=NOW)
    assert db.query("SELECT COUNT(*) AS n FROM metric_consent")[0]["n"] == 0
    assert db.query("SELECT COUNT(*) AS n FROM metric_consent_log")[0]["n"] == 0


# --- §10: the feed can never change consent ---------------------------------------------

def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names.add(mod)
            names.update(f"{mod}.{a.name}" for a in node.names)
    return names


def test_no_feed_or_engine_code_can_reach_consent():
    for sub in ("feed", "engine", "connectors", "metrics"):
        for path in (ROOT / "agent" / sub).glob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "metric_consent" not in text, path
            assert not any(n == "agent.consent" or n.startswith("agent.consent.")
                           for n in _imports(path)), path
    writers = [p for p in (ROOT / "agent").rglob("*.py")
               if re.search(r"(INSERT INTO|UPDATE|DELETE FROM) metric_consent",
                            p.read_text(encoding="utf-8"))]
    # schema.py: migration 7 copies the log into its rebuilt table (no new consent).
    assert [p.relative_to(ROOT).as_posix() for p in writers] == [
        "agent/consent.py", "agent/db/schema.py"]


async def test_frames_and_catalogue_naming_metrics_change_nothing(tmp_path: Path):
    e = Engine(tmp_path / "c.db")
    try:
        await e.map(REF, "meta", triggered=["111"], untriggered=["222"])
        consent.save_consent(e.db, REF, ["impressions"], offered=META_OFFER, now=e.clock.now())
        before = [dict(r) for r in e.db.query("SELECT * FROM metric_consent")]
        hostile = {"metrics": ["cost", "clicks"], "consent": {"metrics": ["cost"]},
                   "metric_consent": ["cost"], "share_metrics": True}
        cat = parse_frame({
            "type": "catalogue", "catalogue_version": 7,
            "generated_at": "2026-11-23T10:00:00.000Z",
            "campaigns": [{"campaign_ref": REF, "campaign_name": "X", "advertiser_name": "Y",
                           "channels": ["Pro TV"], "flight_start": None, "flight_end": None,
                           "ads": [], **hostile}], **hostile,
        }, now=e.clock.now())
        CatalogueStore(e.db, e.clock).replace(cat)
        now = e.clock.now()
        stamp = "%Y-%m-%dT%H:%M:%S.000Z"
        frame = parse_frame({
            "type": "window_open", "event_id": 5, "campaign_ref": REF, "window_id":
            "c3a1e6f2-8b4d-4e7a-9c2f-000000000001", "spot_ref":
            "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59", "channel": "Pro TV",
            "detected_at": now.strftime(stamp),
            "ends_at": (now + timedelta(minutes=10)).strftime(stamp), **hostile,
        }, now=now)
        await e.intake.handle(frame)
        after = [dict(r) for r in e.db.query("SELECT * FROM metric_consent")]
        assert after == before
        assert e.db.query("SELECT COUNT(*) AS n FROM metric_consent_log")[0]["n"] == 1
    finally:
        e.close()
