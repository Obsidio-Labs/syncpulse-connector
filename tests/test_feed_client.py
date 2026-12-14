"""Feed client against the loopback fake feed (tests/fake_feed.py).

Real sockets on 127.0.0.1 only (WebSocket + HTTP through uvicorn), a real ``connector.db``,
the real intake/executor/closer, fake connectors and a fake engine clock. Client timings are
shrunk (FAST) so reconnects, silence and REST polling happen in tens of milliseconds.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

import pytest

from agent.db.database import META_FEED_CURSOR
from agent.feed.catalogue import CatalogueStore
from agent.feed.client import FeedClient, FeedTimings, backoff_delay
from agent.feed.health import FatalFeedError, FeedHealth, FeedMode
from agent.feed.rest import USER_AGENT, FeedRestClient, RestPoller, rest_truncated
from agent.feed.sink import FeedSink
from tests.engine_support import T0, Engine
from tests.fake_feed import CREF, CREF_2, KEY, FakeFeed, campaign, event, wid, window

FAST = FeedTimings(
    agent_heartbeat_s=0.2, silence_s=0.6, rest_poll_s=0.1, rest_after_failures=2,
    backoff_base_s=0.01, backoff_cap_s=0.05, jitter_s=0.0, rate_limited_min_s=0.5,
    open_timeout_s=2.0, hello_timeout_s=0.5, stable_after_s=30.0, close_timeout_s=0.5,
    watchdog_tick_s=0.05,
)
G = "google_ads"


async def until(cond: Callable[[], bool], timeout: float = 5.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or cond}")
        await asyncio.sleep(0.01)


D8 = [("enable", "T1"), ("pause", "U1")]


@dataclass
class Rig:
    eng: Engine
    feed: FakeFeed
    health: FeedHealth
    sink: FeedSink
    rest: FeedRestClient
    client: FeedClient
    stop: asyncio.Event
    task: asyncio.Task | None = None

    def start(self) -> asyncio.Task:
        self.task = asyncio.create_task(self.client.run(self.stop))
        return self.task

    async def halt(self) -> None:
        self.stop.set()
        if self.task is not None:
            await asyncio.wait_for(asyncio.gather(self.task, return_exceptions=True), 5)

    async def acted(self, ops: int = 2) -> None:
        """The hand-off runs the executor after the intake commit: wait for its calls."""
        await until(lambda: len(self.eng.world.ops()) >= ops, what=f"{ops} platform calls")

    def cursor(self) -> int:
        return int(self.eng.db.get_meta(META_FEED_CURSOR) or 0)

    def frame_ids(self) -> list[int]:
        return [r["event_id"] for r in self.eng.db.query(
            "SELECT event_id FROM feed_frames ORDER BY event_id")]

    def subscribes(self) -> list[object]:
        return [s.since for s in self.feed.sessions if s.since is not ...]


async def make_rig(tmp_path, *, key: str = KEY, map_campaign: bool = True,
                   timings: FeedTimings = FAST, feed: FakeFeed | None = None) -> Rig:
    eng = Engine(tmp_path / "connector.db")
    if map_campaign:
        await eng.map(CREF, G, triggered=["T1"], untriggered=["U1"])
        eng.world.calls.clear()
    feed = feed or FakeFeed(now=eng.clock.now)
    feed.now = eng.clock.now
    await feed.start()
    health = FeedHealth(eng.clock, eng.db)
    sink = FeedSink(eng.intake, CatalogueStore(eng.db, eng.clock), health, eng.clock)
    rest = FeedRestClient(feed.base_url, key, eng.clock)
    client = FeedClient(ws_url=feed.ws_url, api_key=key, rest=rest, sink=sink, clock=eng.clock,
                        agent_version="2.0.0-test", timings=timings, rand=lambda: 0.0)
    return Rig(eng, feed, health, sink, rest, client, asyncio.Event())


@pytest.fixture
async def rig(tmp_path):
    r = await make_rig(tmp_path)
    yield r
    await r.halt()
    await r.feed.stop()
    await r.rest.aclose()
    r.eng.close()


def opened(n: int, eid: int, *, minutes: float = 10, detected=None, **kw):
    detected = detected or T0
    return window("window_open", eid, n, detected, detected + timedelta(minutes=minutes), **kw)


def extended(n: int, eid: int, *, detected, minutes: float = 10, **kw):
    return window("window_extend", eid, n, detected, detected + timedelta(minutes=minutes), **kw)


# --- handshake, subscribe, heartbeat (§2, §3, §4.2) -----------------------------------


async def test_handshake_headers_subscribe_first_with_cursor_then_heartbeats(rig: Rig) -> None:
    with rig.eng.db.transaction() as conn:
        rig.eng.db.set_meta(conn, META_FEED_CURSOR, 41)
    rig.start()
    await until(lambda: rig.feed.sessions and len(rig.feed.sessions[0].client_frames) >= 2)
    req = rig.feed.ws_requests()[0]
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    assert req["headers"]["obsidio-feed-protocol"] == "3.1"
    assert req["headers"]["user-agent"] == USER_AGENT
    assert USER_AGENT.startswith("obsidio-sync-connector/")
    assert KEY not in req["query"] and KEY not in req["path"]  # never in a query string
    frames = rig.feed.sessions[0].client_frames
    assert frames[0] == {"type": "subscribe", "since": 41}  # first, exactly two keys
    hb = frames[1]
    assert set(hb) == {"type", "agent_version", "uptime_s", "feed_lag_s"}
    assert hb["type"] == "agent_heartbeat" and hb["agent_version"] == "2.0.0-test"
    assert isinstance(hb["uptime_s"], int) and hb["feed_lag_s"] is None
    await until(lambda: len(rig.feed.sessions[0].client_frames) >= 4, what="periodic heartbeat")
    assert {f["type"] for f in frames[1:]} == {"agent_heartbeat"}  # nothing else, ever
    assert rig.health.mode is FeedMode.CONNECTED


async def test_fresh_install_subscribes_since_zero(rig: Rig) -> None:
    rig.start()
    await until(lambda: rig.subscribes())
    assert rig.subscribes() == [0]


async def test_frames_reach_the_engine_and_feed_lag_is_reported(rig: Rig) -> None:
    rig.feed.push(event(1, T0 - timedelta(seconds=2)), opened(1, 2))
    rig.start()
    await until(lambda: rig.cursor() == 2, what="frames processed")
    await rig.acted()
    assert rig.eng.window(1)["state"] == "open"
    assert rig.eng.world.ops() == D8  # pause-gate order
    s = rig.feed.sessions[0]
    await until(lambda: any(f.get("feed_lag_s") == 2.0 for f in s.client_frames),
                what="lag in a heartbeat")
    assert rig.health.feed_lag_s == 2.0


# --- delivery: reconnect, cursor, dedupe (§7.1) -------------------------------------------


async def test_reconnect_resumes_from_the_cursor_with_no_loss_or_duplicate(rig: Rig) -> None:
    rig.feed.push(event(1, T0), opened(1, 2), event(3, T0))
    rig.start()
    await until(lambda: rig.cursor() == 3)
    await rig.acted()
    rig.feed.drop(1001)  # server restarting
    rig.feed.push(event(4, T0), extended(1, 5, detected=T0 + timedelta(minutes=1)))
    await until(lambda: rig.cursor() == 5, what="resumed delivery")
    assert rig.subscribes() == [0, 3]
    assert rig.frame_ids() == [1, 2, 3, 4, 5]
    assert rig.eng.window(1)["ends_at"] == "2026-11-17T12:11:00.000Z"
    assert rig.eng.world.ops() == D8  # extend: no new call


async def test_at_least_once_redelivery_is_deduped(rig: Rig) -> None:
    rig.feed.push(event(1, T0), opened(1, 2))
    rig.feed.replay_from_zero = True
    rig.start()
    await until(lambda: rig.cursor() == 2)
    await rig.acted()
    rig.feed.drop(1000)
    await until(lambda: len(rig.subscribes()) == 2 and rig.health.mode is FeedMode.CONNECTED)
    rig.feed.push(event(3, T0))
    await until(lambda: rig.cursor() == 3)
    assert rig.frame_ids() == [1, 2, 3]
    assert rig.eng.world.ops() == D8  # the open acted once


async def test_intake_failure_closes_and_the_frame_is_redelivered_not_skipped(
    rig: Rig, monkeypatch
) -> None:
    real = rig.eng.intake.process
    failed = []

    def flaky(frame):
        if frame.event_id == 2 and not failed:
            failed.append(2)
            raise RuntimeError("database is locked")
        return real(frame)

    monkeypatch.setattr(rig.eng.intake, "process", flaky)
    rig.feed.push(event(1, T0), opened(1, 2), event(3, T0))
    rig.start()
    await until(lambda: rig.cursor() == 3, what="redelivery after the failure")
    assert failed == [2]
    assert rig.frame_ids() == [1, 2, 3]
    assert rig.subscribes() == [0, 1]  # resumed from the durable cursor, frame 2 again
    assert rig.eng.window(1)["state"] == "open"


async def test_unknown_and_invalid_frames_are_dropped_and_the_stream_continues(rig: Rig) -> None:
    rig.feed.push(
        {"type": "enable", "event_id": 1, "campaign_ref": CREF},  # §10 item 1: no verbs
        {**opened(1, 2), "ends_at": "2026-11-17T12:10:00+00:00"},  # offset, not Z
        event(3, T0),
    )
    rig.start()
    await until(lambda: rig.cursor() == 3)
    assert rig.frame_ids() == [3] and rig.eng.window(1) is None
    assert rig.eng.world.calls == []


# --- catalogue (§5.1, §8.6) ---------------------------------------------------------------


async def test_catalogue_full_snapshot_replace_and_removed_ref_flagged(rig: Rig) -> None:
    rig.feed.set_catalogue([campaign(CREF), campaign(CREF_2, "Other")], version=5)
    rig.start()
    await until(lambda: CatalogueStore(rig.eng.db, rig.eng.clock).version() == 5)
    rig.feed.set_catalogue([campaign(CREF_2, "Other renamed")], version=6)
    store = CatalogueStore(rig.eng.db, rig.eng.clock)
    await until(lambda: store.version() == 6, what="catalogue re-sent on change")
    rows = {c["campaign_ref"]: c for c in store.campaigns()}
    assert rows[CREF]["registered"] is False and rows[CREF]["mapped"] is True
    assert rows[CREF_2]["campaign_name"] == "Other renamed" and rows[CREF_2]["registered"]
    snap = rig.health.snapshot()
    assert snap["no_longer_registered"] == [CREF]
    assert "NO_LONGER_REGISTERED" in {a["code"] for a in snap["alerts"]}
    # Display only: the mapping is kept and nothing was switched.
    assert rig.eng.mappings.binding(CREF, G) is not None
    assert rig.eng.world.calls == []


# --- gap warning (§7.1) --------------------------------------------------------------


async def test_ws_replay_truncated_raises_a_persistent_gap_warning(rig: Rig) -> None:
    with rig.eng.db.transaction() as conn:
        rig.eng.db.set_meta(conn, META_FEED_CURSOR, 5)
    rig.feed.oldest_retained = 20
    rig.feed.push(event(20, T0), event(21, T0))
    rig.start()
    await until(lambda: rig.cursor() == 21)
    gap = rig.health.gap()
    assert gap["transport"] == "ws" and gap["exact"] is True
    assert (gap["requested_since"], gap["oldest_event_id"]) == (5, 20)
    assert "REPLAY_GAP" in {a["code"] for a in rig.health.snapshot()["alerts"]}
    # Persistent: a new FeedHealth on the same DB (a restart) still shows it until acked.
    again = FeedHealth(rig.eng.clock, rig.eng.db)
    assert again.gap() == gap
    again.acknowledge_gap()
    assert rig.health.gap() is None


async def test_since_zero_is_never_a_gap(rig: Rig) -> None:
    rig.feed.oldest_retained = 20
    rig.feed.push(event(20, T0))
    rig.start()
    await until(lambda: rig.cursor() == 20)
    assert rig.health.gap() is None
    rig.sink.gap(transport="ws", requested_since=0, oldest_event_id=20, exact=True)
    rig.sink.gap(transport="ws", requested_since=None, oldest_event_id=20, exact=True)
    assert rig.health.gap() is None
    assert not rest_truncated(0, 20)


def test_rest_truncation_rule() -> None:
    assert rest_truncated(5, 20)  # since > 0 and since < oldest
    assert not rest_truncated(20, 20)
    assert not rest_truncated(25, 20)
    assert not rest_truncated(0, 20)  # first sync
    assert not rest_truncated(5, None)  # no retained frames


# --- liveness (§7.2) ----------------------------------------------------------------------


async def test_silence_reconnects_and_never_changes_platform_state(rig: Rig) -> None:
    rig.feed.push(opened(1, 1))
    rig.feed.ws_script.extend(["normal", "silent"])
    rig.start()
    await until(lambda: rig.cursor() == 1)
    await rig.acted()
    calls = list(rig.eng.world.calls)
    rig.feed.drop(1001)
    await until(lambda: len(rig.feed.ws_requests()) >= 3, timeout=5, what="silence reconnect")
    assert rig.health.last_disconnect is not None
    assert any(s.since == 1 for s in rig.feed.sessions[1:])
    assert rig.eng.world.calls == calls  # silence changed nothing


# --- close codes (§4.4) -------------------------------------------------------------------


@pytest.mark.parametrize("code", [4401, 4403, 4426])
async def test_fatal_close_codes_stop_until_the_operator_acts(tmp_path, code) -> None:
    key = KEY if code != 4401 else "obs_feed_" + "x" * 43
    r = await make_rig(tmp_path, key=key)
    try:
        if code != 4401:
            r.feed.ws_default = f"close:{code}"
        task = r.start()
        with pytest.raises(FatalFeedError) as info:
            await asyncio.wait_for(task, 5)
        assert info.value.info.code == code and info.value.info.transport == "ws"
        if code in (4403, 4426):
            assert info.value.info.error_code in ("KEY_REVOKED", "UNSUPPORTED_PROTOCOL")
        assert r.health.mode is FeedMode.FATAL
        assert f"FEED_FATAL_{code}" in {a["code"] for a in r.health.snapshot()["alerts"]}
        n = len(r.feed.requests)
        await asyncio.sleep(0.2)
        assert len(r.feed.requests) == n == 1  # no reconnect, no REST
        assert r.eng.world.calls == []
    finally:
        await r.feed.stop()
        await r.rest.aclose()
        r.eng.close()


async def test_4409_reconnects_and_is_surfaced_when_repeated(rig: Rig) -> None:
    rig.feed.ws_script.extend(["close-after-hello:4409", "close-after-hello:4409"])
    rig.start()
    await until(lambda: rig.health.mode is FeedMode.CONNECTED and len(rig.feed.ws_requests()) == 3)
    assert rig.health.superseded_repeatedly()
    assert "KEY_IN_USE" in {a["code"] for a in rig.health.snapshot()["alerts"]}
    assert not rig.task.done()


async def test_4429_backs_off_at_least_the_rate_limit_minimum(rig: Rig) -> None:
    rig.feed.ws_script.append("close:4429")
    rig.start()
    await until(lambda: len(rig.feed.ws_requests()) == 2, timeout=5)
    first, second = rig.feed.ws_requests()[:2]
    assert second["at"] - first["at"] >= FAST.rate_limited_min_s - 0.05


async def test_4400_is_logged_as_a_bug_and_reconnects(rig: Rig, caplog) -> None:
    rig.feed.ws_script.append("close-after-hello:4400")
    with caplog.at_level(logging.ERROR, logger="agent.feed.client"):
        rig.start()
        await until(lambda: len(rig.feed.ws_requests()) == 2)
    assert any("4400" in r.message and "bug" in r.message for r in caplog.records)


@pytest.mark.parametrize("code", [1000, 1001, 4408])
async def test_normal_and_heartbeat_closes_reconnect(rig: Rig, code) -> None:
    rig.feed.ws_script.append(f"close-after-hello:{code}")
    rig.start()
    await until(lambda: len(rig.feed.ws_requests()) == 2 and rig.health.mode is FeedMode.CONNECTED)
    assert rig.health.last_disconnect["code"] == code
    assert not rig.task.done()


def test_backoff_is_min_60_2_pow_n_plus_jitter() -> None:
    t = FeedTimings()
    assert [backoff_delay(n, t, lambda: 0.0) for n in range(8)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert backoff_delay(0, t, lambda: 0.999) == pytest.approx(1.999)
    assert backoff_delay(100, t, lambda: 0.5) == 60.5


# --- REST fallback (§4.3, §7.1) -----------------------------------------------------------


async def test_rest_fallback_after_two_failed_connects_then_back_to_ws(rig: Rig) -> None:
    rig.feed.ws_default = "refuse"  # e.g. a proxy blocking WebSockets
    rig.feed.push(event(1, T0), opened(1, 2))
    rig.start()
    await until(lambda: rig.cursor() == 2, what="frames by REST")
    assert len(rig.feed.ws_requests()) >= 2  # REST only after the second failure
    await rig.acted()
    assert rig.health.mode is FeedMode.REST_ONLY
    assert "REST_ONLY" in {a["code"] for a in rig.health.snapshot()["alerts"]}
    assert rig.eng.world.ops() == D8
    await until(lambda: rig.feed.rest_heartbeats and rig.feed.http_requests("/v3/catalogue"))
    hb = rig.feed.rest_heartbeats[0]
    assert set(hb) == {"agent_version", "uptime_s", "feed_lag_s"}
    assert rig.health.last_heartbeat_transport == "rest"  # the page's heartbeat body counts
    for req in rig.feed.http_requests():
        assert req["headers"]["user-agent"] == USER_AGENT
        assert req["headers"]["authorization"] == f"Bearer {KEY}"
        assert req["headers"]["obsidio-feed-protocol"] == "3.1"
        assert KEY not in req["query"]
    # The WebSocket works again: REST stops before the subscribe, no frame is lost or redone.
    rig.feed.ws_default = "normal"
    rig.feed.push(event(3, T0))
    await until(lambda: rig.health.mode is FeedMode.CONNECTED, what="back on WS")
    rest_count = len(rig.feed.http_requests())
    await until(lambda: rig.cursor() == 3)
    assert rig.subscribes()[0] in (2, 3)
    await asyncio.sleep(0.3)
    assert len(rig.feed.http_requests()) == rest_count  # no REST while WS delivers
    assert rig.frame_ids() == [1, 2, 3]
    assert not rig.client.rest_active


async def test_rest_truncation_sets_a_conservative_gap(rig: Rig) -> None:
    with rig.eng.db.transaction() as conn:
        rig.eng.db.set_meta(conn, META_FEED_CURSOR, 5)
    rig.feed.ws_default = "refuse"
    rig.feed.oldest_retained = 20
    rig.feed.push(event(20, T0))
    rig.start()
    await until(lambda: rig.cursor() == 20)
    gap = rig.health.gap()
    assert gap["transport"] == "rest" and gap["exact"] is False
    assert (gap["requested_since"], gap["oldest_event_id"]) == (5, 20)


async def test_rest_pages_until_has_more_is_false(rig: Rig) -> None:
    rig.feed.ws_default = "refuse"
    rig.feed.push(*[event(i, T0) for i in range(1, 1201)])
    rig.start()
    await until(lambda: rig.cursor() == 1200, timeout=15)
    queries = [r["query"] for r in rig.feed.http_requests("/v3/events")]
    assert "since=0&limit=500" in queries and "since=500&limit=500" in queries
    assert len(rig.frame_ids()) == 1200


async def test_rest_401_from_the_feed_is_fatal(tmp_path) -> None:
    r = await make_rig(tmp_path, key="obs_feed_" + "x" * 43)
    try:
        r.feed.ws_default = "refuse"
        task = r.start()
        with pytest.raises(FatalFeedError) as info:
            await asyncio.wait_for(task, 5)
        assert (info.value.info.code, info.value.info.transport) == (4401, "rest")
        assert info.value.info.error_code == "UNAUTHORIZED"
        assert r.health.mode is FeedMode.FATAL
    finally:
        await r.feed.stop()
        await r.rest.aclose()
        r.eng.close()


async def test_rest_403_html_from_a_proxy_is_not_fatal(rig: Rig) -> None:
    rig.feed.ws_default = "refuse"
    rig.feed.rest_override = (403, "<html>Attention Required</html>", "text/html")
    rig.start()
    await until(lambda: len(rig.feed.http_requests()) >= 3, what="REST retried")
    assert not rig.task.done() and rig.health.fatal is None
    rig.feed.rest_override = None
    rig.feed.push(event(1, T0))
    await until(lambda: rig.cursor() == 1)


async def test_rest_429_honours_retry_after(rig: Rig) -> None:
    rig.feed.rest_override = (429, {"error": "RATE_LIMITED", "message": "slow"}, "json")
    poller = RestPoller(rig.rest, rig.sink, agent_version="t", uptime_s=lambda: 1,
                        interval_s=0.1)
    assert await poller.poll_once() == 1.0  # Retry-After: 1 > interval


# --- health (§6, §7.2, §8.5) --------------------------------------------------------------


async def test_heartbeat_capture_health_skew_and_the_five_minute_alert(tmp_path) -> None:
    feed = FakeFeed(heartbeat_interval_s=0.1, server_time_offset_s=45)
    r = await make_rig(tmp_path, feed=feed)
    try:
        r.start()
        await until(lambda: r.health.last_heartbeat_at is not None)
        snap = r.health.snapshot()
        assert snap["capture"]["detector"]["status"] == "ok"
        assert snap["capture_problems"] == ["Antena 1: missing"]
        assert snap["clock_skew_s"] == pytest.approx(45, abs=1)
        codes = {a["code"] for a in snap["alerts"]}
        assert "CLOCK_SKEW" in codes and "NO_FEED_HEARTBEAT" not in codes
        assert r.eng.world.calls == []  # heartbeat content never changes platform state
        # Silence for 5 min (the engine clock) raises the alert; the next heartbeat clears it.
        await r.halt()
        r.eng.clock.advance(minutes=5)
        assert r.health.heartbeat_alert()
        assert "NO_FEED_HEARTBEAT" in {a["code"] for a in r.health.snapshot()["alerts"]}
        hb_age = r.health.snapshot()["heartbeat_age_s"]
        assert hb_age >= 300
    finally:
        await r.feed.stop()
        await r.rest.aclose()
        r.eng.close()


# --- the feed going away mid-window (§8.2, §8.5) ------------------------------------------


async def test_feed_killed_mid_window_restore_on_time_then_resume(rig: Rig) -> None:
    rig.feed.push(opened(1, 1, minutes=10))
    rig.start()
    await until(lambda: rig.cursor() == 1)
    await rig.acted()
    assert rig.eng.world.get(G, "T1") == "active" and rig.eng.world.get(G, "U1") == "paused"
    port = rig.feed.port
    await rig.feed.stop()  # the feed process dies
    await until(lambda: rig.health.failed_connects >= 2 and rig.client.rest_active,
                what="WS failing, REST failing too")
    # The local closer restores at ends_at with no feed at all (§8.2).
    rig.eng.clock.set(T0 + timedelta(minutes=10))
    await rig.eng.tick()
    assert rig.eng.world.get(G, "T1") == "paused" and rig.eng.world.get(G, "U1") == "active"
    assert rig.eng.window(1)["state"] == "closed"
    # The feed comes back on the same port; the client resumes from the cursor.
    rig.feed.push(event(2, T0 + timedelta(minutes=10)))
    await rig.feed.start(port)
    await until(lambda: rig.cursor() == 2 and rig.health.mode is FeedMode.CONNECTED)
    assert rig.subscribes()[-1] in (1, 2)
    assert rig.frame_ids() == [1, 2]


async def test_stop_closes_cleanly(rig: Rig) -> None:
    rig.start()
    await until(lambda: rig.health.mode is FeedMode.CONNECTED)
    await rig.halt()
    assert rig.task.done() and rig.task.exception() is None
    assert rig.health.mode is FeedMode.STOPPED
    await until(lambda: not rig.feed.live())


async def test_wid_helper_matches_engine_support() -> None:
    from tests.engine_support import wid as engine_wid

    assert wid(3) == engine_wid(3)


async def test_proxy_html_403_on_rest_is_recorded_as_unreachable(rig: Rig) -> None:
    rig.feed.ws_default = "refuse"
    rig.feed.rest_override = (403, "<html>blocked by proxy</html>", "text/html")
    rig.start()
    await until(lambda: rig.health.last_failure is not None
                and rig.health.last_failure["transport"] == "rest", what="REST failure")
    assert "text/html" in rig.health.last_failure["reason"]
    assert rig.health.last_contact_at is None  # a proxy page is not the feed answering
    assert rig.health.fatal is None  # and never fatal
    rig.feed.rest_override = None
    await until(lambda: rig.health.last_contact_at is not None, what="REST contact")
