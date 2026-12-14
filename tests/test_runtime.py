"""The connector runtime wired by AgentController, against the loopback fake feed.

Real store, real ``connector.db``, real engine and feed client (fast timings), fake platform
connectors behind the real registry, wall-clock windows of a second or two.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from pathlib import Path

import pytest

import agent.runtime as runtime_mod
from agent.config import load_settings
from agent.feed.health import FeedMode
from agent.runtime import AgentController, parse_id_list
from tests.engine_support import World
from tests.fake_feed import CREF, KEY, FakeFeed
from tests.ui_support import FAST, extend_frame, fake_registry_factory, now, open_frame

META_ACCT = "101000000000001"


async def until(cond, timeout: float = 10.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or cond}")
        await asyncio.sleep(0.02)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))
    for var in ("OBSIDIO_FEED_API_KEY", "OBSIDIO_DRY_RUN"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.fixture
async def feed(monkeypatch):
    f = FakeFeed()
    await f.start()
    monkeypatch.setenv("OBSIDIO_FEED_URL", f.base_url)
    yield f
    await f.stop()


def _world() -> World:
    w = World()
    w.add("meta", "33333", "paused", account=META_ACCT)
    w.add("meta", "44444", "active", account=META_ACCT)
    return w


async def _controller(world: World, *, dry_run: bool = False,
                      monkeypatch=None) -> AgentController:
    if monkeypatch is not None:
        monkeypatch.setenv("OBSIDIO_DRY_RUN", "true" if dry_run else "false")
    c = AgentController(load_settings(strict=False), registry_factory=fake_registry_factory(world),
                        feed_timings=FAST)
    c.save_api_key(KEY)
    return c


async def _map(c: AgentController) -> None:
    slot = c.create_auth_slot("meta", "BM")
    c.save_auth_slot(slot, {"access_token": "tok"})
    await until(lambda: any(x["campaign_ref"] == CREF for x in c.campaigns()), what="catalogue")
    token, plan = await c.plan_mapping(CREF, "meta", auth_slot_id=slot, account_id=META_ACCT,
                                       triggered="33333", untriggered="44444")
    assert plan.ok, plan.errors
    _, result = await c.apply_mapping(token)
    assert result.applied


def test_parse_id_list_accepts_commas_and_whitespace() -> None:
    assert parse_id_list(" 1, 2,,3\n4 ") == ["1", "2", "3", "4"]
    assert parse_id_list("") == [] and parse_id_list(None) == []


async def test_start_order_closer_then_reassert_then_feed(env, feed, monkeypatch) -> None:
    seen: dict = {}
    real = runtime_mod.restart_reassert

    async def spy(executor):
        seen["sessions_at_reassert"] = len(feed.sessions)
        await asyncio.sleep(0.3)
        seen["sessions_after_sleep"] = len(feed.sessions)
        return await real(executor)

    monkeypatch.setattr(runtime_mod, "restart_reassert", spy)
    c = await _controller(_world(), monkeypatch=monkeypatch)
    assert await c.start_runtime()
    assert await c.start_runtime()  # idempotent
    names = [t.get_name() for t in c._rt.tasks]
    assert names == ["closer", "runtime-main", "activity-flush", "metrics", "sharing"]
    await until(lambda: c.health.mode is FeedMode.CONNECTED, what="connected")
    assert seen == {"sessions_at_reassert": 0, "sessions_after_sleep": 0}
    assert c._rt.reassert_done and c._rt.restart_report is not None
    await c.stop_runtime()
    assert c.db is None and not c.runtime_running()


async def test_window_open_extend_end_through_the_runtime(env, feed, monkeypatch) -> None:
    world = _world()
    c = await _controller(world, monkeypatch=monkeypatch)
    await c.start_runtime()
    await _map(c)
    world.calls.clear()
    feed.push(open_frame(1, 1, seconds=1.0, campaign_ref=CREF))
    await until(lambda: world.status[("meta", META_ACCT, "33333")] == "active", what="enable")
    await until(lambda: world.status[("meta", META_ACCT, "44444")] == "paused", what="pause")
    assert [op for _, _, op in world.calls if op != "get_state"][:2] == ["enable", "pause"]
    feed.push(extend_frame(2, 1, seconds=1.5, campaign_ref=CREF))
    await until(lambda: c.dashboard_snapshot()["open_windows"] and
                c.dashboard_snapshot()["open_windows"][0]["ends_at"] > open_frame(
                    9, 9, seconds=1.2, campaign_ref=CREF)["ends_at"], what="extended")
    await until(lambda: world.status[("meta", META_ACCT, "33333")] == "paused", timeout=5,
                what="restore")
    assert world.status[("meta", META_ACCT, "44444")] == "active"
    phases = [(e["kind"], e["phase"]) for e in c.recent_window_events()]
    assert ("window", "opened") in phases and ("window", "extended") in phases
    assert ("window", "closed") in phases and ("action", "restore") in phases
    await c.stop_runtime()


async def test_fatal_close_stops_the_feed_but_restores_still_happen(env, feed,
                                                                    monkeypatch) -> None:
    world = _world()
    c = await _controller(world, monkeypatch=monkeypatch)
    await c.start_runtime()
    await _map(c)
    feed.push(open_frame(1, 1, seconds=1.5, campaign_ref=CREF))
    await until(lambda: world.status[("meta", META_ACCT, "33333")] == "active", what="enable")
    feed.ws_default = "close:4401"
    feed.drop()
    await until(lambda: c.fatal_auth is not None, what="fatal")
    assert c.fatal_auth.code == 4401 and c.fatal_auth.recoverable
    assert c.feed_state()["label"] == "Stopped: action needed"
    connects = len(feed.ws_requests())
    await until(lambda: world.status[("meta", META_ACCT, "33333")] == "paused", timeout=5,
                what="restore with the feed stopped")
    assert len(feed.ws_requests()) == connects  # no reconnect after a fatal close
    feed.ws_default = "normal"
    check = await c.repaste_api_key(KEY)
    assert check.result == "ok"
    await until(lambda: c.health.mode is FeedMode.CONNECTED, what="reconnect")
    assert c.fatal_auth is None
    await c.stop_runtime()


async def test_restart_across_processes_reasserts_and_restores_on_time(env, feed,
                                                                       monkeypatch) -> None:
    world = _world()
    c1 = await _controller(world, monkeypatch=monkeypatch)
    await c1.start_runtime()
    await _map(c1)
    feed.push(open_frame(1, 1, seconds=2.0, campaign_ref=CREF))
    await until(lambda: world.status[("meta", META_ACCT, "44444")] == "paused", what="open")
    # Simulate a crash: kill the runtime tasks without a clean stop, then drop the object.
    for t in c1._rt.tasks:
        t.cancel()
    await asyncio.gather(*c1._rt.tasks, return_exceptions=True)
    c1._rt.db.close()
    world.status[("meta", META_ACCT, "44444")] = "active"  # someone flipped it meanwhile
    c2 = await _controller(world, monkeypatch=monkeypatch)
    await c2.start_runtime()
    await until(lambda: c2._rt.reassert_done, what="re-assert")
    assert c2._rt.restart_report.open_windows  # the window survived the "crash"
    await until(lambda: world.status[("meta", META_ACCT, "44444")] == "paused",
                what="windowed state re-asserted")
    await until(lambda: world.status[("meta", META_ACCT, "33333")] == "paused"
                and world.status[("meta", META_ACCT, "44444")] == "active", timeout=5,
                what="restore after restart")
    assert feed.sessions[-1].since == 1  # resubscribed from the durable cursor
    await c2.stop_runtime()


async def test_dry_run_makes_no_mutation(env, feed, monkeypatch) -> None:
    world = _world()
    c = await _controller(world, dry_run=True, monkeypatch=monkeypatch)
    assert c.settings.dry_run
    await c.start_runtime()
    await _map(c)
    feed.push(open_frame(1, 1, seconds=0.8, campaign_ref=CREF))
    await until(lambda: any(e["phase"] == "closed" for e in c.recent_window_events()),
                timeout=5, what="close")
    assert world.mutations == []
    assert any(e.get("simulated") for e in c.recent_window_events())
    await c.stop_runtime()


async def test_wizard_key_check_results(env, feed, monkeypatch) -> None:
    c = AgentController(load_settings(strict=False))
    assert (await c.validate_api_key("nope")).result == "bad_format"
    assert (await c.validate_api_key("obs_feed_" + "z" * 43)).result == "auth_rejected"
    ok = await c.validate_api_key(KEY)
    assert ok.result == "ok" and ok.campaigns == 1
    feed.rest_override = (503, {"error": "UNAVAILABLE", "message": "warming up"},
                          "application/json")
    assert (await c.validate_api_key(KEY)).result == "unreachable"
    monkeypatch.setenv("OBSIDIO_FEED_URL", "http://127.0.0.1:9")
    c2 = AgentController(load_settings(strict=False))
    dead = await c2.validate_api_key(KEY)
    assert dead.result == "unreachable" and dead.detail


async def test_start_without_a_key_does_not_start(env) -> None:
    c = AgentController(load_settings(strict=False))
    assert await c.start_runtime() is False
    assert c.feed_state()["label"] == "Not started"
    assert c.dashboard_snapshot()["feed"] is None


async def test_open_window_view_and_ends_in(env, feed, monkeypatch) -> None:
    world = _world()
    c = await _controller(world, monkeypatch=monkeypatch)
    await c.start_runtime()
    await _map(c)
    feed.push(open_frame(1, 1, seconds=30, campaign_ref=CREF,
                         detected=now() - timedelta(seconds=1)))
    await until(lambda: c.dashboard_snapshot()["open_windows"], what="window")
    w = c.dashboard_snapshot()["open_windows"][0]
    assert w["campaign_name"] == "Brand X Winter" and 25 <= w["ends_in_s"] <= 30
    assert {(e["entity_id"], e["role"]) for e in w["entities"]} == {
        ("33333", "triggered"), ("44444", "untriggered")}
    detail = c.campaign(CREF)
    assert detail["windows"] and detail["bindings"]["meta"]["account_id"] == META_ACCT
    await c.stop_runtime()
