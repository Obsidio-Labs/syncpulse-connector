"""Metrics sharing (agent/sharing/): payload building, re-confirmation, the
withdrawal queue across a restart, every response code, the activity rows, and §10 (no feed
input can trigger a send). The feed is a scripted fake client.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from agent import consent
from agent.feed.frames import parse_frame
from agent.feed.health import FatalFeedError, FatalInfo
from agent.feed.rest import RestError
from agent.metrics import store as mstore
from agent.metrics.normalize import MetricRow
from agent.sharing import outbox
from agent.sharing import payload as pl
from agent.sharing.sender import MetricsSharer, backoff, sharing_alerts
from tests.engine_support import CREF_A, CREF_B, META_ACCT, SPOT_1, Engine, wid

ROOT = Path(__file__).resolve().parents[1]
T_ID, U_ID = "120299990000000658", "120299990000000770"
T_NAME, U_NAME = "SYNC TEST T Brandname", "SYNC TEST U Brandname"
META_OFFER = [o.name for o in consent.offered_metrics(["meta"])]
TZ = "Europe/Bucharest"


class FakeFeedClient:
    """Answers ``metrics()`` from a script: an int status, or an exception to raise."""

    host = "feed.test"

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.bodies: list[dict] = []
        self.raw: list[bytes] = []
        self.closed = 0

    async def metrics(self, body: bytes) -> int:
        self.raw.append(body)
        self.bodies.append(json.loads(body))
        step = self.script.pop(0) if self.script else 204
        if isinstance(step, BaseException):
            raise step
        if step != 204:
            raise RestError(step, None, "scripted")
        return 204

    async def aclose(self) -> None:
        self.closed += 1


def rest(status: int | None, code: str | None, retry_after: float | None = None) -> RestError:
    return RestError(status, code, "scripted message", retry_after)


def fatal(code: int, error: str) -> FatalFeedError:
    return FatalFeedError(FatalInfo(code=code, transport="rest", error_code=error,
                                    message="scripted", at=datetime(2026, 11, 22, tzinfo=UTC)))


def cipher() -> mstore.MetricsCipher:
    return mstore.MetricsCipher(Fernet.generate_key())


DAY = {"impressions": 1000, "clicks": 10, "cost": "1.5", "reach": 800, "frequency": 1.25,
       "ctr": 1.0, "post_engagement": 20, "video_thruplay_watched_actions": 50,
       "inline_post_engagement": 7, "actions": [{"action_type": "video_view", "value": 50}]}


def store(eng: Engine, ciph, entity: str, days: dict[str, dict], *, name: str | None = None,
          currency: str | None = "EUR", platform: str = "meta", account: str = META_ACCT,
          tz: str = TZ) -> None:
    with eng.db.transaction() as conn:
        mstore.upsert_rows(conn, ciph, platform=platform, account_id=account, timezone=tz,
                           currency=currency,
                           rows=[MetricRow(entity, d, name, currency, v) for d, v in days.items()],
                           pull_id=1, now=eng.clock.now(), account_today="2026-11-22")
        mstore.put_facts(conn, platform, account, currency=currency or "EUR", timezone=tz,
                         now=eng.clock.now())


def catalogue(eng: Engine, ref: str = CREF_A, start: str | None = "2026-11-01",
              end: str | None = None) -> None:
    stamp = "2026-11-17T12:00:00.000Z"
    with eng.db.transaction() as conn:
        conn.execute(
            "INSERT INTO catalogue (campaign_ref, campaign_name, advertiser_name, channels_json,"
            " flight_start, flight_end, ads_json, catalogue_version, registered, first_seen_at,"
            " last_seen_at) VALUES (?, 'C', 'A', '[]', ?, ?, '[]', 1, 1, ?, ?) "
            "ON CONFLICT(campaign_ref) DO UPDATE SET flight_start = excluded.flight_start, "
            "flight_end = excluded.flight_end", (ref, start, end, stamp, stamp))


def days(first: int, last: int, **over) -> dict[str, dict]:
    return {f"2026-11-{d:02d}": dict(DAY, clicks=10 + d, **over) for d in range(first, last + 1)}


async def mapped(tmp_path: Path) -> tuple[Engine, mstore.MetricsCipher]:
    """Meta T/U mapped 2026-11-17 12:00 UTC (a change day); now 2026-11-22 12:00 UTC.
    Rows stored for 11-14 … 11-22 (11-14..16 before the mapping)."""
    eng = Engine(tmp_path / "connector.db")
    await eng.map(CREF_A, "meta", triggered=[T_ID], untriggered=[U_ID])
    with eng.db.transaction() as conn:  # the platform names on the mapping
        conn.execute("UPDATE mapping_entities SET entity_name = ? WHERE entity_id = ?",
                     ("mapping name T", T_ID))
    eng.clock.advance(days=5)
    catalogue(eng)
    ciph = cipher()
    store(eng, ciph, T_ID, days(14, 22), name=T_NAME)
    store(eng, ciph, U_ID, days(14, 22), name=U_NAME)
    return eng, ciph


def tick(eng: Engine, metrics: list[str], ref: str = CREF_A, *, confirm: bool = True,
         offered: list[str] | None = None) -> None:
    consent.save_consent(eng.db, ref, metrics, offered=offered or META_OFFER,
                         now=eng.clock.now(), activity=eng.activity)
    if confirm:
        consent.confirm_sharing(eng.db, ref, expected=metrics, now=eng.clock.now(),
                                activity=eng.activity)


def sharer(eng: Engine, ciph, client: FakeFeedClient | None, **kw) -> MetricsSharer:
    return MetricsSharer(eng.db, ciph, eng.clock, rest_factory=lambda: client,
                         activity=eng.activity, **kw)


def wire_rows(client: FakeFeedClient) -> list[dict]:
    return [r for b in client.bodies for r in b["rows"]]


# --- payload: consent ∩ whitelist, dates, change days, mapping, splitting ---------------------

async def test_rows_carry_only_consent_and_platform_list_counts_and_cost(tmp_path):
    eng, ciph = await mapped(tmp_path)
    manifest = ["impressions", "reach", "cost", "video_thruplay_watched_actions"]
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, manifest, now=eng.clock.now())
    assert rows and stats.platforms == ["meta"]
    for r in rows:
        metrics = set(r) - set(pl.ROW_FIELDS) - {"currency"}
        assert metrics == {"impressions", "reach", "cost", "video_thruplay_watched_actions"}
        assert r["currency"] == "EUR" and r["cost"] == "1.5"
        assert isinstance(r["video_thruplay_watched_actions"], int)
        assert r["timezone"] == TZ
    names = {r["entity_id"]: r["entity_name"] for r in rows}
    assert names == {T_ID: T_NAME, U_ID: U_NAME}  # the platform's name from the pull
    # Rates and local-only fields are never on the wire, even if a manifest named them.
    assert pl.wire_metrics(["ctr", "frequency", "impressions", "inline_post_engagement"],
                           "meta") == ("impressions",)
    assert pl.wire_manifest(["ctr", "clicks", "interaction_rate"]) == ["clicks"]
    # A Google-only metric never lands on a Meta row; a Meta-only one never on Google's.
    assert pl.wire_metrics(["video_trueview_views", "reach"], "meta") == ("reach",)
    assert pl.wire_metrics(["video_trueview_views", "reach"], "google_ads") == (
        "video_trueview_views",)
    eng.close()


async def test_restate_range_mapped_days_and_change_days(tmp_path):
    eng, ciph = await mapped(tmp_path)
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())
    got = sorted({r["date"] for r in rows})
    # Restate = 11-15 … 11-22 (account today 11-22, Bucharest); 11-15/16 were not mapped,
    # 11-17 is the mapping day (a change day): left out.
    assert got == [f"2026-11-{d}" for d in range(18, 23)]
    assert stats.unmapped_days == 4 and stats.change_days == 2
    roles = {(r["entity_id"], r["date"]): r["role"] for r in rows}
    assert roles[(T_ID, "2026-11-18")] == "triggered"
    assert roles[(U_ID, "2026-11-18")] == "untriggered"
    # a role swap on 11-22 (Bucharest): that day becomes a change day for both
    eng.clock.set(datetime(2026, 11, 22, 8, 0, tzinfo=UTC))
    await eng.map(CREF_A, "meta", triggered=[U_ID], untriggered=[T_ID])
    eng.clock.set(datetime(2026, 11, 22, 12, 0, tzinfo=UTC))
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())
    assert "2026-11-22" not in {r["date"] for r in rows} and stats.change_days == 4
    eng.close()


async def test_full_history_and_flight_clip(tmp_path):
    eng, ciph = await mapped(tmp_path)
    store(eng, ciph, T_ID, days(1, 13), name=T_NAME)  # older rows, before the mapping
    rows, _ = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now(),
                           full_history=True)
    assert min(r["date"] for r in rows) == "2026-11-18"  # mapped days only, still
    catalogue(eng, start="2026-11-19", end="2026-11-20")
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now(),
                               full_history=True)
    assert sorted({r["date"] for r in rows}) == ["2026-11-19", "2026-11-20"]
    assert stats.outside_flight > 0
    catalogue(eng, start="2026-12-01", end=None)  # flight not started yet: nothing
    assert pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())[0] == []
    eng.close()


async def test_account_day_ahead_of_utc_is_capped_at_utc_plus_one(tmp_path):
    eng, ciph = await mapped(tmp_path)
    store(eng, ciph, T_ID, days(23, 25), name=T_NAME, tz="Pacific/Kiritimati")  # UTC+14
    with eng.db.transaction() as conn:
        mstore.put_facts(conn, "meta", META_ACCT, currency="EUR", timezone="Pacific/Kiritimati",
                         now=eng.clock.now())
    eng.clock.set(datetime(2026, 11, 22, 23, 0, tzinfo=UTC))  # Kiritimati: 11-23 13:00
    rows, _ = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())
    assert max(r["date"] for r in rows) == "2026-11-23"  # ≤ UTC today + 1
    eng.close()


async def test_unmapped_entities_stop_being_sent(tmp_path):
    eng, ciph = await mapped(tmp_path)
    await eng.map(CREF_A, "meta", triggered=[T_ID], untriggered=[])
    rows, _ = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())
    assert {r["entity_id"] for r in rows} == {T_ID}
    eng.close()


async def test_missing_values_are_left_out_and_cost_needs_currency(tmp_path):
    eng, ciph = await mapped(tmp_path)
    store(eng, ciph, T_ID, {"2026-11-21": {"impressions": 5}}, name=T_NAME, currency=None)
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, ["clicks", "cost"], now=eng.clock.now())
    assert all(r["date"] != "2026-11-21" or r["entity_id"] != T_ID for r in rows)
    assert stats.no_metric == 1
    row = pl.build_row(platform="meta", entity_id="1", entity_name="n", role="triggered",
                       day="2026-11-21", timezone=TZ, values={"cost": "2", "clicks": 3},
                       currency=None, manifest=["cost", "clicks"])
    assert row is not None and "cost" not in row and "currency" not in row and row["clicks"] == 3
    eng.close()


async def test_unreadable_rows_are_skipped_and_counted(tmp_path):
    eng, ciph = await mapped(tmp_path)
    store(eng, cipher(), T_ID, {"2026-11-21": DAY}, name=T_NAME)  # another key
    rows, stats = pl.load_rows(eng.db, ciph, CREF_A, ["clicks"], now=eng.clock.now())
    assert stats.unreadable == 1 and (T_ID, "2026-11-21") not in {
        (r["entity_id"], r["date"]) for r in rows}
    eng.close()


def _row(i: int, **extra) -> dict:
    return {"platform": "meta", "entity_id": str(1000 + i), "entity_name": f"n{i}",
            "role": "triggered", "date": "2026-11-20", "timezone": TZ, "clicks": i, **extra}


def test_split_by_rows_and_bytes_each_part_carries_the_manifest():
    manifest, granted = ["clicks"], "2026-11-20T10:00:00.000Z"
    parts = pl.split(CREF_A, manifest, granted, [_row(i) for i in range(2500)])
    assert [p.rows for p in parts] == [1000, 1000, 500] and [p.count for p in parts] == [3] * 3
    for p in parts:
        body = json.loads(p.body)
        assert body["consent"] == {"campaign_ref": CREF_A, "metrics": manifest,
                                   "granted_at": granted}
    rows = [_row(i, entity_name="x" * 400) for i in range(50)]
    cap = 6000
    parts = pl.split(CREF_A, manifest, granted, rows, max_bytes=cap)
    assert len(parts) > 1 and all(len(p.body) <= cap for p in parts)
    assert sum(p.rows for p in parts) == 50
    assert [r["entity_id"] for p in parts for r in json.loads(p.body)["rows"]] == [
        r["entity_id"] for r in rows]  # order kept
    assert pl.split(CREF_A, manifest, granted, [])[0].rows == 0


@pytest.mark.parametrize("bad, why", [
    ({"ctr": 1.2}, "outside manifest"),
    ({"cost": "1.5"}, "cost and currency"),
    ({"clicks": True}, "integer"),
    ({"clicks": 2 ** 53 + 1}, "integer"),
    ({"clicks": 1.5}, "integer"),
    ({"entity_id": "bad id!"}, "pattern"),
    ({"entity_name": "a\x00b"}, "control"),
    ({"role": "changed"}, "role"),
])
def test_final_assert_refuses_what_the_feed_would_refuse(bad, why):
    row = _row(1)
    row.update(bad)
    with pytest.raises(pl.PayloadError, match=why):
        pl.split(CREF_A, ["clicks", "cost"], "2026-11-20T10:00:00.000Z", [row])


def test_cost_must_be_the_decimal_string_and_currency_iso():
    ok = _row(1, cost="184.20", currency="RON")
    pl.assert_row(ok, ["clicks", "cost"])
    for bad in ({"cost": 184.2}, {"cost": "1e3"}, {"currency": "ron"}):
        with pytest.raises(pl.PayloadError):
            pl.assert_row(dict(ok, **bad), ["clicks", "cost"])


def test_entity_names_are_cleaned():
    assert pl.clean_name("  a\x07b\nc  ") == "abc"
    assert pl.clean_name("", None, "fallback") == "fallback"
    assert len(pl.clean_name("x" * 900)) == 512


# --- re-confirmation -----------------------------------------------------------

async def test_nothing_is_sent_before_confirmation(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks"], confirm=False)
    client = FakeFeedClient()
    s = sharer(eng, ciph, client)
    assert s.kick(campaigns=[CREF_A]) == [] and s.kick(accounts=[("meta", META_ACCT)]) == []
    assert await s.run_once() == [] and client.bodies == []
    c = consent.get_consent(eng.db, CREF_A)
    assert c.reconfirm_required and c.effective == () and c.unconfirmed == ("impressions",
                                                                            "clicks")
    eng.close()


async def test_confirm_sends_now_then_additions_wait_and_removals_apply(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks"])
    c = consent.get_consent(eng.db, CREF_A)
    assert not c.reconfirm_required and c.effective == ("impressions", "clicks")
    client = FakeFeedClient()
    s = sharer(eng, ciph, client)
    assert s.kick(campaigns=[CREF_A], reason="confirm") == [CREF_A]
    (res,) = await s.run_once()
    assert res.result == "ok" and res.rows == 10  # 5 mapped days × 2 entities (full history)
    assert client.bodies[0]["consent"] == {"campaign_ref": CREF_A,
                                           "metrics": ["impressions", "clicks"],
                                           "granted_at": c.confirmed_at}
    with eng.db.transaction() as conn:
        assert outbox.held_metrics(conn, CREF_A) == {"impressions", "clicks"}

    # an addition: stored, not sent, until confirmed
    eng.clock.advance(minutes=5)
    consent.save_consent(eng.db, CREF_A, ["impressions", "clicks", "reach"],
                         offered=META_OFFER, now=eng.clock.now())
    c = consent.get_consent(eng.db, CREF_A)
    assert c.reconfirm_required and c.effective == ("impressions", "clicks")
    s.kick(accounts=[("meta", META_ACCT)])
    await s.run_once()
    assert client.bodies[-1]["consent"]["metrics"] == ["impressions", "clicks"]
    assert all("reach" not in r for r in client.bodies[-1]["rows"])
    # a stale confirm page (the ticks changed since) is refused
    with pytest.raises(consent.ConsentError, match="changed"):
        consent.confirm_sharing(eng.db, CREF_A, expected=["impressions"], now=eng.clock.now())

    # a removal applies at once: clicks leaves the shared set and is withdrawn (held)
    eng.clock.advance(minutes=5)
    change = consent.save_consent(eng.db, CREF_A, ["impressions", "reach"],
                                  offered=META_OFFER, now=eng.clock.now())
    assert change.withdrawal_queued == ("clicks",)
    c = consent.get_consent(eng.db, CREF_A)
    assert c.effective == ("impressions",) and c.confirmed_at == consent.format_utc(
        eng.clock.now())
    with eng.db.transaction() as conn:
        w = outbox.get_withdrawal(conn, CREF_A)
    assert w.manifest == ("impressions",)
    await s.run_once()
    assert client.bodies[-1] == {"consent": {"campaign_ref": CREF_A, "metrics": ["impressions"],
                                             "granted_at": c.confirmed_at}, "rows": []}
    with eng.db.transaction() as conn:
        assert outbox.get_withdrawal(conn, CREF_A) is None
        assert outbox.held_metrics(conn, CREF_A) == {"impressions"}
    log = [r["change"] for r in reversed(consent.consent_log(eng.db, CREF_A))]
    assert log == ["grant", "confirm", "grant", "withdraw"]
    eng.close()


async def test_withdrawal_only_for_metrics_ever_delivered(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks"])  # confirmed but never delivered
    change = consent.save_consent(eng.db, CREF_A, [], offered=META_OFFER, now=eng.clock.now())
    assert change.withdrawal_queued == ()
    with eng.db.transaction() as conn:
        assert outbox.pending_withdrawals(conn) == []
    eng.close()


async def test_restate_after_first_delivery_and_history_again_after_a_withdrawal(tmp_path):
    eng, ciph = await mapped(tmp_path)
    store(eng, ciph, T_ID, days(1, 13), name=T_NAME)
    tick(eng, ["clicks"])
    client = FakeFeedClient()
    s = sharer(eng, ciph, client)
    s.kick(campaigns=[CREF_A])
    await s.run_once()
    first = {r["date"] for r in wire_rows(client)}
    eng.clock.advance(days=7)  # now 11-29; restate 11-22 … 11-29
    s.kick(accounts=[("meta", META_ACCT)])
    await s.run_once()
    second = {r["date"] for r in client.bodies[-1]["rows"]}
    assert min(first) == "2026-11-18" and second == {"2026-11-22"}
    eng.close()


# --- the withdrawal queue: retries, Retry-After, restart --------------------------------------

async def _delivered_then_withdrawn(tmp_path, *script):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks"])
    client = FakeFeedClient()
    s = sharer(eng, ciph, client)
    s.kick(campaigns=[CREF_A])
    await s.run_once()
    consent.save_consent(eng.db, CREF_A, ["impressions"], offered=META_OFFER,
                         now=eng.clock.now())
    client.script = list(script)
    return eng, ciph, client, s


async def test_withdrawal_retries_with_backoff_and_survives_a_restart(tmp_path):
    eng, ciph, client, s = await _delivered_then_withdrawn(
        tmp_path, rest(503, "UNAVAILABLE"), rest(None, "ConnectError"))
    (r1,) = await s.run_once()
    assert r1.kind == "withdrawal" and r1.result == "retry"
    with eng.db.transaction() as conn:
        w = outbox.get_withdrawal(conn, CREF_A)
    assert w.attempts == 1 and w.next_attempt_at == consent.format_utc(
        eng.clock.now() + backoff(1))
    assert await s.run_once() == []  # not due yet: nothing sent
    eng.clock.advance(seconds=10)
    (r2,) = await s.run_once()
    assert r2.result == "retry"
    # restart: a new process, a new sender; the outbox is in connector.db
    eng2 = eng.reopen()
    client2 = FakeFeedClient()
    s2 = MetricsSharer(eng2.db, ciph, eng2.clock, rest_factory=lambda: client2,
                       activity=eng2.activity)
    eng2.clock.advance(seconds=20)
    (r3,) = await s2.run_once()
    assert r3.result == "ok" and client2.bodies[0]["rows"] == []
    assert client2.bodies[0]["consent"]["metrics"] == ["impressions"]
    with eng2.db.transaction() as conn:
        assert outbox.pending_withdrawals(conn) == []
        assert outbox.held_metrics(conn, CREF_A) == {"impressions"}
    eng2.close()


async def test_withdrawal_honours_retry_after_and_holds_every_send(tmp_path):
    eng, ciph, client, s = await _delivered_then_withdrawn(tmp_path, rest(429, "RATE_LIMITED",
                                                                          37))
    (r,) = await s.run_once()
    assert r.status == 429
    assert s.hold_until == eng.clock.now() + timedelta(seconds=37)
    with eng.db.transaction() as conn:
        assert outbox.get_withdrawal(conn, CREF_A).next_attempt_at == consent.format_utc(
            eng.clock.now() + timedelta(seconds=37))
    s.kick(campaigns=[CREF_A])
    eng.clock.advance(seconds=36)
    sent = len(client.bodies)
    assert await s.run_once() == [] and len(client.bodies) == sent  # held
    eng.clock.advance(seconds=1)
    results = await s.run_once()
    assert [x.kind for x in results] == ["withdrawal", "share"]  # withdrawal first
    eng.close()


async def test_refused_withdrawal_retries_hourly_and_alerts_after_three(tmp_path):
    eng, ciph, client, s = await _delivered_then_withdrawn(
        tmp_path, rest(403, "FORBIDDEN"), rest(403, "FORBIDDEN"), rest(400, "BAD_REQUEST"))
    for _ in range(3):
        (r,) = await s.run_once()
        assert r.result == "retry"
        with eng.db.transaction() as conn:
            w = outbox.get_withdrawal(conn, CREF_A)
        assert w.next_attempt_at == consent.format_utc(eng.clock.now() + timedelta(hours=1))
        eng.clock.advance(hours=1)
    assert [a["code"] for a in sharing_alerts(eng.db)] == ["WITHDRAWAL_PENDING"]
    (r,) = await s.run_once()
    assert r.result == "ok" and sharing_alerts(eng.db) == []
    eng.close()


async def test_a_share_waits_for_the_pending_withdrawal(tmp_path):
    eng, ciph, client, s = await _delivered_then_withdrawn(tmp_path, rest(500, None))
    s.kick(campaigns=[CREF_A])
    results = await s.run_once()
    assert [(x.kind, x.result) for x in results] == [("withdrawal", "retry"),
                                                     ("share", "skipped")]
    assert all(b["rows"] == [] for b in client.bodies[1:])  # no row send meanwhile
    eng.close()


async def test_a_newer_withdrawal_narrows_the_pending_one(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks", "reach"])
    s = sharer(eng, ciph, FakeFeedClient())
    s.kick(campaigns=[CREF_A])
    await s.run_once()
    consent.save_consent(eng.db, CREF_A, ["impressions", "clicks"], offered=META_OFFER,
                         now=eng.clock.now())
    tick(eng, ["impressions", "clicks", "reach"])  # reach re-added and confirmed
    consent.save_consent(eng.db, CREF_A, ["reach"], offered=META_OFFER, now=eng.clock.now())
    with eng.db.transaction() as conn:
        w = outbox.get_withdrawal(conn, CREF_A)
    # {impressions, clicks} ∩ {reach} = {}: the first withdrawal (of reach's old history) is
    # not lost by the second one
    assert w.manifest == ()
    eng.close()


# --- shares: every response code ----------------------------------------------------------------

async def _ready(tmp_path, *script, **kw):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks", "cost"])
    client = FakeFeedClient(*script)
    s = sharer(eng, ciph, client, **kw)
    s.kick(accounts=[("meta", META_ACCT)])
    return eng, ciph, client, s


async def test_share_429_holds_then_resends_the_same_part(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, 204, rest(429, "RATE_LIMITED", 20),
                                        max_rows=4)
    (r,) = await s.run_once()
    assert r.result == "retry" and r.rows == 4 and len(client.bodies) == 2
    eng.clock.advance(seconds=20)
    (r,) = await s.run_once()
    assert r.result == "ok"
    assert [len(b["rows"]) for b in client.bodies] == [4, 4, 4, 2]  # part 2 again, then 3
    assert client.bodies[1] == client.bodies[2]
    eng.close()


async def test_share_503_unavailable_retries_in_five_minutes(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(503, "UNAVAILABLE"))
    (r,) = await s.run_once()
    assert r.result == "retry"
    assert s.due_campaigns()[CREF_A] == eng.clock.now() + timedelta(minutes=5)
    eng.clock.advance(minutes=5)
    assert (await s.run_once())[0].result == "ok"
    eng.close()


@pytest.mark.parametrize("error", [rest(500, None), rest(None, "ConnectError"),
                                   rest(403, None), rest(502, "BAD_BODY")])
async def test_share_transient_errors_back_off(tmp_path, error):
    eng, ciph, client, s = await _ready(tmp_path, error, error)
    await s.run_once()
    assert s.due_campaigns()[CREF_A] == eng.clock.now() + timedelta(seconds=10)
    eng.clock.advance(seconds=10)
    await s.run_once()
    assert s.due_campaigns()[CREF_A] == eng.clock.now() + timedelta(seconds=20)
    eng.clock.advance(seconds=20)
    assert (await s.run_once())[0].result == "ok"
    eng.close()


async def test_share_retries_stop_at_the_next_tick(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, *[rest(500, None)] * 200)
    for _ in range(200):
        await s.run_once()
        due = s.due_campaigns()
        if CREF_A not in due:
            break
        eng.clock.set(due[CREF_A])
    assert CREF_A not in s.due_campaigns()
    assert eng.clock.now() <= datetime(2026, 11, 22, 18, 0, tzinfo=UTC)
    eng.close()


async def test_share_403_waits_for_the_next_tick_with_an_alert(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(403, "FORBIDDEN"))
    (r,) = await s.run_once()
    assert r.result == "blocked" and CREF_A not in s.due_campaigns()
    assert [a["code"] for a in sharing_alerts(eng.db)] == ["METRICS_FORBIDDEN"]
    assert await s.run_once() == []  # no retry within the tick
    s.kick(accounts=[("meta", META_ACCT)])  # the next tick
    assert (await s.run_once())[0].result == "ok" and sharing_alerts(eng.db) == []
    with eng.db.transaction() as conn:  # registered: an ordinary 403, not a lapse
        assert outbox.get_state(conn, CREF_A)["lapsed_at"] is None
    eng.close()


# --- a lapsed flight (no longer registered + 403) --------------------------------------

def unregister(eng: Engine, ref: str = CREF_A, registered: int = 0) -> None:
    with eng.db.transaction() as conn:
        conn.execute("UPDATE catalogue SET registered = ? WHERE campaign_ref = ?",
                     (registered, ref))


async def test_lapse_first_403_while_unregistered_stops_row_sends(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(403, "FORBIDDEN"))
    unregister(eng)
    (r,) = await s.run_once()
    assert r.result == "blocked" and len(client.bodies) == 1
    with eng.db.transaction() as conn:
        state = outbox.get_state(conn, CREF_A)
        assert state["lapsed_at"] == "2026-11-22T12:00:00.000Z"
        assert state["blocked"] is None  # one alert for this state: METRICS_LAPSED
        assert outbox.lapsed_since(conn, CREF_A) == state["lapsed_at"]
    (alert,) = sharing_alerts(eng.db)
    assert alert["code"] == "METRICS_LAPSED" and "2026-11-29" in alert["message"]
    (row,) = eng.activity_rows(event="metrics_sent")
    assert row["http_status"] == 403 and row["result"] == "blocked"
    assert json.loads(row["detail"])["lapsed"] is True
    for _ in range(3):  # later ticks: no request at all
        eng.clock.advance(hours=6)
        s.kick(accounts=[("meta", META_ACCT)])
        (r,) = await s.run_once()
        assert r.result == "blocked" and r.code == "LAPSED"
    assert len(client.bodies) == 1
    with eng.db.transaction() as conn:  # the first 403's time is kept
        assert outbox.get_state(conn, CREF_A)["lapsed_at"] == "2026-11-22T12:00:00.000Z"
    eng.close()


async def test_lapse_withdrawals_continue_after_the_lapse(tmp_path):
    eng, ciph, client, s = await _delivered_then_withdrawn(tmp_path)
    # Delivered while registered; now the flight lapses before the withdrawal is sent.
    client.script = [rest(403, "FORBIDDEN")]
    with eng.db.transaction() as conn:
        outbox.mark_lapsed(conn, CREF_A, eng.clock.now())
    unregister(eng)
    s.kick(campaigns=[CREF_A])
    results = await s.run_once()
    assert [(r.kind, r.result) for r in results] == [("withdrawal", "retry"),
                                                       ("share", "blocked")]
    eng.clock.advance(hours=1)
    results = await s.run_once()
    assert [(r.kind, r.result) for r in results] == [("withdrawal", "ok")]
    assert all(b["rows"] == [] for b in client.bodies[1:])  # only withdrawals went out
    eng.close()


async def test_lapse_registered_again_resumes_row_sends(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(403, "FORBIDDEN"))
    unregister(eng)
    await s.run_once()
    unregister(eng, registered=1)  # back in the catalogue
    s.kick(accounts=[("meta", META_ACCT)])
    (r,) = await s.run_once()
    assert r.result == "ok" and len(client.bodies) == 2
    with eng.db.transaction() as conn:
        assert outbox.get_state(conn, CREF_A)["lapsed_at"] is None
    assert sharing_alerts(eng.db) == []
    eng.close()


async def test_lapse_a_stale_lapse_is_not_shown_once_registered_again(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(403, "FORBIDDEN"))
    unregister(eng)
    await s.run_once()
    assert [a["code"] for a in sharing_alerts(eng.db)] == ["METRICS_LAPSED"]
    unregister(eng, registered=1)
    assert sharing_alerts(eng.db) == []  # before any send: the lapse no longer applies
    eng.close()


async def test_share_400_is_not_retried_and_alerts(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(400, "BAD_REQUEST"))
    (r,) = await s.run_once()
    assert r.result == "blocked" and len(client.bodies) == 1
    assert await s.run_once() == []
    (alert,) = sharing_alerts(eng.db)
    assert alert["code"] == "METRICS_REJECTED" and "scripted message" in alert["message"]
    eng.close()


async def test_stale_consent_is_never_retried_until_confirmed_again(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, rest(400, "STALE_CONSENT"))
    (r,) = await s.run_once()
    assert r.code == "STALE_CONSENT" and r.result == "blocked"
    assert [a["code"] for a in sharing_alerts(eng.db)] == ["CONSENT_STALE"]
    s.kick(accounts=[("meta", META_ACCT)])  # later ticks: still blocked, nothing sent
    (r,) = await s.run_once()
    assert r.result == "blocked" and len(client.bodies) == 1
    eng.clock.advance(minutes=1)
    consent.confirm_sharing(eng.db, CREF_A, expected=["impressions", "clicks", "cost"],
                            now=eng.clock.now())  # a new granted_at
    assert sharing_alerts(eng.db) == []
    s.kick(campaigns=[CREF_A])
    (r,) = await s.run_once()
    assert r.result == "ok" and client.bodies[-1]["consent"]["granted_at"] == consent.format_utc(
        eng.clock.now())
    eng.close()


async def test_fatal_answers_go_to_the_feed_client(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, fatal(4401, "UNAUTHORIZED"))
    seen = []
    s._on_fatal = seen.append
    s.kick(campaigns=[CREF_B])  # nothing consented: not due
    (r,) = await s.run_once()
    assert r.status == 401 and r.result == "failed"
    assert [i.code for i in seen] == [4401] and s.due_campaigns() == {}
    eng.close()


async def test_no_feed_key_sends_nothing(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["clicks"])
    s = sharer(eng, ciph, None)
    s.kick(campaigns=[CREF_A])
    (r,) = await s.run_once()
    assert r.result == "skipped"
    eng.close()


# --- activity rows: one per request, never values / ids / names --------------------------

async def test_one_activity_row_per_request_without_values_ids_or_names(tmp_path):
    eng, ciph, client, s = await _ready(tmp_path, 204, rest(503, "UNAVAILABLE"), max_rows=3)
    await s.run_once()
    eng.clock.advance(minutes=5)
    await s.run_once()
    consent.save_consent(eng.db, CREF_A, ["impressions"], offered=META_OFFER,
                         now=eng.clock.now(), activity=eng.activity)
    await s.run_once()
    rows = eng.activity_rows(kind="feed")
    assert [r["event"] for r in rows].count("metrics_sent") + [
        r["event"] for r in rows].count("metrics_withdrawn") == len(client.bodies)
    assert len(rows) == len(client.bodies)
    sent = [r for r in rows if r["event"] == "metrics_sent"]
    assert [r["http_status"] for r in sent][:2] == [204, 503]
    d = json.loads(sent[0]["detail"])
    assert d["metrics"] == ["impressions", "clicks", "cost"] and d["rows"] == 3
    assert d["part"] == 1 and d["parts"] == 4
    assert all(r["http_method"] == "POST" and r["http_path"] == "/v3/metrics" for r in rows)
    assert all(r["campaign_ref"] == CREF_A for r in rows)
    # the scan: no stored value, id or name in any sharing or consent row
    forbidden = {T_ID, U_ID, T_NAME, U_NAME, "mapping name T", "1.5", "1000", "800"}
    forbidden |= {str(10 + d) for d in range(14, 23)}  # the clicks values
    scanned = [r for r in eng.activity_rows() if r["kind"] == "feed"
               or r["event"] in ("metric_consent_changed", "metric_sharing_confirmed")]
    assert scanned
    for r in scanned:
        text = json.dumps({k: r[k] for k in ("summary", "detail", "entity", "account")})
        for word in forbidden:
            assert not re.search(rf"(?<![\w.]){re.escape(word)}(?![\w])", text), (word, text)
    eng.close()


# --- §10: no feed input can trigger a send -----------------------------------------------------

def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    return names


def test_nothing_under_feed_engine_connectors_or_metrics_reaches_sharing():
    for sub in ("feed", "engine", "connectors", "metrics"):
        for path in (ROOT / "agent" / sub).rglob("*.py"):
            assert not any(n == "agent.sharing" or n.startswith("agent.sharing.")
                           for n in _imports(path)), path
            assert "MetricsSharer" not in path.read_text(encoding="utf-8"), path


def test_only_the_runtime_triggers_a_send():
    callers = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "agent").rglob("*.py")
                     if re.search(r"\.kick\(|sharer\.wake\(", p.read_text(encoding="utf-8"))
                     and "sharing" not in p.parts)
    assert callers == ["agent/runtime.py"]
    text = (ROOT / "agent" / "runtime.py").read_text(encoding="utf-8")
    # the triggers: a finished local pull, a local confirm, a local consent change
    assert text.count(".kick(") == 2 and text.count("sharer.wake()") == 1
    rest_text = (ROOT / "agent" / "feed" / "rest.py").read_text(encoding="utf-8")
    assert rest_text.count("/v3/metrics") == 2  # the method and its docstring only


async def test_frames_catalogue_and_heartbeats_make_nothing_due(tmp_path):
    eng, ciph = await mapped(tmp_path)
    tick(eng, ["impressions", "clicks"])
    s = sharer(eng, ciph, client := FakeFeedClient())
    hostile = {"metrics": ["cost"], "share_metrics": True, "send_metrics": CREF_A,
               "consent": {"metrics": ["cost"]}, "rows": [], "request": "metrics"}
    now = eng.clock.now()
    for n, kind in enumerate(("window_open", "event", "window_extend"), start=1):
        data = {"type": kind, "event_id": n, "campaign_ref": CREF_A, "spot_ref": SPOT_1,
                "channel": "Pro TV", "detected_at": consent.format_utc(now), **hostile}
        if kind != "event":
            data.update(window_id=wid(1), ends_at=consent.format_utc(now + timedelta(minutes=5)))
        await eng.intake.handle(parse_frame(data, now=now))
    await eng.tick()
    assert s.due_campaigns() == {} and await s.run_once() == [] and client.bodies == []
    eng.close()


# --- migration 7 + the sender task ----------------------------------------------------------

def test_migration_7_keeps_consent_rows_and_the_log(tmp_path):
    from agent.db import Database
    from agent.db.schema import MIGRATIONS

    path = tmp_path / "connector.db"
    t0 = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    with Database(path, migrations=MIGRATIONS[:6]) as v6:
        with v6.transaction() as c:
            c.execute("INSERT INTO metric_consent (campaign_ref, metrics, granted_at, "
                      "reconfirm_required, updated_at) VALUES (?, '[\"clicks\"]', ?, 1, ?)",
                      (CREF_A, consent.format_utc(t0), consent.format_utc(t0)))
            c.execute("INSERT INTO metric_consent_log (ts, campaign_ref, change, operator, "
                      "before, after, granted_at) VALUES (?, ?, 'grant', 'admin', '[]', "
                      "'[\"clicks\"]', ?)", (consent.format_utc(t0), CREF_A,
                                             consent.format_utc(t0)))
        log_before = [tuple(r) for r in v6.query("SELECT * FROM metric_consent_log")]
    with Database(path, migrations=MIGRATIONS[:7]) as v7:
        assert v7.schema_version() == 7
        c = consent.get_consent(v7, CREF_A)
        assert c.metrics == ("clicks",) and c.confirmed_metrics is None and c.effective == ()
        assert c.reconfirm_required  # every Stage-3 tick set needs one confirm
        assert [tuple(r) for r in v7.query("SELECT * FROM metric_consent_log")] == log_before
        consent.confirm_sharing(v7, CREF_A, expected=["clicks"], now=t0 + timedelta(hours=1))
        assert consent.get_consent(v7, CREF_A).effective == ("clicks",)
        import sqlite3
        for sql in ("UPDATE metric_consent_log SET operator = 'x'",
                    "DELETE FROM metric_consent_log"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"), \
                    v7.transaction() as conn:
                conn.execute(sql)
        with pytest.raises(sqlite3.IntegrityError), v7.transaction() as conn:
            conn.execute("INSERT INTO metric_share_state (campaign_ref, blocked) VALUES "
                         "('x', 'NOPE')")


def test_migration_8_adds_lapsed_at_and_keeps_share_state(tmp_path):
    from agent.db import Database
    from agent.db.schema import LATEST_VERSION, MIGRATIONS

    path = tmp_path / "connector.db"
    with Database(path, migrations=MIGRATIONS[:7]) as v7:
        with v7.transaction() as c:
            c.execute("INSERT INTO metric_share_state (campaign_ref, last_status, blocked) "
                      "VALUES (?, 403, 'FORBIDDEN')", (CREF_A,))
    with Database(path) as v8:
        assert v8.schema_version() == LATEST_VERSION == 8
        with v8.transaction() as conn:
            state = outbox.get_state(conn, CREF_A)
        assert state["last_status"] == 403 and state["blocked"] == "FORBIDDEN"
        assert state["lapsed_at"] is None


async def test_the_sender_task_runs_kicks_and_stops(tmp_path):
    import asyncio

    eng, ciph = await mapped(tmp_path)
    tick(eng, ["clicks"])
    client = FakeFeedClient()
    s = sharer(eng, ciph, client)
    stop = asyncio.Event()
    task = asyncio.create_task(s.run(stop))
    await asyncio.sleep(0)
    s.kick(campaigns=[CREF_A])
    for _ in range(200):
        if client.bodies:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert client.bodies and client.closed >= 1
    eng.close()
