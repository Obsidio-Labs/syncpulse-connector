"""Golden vectors ported from SyncPulse's own switching tests, adapted to campaign scope,
max-extend, the per-platform pause gate and the connector's retries.

Each test names the scenario it was ported from.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta

import pytest

from agent.engine.intake import Decision
from tests.engine_support import CREF_A, CREF_B, SPOT_2, T0, Engine, err, frame

G, M = "google_ads", "meta"


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


async def _seed(e: Engine, campaign=CREF_A, triggered=("T",), untriggered=("CTRL1",)):
    await e.map(campaign, G, triggered=list(triggered), untriggered=list(untriggered))
    e.world.calls.clear()
    e.world.mutations.clear()


# --- test_activation_split: create path ----------------------------------------------------


async def test_split_create_enables_triggered_pauses_untriggered(eng) -> None:
    """test_create_enables_triggered_pauses_untriggered"""
    await _seed(eng)
    await eng.open(1, minutes=10)
    assert eng.world.ops() == [("enable", "T"), ("pause", "CTRL1")]
    w = eng.window()
    assert w["state"] == "open" and w["ends_at"] == "2026-11-17T12:10:00.000Z"


async def test_split_connector_exception_is_recorded_never_raised(eng) -> None:
    """test_connector_exception_ends_failed_never_pending — adapted: an unexpected exception
    is PLATFORM_ERROR, controls are not paused, and (beyond the backend) it is retried."""
    await _seed(eng)
    eng.world.fail(G, "T", "enable", RuntimeError("socket reset"))
    await eng.open(1)  # must not raise
    row = eng.entity(G, "T")
    assert row["last_error_code"] == "PLATFORM_ERROR"
    assert row["last_error_message"] == "unexpected RuntimeError: socket reset"
    assert eng.world.get(G, "CTRL1") == "active"
    eng.clock.advance(seconds=10)
    await eng.tick()
    assert eng.world.get(G, "T") == "active" and eng.world.get(G, "CTRL1") == "paused"


async def test_split_rejected_enable_skips_control_pause(eng) -> None:
    """test_rejected_enable_records_failed_and_skips_control_pause — adapted per platform:
    only the failing platform's controls are held back."""
    await _seed(eng)
    await eng.map(CREF_A, M, triggered=["MT"], untriggered=["MC"])
    eng.world.calls.clear()
    eng.world.fail_always(G, "T", "enable", err("CREDENTIALS_EXPIRED", "enable rejected"))
    await eng.open(1)
    assert [op for p, _, op in eng.world.calls if p == G] == ["enable"]
    assert eng.entity(G, "T")["last_error_message"] == "enable rejected"
    assert eng.world.get(M, "MC") == "paused"


async def test_split_unregistered_or_unmapped_campaign_makes_no_call(eng) -> None:
    """test_disabled_campaign_or_advertiser_skips_activation — adapted: the activity check
    is feed-side; the agent's equivalent is "unmapped campaign → record only" (§8.1)."""
    await _seed(eng)
    r = await eng.open(1, campaign=CREF_B)
    assert r.decision is Decision.UNMAPPED and eng.world.calls == []


async def test_split_extend_makes_no_platform_call(eng) -> None:
    """test_extend_keeps_mapping_reassigns_detection_bumps_count"""
    await _seed(eng)
    await eng.open(1)
    eng.clock.advance(minutes=4)
    r = await eng.extend(2, minutes=10)
    assert r.decision is Decision.EXTENDED
    assert eng.world.ops() == [("enable", "T"), ("pause", "CTRL1")]  # no re-enable
    assert eng.window()["last_detected_at"] == "2026-11-17T12:04:00.000Z"


