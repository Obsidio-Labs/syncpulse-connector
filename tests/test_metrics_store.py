"""Metrics building blocks: normaliser, exact-rate definitions, encrypted storage,
mapping history, Google Ads budget guard, migration 5."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from agent import consent
from agent.config import AgentSettings
from agent.db import Database
from agent.db.schema import MIGRATIONS
from agent.engine.clock import ts
from agent.metrics import budget, exact_rates, history
from agent.metrics import store as mstore
from agent.metrics.normalize import (
    LOCAL_ONLY_FIELDS,
    METRIC_FIELDS,
    NOT_COLLECTED,
    MetricRow,
    MetricsLeakError,
    MetricsValueError,
    allowed_fields,
    normalize_row,
    sanitize_meta_actions,
    to_cost,
)
from agent.storage.encrypted_store import EncryptedStore
from tests.engine_support import CREF_A, CREF_B, META_ACCT, Engine

ROOT = Path(__file__).resolve().parents[1]


# --- normaliser ----------------------------------------------------------------------------

def test_metric_fields_equal_the_consent_table_and_the_spec():
    assert METRIC_FIELDS == consent.PROTOCOL_METRICS
    assert NOT_COLLECTED == consent.NOT_COLLECTED
    for platform, local in LOCAL_ONLY_FIELDS.items():
        assert not set(local) & set(METRIC_FIELDS[platform])  # never shareable
        assert not set(local) & consent.all_metric_names()


def test_cost_is_kept_and_typed_never_refused():
    row = normalize_row("meta", {"entity_id": "1", "date": "2026-11-26", "spend": "184.20",
                                 "impressions": "10"})
    assert row.values == {"cost": "184.2", "impressions": 10, "post_engagement": 0}


@pytest.mark.parametrize("value, micros, expected", [
    ("184.20", False, "184.2"), ("0", False, "0"), ("1,234.5678919", False, "1234.567892"),
    (184_200_000, True, "184.2"), (1, True, "0.000001"), ("-1", False, None),
    ("abc", False, None), (True, False, None), ("1e3", False, "1000"),
])
def test_cost_formats(value, micros, expected):
    assert to_cost(value, micros=micros) == expected


@pytest.mark.parametrize("key", ["cpm", "cost_per_conversion", "purchase_roas", "budget",
                                 "spend_cap", "revenue", "website_purchase_value",
                                 "average_cpc", "cost_micros_extra"])
def test_tripwire_on_an_unexpected_financial_field(key):
    with pytest.raises(MetricsLeakError, match=key):
        normalize_row("meta", {"entity_id": "1", "date": "2026-11-26", key: "1"})


def test_unknown_non_financial_fields_are_dropped_quietly():
    row = normalize_row("tiktok", {"entity_id": "1", "date": "2026-11-26",
                                   "impressions": "5", "secret_sauce": "x", "reach": "9"})
    assert row.values == {"impressions": 5, "reach": 9}


def test_whitelist_and_local_only_fields():
    assert "engagement_rate" in allowed_fields("google_ads")
    assert "engagement_rate" not in allowed_fields("meta")
    row = normalize_row("dv360", {"entity_id": "1", "date": "2026-11-26",
                                  "view_rate_views": 7, "media_cost": "1.5", "ctr": 1.2})
    assert row.values == {"view_rate_views": 7, "cost": "1.5", "ctr": 1.2}


def test_bad_values_are_left_out_never_zero():
    row = normalize_row("tiktok", {"entity_id": "1", "date": "2026-11-26",
                                   "impressions": "-", "clicks": "n/a", "ctr": "-1"})
    assert row.values == {}


def test_identity_is_validated():
    with pytest.raises(MetricsValueError):
        normalize_row("meta", {"date": "2026-11-26"})
    with pytest.raises(MetricsValueError):
        normalize_row("meta", {"entity_id": "1", "date": "26/11/2026"})
    with pytest.raises(MetricsValueError):
        normalize_row("meta", {"entity_id": "1", "date": "2026-11-26", "currency": "euro"})
    with pytest.raises(MetricsLeakError):
        normalize_row("gam", {"entity_id": "1", "date": "2026-11-26"})


def test_meta_actions_default_deny_and_once_per_type():
    kept = sanitize_meta_actions([
        {"action_type": "link_click", "value": "5"},
        {"action_type": "link_click", "value": "6"},
        {"action_type": "omni_purchase", "value": "99.9"},
        {"action_type": "brand_new_type", "value": "1"},
        {"action_type": "comment", "value": 2.5},
        "garbage",
    ])
    assert kept == [{"action_type": "link_click", "value": 5},
                    {"action_type": "comment", "value": 2.5}]


def test_meta_video_lists_take_only_the_video_view_value():
    row = normalize_row("meta", {"entity_id": "1", "date": "2026-11-26",
                                 "video_p50_watched_actions": [
                                     {"action_type": "other", "value": "1"},
                                     {"action_type": "video_view", "value": "77"}],
                                 "video_p75_watched_actions": []})
    assert row.values["video_p50_watched_actions"] == 77
    assert row.values["video_p75_watched_actions"] == 0


# --- exact rates -----------------------------------------------------------------------

def test_rate_mode_setting_defaults_to_exact(monkeypatch):
    assert AgentSettings().rate_definitions == "exact"  # type: ignore[call-arg]
    monkeypatch.setenv("OBSIDIO_RATE_DEFINITIONS", "LEGACY")
    assert AgentSettings().rate_definitions == "legacy"  # type: ignore[call-arg]
    monkeypatch.setenv("OBSIDIO_RATE_DEFINITIONS", "fancy")
    with pytest.raises(ValueError):
        AgentSettings()  # type: ignore[call-arg]


def test_every_rate_input_is_something_the_normaliser_stores():
    for mode in exact_rates.MODES:
        for platform in METRIC_FIELDS:
            assert exact_rates.required_fields(platform, mode) <= allowed_fields(platform)


def test_exact_count_platforms_divide_by_impressions():
    days = [{"impressions": 1000, "post_engagement": 30, "video_thruplay_watched_actions": 0},
            {"impressions": 3000, "post_engagement": 90, "video_thruplay_watched_actions": 300}]
    eng = exact_rates.rate_inputs(exact_rates.definition("meta", "engagement"), days)
    view = exact_rates.rate_inputs(exact_rates.definition("meta", "view"), days)
    assert eng.percent == pytest.approx(3.0)
    assert view.percent == pytest.approx(300 / 4000 * 100)  # every impression counts
    legacy = exact_rates.rate_inputs(exact_rates.definition("meta", "view", "legacy"), days)
    assert legacy.percent == pytest.approx(10.0)  # only the day with views


def test_google_exact_rebuilds_daily_denominators_from_googles_rate():
    days = [{"engagements": 20, "engagement_rate": 4.0, "impressions": 900},   # den 500
            {"engagements": 30, "engagement_rate": 2.0, "impressions": 2000},  # den 1500
            {"engagements": 0, "engagement_rate": 0.0, "impressions": 700}]    # unknown
    out = exact_rates.rate_inputs(exact_rates.definition("google_ads", "engagement"), days)
    assert out.denominator == Decimal(2000) and out.unknown_days == 1
    assert out.percent == pytest.approx(50 / 2000 * 100)


def test_tiktok_legacy_has_no_engagements_and_no_division_by_zero():
    rate_def = exact_rates.definition("tiktok", "engagement", "legacy")
    assert exact_rates.rate_inputs(rate_def, [{"impressions": 100}]).percent == 0.0
    assert exact_rates.rate_inputs(rate_def, []).percent is None


# --- encryption ------------------------------------------------------------------------

def _row(entity="ent-1", day="2026-11-26", **values) -> MetricRow:
    values = values or {"impressions": 987_654_321, "clicks": 4_321_987, "cost": "4242.4242"}
    return MetricRow(entity, day, "Zebra Unique Campaign Name", "RON", values)


def test_subkey_is_hkdf_domain_separated_and_stable(tmp_path):
    store = EncryptedStore(store_dir=tmp_path)
    a = store.derive_subkey(mstore.METRICS_KEY_INFO)
    assert a == EncryptedStore(store_dir=tmp_path).derive_subkey(mstore.METRICS_KEY_INFO)
    assert a != store.derive_subkey(b"obsidio-connector/other/v1")
    assert a != store._derive_key(store._ikm, store._salt)  # not the store's own key
    assert a != EncryptedStore(store_dir=tmp_path / "other").derive_subkey(
        mstore.METRICS_KEY_INFO)
    with pytest.raises(Exception):
        store.derive_subkey(b"")


def _write(db, cipher, rows, *, pull_id=1, today="2026-11-27"):
    with db.transaction() as conn:
        return mstore.upsert_rows(conn, cipher, platform="meta", account_id=META_ACCT,
                                  timezone="Europe/Bucharest", currency="RON", rows=rows,
                                  pull_id=pull_id, now=datetime(2026, 11, 27, tzinfo=UTC),
                                  account_today=today)


def test_round_trip_and_restate_replaces(tmp_path):
    db = Database(tmp_path / "connector.db")
    cipher = mstore.MetricsCipher.from_store(EncryptedStore(store_dir=tmp_path / "s"))
    assert _write(db, cipher, [_row(), _row(day="2026-11-27")]) == 2
    got = mstore.read_rows(db, cipher, platform="meta")
    assert [(r.date, r.partial) for r in got] == [("2026-11-26", False), ("2026-11-27", True)]
    assert got[0].values == {"impressions": 987_654_321, "clicks": 4_321_987,
                             "cost": "4242.4242"}
    assert got[0].entity_name == "Zebra Unique Campaign Name" and got[0].currency == "RON"
    _write(db, cipher, [_row(impressions=5)], pull_id=2)
    again = mstore.read_rows(db, cipher, platform="meta", date_to="2026-11-26")
    assert again[0].values == {"impressions": 5} and again[0].pull_id == 2


def test_no_plaintext_metric_value_or_name_in_the_db_files(tmp_path):
    db = Database(tmp_path / "connector.db")
    cipher = mstore.MetricsCipher.from_store(EncryptedStore(store_dir=tmp_path / "s"))
    _write(db, cipher, [_row(), _row("ent-2", "2026-11-27")])
    blobs = b"".join(p.read_bytes() for p in tmp_path.glob("connector.db*"))
    db.close()
    blobs += b"".join(p.read_bytes() for p in tmp_path.glob("connector.db*"))
    for needle in ("987654321", "4321987", "4242.4242", "Zebra Unique", '"impressions"',
                   '"cost"', '"metrics"'):
        assert needle.encode() not in blobs, needle
        assert needle.encode("utf-16-le") not in blobs, needle
    assert META_ACCT.encode() in blobs  # ids stay plaintext (the scan is not vacuous)


def test_wrong_key_reports_unreadable_never_zero(tmp_path):
    db = Database(tmp_path / "connector.db")
    cipher = mstore.MetricsCipher.from_store(EncryptedStore(store_dir=tmp_path / "s1"))
    _write(db, cipher, [_row()])
    other = mstore.MetricsCipher.from_store(EncryptedStore(store_dir=tmp_path / "s2"))
    [row] = mstore.read_rows(db, other)
    assert row.unreadable and row.values is None and row.entity_name is None


# --- migration 5 + mapping history ----------------------------------------------------------

def test_migration_5_backfills_history_from_the_current_mapping(tmp_path):
    path = tmp_path / "connector.db"
    with Database(path, migrations=MIGRATIONS[:4]) as v4, v4.transaction() as c:
        bid = c.execute("INSERT INTO mapping_bindings (campaign_ref, platform, auth_slot_id, "
                        "account_id, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                        (CREF_A, "meta", "s", META_ACCT, "2026-11-01T00:00:00.000Z",
                         "2026-11-01T00:00:00.000Z")).lastrowid
        c.execute("INSERT INTO mapping_entities (binding_id, platform, account_id, entity_id, "
                  "role, entity_name, created_at) VALUES (?,?,?,?,?,?,?)",
                  (bid, "meta", META_ACCT, "T1", "triggered", "T one",
                   "2026-11-02T10:00:00.000Z"))
    with Database(path, migrations=MIGRATIONS[:5]) as v5:
        assert v5.schema_version() == 5
        [span] = history.spans(v5)
        assert (span["entity_id"], span["role"], span["added_at"], span["removed_at"]) == (
            "T1", "triggered", "2026-11-02T10:00:00.000Z", None)
        with pytest.raises(sqlite3.IntegrityError), v5.transaction() as c:
            c.execute("DELETE FROM mapping_history")
        with pytest.raises(sqlite3.IntegrityError), v5.transaction() as c:
            c.execute("UPDATE mapping_history SET role = 'untriggered'")


async def test_history_follows_apply_role_change_and_removal(tmp_path):
    eng = Engine(tmp_path / "connector.db")
    t0 = eng.clock.now()  # 2026-11-17 12:00 UTC
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    eng.clock.advance(days=2)
    await eng.map(CREF_A, "meta", triggered=["U1"], untriggered=["T1"])  # swap roles
    eng.clock.advance(days=2)
    plan = await eng.mappings.plan_delete(CREF_A, "meta")
    assert (await eng.mappings.apply(plan, confirmed=True)).applied
    spans = history.spans(eng.db, campaign_ref=CREF_A)
    assert [(s["entity_id"], s["role"], s["added_at"], s["removed_at"]) for s in spans] == [
        ("T1", "triggered", ts(t0), ts(t0 + timedelta(days=2))),
        ("U1", "untriggered", ts(t0), ts(t0 + timedelta(days=2))),
        ("T1", "untriggered", ts(t0 + timedelta(days=2)), ts(t0 + timedelta(days=4))),
        ("U1", "triggered", ts(t0 + timedelta(days=2)), ts(t0 + timedelta(days=4))),
    ]
    roles = history.roles_by_day(eng.db, campaign_ref=CREF_A, platform="meta",
                                 account_id=META_ACCT, timezone="Europe/Bucharest",
                                 date_from=date(2026, 11, 16), date_to=date(2026, 11, 23))
    t1 = {d.isoformat(): r for (e, d), r in roles.items() if e == "T1"}
    assert t1 == {"2026-11-17": history.CHANGED, "2026-11-18": "triggered",
                  "2026-11-19": history.CHANGED, "2026-11-20": "untriggered",
                  "2026-11-21": history.CHANGED}
    # A second campaign mapping the same entity has its own history.
    await eng.map(CREF_B, "meta", triggered=["T1"])
    assert len(history.spans(eng.db, campaign_ref=CREF_B)) == 1
    eng.close()


async def test_a_refused_apply_writes_no_history(tmp_path):
    eng = Engine(tmp_path / "connector.db")
    await eng.map(CREF_A, "meta", triggered=["T1"])
    plan = await eng.mappings.plan_save(CREF_B, "meta", auth_slot_id="slot1",
                                        account_id=META_ACCT, triggered=(),
                                        untriggered=["T1"])
    if plan.ok:  # the DB refuses the other role
        result = await eng.mappings.apply(plan, confirmed=True)
        assert not result.applied
    assert len(history.spans(eng.db)) == 1
    eng.close()


# --- Google Ads budget guard ---------------------------------------------------------

def _google_calls(eng, n, at):
    rows = [eng.activity.make("call", "rpc", actor="engine", summary="x", at=at,
                              platform="google_ads", http_method="gRPC",
                              http_path="GoogleAdsService/SearchStream") for _ in range(n)]
    eng.activity.queue(*rows)
    eng.activity.flush()


def test_quota_day_is_pacific_and_dst_correct():
    start, end = budget.quota_day_bounds(datetime(2026, 11, 27, 9, 0, tzinfo=UTC))
    assert (start.astimezone(UTC), end.astimezone(UTC)) == (
        datetime(2026, 11, 27, 8, 0, tzinfo=UTC), datetime(2026, 11, 28, 8, 0, tzinfo=UTC))
    start, _ = budget.quota_day_bounds(datetime(2026, 11, 27, 7, 0, tzinfo=UTC))  # 23:00 PT
    assert start.astimezone(UTC) == datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
    start, _ = budget.quota_day_bounds(datetime(2026, 7, 1, 12, 0, tzinfo=UTC))
    assert start.astimezone(UTC) == datetime(2026, 7, 1, 7, 0, tzinfo=UTC)


def test_guard_counts_only_todays_google_calls(tmp_path):
    eng = Engine(tmp_path / "connector.db")
    now = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)  # Pacific day began 08:00 UTC
    _google_calls(eng, 1500, datetime(2026, 11, 27, 7, 59, tzinfo=UTC))  # yesterday (PT)
    _google_calls(eng, 1999, datetime(2026, 11, 27, 8, 30, tzinfo=UTC))
    assert budget.google_ads_operations_today(eng.db, now) == 1999
    assert budget.metrics_pull_allowed(eng.db, now) == (True, 1999)
    _google_calls(eng, 1, datetime(2026, 11, 27, 8, 31, tzinfo=UTC))
    assert budget.metrics_pull_allowed(eng.db, now) == (False, 2000)
    eng.close()


def test_switching_code_never_reads_the_guard():
    for path in (ROOT / "agent/engine").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "budget" not in text.replace("budgeted", ""), path.name
