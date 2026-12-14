"""Intake: one transaction per frame, §7.1 dedupe/cursor, §8.1 window semantics."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest

from agent.db.database import META_FEED_CURSOR
from agent.engine.intake import Decision
from tests.engine_support import (
    CREF_A,
    CREF_B,
    SPOT_2,
    T0,
    Engine,
    frame,
    wid,
)


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    await e.map(CREF_A, "google_ads", triggered=["T1"], untriggered=["U1"])
    e.world.calls.clear()
    yield e
    e.close()


def frames(e: Engine):
    return {r["event_id"]: dict(r) for r in e.db.query("SELECT * FROM feed_frames")}


async def test_open_persists_window_entities_frame_and_cursor_together(eng: Engine) -> None:
    r = await eng.open(10, minutes=10)
    assert r.decision is Decision.OPENED and r.entities == 2
    w = eng.window()
    assert (w["state"], w["campaign_ref"], w["ends_at"]) == ("open", CREF_A,
                                                              "2026-11-17T12:10:00.000Z")
    ents = eng.db.query("SELECT entity_id, role, auth_slot_id FROM window_entities ORDER BY role")
    assert [(x["entity_id"], x["role"], x["auth_slot_id"]) for x in ents] == [
        ("T1", "triggered", "slot1"), ("U1", "untriggered", "slot1")]
    assert eng.db.get_meta(META_FEED_CURSOR) == "10"
    stored = frames(eng)[10]
    assert stored["decision"] == "opened" and stored["type"] == "window_open"
    assert json.loads(stored["payload"])["window_id"] == wid(1)


async def test_cursor_is_written_in_the_frames_transaction_and_a_failure_rolls_back_all(
    eng: Engine, monkeypatch
) -> None:
    """A crash inside the transaction (here: the cursor write) loses the frame AND the window:
    redelivery, never loss (§7.1)."""
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(eng.db, "set_meta", boom)
    with pytest.raises(RuntimeError):
        await eng.open(10)
    assert eng.window() is None and frames(eng) == {}
    assert eng.db.get_meta(META_FEED_CURSOR) is None
    assert eng.world.calls == []
    monkeypatch.undo()
    assert (await eng.open(10)).decision is Decision.OPENED  # redelivered, processed once


async def test_dedupe_by_event_id_high_water_mark_and_seen_set(eng: Engine) -> None:
    await eng.open(10)
    assert (await eng.open(10)).decision is Decision.DUPLICATE  # same id
    assert (await eng.open(9, window=2)).decision is Decision.DUPLICATE  # below the mark
    assert eng.window(2) is None
    assert eng.db.get_meta(META_FEED_CURSOR) == "10"
    assert sorted(frames(eng)) == [10]


async def test_repeat_window_open_for_a_held_window_id_is_a_noop(eng: Engine) -> None:
    await eng.open(10, minutes=10)
    eng.world.calls.clear()
    r = await eng.open(11, minutes=30)  # new event id, same window_id
    assert r.decision is Decision.ALREADY_HELD
    assert eng.window()["ends_at"] == "2026-11-17T12:10:00.000Z"
    assert eng.world.calls == []
    assert eng.db.get_meta(META_FEED_CURSOR) == "11"


async def test_event_frames_are_recorded_only(eng: Engine) -> None:
    f = frame("event", 5, detected_at=T0, now=T0)
    r = await eng.intake.handle(f)
    assert r.decision is Decision.RECORDED
    assert eng.db.query("SELECT COUNT(*) AS n FROM windows")[0]["n"] == 0
    assert eng.world.calls == [] and eng.db.get_meta(META_FEED_CURSOR) == "5"


async def test_clamp_to_local_max_with_warning(tmp_path, caplog) -> None:
    e = Engine(tmp_path / "c.db", max_window_minutes=15)
    await e.map(CREF_A, "google_ads", triggered=["T1"])
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"):
        r = await e.open(1, minutes=120)
    assert r.clamped and any("clamped" in m for m in caplog.messages)
    w = e.window()
    assert w["ends_at"] == "2026-11-17T12:15:00.000Z"
    assert w["ends_at_raw"] == "2026-11-17T14:00:00.000Z"
    e.close()


async def test_refuse_when_ends_at_le_now_after_the_clamp(eng: Engine) -> None:
    """A replayed window whose clamped end has passed is refused (recorded, no window)."""
    detected = T0 - timedelta(minutes=90)
    f = frame("window_open", 3, detected_at=detected, ends_at=T0 + timedelta(minutes=5),
              now=T0)  # raw end in the future, but detected_at + 60 min is in the past
    r = await eng.intake.handle(f)
    assert r.decision is Decision.REFUSED_EXPIRED and r.clamped
    assert eng.window() is None and eng.world.calls == []
    assert frames(eng)[3]["decision"] == "refused_expired"
    assert eng.db.get_meta(META_FEED_CURSOR) == "3"  # recorded, cursor advances


async def test_replayed_window_still_running_is_honoured_for_its_remaining_time(eng) -> None:
    f = frame("window_open", 4, detected_at=T0 - timedelta(minutes=8),
              ends_at=T0 + timedelta(minutes=2), now=T0)
    r = await eng.intake.handle(f)
    assert r.decision is Decision.OPENED
    assert eng.world.ops() == [("enable", "T1"), ("pause", "U1")]
    assert eng.window()["ends_at"] == "2026-11-17T12:02:00.000Z"


async def test_unmapped_campaign_is_recorded_only(eng: Engine) -> None:
    """The window row is recorded with no entities; nothing acts."""
    r = await eng.open(10, campaign=CREF_B)
    assert r.decision is Decision.UNMAPPED and r.entities == 0
    w = eng.window()
    assert (w["state"], w["campaign_ref"]) == ("open", CREF_B)
    assert eng.db.query("SELECT * FROM window_entities") == []
    assert eng.world.calls == []
    assert frames(eng)[10]["decision"] == "unmapped"


async def test_mapping_saved_mid_window_takes_effect_from_the_next_window(eng) -> None:
    await eng.open(10, campaign=CREF_B, minutes=10)
    eng.clock.advance(minutes=2)
    await eng.map(CREF_B, "meta", triggered=["MT"], untriggered=["MU"])
    eng.world.calls.clear()
    # The extend finds the held (empty) window: no entity joins it, nothing is switched.
    r = await eng.extend(11, campaign=CREF_B, minutes=10)
    assert r.decision is Decision.EXTENDED
    assert eng.window()["ends_at"] == "2026-11-17T12:12:00.000Z"
    assert eng.db.query("SELECT * FROM window_entities") == []
    assert eng.world.ops() == []
    # It ends on its own; still nothing to restore.
    eng.clock.advance(minutes=11)
    await eng.tick()
    assert eng.window()["state"] == "closed" and eng.world.ops() == []
    # The next window of that campaign acts on the mapping (pause-gate order).
    r = await eng.open(12, window=2, campaign=CREF_B, minutes=10)
    assert r.decision is Decision.OPENED and r.entities == 2
    assert eng.world.ops() == [("enable", "MT"), ("pause", "MU")]


async def test_unmapped_open_window_makes_the_save_warn(eng) -> None:
    await eng.open(10, campaign=CREF_B)
    eng.world.add("meta", "MT", "paused")
    plan = await eng.mappings.plan_save(CREF_B, "meta", auth_slot_id="slot1",
                                        account_id="101000000000001", triggered=["MT"],
                                        untriggered=[])
    assert plan.ok, plan.errors
    assert plan.open_windows == [wid(1)]
    assert "take effect from the next window" in (plan.warning or "")


async def test_extend_is_max_and_never_shortens(eng: Engine) -> None:
    await eng.open(10, minutes=10)
    eng.world.calls.clear()
    eng.clock.advance(minutes=3)
    r = await eng.extend(11, minutes=10, spot=SPOT_2, channel="Antena 1")
    assert r.decision is Decision.EXTENDED
    w = eng.window()
    assert w["ends_at"] == "2026-11-17T12:13:00.000Z"
    assert w["last_detected_at"] == "2026-11-17T12:03:00.000Z"
    assert w["detected_at"] == "2026-11-17T12:00:00.000Z"  # the opening detection is kept
    # An extend with an earlier end is ignored and logged.
    r = await eng.extend(12, minutes=5)  # 12:08 < 12:13
    assert r.decision is Decision.NOT_LATER
    assert eng.window()["ends_at"] == "2026-11-17T12:13:00.000Z"
    assert eng.world.calls == []  # no platform call is needed for an extend


async def test_unknown_extend_is_treated_as_an_open(eng: Engine) -> None:
    r = await eng.extend(20, window=7, minutes=10)
    assert r.decision is Decision.OPENED
    assert eng.window(7)["state"] == "open"
    assert eng.world.ops() == [("enable", "T1"), ("pause", "U1")]


async def test_unknown_extend_with_end_le_now_is_refused(eng: Engine) -> None:
    f = frame("window_extend", 21, window=8, detected_at=T0 - timedelta(minutes=20),
              ends_at=T0 - timedelta(minutes=10), now=T0)
    assert (await eng.intake.handle(f)).decision is Decision.REFUSED_EXPIRED
    assert eng.window(8) is None


async def test_extend_of_a_locally_ended_window_reopens_it(tmp_path) -> None:
    """The local clamp ended the window; a later repeat airing extends it: treated as an open
    with a fresh entity set."""
    e = Engine(tmp_path / "c.db", max_window_minutes=10)
    await e.map(CREF_A, "google_ads", triggered=["T1"])
    await e.open(1, minutes=10)
    e.clock.advance(minutes=10)
    await e.tick()
    assert e.window()["state"] == "closed"
    assert e.world.get("google_ads", "T1") == "paused"
    e.clock.advance(minutes=1)
    r = await e.extend(2, minutes=10)
    assert r.decision is Decision.REOPENED
    w = e.window()
    assert (w["state"], w["closed_at"], w["ends_at"]) == ("open", None,
                                                           "2026-11-17T12:21:00.000Z")
    assert e.world.get("google_ads", "T1") == "active"
    e.close()


async def test_frame_cannot_move_a_window_to_another_campaign(eng: Engine) -> None:
    await eng.map(CREF_B, "google_ads", triggered=["T9"])
    await eng.open(10)
    eng.world.calls.clear()
    r = await eng.extend(11, campaign=CREF_B, minutes=30)
    assert r.decision is Decision.MISMATCH
    assert eng.window()["campaign_ref"] == CREF_A
    assert eng.world.calls == []


async def test_entity_set_is_captured_at_open(eng: Engine) -> None:
    """The window acts on the set captured at open; a later mapping edit does not join
    the open window."""
    await eng.open(10)
    await eng.map(CREF_A, "google_ads", triggered=["T1", "T2"], untriggered=["U1"])
    ents = {r["entity_id"] for r in eng.db.query("SELECT entity_id FROM window_entities")}
    assert ents == {"T1", "U1"}
    assert eng.world.get("google_ads", "T2") == "paused"  # baseline, not windowed


async def test_pre_registration_frames_are_tolerated(eng: Engine) -> None:
    """A frame for a detection before the campaign's registration goes through the
    normal rules: an expired one is refused, nothing crashes, nothing is switched."""
    old = T0 - timedelta(days=3)
    f = frame("window_open", 2, window=3, detected_at=old, ends_at=old + timedelta(minutes=10),
              now=T0)
    assert (await eng.intake.handle(f)).decision is Decision.REFUSED_EXPIRED
    e = frame("event", 1, detected_at=old, now=T0)
    assert (await eng.intake.handle(e)).decision is Decision.DUPLICATE  # below the mark now
    assert eng.world.calls == []


async def test_hand_off_runs_only_after_commit_and_only_for_window_changes(tmp_path) -> None:
    e = Engine(tmp_path / "c.db")
    await e.map(CREF_A, "google_ads", triggered=["T1"])
    seen = []

    def hand_off(result):
        # The frame and window are committed: an independent read sees them.
        seen.append((result.decision, e.db.get_meta(META_FEED_CURSOR),
                     e.window() is not None))

    e.intake._hand_off = hand_off
    await e.intake.handle(frame("event", 1, detected_at=T0, now=T0))
    await e.open(2)
    await e.open(2)  # duplicate: no hand-off
    assert seen == [(Decision.OPENED, "2", True)]
    e.close()
