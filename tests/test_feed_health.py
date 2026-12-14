"""Feed health: alerts, persistence, restore alerts in the snapshot."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent.engine import state
from agent.engine.clock import parse_ts
from agent.feed.frames import format_utc, parse_frame
from agent.feed.health import (
    SUPERSEDED_ALERT_COUNT,
    FatalInfo,
    FeedHealth,
    FeedMode,
)
from tests.engine_support import CREF_A, T0, Engine, err


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


def heartbeat(server_time, *, detector="ok", capture="ok"):
    return parse_frame({
        "type": "heartbeat", "server_time": format_utc(server_time), "last_event_id": 7,
        "detector": {"status": detector, "last_cycle_age_s": 4},
        "channels": [{"channel": "Pro TV", "capture": capture, "recording_age_s": 1,
                      "segment_age_s": 2}],
    }, now=server_time)


def codes(h: FeedHealth) -> set[str]:
    return {a["code"] for a in h.snapshot()["alerts"]}


async def test_no_heartbeat_alert_after_five_minutes_from_start_and_cleared(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    eng.clock.advance(minutes=4, seconds=59)
    assert "NO_FEED_HEARTBEAT" not in codes(h)
    eng.clock.advance(seconds=1)
    assert "NO_FEED_HEARTBEAT" in codes(h)
    h.on_heartbeat(heartbeat(eng.clock.now()), "ws")
    assert "NO_FEED_HEARTBEAT" not in codes(h)
    eng.clock.advance(minutes=5)
    assert "NO_FEED_HEARTBEAT" in codes(h)
    assert h.snapshot()["heartbeat_age_s"] == 300


async def test_last_heartbeat_is_persisted_for_display_across_a_restart(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    h.on_heartbeat(heartbeat(T0), "rest")
    again = FeedHealth(eng.clock, eng.db)
    assert again.snapshot()["previous_heartbeat_at"] == "2026-11-17T12:00:00.000Z"
    assert again.last_heartbeat_at is None  # the alert counts from this process's start


@pytest.mark.parametrize(("offset", "warn"), [(30, False), (-30, False), (31, True), (-31, True)])
async def test_clock_skew_warning_above_30s(eng, offset, warn) -> None:
    h = FeedHealth(eng.clock, eng.db)
    h.on_server_time(T0 + timedelta(seconds=offset))
    assert ("CLOCK_SKEW" in codes(h)) is warn
    assert h.snapshot()["clock_skew_s"] == offset


async def test_capture_health_display_data(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    h.on_heartbeat(heartbeat(T0, detector="stale", capture="missing"), "ws")
    snap = h.snapshot()
    assert snap["capture"]["channels"][0]["channel"] == "Pro TV"
    assert snap["capture_problems"] == ["detector stale", "Pro TV: missing"]


async def test_4409_alert_needs_repeats_inside_ten_minutes(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    h.on_superseded()
    assert "KEY_IN_USE" not in codes(h)
    eng.clock.advance(minutes=11)
    h.on_superseded()
    assert "KEY_IN_USE" not in codes(h)  # the first one aged out
    for _ in range(SUPERSEDED_ALERT_COUNT - 1):
        h.on_superseded()
    assert "KEY_IN_USE" in codes(h)
    eng.clock.advance(minutes=11)
    assert "KEY_IN_USE" not in codes(h)


async def test_fatal_is_persistent_until_cleared(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    h.on_fatal(FatalInfo(4426, "ws", "UNSUPPORTED_PROTOCOL", "", T0))
    h.on_connecting()
    assert h.mode is FeedMode.FATAL
    snap = h.snapshot()
    assert snap["fatal"]["message"].startswith("Update required")
    assert "FEED_FATAL_4426" in codes(h)
    h.clear_fatal()
    assert "FEED_FATAL_4426" not in codes(h) and h.mode is FeedMode.STARTING


async def test_snapshot_folds_in_restore_alerts(eng) -> None:
    await eng.map(CREF_A, "google_ads", triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    eng.world.fail_always("google_ads", "T1", "pause", err("CREDENTIALS_EXPIRED"))
    eng.clock.advance(minutes=10)
    await eng.tick()
    for _ in range(state.RESTORE_ALERT_ATTEMPTS - 1):
        eng.clock.set(parse_ts(eng.entity("google_ads", "T1")["next_retry_at"]))
        await eng.tick()
    h = FeedHealth(eng.clock, eng.db)
    snap = h.snapshot()
    assert [r["entity_id"] for r in snap["failing_restores"]] == ["T1"]
    alert = next(a for a in snap["alerts"] if a["code"] == "RESTORE_FAILING")
    assert alert["level"] == "error" and "still retrying" in alert["message"]


async def test_a_permission_refusal_is_retried_in_the_window_and_alerted_until_fixed(eng) -> None:
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    eng.world.fail_always("meta", "T1", "enable", err(
        "NO_PERMISSION", "Meta refused the change: ... Manage campaigns ..."))
    await eng.open(1, minutes=30)
    t1 = eng.entity("meta", "T1")
    assert t1["last_error_code"] == "NO_PERMISSION" and t1["next_retry_at"] is not None
    alert = next(a for a in FeedHealth(eng.clock, eng.db).snapshot()["alerts"]
                 if a["code"] == "NO_PERMISSION")
    assert alert["level"] == "error" and "T1" in alert["message"]
    assert "Manage campaigns" in alert["message"] and "still retrying" in alert["message"]
    # the permission is fixed during the window: the next retry switches, the alert clears
    eng.world.heal("meta", "T1", "enable")
    eng.clock.set(parse_ts(t1["next_retry_at"]))
    await eng.tick()
    assert eng.entity("meta", "T1")["last_result"] != "failed"
    assert "NO_PERMISSION" not in codes(FeedHealth(eng.clock, eng.db))


# --- the unreachable alert and the live-only lag -------------------------------------------


def test_unreachable_alert_after_five_minutes_without_any_feed_answer(eng) -> None:
    from agent.feed.health import UNREACHABLE_ALERT_AFTER

    h = FeedHealth(eng.clock, eng.db)
    h.on_connecting()
    h.on_disconnected(code=None, reason="InvalidStatus: HTTP 403", established=False)
    h.on_unreachable("rest", "feed REST 403 : non-feed response (text/html)")
    eng.clock.advance(seconds=UNREACHABLE_ALERT_AFTER.total_seconds() - 1)
    assert "FEED_UNREACHABLE" not in codes(h)
    eng.clock.advance(seconds=2)
    alerts = {a["code"]: a for a in h.snapshot()["alerts"]}
    assert "FEED_UNREACHABLE" in alerts
    assert "text/html" in alerts["FEED_UNREACHABLE"]["message"]  # the cause is shown
    # A feed answer resets it; a connected WebSocket never shows it.
    h.on_contact("rest")
    assert "FEED_UNREACHABLE" not in codes(h)
    eng.clock.advance(minutes=10)
    h.on_connected("ws")
    eng.clock.advance(minutes=10)
    assert "FEED_UNREACHABLE" not in codes(h)
    # The end of a long session counts as contact.
    h.on_disconnected(code=1006, reason="", established=True)
    eng.clock.advance(minutes=4)
    assert "FEED_UNREACHABLE" not in codes(h)
    eng.clock.advance(minutes=2)
    assert "FEED_UNREACHABLE" in codes(h)


def test_not_shown_when_fatal_or_stopped(eng) -> None:
    h = FeedHealth(eng.clock, eng.db)
    eng.clock.advance(minutes=6)
    assert h.unreachable_alert()
    h.on_fatal(FatalInfo(code=4401, transport="ws", error_code=None, message="",
                         at=eng.clock.now()))
    assert "FEED_UNREACHABLE" not in codes(h) and "FEED_FATAL_4401" in codes(h)


def test_feed_json_errors_count_as_an_answer() -> None:
    from agent.feed.rest import RestError, _feed_answered

    assert _feed_answered(RestError(503, "UNAVAILABLE", "warming"))
    assert _feed_answered(RestError(429, "RATE_LIMITED", "slow"))
    assert not _feed_answered(RestError(403, None, "non-feed response (text/html)"))
    assert not _feed_answered(RestError(None, "ConnectError", "refused"))
    assert not _feed_answered(RestError(200, "BAD_BODY", "not json"))


async def test_live_lag_counts_only_events_after_the_session_start(eng) -> None:
    from agent.feed.catalogue import CatalogueStore
    from agent.feed.sink import FeedSink

    h = FeedHealth(eng.clock, eng.db)
    sink = FeedSink(eng.intake, CatalogueStore(eng.db, eng.clock), h, eng.clock)

    def ev(event_id: int, age_s: float):
        return parse_frame({
            "type": "event", "event_id": event_id, "campaign_ref": CREF_A,
            "spot_ref": "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59", "channel": "Pro TV",
            "detected_at": format_utc(eng.clock.now() - timedelta(seconds=age_s)),
        }, now=eng.clock.now())

    sink.new_connection("ws", live_after=5)
    await sink.replayable(ev(4, 3600), "ws")  # replayed backlog
    assert h.feed_lag_s == 3600 and h.live_lag_s is None  # §7.2 literal vs live-only
    await sink.replayable(ev(6, 2.5), "ws")
    assert h.live_lag_s == 2.5 and h.snapshot()["live_lag_s"] == 2.5
    # REST: unknown until the first full drain, then live.
    sink.new_connection("rest")
    await sink.replayable(ev(7, 100), "rest")
    assert h.live_lag_s is None
    sink.mark_caught_up()
    await sink.replayable(ev(8, 1.0), "rest")
    assert h.live_lag_s == 1.0


# --- capture status debounce ---------------------------------------------------------

def beat(at, detector="ok", **channels):
    """A heartbeat at ``at`` with the given channels (name → capture)."""
    return parse_frame({
        "type": "heartbeat", "server_time": format_utc(at), "last_event_id": 7,
        "detector": {"status": detector, "last_cycle_age_s": 4},
        "channels": [{"channel": ch.replace("_", " "), "capture": cap, "recording_age_s": 1,
                      "segment_age_s": 2} for ch, cap in channels.items()],
    }, now=at)


def capture_events(eng):
    events: list[tuple[str, dict]] = []
    h = FeedHealth(eng.clock, eng.db, on_event=lambda e, summary, d: (
        events.append((summary, d)) if e == "capture_status" else None))
    return h, events


def every_30s(eng, h, n, **status_at):
    """``n`` heartbeats, 30 s apart; ``status_at(i)`` gives each heartbeat's channels."""
    for i in range(n):
        eng.clock.advance(seconds=30)
        h.on_heartbeat(beat(eng.clock.now(), **{k: f(i) for k, f in status_at.items()}), "ws")