async def test_split_concurrent_detections_make_one_activation(eng) -> None:
    """test_concurrent_detections_of_one_target_make_one_activation — adapted: two windows
    of one campaign landing together switch the entity once."""
    await _seed(eng)
    await asyncio.gather(eng.open(1, window=1), eng.open(2, window=2))
    assert eng.world.mutations == [(G, "T", "active"), (G, "CTRL1", "paused")]
    assert eng.db.query("SELECT COUNT(*) AS n FROM windows WHERE state='open'")[0]["n"] == 2


async def test_split_one_failing_entity_does_not_stop_the_others(eng) -> None:
    """test_one_failing_mapping_does_not_stop_the_others"""
    await _seed(eng, triggered=("T", "OTHER"), untriggered=())
    eng.world.fail(G, "OTHER", "enable", RuntimeError("database is locked"))
    await eng.open(1)
    assert eng.world.get(G, "T") == "active"
    assert eng.entity(G, "OTHER")["last_result"] == "failed"


async def test_split_no_write_lock_and_window_committed_during_calls(eng) -> None:
    """test_no_write_lock_and_no_pool_connection_during_create_calls (+ expiry): inside every
    connector call an independent connection can take the write lock at once, and the window
    is already committed."""
    await _seed(eng)
    seen = []

    def probe(op):
        def fn():
            conn = sqlite3.connect(eng.path, timeout=0.1)
            try:
                conn.execute("BEGIN IMMEDIATE")  # raises if a writer holds the lock
                row = conn.execute("SELECT state FROM windows").fetchone()
                conn.rollback()
            finally:
                conn.close()
            seen.append((op, row[0] if row else None))
        return fn

    for e_, op in (("T", "enable"), ("CTRL1", "pause"), ("T", "pause"), ("CTRL1", "enable")):
        eng.world.hooks[(G, e_, op)] = probe(op)
    await eng.open(1)
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert seen == [("enable", "open"), ("pause", "open"), ("pause", "closed"),
                    ("enable", "closed")]


# --- test_activation_split: expiry path ----------------------------------------------------


async def test_split_expiry_pauses_triggered_reenables_untriggered(eng) -> None:
    """test_expiry_pauses_triggered_reenables_untriggered"""
    await _seed(eng)
    await eng.open(1)
    eng.world.calls.clear()
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert eng.world.ops() == [("pause", "T"), ("enable", "CTRL1")]
    assert eng.window()["state"] == "closed"


async def test_split_untriggered_reenabled_even_when_triggered_pause_fails(eng) -> None:
    """test_untriggered_reenabled_even_when_triggered_pause_fails — plus the retry."""
    await _seed(eng)
    await eng.open(1)
    eng.world.calls.clear()
    eng.world.fail(G, "T", "pause", err("PLATFORM_ERROR", "pause rejected"))
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert eng.world.ops() == [("pause", "T"), ("enable", "CTRL1")]
    assert eng.entity(G, "T")["last_error_message"] == "pause rejected"
    assert eng.entity(G, "T")["next_retry_at"] is not None


async def test_split_expiry_connector_exception_still_restores_controls(eng) -> None:
    """test_expiry_connector_exception_ends_failed"""
    await _seed(eng)
    await eng.open(1)
    eng.world.fail(G, "T", "pause", TimeoutError("read timed out"))
    eng.clock.advance(minutes=10)
    await eng.tick()  # must not raise
    assert eng.world.get(G, "CTRL1") == "active"
    assert "TimeoutError: read timed out" in eng.entity(G, "T")["last_error_message"]


async def test_split_each_result_commits_before_the_next_call(eng) -> None:
    """test_each_expired_row_commits_before_the_next_rows_calls — per entity here."""
    await eng.map(CREF_A, G, triggered=["A1"])
    await eng.map(CREF_B, G, triggered=["B1"])
    await eng.open(1, window=1, campaign=CREF_A)
    await eng.open(2, window=2, campaign=CREF_B)
    seen = {}

    def peek():
        conn = sqlite3.connect(eng.path, timeout=0.1)
        try:
            seen["A1"] = conn.execute(
                "SELECT observed FROM entity_state WHERE entity_id = 'A1'").fetchone()[0]
        finally:
            conn.close()

    eng.world.hooks[(G, "B1", "pause")] = peek
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert seen == {"A1": "paused"}


