"""Closer: restore at ends_at (§8.2/§8.3), any-open-window, offline, wake-up."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from agent.engine.clock import ts
from tests.engine_support import CREF_A, CREF_B, SPOT_2, T0, Engine, err

G = "google_ads"


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


async def test_scenario_open_extend_end_with_fake_clock(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"], untriggered=["U1"])
    eng.world.calls.clear()
    await eng.open(1, minutes=10)  # 12:00 → 12:10
    assert eng.world.ops() == [("enable", "T1"), ("pause", "U1")]
    eng.clock.advance(minutes=6)
    await eng.extend(2, minutes=10, spot=SPOT_2)  # 12:06 → 12:16
    eng.clock.set(T0 + timedelta(minutes=10))
    assert await eng.tick() == []  # the old end passes: nothing happens
    assert eng.window()["state"] == "open"
    assert eng.closer.next_wake_at() == T0 + timedelta(minutes=16)
    eng.clock.set(T0 + timedelta(minutes=16) - timedelta(milliseconds=1))
    assert await eng.tick() == []
    eng.clock.set(T0 + timedelta(minutes=16))
    records = await eng.tick()
    assert [(r.key.entity_id, r.desired) for r in records] == [
        ("T1", "paused"), ("U1", "enabled")]
    assert eng.world.ops()[-2:] == [("pause", "T1"), ("enable", "U1")]
    assert eng.window()["closed_at"] == "2026-11-17T12:16:00.000Z"


async def test_untriggered_reenabled_even_when_triggered_pause_fails(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    eng.world.fail(G, "T1", "pause", err("PLATFORM_ERROR"))
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert eng.world.get(G, "U1") == "active"
    assert eng.entity(G, "T1")["next_retry_at"] == "2026-11-17T12:10:10.000Z"
    eng.clock.advance(seconds=10)
    await eng.tick()
    assert eng.world.get(G, "T1") == "paused"


async def test_restore_runs_regardless_of_earlier_results(eng) -> None:
    """A window whose triggered enable never succeeded still restores everything at its end
    (the backend leaves FAILED rows untouched; v2 reconciles)."""
    await eng.map(CREF_A, G, triggered=["T1"], untriggered=["U1"])
    eng.world.fail_always(G, "T1", "enable", err("CREDENTIALS_EXPIRED"))
    await eng.open(1, minutes=10)
    assert eng.world.get(G, "U1") == "active"
    eng.world.calls.clear()
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert eng.world.ops() == [("pause", "T1"), ("enable", "U1")]


async def test_shared_triggered_entity_stays_on_until_the_last_window(eng) -> None:
    """Any-open-window: T is triggered in A and in B."""
    await eng.map(CREF_A, G, triggered=["T"])
    await eng.map(CREF_B, G, triggered=["T"])
    await eng.open(1, window=1, campaign=CREF_A, minutes=10)
    eng.clock.advance(minutes=5)
    await eng.open(2, window=2, campaign=CREF_B, minutes=10)  # until 12:15
    eng.world.calls.clear()
    eng.clock.set(T0 + timedelta(minutes=10))
    await eng.tick()
    assert eng.world.get(G, "T") == "active" and eng.world.calls == []
    assert eng.window(1)["state"] == "closed"
    eng.clock.set(T0 + timedelta(minutes=15))
    await eng.tick()
    assert eng.world.get(G, "T") == "paused"


async def test_shared_untriggered_entity_stays_paused_while_a_gated_window_is_open(eng):
    await eng.map(CREF_A, G, triggered=["TA"], untriggered=["U"])
    await eng.map(CREF_B, G, triggered=["TB"], untriggered=["U"])
    await eng.open(1, window=1, campaign=CREF_A, minutes=10)
    eng.clock.advance(minutes=5)
    await eng.open(2, window=2, campaign=CREF_B, minutes=10)
    eng.clock.set(T0 + timedelta(minutes=10))
    await eng.tick()
    assert eng.world.get(G, "U") == "paused"  # B's gate passed: held
    assert eng.world.get(G, "TA") == "paused" and eng.world.get(G, "TB") == "active"
    eng.clock.set(T0 + timedelta(minutes=15))
    await eng.tick()
    assert eng.world.get(G, "U") == "active"


async def test_shared_untriggered_released_when_the_holding_windows_gate_never_passed(eng):
    """U is held paused only by windows whose gate passed. B's triggered enable fails, so once
    A ends U is re-enabled although B is still open."""
    await eng.map(CREF_A, G, triggered=["TA"], untriggered=["U"])
    await eng.map(CREF_B, G, triggered=["TB"], untriggered=["U"])
    eng.world.fail_always(G, "TB", "enable", err("CREDENTIALS_EXPIRED"))
    await eng.open(1, window=1, campaign=CREF_A, minutes=10)
    await eng.open(2, window=2, campaign=CREF_B, minutes=20)
    assert eng.world.get(G, "U") == "paused"
    eng.clock.set(T0 + timedelta(minutes=10))
    await eng.tick()
    assert eng.world.get(G, "U") == "active"


async def test_two_windows_on_one_campaign_restore_when_the_last_ends(eng) -> None:
    """Catch-up may open a second window instead of extending; the campaign is windowed
    while any is open (§8.3)."""
    await eng.map(CREF_A, G, triggered=["T"], untriggered=["U"])
    await eng.open(1, window=1, minutes=10)
    eng.clock.advance(minutes=8)
    await eng.open(2, window=2, minutes=10)  # until 12:18
    eng.world.calls.clear()
    eng.clock.set(T0 + timedelta(minutes=10))
    await eng.tick()
    assert eng.world.calls == []
    eng.clock.set(T0 + timedelta(minutes=18))
    await eng.tick()
    assert eng.world.ops() == [("pause", "T"), ("enable", "U")]


async def test_offline_no_feed_for_the_whole_window_restore_at_ends_at(eng) -> None:
    """The closer loop alone (no intake after the open, no feed client at all) restores at
    ends_at, and its sleeps land on the deadline."""
    await eng.map(CREF_A, G, triggered=["T"], untriggered=["U"])
    await eng.open(1, minutes=10)
    stop = asyncio.Event()

    async def wait(timeout, wake):
        eng.waits.append(timeout)
        eng.clock.advance(seconds=timeout)
        await asyncio.sleep(0)
        if eng.world.get(G, "T") == "paused":
            stop.set()

    eng.closer._wait = wait
    await asyncio.wait_for(eng.closer.run(stop), 5)
    assert eng.world.get(G, "T") == "paused" and eng.world.get(G, "U") == "active"
    assert eng.window()["closed_at"] == ts(T0 + timedelta(minutes=10))
    # Sleeps of ≤ 60 s (backstop) whose sum lands exactly on ends_at; after the restore,
    # with nothing open or due, the closer only idles on the backstop.
    assert all(w <= 60 for w in eng.waits)
    assert sum(eng.waits[:-1]) == 600 and eng.waits[-1] == 60


async def test_wake_is_the_next_ends_at_or_retry_not_a_fixed_poll(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T"])
    assert eng.closer.next_wake_at() is None
    await eng.open(1, minutes=10, detected_at=T0 - timedelta(minutes=9, seconds=58))
    assert eng.closer.seconds_until_next() == pytest.approx(2.0)
    eng.world.fail(G, "T", "pause", err("RATE_LIMITED"))
    eng.clock.advance(seconds=2)
    await eng.tick()
    assert eng.closer.seconds_until_next() == pytest.approx(10.0)  # the restore retry


async def test_closer_loop_survives_an_unexpected_error(eng, monkeypatch) -> None:
    await eng.map(CREF_A, G, triggered=["T"])
    await eng.open(1, minutes=1)
    calls = {"n": 0}
    real = eng.executor.run_due

    async def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return await real(**kw)

    monkeypatch.setattr(eng.executor, "run_due", flaky)
    stop = asyncio.Event()

    async def wait(timeout, wake):
        eng.clock.advance(seconds=timeout or 0)
        await asyncio.sleep(0)
        if calls["n"] >= 3:
            stop.set()

    eng.closer._wait = wait
    await asyncio.wait_for(eng.closer.run(stop), 5)
    assert eng.world.get(G, "T") == "paused"


async def test_wake_interrupts_the_real_sleep_and_stop_ends_the_loop(eng) -> None:
    """With the real waiter: the closer sleeps (here up to the 60 s backstop), a wake makes
    it re-plan at once (intake moved the deadline), and stop ends the loop promptly."""
    from agent.engine.closer import Closer

    passes = []
    real = eng.executor.run_due

    async def counting(**kw):
        passes.append(1)
        return await real(**kw)

    eng.executor.run_due = counting
    closer = Closer(eng.db, eng.executor, eng.clock)  # default asyncio waiter
    stop = asyncio.Event()
    task = asyncio.create_task(closer.run(stop))
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(passes) == 1  # asleep, not polling
    closer.wake()
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(passes) == 2
    stop.set()
    await asyncio.wait_for(task, 2)
