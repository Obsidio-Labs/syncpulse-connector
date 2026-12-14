"""Kill points and the §8.4 restart path: restore proven across crashes.

A "crash" is either a real child process killed with ``os._exit`` right after the intake
commit, or an in-process ``BaseException`` thrown from inside a platform call (it escapes
every ``except Exception``, like a kill would), after which the engine is rebuilt on the same
``connector.db`` file with nothing carried over in memory. The fake platforms persist across
the "restart", as real ones would.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from datetime import timedelta
from pathlib import Path

import pytest

from agent.engine.restart import restart_reassert
from tests.engine_support import CREF_A, T0, Engine, err, wid

G = "google_ads"
_REPO = Path(__file__).resolve().parents[1]


class Crash(BaseException):
    """Stands in for the process dying mid-call."""


def crash():
    raise Crash()


async def _mapped(tmp_path) -> Engine:
    e = Engine(tmp_path / "connector.db")
    await e.map(CREF_A, G, triggered=["T"], untriggered=["U"])
    e.world.calls.clear()
    return e


def _child_intake_then_die(path: Path, *, minutes: int = 10) -> None:
    """A real process: open the DB, take one window_open through the intake (one commit),
    then die before any platform call (``os._exit``, no close, no checkpoint)."""
    script = textwrap.dedent(f"""
        import os
        from datetime import datetime, timedelta, timezone
        from agent.db import Database
        from agent.engine.intake import WindowIntake
        from agent.feed.frames import parse_frame
        T0 = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
        class Clock:
            def now(self):
                return T0
        db = Database({str(path)!r})
        intake = WindowIntake(db, Clock(), max_window=timedelta(minutes=60))
        f = parse_frame({{"type": "window_open", "event_id": 41, "window_id": {wid(1)!r},
                          "campaign_ref": {CREF_A!r},
                          "spot_ref": "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59",
                          "channel": "Pro TV", "detected_at": "2026-11-17T12:00:00.000Z",
                          "ends_at": "2026-11-17T12:{minutes:02d}:00.000Z"}}, now=T0)
        r = intake.process(f)
        assert r.decision.value == "opened", r
        os._exit(17)
    """)
    proc = subprocess.run([sys.executable, "-c", script], cwd=_REPO, capture_output=True,
                          timeout=60)
    assert proc.returncode == 17, proc.stderr.decode(errors="replace")


# --- K1: crash after commit, before any platform call ---------------------------------------


async def test_k1_crash_after_commit_before_act_restart_mid_window(tmp_path) -> None:
    e = await _mapped(tmp_path)
    e.close()
    _child_intake_then_die(e.path)
    e2 = Engine(e.path, world=e.world, clock=e.clock)  # restart, before ends_at
    assert e2.window()["state"] == "open" and e2.db.get_meta("feed_cursor") == "41"
    report = await restart_reassert(e2.executor)
    assert report.open_windows == [wid(1)] and report.closed_windows == []
    assert e2.world.get(G, "T") == "active" and e2.world.get(G, "U") == "paused"
    e2.clock.set(T0 + timedelta(minutes=10))
    await e2.tick()  # no feed at all: the closer restores on time
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    e2.close()


async def test_k1b_crash_after_commit_restart_after_ends_at_restores_baseline(tmp_path):
    e = await _mapped(tmp_path)
    e.close()
    _child_intake_then_die(e.path)
    e.clock.set(T0 + timedelta(minutes=30))
    e2 = Engine(e.path, world=e.world, clock=e.clock)
    report = await restart_reassert(e2.executor)
    assert report.closed_windows == [wid(1)]
    assert ("enable", "T") not in e2.world.ops()  # an expired window never activates
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    assert e2.world.mutations == []
    e2.close()


# --- K2: crash between the triggered enable and the untriggered pause ----------------------


async def test_k2_crash_between_triggered_enable_and_untriggered_pause(tmp_path) -> None:
    e = await _mapped(tmp_path)
    e.world.hooks[(G, "U", "pause")] = crash
    with pytest.raises(Crash):
        await e.open(1, minutes=10)
    assert e.world.get(G, "T") == "active" and e.world.get(G, "U") == "active"
    e.world.hooks.clear()
    e.clock.advance(minutes=2)
    e2 = e.reopen()
    rows = {r["entity_id"]: r["result"] for r in e2.db.query(
        "SELECT entity_id, result FROM window_entities")}
    assert rows == {"T": "ok", "U": None}  # the enable's result was committed
    await restart_reassert(e2.executor)
    assert e2.world.get(G, "U") == "paused"  # the restart completes the gated open
    e2.clock.set(T0 + timedelta(minutes=10))
    await e2.tick()
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    e2.close()


async def test_k2b_crash_inside_the_enable_before_its_result_is_recorded(tmp_path) -> None:
    e = await _mapped(tmp_path)
    e.world.hooks[(G, "T", "enable")] = crash
    with pytest.raises(Crash):
        await e.open(1, minutes=10)
    e.world.hooks.clear()
    e2 = e.reopen()
    await restart_reassert(e2.executor)
    assert e2.world.get(G, "T") == "active" and e2.world.get(G, "U") == "paused"
    e2.close()


# --- K3: crash mid-restore ------------------------------------------------------------------


async def test_k3_crash_mid_restore_restart_finishes_the_restore(tmp_path) -> None:
    e = await _mapped(tmp_path)
    await e.open(1, minutes=10)
    e.world.hooks[(G, "U", "enable")] = crash
    e.clock.set(T0 + timedelta(minutes=10))
    with pytest.raises(Crash):
        await e.tick()
    assert e.world.get(G, "T") == "paused" and e.world.get(G, "U") == "paused"
    e.world.hooks.clear()
    e.clock.advance(seconds=30)
    e2 = e.reopen()
    assert e2.window()["state"] == "closed"  # the close was committed before the calls
    await restart_reassert(e2.executor)
    assert e2.world.get(G, "U") == "active"
    e2.close()


async def test_k3b_crash_mid_restore_restart_with_a_failing_platform_keeps_retrying(tmp_path):
    e = await _mapped(tmp_path)
    await e.open(1, minutes=10)
    e.world.hooks[(G, "U", "enable")] = crash
    e.clock.set(T0 + timedelta(minutes=10))
    with pytest.raises(Crash):
        await e.tick()
    e.world.hooks.clear()
    e.world.fail(G, "U", "enable", *[err("PLATFORM_ERROR")] * 4)
    e2 = e.reopen()
    await restart_reassert(e2.executor)
    for _ in range(4):
        nxt = e2.closer.next_wake_at()
        assert nxt is not None
        e2.clock.set(nxt)
        await e2.tick()
    assert e2.world.get(G, "U") == "active"
    e2.close()


# --- K4: crash mid-window, restart, feed never comes back ----------------------------------


async def test_k4_restart_mid_window_then_offline_restores_on_time(tmp_path) -> None:
    e = await _mapped(tmp_path)
    await e.open(1, minutes=10)
    e.clock.advance(minutes=4)
    e2 = e.reopen()  # killed while the window is open; no feed after the restart
    e2.world.calls.clear()
    await restart_reassert(e2.executor)
    assert e2.world.mutations[-2:] == [(G, "T", "active"), (G, "U", "paused")]
    assert sorted(e2.world.ops()) == [("enable", "T"), ("pause", "U")]  # re-asserted (SKIP)
    assert e2.closer.next_wake_at() == T0 + timedelta(minutes=10)
    e2.clock.set(T0 + timedelta(minutes=10))
    await e2.tick()
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    e2.close()


# --- §8.4 restart rules ---------------------------------------------------------------------


async def test_restart_reasserts_baseline_on_every_mapped_entity(tmp_path) -> None:
    e = await _mapped(tmp_path)
    e.world.status[(G, "4440001111", "T")] = "active"  # drifted while the agent was down
    e.world.status[(G, "4440001111", "U")] = "paused"
    e2 = e.reopen()
    await restart_reassert(e2.executor)
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    e2.close()


async def test_restart_reasserts_windowed_state_through_the_gate(tmp_path) -> None:
    """The gate never passed before the crash (the triggered enable kept failing): after the
    restart the untriggered entity stays running until the enable succeeds."""
    e = await _mapped(tmp_path)
    e.world.fail(G, "T", "enable", err("RATE_LIMITED"))
    await e.open(1, minutes=10)
    assert e.world.get(G, "U") == "active"
    e.world.fail(G, "T", "enable", err("RATE_LIMITED"))  # fails once more after restart
    e2 = e.reopen()
    await restart_reassert(e2.executor)
    assert e2.world.get(G, "T") == "paused" and e2.world.get(G, "U") == "active"
    e2.clock.set(e2.closer.next_wake_at())
    await e2.tick()
    assert e2.world.get(G, "T") == "active" and e2.world.get(G, "U") == "paused"
    e2.close()


async def test_restart_does_not_flap_untriggered_in_a_gated_window(tmp_path) -> None:
    e = await _mapped(tmp_path)
    await e.open(1, minutes=10)
    e.world.mutations.clear()
    e2 = e.reopen()
    await restart_reassert(e2.executor)
    assert e2.world.mutations == []  # re-assert is read-then-act; nothing toggles
    e2.close()


async def test_restart_with_an_empty_database_does_nothing(tmp_path) -> None:
    e = Engine(tmp_path / "connector.db")
    report = await restart_reassert(e.executor)
    assert report.actions == [] and e.world.calls == []
    e.close()