async def test_capture_first_heartbeat_is_logged_at_once(eng) -> None:
    h, events = capture_events(eng)
    h.on_heartbeat(beat(eng.clock.now(), Pro_TV="ok", Antena_1="stale"), "ws")
    assert [s for s, _ in events] == ["capture status: detector ok, Antena 1 stale, Pro TV ok"]
    assert events[0][1]["channels"] == {"Antena 1": "stale", "Pro TV": "ok"}


async def test_capture_flapping_is_not_logged_and_a_held_change_is(eng) -> None:
    h, events = capture_events(eng)
    h.on_heartbeat(beat(eng.clock.now(), Pro_TV="ok"), "ws")
    # Two hours of ok/stale flapping every 30 s: no row (it was ~446 rows in 2.7 days).
    every_30s(eng, h, 240, Pro_TV=lambda i: "stale" if i % 2 == 0 else "ok")
    assert len(events) == 1
    # The display is not debounced: the dashboard shows the latest heartbeat.
    h.on_heartbeat(beat(eng.clock.now(), Pro_TV="stale"), "ws")
    assert h.snapshot()["capture_problems"] == ["Pro TV: stale"]
    changed_at = eng.clock.now()
    every_30s(eng, h, 19, Pro_TV=lambda i: "stale")  # 9 min 30 s: not yet
    assert len(events) == 1
    every_30s(eng, h, 1, Pro_TV=lambda i: "stale")  # 10 min: logged once
    every_30s(eng, h, 20, Pro_TV=lambda i: "stale")
    assert len(events) == 2
    summary, detail = events[1]
    assert summary.startswith("capture status changed: detector ok, Pro TV stale (held 10 min;")
    assert detail["changed"] == {"Pro TV": {"from": "ok", "to": "stale",
                                            "since": format_utc(changed_at)}}
    assert detail["unlogged_changes"] == 120  # 120 trips to stale and back, none held
    # Back to ok and held: one more row, with nothing suppressed in between.
    every_30s(eng, h, 21, Pro_TV=lambda i: "ok")
    assert len(events) == 3 and events[2][1]["unlogged_changes"] == 0
    assert events[2][1]["changed"]["Pro TV"]["to"] == "ok"