async def test_split_failed_window_is_still_restored(eng) -> None:
    """test_expired_failed_direct_mode_left_untouched — DIVERGENCE (pause gate): the backend leaves a
    FAILED activation alone at expiry; the agent restores baseline regardless."""
    await _seed(eng)
    eng.world.fail_always(G, "T", "enable", err("CREDENTIALS_EXPIRED"))
    await eng.open(1)
    eng.world.heal(G, "T", "enable")
    eng.world.status[(G, "4440001111", "T")] = "active"  # e.g. the operator switched it on
    eng.world.calls.clear()
    eng.clock.advance(minutes=10)
    await eng.tick()
    assert eng.world.ops() == [("pause", "T"), ("enable", "CTRL1")]
    assert eng.world.get(G, "T") == "paused"


async def test_split_expiry_superseded_by_newer_window_leaves_platform_alone(eng) -> None:
    """test_expiry_superseded_by_newer_window_leaves_platform_alone"""
    await _seed(eng)
    await eng.open(1, window=1, minutes=10)
    eng.clock.advance(minutes=10)  # window 1 has expired but is not closed yet
    now = eng.clock.now()
    eng.intake._hand_off = None  # a new window on the campaign lands first (catch-up)
    await eng.intake.handle(frame("window_open", 2, window=2, detected_at=now,
                                  ends_at=now + timedelta(minutes=10), now=now))
    eng.world.calls.clear()
    await eng.tick()
    assert ("pause", "T") not in eng.world.ops()
    assert ("enable", "CTRL1") not in eng.world.ops()
    assert eng.world.get(G, "T") == "active" and eng.world.get(G, "CTRL1") == "paused"
    assert eng.window(1)["state"] == "closed" and eng.window(2)["state"] == "open"


async def test_split_expiry_and_new_window_race_ends_enabled(eng) -> None:
    """test_expiry_and_new_window_race_ends_enabled"""
    await _seed(eng, untriggered=())
    await eng.open(1, window=1)
    eng.clock.advance(minutes=10)
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_pause():
        started.set()
        await release.wait()

    eng.world.hooks[(G, "T", "pause")] = slow_pause
    expiry = asyncio.create_task(eng.tick())
    await started.wait()
    opening = asyncio.create_task(eng.open(2, window=2))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(expiry, opening)
    await eng.tick()
    assert eng.world.ops()[-1] == ("enable", "T")
    assert eng.world.get(G, "T") == "active"
    assert eng.window(1)["state"] == "closed" and eng.window(2)["state"] == "open"


async def test_split_in_flight_enable_is_not_closed_mid_call(eng) -> None:
    """test_in_flight_pending_is_not_closed_by_expiry: the deadline passes while the enable is
    still running; the close waits for it, then restores."""
    await _seed(eng, untriggered=())
    release = asyncio.Event()

    async def slow_enable():
        eng.clock.advance(minutes=11)  # the window's end passes mid-call
        await release.wait()

    eng.world.hooks[(G, "T", "enable")] = slow_enable
    create = asyncio.create_task(eng.open(1, minutes=10))
    for _ in range(20):
        await asyncio.sleep(0)
    expiry = asyncio.create_task(eng.tick())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(create, expiry)
    assert eng.world.ops() == [("enable", "T"), ("pause", "T")]
    assert eng.world.get(G, "T") == "paused" and eng.window()["state"] == "closed"


# --- test_activation_extend ----------------------------------------------------------------


