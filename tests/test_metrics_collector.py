"""The metrics collector (agent/metrics/collector.py).

Mappings are made through the real mapping store (tests/engine_support.Engine); metrics
come from fake connectors that return **real-format raw rows** (Meta strings and action
lists, Google fractions + micros, TikTok strings), or from the real DV360 connector over a
mock Bid Manager (tests/test_dv360_metrics.FakeBidManager). Nothing leaves loopback.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from agent.connectors.base import (
    AccountFacts,
    Connector,
    ConnectorError,
    ConnectorErrorCode,
    ConnectorResult,
    EntityState,
    EntityStatus,
    HealthcheckResult,
)
from agent.connectors.dv360 import DV360Connector
from agent.engine.clock import ts
from agent.metrics import budget
from agent.metrics import store as mstore
from agent.metrics.collector import (
    MetricsCollector,
    backfill_floor,
    chunks,
    next_tick_at,
)
from agent.storage.encrypted_store import EncryptedStore
from tests.engine_support import (
    CREF_A,
    CREF_B,
    DV360_ACCT,
    GOOGLE_ACCT,
    META_ACCT,
    Engine,
    FakeClock,
)
from tests.test_dv360_metrics import ACCESS_TOKEN, FakeBidManager

# 22:30 UTC = 00:30 the next day in Bucharest: the account day is NOT the UTC day.
NOW = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)


def _days(dfrom: date, dto: date):
    d = dfrom
    while d <= dto:
        yield d
        d += timedelta(days=1)


def raw_row(platform: str, entity: str, day: str) -> dict:
    if platform == "meta":
        return {"campaign_id": entity, "entity_id": entity, "date": day,
                "entity_name": f"Meta {entity}", "currency": "EUR", "spend": "12.50",
                "impressions": "1000", "clicks": "20", "ctr": "2.0",
                "video_thruplay_watched_actions": [{"action_type": "video_view",
                                                    "value": "70"}],
                "actions": [{"action_type": "post_engagement", "value": "33"}],
                "date_start": day, "date_stop": day}
    if platform == "google_ads":
        return {"entity_id": entity, "date": day, "entity_name": f"G {entity}",
                "currency": "RON", "timezone": "Europe/Bucharest", "impressions": 500,
                "clicks": 5, "ctr": 0.01, "cost_micros": 2_500_000, "engagements": 4,
                "engagement_rate": 0.02}
    return {"entity_id": entity, "date": day, "entity_name": None, "impressions": "10",
            "spend": "1.00"}


class MetricsFake(Connector):
    """A connector that serves raw metric rows for whatever entities and days are asked."""

    def __init__(self, platform: str, *, tz="Europe/Bucharest", currency="EUR") -> None:
        self.platform = platform
        self.facts = AccountFacts(currency, tz)
        self.fetches: list[tuple[str, tuple[str, ...], date, date]] = []
        self.facts_calls = 0
        self.error: Exception | None = None
        self.facts_error: Exception | None = None
        self.extra: dict = {}

    async def fetch_metrics(self, account_id, entity_ids, date_from, date_to, **kw):
        self.fetches.append((account_id, tuple(entity_ids), date_from, date_to))
        if self.error is not None:
            raise self.error
        return [{**raw_row(self.platform, e, d.isoformat()), **self.extra}
                for e in entity_ids for d in _days(date_from, date_to)]

    async def account_facts(self, account_id):
        self.facts_calls += 1
        if self.facts_error is not None:
            raise self.facts_error
        return self.facts

    async def enable(self, entity_id):  # pragma: no cover - not used here
        return ConnectorResult.SKIPPED

    async def pause(self, entity_id):  # pragma: no cover
        return ConnectorResult.SKIPPED

    async def get_state(self, entity_id):  # pragma: no cover
        return EntityState(entity_id, EntityStatus.ACTIVE, "ACTIVE", None, "")

    async def healthcheck(self):  # pragma: no cover
        return HealthcheckResult(True, "fake")


class Registry:
    def __init__(self, connectors: dict[str, Connector]) -> None:
        self.connectors = connectors
        self.missing: set[str] = set()

    def get_with_reason(self, slot, platform, account):
        if platform in self.missing or platform not in self.connectors:
            return None, "awaiting_registration"
        return self.connectors[platform], None


@pytest.fixture
def setup(tmp_path):
    eng = Engine(tmp_path / "connector.db", dry_run=True, clock=FakeClock(NOW))
    cipher = mstore.MetricsCipher.from_store(EncryptedStore(store_dir=tmp_path / "store"))
    fakes = {p: MetricsFake(p) for p in ("meta", "google_ads", "tiktok")}
    fakes["google_ads"].facts = AccountFacts("RON", "Europe/Bucharest")
    registry = Registry(dict(fakes))
    collector = MetricsCollector(eng.db, registry, eng.clock, cipher, activity=eng.activity,
                                 rng=random.Random(1))
    yield eng, collector, fakes, registry, cipher
    eng.close()


def catalogue(eng, ref, start: str | None, end: str | None) -> None:
    with eng.db.transaction() as c:
        c.execute(
            "INSERT INTO catalogue (campaign_ref, campaign_name, advertiser_name, channels_json,"
            " flight_start, flight_end, ads_json, catalogue_version, first_seen_at, "
            "last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(campaign_ref) DO UPDATE "
            "SET flight_start = excluded.flight_start, flight_end = excluded.flight_end",
            (ref, "Brand X", "Brand X", "[]", start, end, "[]", 1, ts(NOW), ts(NOW)))


def pulls(eng) -> list[dict]:
    return [dict(r) for r in eng.db.query("SELECT * FROM metric_pulls ORDER BY id")]


# --- schedule -----------------------------------------------------------------------------

def test_ticks_are_utc_boundaries_plus_up_to_ten_minutes():
    rng = random.Random(7)
    for now, boundary in [
        (datetime(2026, 11, 27, 5, 59, tzinfo=UTC), datetime(2026, 11, 27, 6, tzinfo=UTC)),
        (datetime(2026, 11, 27, 6, 0, tzinfo=UTC), datetime(2026, 11, 27, 12, tzinfo=UTC)),
        (datetime(2026, 11, 27, 23, 0, tzinfo=UTC), datetime(2026, 11, 28, 0, tzinfo=UTC)),
        # A non-UTC clock gives the same UTC boundary (no local-time drift on DST nights).
        (datetime(2026, 3, 29, 3, 30, tzinfo=UTC).astimezone(), datetime(2026, 3, 29, 6,
                                                                          tzinfo=UTC)),
    ]:
        nxt = next_tick_at(now, rng)
        assert boundary <= nxt <= boundary + timedelta(minutes=10)


def test_chunks_and_floor():
    assert chunks(date(2026, 1, 1), date(2026, 3, 1)) == [
        (date(2026, 1, 31), date(2026, 3, 1)), (date(2026, 1, 1), date(2026, 1, 30))]
    assert backfill_floor(date(2026, 11, 28)) == date(2024, 11, 29)
    assert backfill_floor(date(2028, 2, 29)) == date(2026, 3, 1)


async def test_first_tick_two_minutes_after_start_then_on_schedule(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    stop = asyncio.Event()
    waits: list[float] = []

    async def sleep(seconds, _stop):
        waits.append(seconds)
        eng.clock.advance(seconds=seconds)
        if len(fakes["meta"].fetches) >= 2:
            stop.set()
        await asyncio.sleep(0)

    collector._sleep = sleep
    await asyncio.wait_for(collector.run(stop), timeout=5)
    assert waits[0] == pytest.approx(60.0) and sum(waits[:2]) == pytest.approx(120.0)
    assert len(fakes["meta"].fetches) >= 2
    assert collector.last_tick is not None and collector.last_tick.minute <= 10


# --- the tick ---------------------------------------------------------------------------------

async def test_tick_is_one_pull_per_account_over_today_and_seven_days_in_account_tz(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1", "T2"], untriggered=["U1"])
    await eng.map(CREF_B, "meta", triggered=["T3"])
    outcomes = await collector.run_tick()
    assert [(o.kind, o.result) for o in outcomes] == [("tick", "ok")]
    [(account, ids, dfrom, dto)] = fakes["meta"].fetches
    assert account == META_ACCT and set(ids) == {"T1", "T2", "T3", "U1"}
    # NOW is 2026-11-28 00:30 in Bucharest.
    assert (dfrom, dto) == (date(2026, 11, 21), date(2026, 11, 28))
    stored = mstore.read_rows(eng.db, collector._cipher, platform="meta")
    assert len(stored) == 4 * 8
    assert {r.date for r in stored if r.partial} == {"2026-11-28"}
    assert {r.timezone for r in stored} == {"Europe/Bucharest"}
    one = next(r for r in stored if r.entity_id == "T1" and r.date == "2026-11-27")
    assert one.values["cost"] == "12.5" and one.values["post_engagement"] == 33
    assert one.values["video_thruplay_watched_actions"] == 70 and one.currency == "EUR"
    [pull] = pulls(eng)
    assert (pull["result"], pull["row_count"], pull["entity_count"]) == ("ok", 32, 4)


async def test_restate_replaces_and_facts_are_cached(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await collector.run_tick()
    fakes["meta"].extra = {"impressions": "2000"}
    eng.clock.advance(hours=6)
    await collector.run_tick()
    assert fakes["meta"].facts_calls == 1
    rows = mstore.read_rows(eng.db, collector._cipher, platform="meta", date_from="2026-11-27",
                            date_to="2026-11-27")
    assert rows[0].values["impressions"] == 2000
    eng.clock.advance(hours=25)
    await collector.run_tick()
    assert fakes["meta"].facts_calls == 2


async def test_google_rows_and_utc_account(setup):
    eng, collector, fakes, *_ = setup
    fakes["google_ads"].facts = AccountFacts("RON", "UTC")
    eng.world.add("google_ads", "44400000101", "paused")
    await eng.map(CREF_A, "google_ads", triggered=["44400000101"])
    await collector.run_tick()
    [(account, _ids, dfrom, dto)] = fakes["google_ads"].fetches
    assert account == GOOGLE_ACCT and dto == date(2026, 11, 27)  # UTC account: UTC day
    row = mstore.read_rows(eng.db, collector._cipher, platform="google_ads")[-1]
    assert row.values["cost"] == "2.5" and row.values["ctr"] == pytest.approx(1.0)
    # The row's own time zone wins over the cached facts.
    assert row.timezone == "Europe/Bucharest"


async def test_every_pull_is_one_activity_row_without_values(setup):
    eng, collector, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await collector.run_tick()
    [row] = eng.activity_rows(event="metrics_pull")
    assert (row["kind"], row["actor"], row["platform"], row["account"], row["result"]) == (
        "runtime", "engine", "meta", META_ACCT, "ok")
    assert "8 day(s)" in row["summary"] and "8 row(s)" in row["summary"]
    assert '"rows":8' in row["detail"] and '"days":8' in row["detail"]
    everything = " ".join(str(v) for r in eng.activity_rows() for v in r.values())
    assert "12.5" not in everything and "Meta T1" not in everything


async def test_a_failed_account_waits_for_the_next_tick_and_others_continue(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_A, "tiktok", triggered=["K1"])
    fakes["meta"].error = ConnectorError(ConnectorErrorCode.RATE_LIMITED, "slow down")
    outcomes = await collector.run_tick()
    assert {(o.platform, o.result, o.code) for o in outcomes} == {
        ("meta", "failed", "RATE_LIMITED"), ("tiktok", "ok", None)}
    assert len(fakes["meta"].fetches) == 1  # no retry inside the tick
    assert mstore.read_rows(eng.db, collector._cipher, platform="meta") == []
    fakes["meta"].error = None
    await collector.run_tick()
    assert len(mstore.read_rows(eng.db, collector._cipher, platform="meta")) == 8


async def test_missing_facts_or_connector_store_nothing(setup):
    eng, collector, fakes, registry, _ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    fakes["meta"].facts = AccountFacts("EUR", None)
    [o] = await collector.run_tick()
    assert (o.result, o.code) == ("failed", "MISCONFIGURED") and fakes["meta"].fetches == []
    registry.missing.add("meta")
    [o] = await collector.run_tick()
    assert (o.result, o.code) == ("skipped", "awaiting_registration")
    assert eng.db.query("SELECT COUNT(*) AS n FROM metric_rows")[0]["n"] == 0


async def test_tripwire_refuses_the_whole_pull(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    fakes["meta"].extra = {"cpm": "3.1"}
    [o] = await collector.run_tick()
    assert (o.result, o.code) == ("failed", "METRICS_REFUSED")
    assert eng.db.query("SELECT COUNT(*) AS n FROM metric_rows")[0]["n"] == 0


async def test_unmapped_entities_stop_being_collected_but_their_rows_stay(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1", "T2"])
    await collector.run_tick()
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await collector.run_tick()
    assert set(fakes["meta"].fetches[-1][1]) == {"T1"}
    t2 = mstore.read_rows(eng.db, collector._cipher, entity_ids=["T2"])
    assert len(t2) == 8  # never deleted


# --- flight: backfill and stop -------------------------------------------------------

async def test_backfill_from_flight_start_once_in_30_day_chunks_newest_first(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-09-01", None)
    await eng.map(CREF_A, "meta", triggered=["T1"])
    outcomes = await collector.run_tick()
    spans = [(o.kind, o.date_from, o.date_to) for o in outcomes]
    assert spans == [("tick", "2026-11-21", "2026-11-28"),
                     ("backfill", "2026-10-22", "2026-11-20"),
                     ("backfill", "2026-09-22", "2026-10-21"),
                     ("backfill", "2026-09-01", "2026-09-21")]
    assert len(mstore.read_rows(eng.db, collector._cipher)) == (date(2026, 11, 28) -
                                                                date(2026, 9, 1)).days + 1
    eng.clock.advance(hours=6)
    again = await collector.run_tick()
    assert [o.kind for o in again] == ["tick"]  # once per mapping
    # A new campaign mapping of the same entity is a new mapping: it backfills its flight.
    catalogue(eng, CREF_B, "2026-11-01", None)
    await eng.map(CREF_B, "meta", triggered=["T1"])
    assert [o.kind for o in await collector.run_tick()] == ["tick", "backfill"]


async def test_backfill_is_capped_at_two_years(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2022-01-01", None)
    await eng.map(CREF_A, "meta", triggered=["T1"])
    outcomes = await collector.run_tick()
    assert min(o.date_from for o in outcomes) == "2024-11-29"


async def test_backfill_without_flight_start_or_inside_the_tick_range_needs_no_pull(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, None, None)
    catalogue(eng, CREF_B, "2026-11-25", None)
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_B, "meta", triggered=["T2"])
    assert [o.kind for o in await collector.run_tick()] == ["tick"]
    notes = {r["entity_id"]: r["note"] for r in eng.db.query("SELECT * FROM metric_backfills")}
    assert notes == {"T1": "no flight start in the catalogue",
                     "T2": "covered by the regular pulls"}


async def test_failed_backfill_chunk_is_retried_next_tick(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-10-01", None)
    await eng.map(CREF_A, "meta", triggered=["T1"])
    calls = {"n": 0}
    original = fakes["meta"].fetch_metrics

    async def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR, "boom")
        return await original(*a, **kw)

    fakes["meta"].fetch_metrics = flaky
    assert [o.result for o in await collector.run_tick()] == ["ok", "failed"]
    assert eng.db.query("SELECT COUNT(*) AS n FROM metric_backfills")[0]["n"] == 0
    assert [o.result for o in await collector.run_tick()][1:] == ["ok", "ok"]
    assert eng.db.query("SELECT COUNT(*) AS n FROM metric_backfills")[0]["n"] == 1


@pytest.mark.parametrize("end, collected", [("2026-11-21", True), ("2026-11-20", False)])
async def test_collection_stops_seven_days_after_the_flight_end(setup, end, collected):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-11-01", end)  # account today = 2026-11-28
    await eng.map(CREF_A, "meta", triggered=["T1"])
    outcomes = await collector.run_tick()
    assert bool(fakes["meta"].fetches) is collected
    if not collected:
        assert outcomes == []
    else:
        assert outcomes[0].date_to == "2026-11-28"
        backfill = [o for o in outcomes if o.kind == "backfill"]
        assert backfill and max(o.date_to for o in backfill) == "2026-11-20"


@pytest.mark.parametrize("lapsed_at, registered, collected", [
    # Account today = 2026-11-28 (Europe/Bucharest); the lapsed day is in the account tz.
    ("2026-11-20T22:30:00.000Z", 0, True),   # 11-21 00:30 local: 11-28 <= 11-21 + 7
    ("2026-11-20T21:00:00.000Z", 0, False),  # 11-20 23:00 local: past + 7 days
    ("2026-11-01T10:00:00.000Z", 1, True),   # registered again: the lapse no longer counts
])
async def test_lapse_collection_stops_seven_days_after_a_lapsed_403(setup, lapsed_at,
                                                                   registered, collected):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-11-01", None)  # the flight end never reached this connector
    with eng.db.transaction() as c:
        c.execute("UPDATE catalogue SET registered = ? WHERE campaign_ref = ?",
                  (registered, CREF_A))
        c.execute("INSERT INTO metric_share_state (campaign_ref, lapsed_at) VALUES (?, ?)",
                  (CREF_A, lapsed_at))
    await eng.map(CREF_A, "meta", triggered=["T1"])
    outcomes = await collector.run_tick()
    assert bool(fakes["meta"].fetches) is collected
    if not collected:
        assert outcomes == []


async def test_lapse_a_lapsed_campaign_does_not_stop_an_entity_another_campaign_maps(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-11-01", None)
    catalogue(eng, CREF_B, "2026-11-01", None)
    with eng.db.transaction() as c:
        c.execute("UPDATE catalogue SET registered = 0 WHERE campaign_ref = ?", (CREF_A,))
        c.execute("INSERT INTO metric_share_state (campaign_ref, lapsed_at) VALUES (?, ?)",
                  (CREF_A, "2026-11-01T10:00:00.000Z"))
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_B, "meta", triggered=["T1"])
    await collector.run_tick()
    assert fakes["meta"].fetches[0][1] == ("T1",)


async def test_an_entity_in_a_live_campaign_keeps_being_collected(setup):
    eng, collector, fakes, *_ = setup
    catalogue(eng, CREF_A, "2026-01-01", "2026-02-01")
    catalogue(eng, CREF_B, "2026-11-01", None)
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_B, "meta", triggered=["T1"])
    await collector.run_tick()
    assert fakes["meta"].fetches[0][1] == ("T1",)


# --- Google Ads guard ----------------------------------------------------------------

def _google_calls(eng, n):
    eng.activity.queue(*[eng.activity.make(
        "call", "rpc", actor="engine", summary="x", platform="google_ads",
        http_method="gRPC", http_path="GoogleAdsService/Search") for _ in range(n)])
    eng.activity.flush()


async def test_google_metrics_stop_at_2000_but_switching_does_not(setup):
    eng, collector, fakes, *_ = setup
    eng.world.add("google_ads", "44400000101", "paused")
    await eng.map(CREF_A, "google_ads", triggered=["44400000101"])
    await eng.map(CREF_A, "meta", triggered=["T1"])
    _google_calls(eng, budget.METRICS_CUTOFF - budget.google_ads_operations_today(
        eng.db, eng.clock.now()))
    outcomes = {o.platform: o for o in await collector.run_tick()}
    assert (outcomes["google_ads"].result, outcomes["google_ads"].code) == (
        "skipped", "QUOTA_GUARD")
    assert fakes["google_ads"].fetches == [] and outcomes["meta"].result == "ok"
    # Switching is never gated: a window still enables the triggered Google campaign.
    before = len(eng.world.calls)
    await eng.open(1, campaign=CREF_A)
    assert ("google_ads", "44400000101", "enable") in eng.world.calls[before:]


async def test_google_metrics_run_below_the_cutoff(setup):
    eng, collector, fakes, *_ = setup
    eng.world.add("google_ads", "44400000101", "paused")
    await eng.map(CREF_A, "google_ads", triggered=["44400000101"])
    _google_calls(eng, budget.METRICS_CUTOFF - 1 - budget.google_ads_operations_today(
        eng.db, eng.clock.now()))
    [o] = await collector.run_tick()
    assert o.result == "ok"


# --- DV360 in the background, DRY_RUN, query cleanup -----------------------------------------

def _dv360(fake: FakeBidManager) -> DV360Connector:
    async def no_sleep(_s):
        await asyncio.sleep(0)

    return DV360Connector(refresh_token="1//r", client_id="c", client_secret="s",
                          advertiser_id=DV360_ACCT, dry_run=True,
                          client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
                          metrics_poll_interval=0.0, metrics_sleep=no_sleep)


async def test_dv360_runs_in_background_dry_run_zero_mutating_and_deletes_queries(setup):
    eng, collector, fakes, registry, _ = setup
    bm = FakeBidManager(csv_text=FakeBidManager().csv_text.replace("900000746", DV360_ACCT))
    registry.connectors["dv360"] = _dv360(bm)
    eng.world.add("dv360", "90000099", "paused")
    await eng.map(CREF_A, "dv360", triggered=["90000099"])
    await eng.map(CREF_A, "meta", triggered=["T1"])
    outcomes = await collector.run_tick()
    assert [o.platform for o in outcomes] == ["meta"]  # DV360 is not awaited by the tick
    [dv] = await collector.wait_background()
    assert (dv.platform, dv.result) == ("dv360", "ok")
    bm.assert_no_query_left()
    assert mstore.undeleted_report_queries(eng.db) == []
    calls = eng.activity_rows(kind="call", platform="dv360")
    assert calls and all(r["mutating"] == 0 for r in calls)
    # Bid Manager create / run / delete are their own kind, never mutating.
    assert [r["event"] for r in eng.activity_rows(kind="report_query")] == [
        "report_query_create", "report_query_run", "report_query_delete"]
    assert eng.activity_rows(mutating=1) == []
    rows = mstore.read_rows(eng.db, collector._cipher, platform="dv360")
    assert {r.date for r in rows} == {"2026-11-26", "2026-11-27"}
    assert ACCESS_TOKEN not in " ".join(str(v) for r in eng.activity_rows()
                                        for v in r.values())


async def test_a_leftover_query_is_deleted_at_the_next_tick_and_no_other(setup):
    eng, collector, fakes, registry, _ = setup
    bm = FakeBidManager(delete_status=503)
    registry.connectors["dv360"] = _dv360(bm)
    eng.world.add("dv360", "90000099", "paused")
    await eng.map(CREF_A, "dv360", triggered=["90000099"])
    await collector.run_tick()
    await collector.wait_background()
    [left] = mstore.undeleted_report_queries(eng.db)
    assert left["query_id"] == "q1" and left["attempts"] == 1
    bm.delete_status = 200
    bm.requests.clear()
    await collector.run_tick()
    await collector.wait_background()
    assert mstore.undeleted_report_queries(eng.db) == []
    deletes = [r.url.path.rsplit("/", 1)[-1] for r in bm.requests if r.method == "DELETE"]
    assert deletes == ["q1", "q2"]  # the leftover, then this tick's own query


async def test_shutdown_mid_poll_deletes_the_query(setup):
    eng, collector, fakes, registry, _ = setup
    bm = FakeBidManager(poll_states=("RUNNING",))
    registry.connectors["dv360"] = _dv360(bm)
    eng.world.add("dv360", "90000099", "paused")
    await eng.map(CREF_A, "dv360", triggered=["90000099"])
    await collector.run_tick()
    for _ in range(20):
        await asyncio.sleep(0)
    await collector.shutdown()
    bm.assert_no_query_left()
    assert mstore.undeleted_report_queries(eng.db) == []
    assert [p["code"] for p in pulls(eng)] == ["CANCELLED"]


async def test_a_still_running_dv360_pull_is_not_started_twice(setup):
    eng, collector, fakes, registry, _ = setup
    bm = FakeBidManager(poll_states=("RUNNING",))
    registry.connectors["dv360"] = _dv360(bm)
    eng.world.add("dv360", "90000099", "paused")
    await eng.map(CREF_A, "dv360", triggered=["90000099"])
    await collector.run_tick()
    await asyncio.sleep(0)
    await collector.run_tick()
    await asyncio.sleep(0)
    assert len(bm.created) == 1
    await collector.shutdown()
    bm.assert_no_query_left()


# --- after a pull: the hand-off to sharing, and Refresh now ---------------------------

async def test_on_pulled_gets_every_finished_account_after_a_tick(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_A, "google_ads", triggered=["G1"])
    seen: list[tuple[list, str]] = []
    collector.on_pulled = lambda outcomes, reason: seen.append((outcomes, reason))
    await collector.run_tick()
    ((outcomes, reason),) = seen
    assert reason == "tick" and {(o.platform, o.result) for o in outcomes} == {
        ("meta", "ok"), ("google_ads", "ok")}
    collector.on_pulled = lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))
    assert await collector.run_tick()  # a failing hand-off never breaks collection


async def test_refresh_account_pulls_one_account_in_the_background(setup):
    eng, collector, fakes, *_ = setup
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.map(CREF_A, "google_ads", triggered=["G1"])
    seen: list[str] = []
    collector.on_pulled = lambda outcomes, reason: seen.append(
        f"{reason}:{','.join(o.platform for o in outcomes)}")
    assert collector.refresh_account("meta", "nope") is None
    task = collector.refresh_account("meta", META_ACCT)
    assert task is not None and collector.running("meta", META_ACCT)
    assert collector.refresh_account("meta", META_ACCT) is None  # still running
    await task
    assert seen == ["refresh:meta"] and len(fakes["meta"].fetches) == 1
    assert fakes["google_ads"].fetches == []