async def test_capture_debounce_is_per_component(eng) -> None:
    h, events = capture_events(eng)
    h.on_heartbeat(beat(eng.clock.now(), Pro_TV="ok", Antena_1="ok"), "ws")
    # Pro TV keeps flapping; Antena 1 goes missing and stays: Antena 1 is still logged.
    every_30s(eng, h, 30, Pro_TV=lambda i: "stale" if i % 2 else "ok",
              Antena_1=lambda i: "missing")
    assert len(events) == 2
    assert set(events[1][1]["changed"]) == {"Antena 1"}
    assert events[1][1]["channels"] == {"Antena 1": "missing", "Pro TV": "ok"}


async def test_capture_detector_and_a_channel_that_leaves_are_debounced_too(eng) -> None:
    h, events = capture_events(eng)
    h.on_heartbeat(beat(eng.clock.now(), Pro_TV="ok", Antena_1="ok"), "ws")
    for _ in range(25):
        eng.clock.advance(seconds=30)
        h.on_heartbeat(beat(eng.clock.now(), detector="stale", Pro_TV="ok"), "ws")
    assert len(events) == 2
    summary, detail = events[1]
    assert detail["changed"]["detector"]["to"] == "stale"
    assert detail["changed"]["Antena 1"]["to"] is None
    assert "no longer listed: Antena 1" in summary
    assert detail["channels"] == {"Pro TV": "ok"}