async def test_extend_shared_target_extends_existing_window(eng) -> None:
    """test_shared_target_extends_existing_activation — campaign scope: another ad (spot) of
    the same campaign extends the one window; no platform call."""
    await _seed(eng)
    await eng.open(1)
    eng.world.calls.clear()
    eng.clock.advance(minutes=5)
    assert (await eng.extend(2, spot=SPOT_2)).decision is Decision.EXTENDED
    assert eng.world.calls == []
    assert eng.db.query("SELECT COUNT(*) AS n FROM windows")[0]["n"] == 1


async def test_extend_distinct_targets_get_independent_windows(eng) -> None:
    """test_distinct_target_creates_new_activation"""
    await eng.map(CREF_A, G, triggered=["G1"])
    await eng.map(CREF_B, G, triggered=["G2"])
    eng.world.calls.clear()
    await eng.open(1, window=1, campaign=CREF_A)
    await eng.open(2, window=2, campaign=CREF_B)
    assert eng.world.ops("enable") == [("enable", "G1"), ("enable", "G2")]


async def test_extend_sibling_mappings_share_the_open_window(eng) -> None:
    """test_sibling_mapping_shares_open_window_via_target — an entity mapped (same role)
    by two campaigns is enabled while either campaign's window is open."""
    await eng.map(CREF_A, G, triggered=["G1"])
    await eng.map(CREF_B, G, triggered=["G1"])
    await eng.open(1, window=1, campaign=CREF_A)
    assert eng.entity(G, "G1")["desired"] == "enabled"
    assert eng.world.get(G, "G1") == "active"


# --- test_coverage (window interval math) --------------------------------------------------


def _intervals(eng: Engine) -> list[tuple[float, float]]:
    """Windowed intervals of T, in seconds from T0, from the executor's action log."""
    on = None
    out = []
    for at, desired in eng.log:
        s = (at - T0).total_seconds()
        if desired == "enabled" and on is None:
            on = s
        elif desired == "paused" and on is not None:
            out.append((on, s))
            on = None
    return out


@pytest.fixture
async def logged(eng):
    eng.log = []
    eng.executor._on_action = lambda r: eng.log.append((r.at, r.desired)) if (
        r.key.entity_id == "T" and r.ok) else None
    await _seed(eng, untriggered=())
    return eng


async def _run_until(eng: Engine, seconds: float) -> None:
    while True:
        nxt = eng.closer.next_wake_at()
        if nxt is None or (nxt - T0).total_seconds() > seconds:
            break
        eng.clock.set(nxt)
        await eng.tick()


async def test_coverage_chained_extend(logged) -> None:
    """test_chained_extend: [0,600] → d=300 → 900 → d=550 → 1150 (max semantics)."""
    eng = logged
    await eng.open(1, minutes=10)
    for eid, at in ((2, 300), (3, 550)):
        eng.clock.set(T0 + timedelta(seconds=at))
        await eng.tick()
        await eng.extend(eid, minutes=10)
    await _run_until(eng, 2000)
    assert _intervals(eng) == [(0, 1150)]


async def test_coverage_gap_between_windows(logged) -> None:
    """test_gap_between_windows: two detections far apart → two disjoint windows."""
    eng = logged
    await eng.open(1, window=1, minutes=10)
    await _run_until(eng, 1200)
    eng.clock.set(T0 + timedelta(seconds=1200))
    await eng.open(2, window=2, minutes=10)
    await _run_until(eng, 3600)
    assert _intervals(eng) == [(0, 600), (1200, 1800)]


async def test_coverage_out_of_order_extend_never_shortens(logged) -> None:
    """feed test_divergence_13_out_of_order_detected_at_never_shortens, agent side: a late
    extend carrying an earlier end does not move the restore earlier."""
    eng = logged
    await eng.open(1, minutes=10)
    eng.clock.set(T0 + timedelta(seconds=300))
    await eng.extend(2, minutes=10)  # → 900
    await eng.extend(3, minutes=10, detected_at=T0 + timedelta(seconds=100))  # → 700, ignored
    await _run_until(eng, 2000)
    assert _intervals(eng) == [(0, 900)]
