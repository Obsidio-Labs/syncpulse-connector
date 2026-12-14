"""Maximum window length setting and the daily chain-head line.

A Settings-page value in ``connector.db``, 1-60 min, that may only shorten the local
clamp; applied to new frames only; the active value and its source always shown.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

import pytest

from agent.activity import chain_head
from agent.engine import max_window as mw
from agent.engine.intake import Decision
from tests import test_ui_server as _ui_server
from tests.engine_support import Engine
from tests.test_ui_server import Ui

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready


# --- validation + resolution ------------------------------------------------------------

@pytest.mark.parametrize("raw", ["0", "61", "-5", "abc", "", "  ", "1.5", "1e1", "٣", "999"])
def test_out_of_range_or_non_numbers_are_refused(raw):
    with pytest.raises(ValueError):
        mw.parse_ui_value(raw)


@pytest.mark.parametrize("raw, minutes", [("1", 1), ("60", 60), (" 30 ", 30)])
def test_whole_minutes_1_to_60_are_accepted(raw, minutes):
    assert mw.parse_ui_value(raw) == minutes


def test_the_shorter_limit_is_active_and_its_source_is_named():
    assert mw.resolve(None, 60, False) == mw.MaxWindow(60, "default", None, 60, False)
    assert mw.resolve(None, 45, True).source == "env"
    w = mw.resolve(20, 60, False)
    assert (w.minutes, w.source, w.stored_ignored) == (20, "settings", False)
    assert "Settings page" in w.source_label
    w = mw.resolve(50, 30, True)  # never lengthens the env ceiling
    assert (w.minutes, w.source, w.stored_ignored) == (30, "env", True)
    assert w.source_label == "OBSIDIO_MAX_WINDOW_MINUTES"


def test_store_refuses_out_of_range_and_unreadable_values_count_as_unset(tmp_path: Path):
    e = Engine(tmp_path / "c.db")
    try:
        with pytest.raises(ValueError):
            mw.store(e.db, 61)
        mw.store(e.db, 15)
        assert mw.read_stored(e.db) == 15
        with e.db.transaction() as conn:
            e.db.set_meta(conn, mw.META_MAX_WINDOW, "999")  # e.g. written by hand
        assert mw.read_stored(e.db) is None
        mw.store(e.db, None)
        assert e.db.get_meta(mw.META_MAX_WINDOW) is None
    finally:
        e.close()


# --- intake: new frames only --------------------------------------------------------------

async def test_a_shorter_limit_applies_to_new_frames_only(tmp_path: Path):
    e = Engine(tmp_path / "c.db", max_window_minutes=60)
    try:
        await e.map("5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30", "meta", triggered=["111"])
        r1 = await e.open(1, window=1, minutes=30)  # before the change: 30 min kept
        assert r1.decision is Decision.OPENED and not r1.clamped
        first_end = e.window(1)["ends_at"]

        mw.store(e.db, 10)
        assert e.intake.max_window() == timedelta(minutes=10)
        # The stored window keeps its end; an extend is clamped by the new limit, and an
        # extend never shortens a window, so it is ignored.
        r2 = await e.extend(2, window=1, minutes=40)
        assert r2.decision is Decision.NOT_LATER and r2.clamped
        assert e.window(1)["ends_at"] == first_end
        # A new window is clamped to the new limit, and the activity row says so.
        r3 = await e.open(3, window=2, minutes=30)
        assert r3.decision is Decision.OPENED and r3.clamped
        w2 = e.window(2)
        assert w2["ends_at"] < w2["ends_at_raw"]
        row = e.activity_rows(event_id=3)[0]
        assert '"max_window_minutes":10' in row["detail"] and "[clamped]" in row["summary"]

        # A stored value longer than the env ceiling never lengthens it.
        e2 = Engine(tmp_path / "d.db", max_window_minutes=5)
        try:
            mw.store(e2.db, 30)
            assert e2.intake.max_window() == timedelta(minutes=5)
        finally:
            e2.close()
    finally:
        e.close()


# --- UI ----------------------------------------------------------------------------------

def _window_rows(ui: Ui) -> list[dict]:
    ui.controller.flush_activity()
    return [dict(r) for r in ui.controller.db.query(
        "SELECT * FROM activity WHERE event = 'max_window_changed' ORDER BY id")]


@pytest.mark.parametrize("raw", ["0", "61", "abc", ""])
def test_settings_refuses_bad_values_and_stores_nothing(ready: Ui, raw):
    r = ready.client.post("/settings/max-window", data={"minutes": raw})
    assert r.status_code == 200 and 'id="window-error"' in r.text
    assert ready.controller.db.get_meta(mw.META_MAX_WINDOW) is None
    assert "<strong>60 min</strong>" in r.text and "the built-in default" in r.text
    assert _window_rows(ready) == []


def test_settings_saves_shows_source_logs_and_clears(ready: Ui):
    page = ready.client.get("/settings").text
    assert "Window length is set in SyncPulse." in page
    assert "<strong>60 min</strong>" in page and "(from the built-in default)" in page

    r = ready.client.post("/settings/max-window", data={"minutes": "15"})
    assert 'id="window-notice"' in r.text and "Applies to new windows only" in r.text
    assert "<strong>15 min</strong>" in r.text
    assert "(from the Settings page (stored in connector.db))" in r.text
    assert ready.controller.db.get_meta(mw.META_MAX_WINDOW) == "15"
    assert ready.controller.max_window().minutes == 15
    assert ready.controller.dashboard_snapshot()["max_window_minutes"] == 15
    rows = _window_rows(ready)
    assert len(rows) == 1 and rows[0]["actor"] == "operator"
    assert "set to 15 min" in rows[0]["summary"] and "applies to new frames" in rows[0]["summary"]

    r = ready.client.post("/settings/max-window", data={"clear": "1", "minutes": "x"})
    assert "Maximum window length reset: 60 min" in r.text
    assert ready.controller.db.get_meta(mw.META_MAX_WINDOW) is None
    assert len(_window_rows(ready)) == 2


def test_settings_explains_dry_run_without_a_switch(ready: Ui):
    page = ready.client.get("/settings").text
    assert 'id="dry-run-on"' in page and "never switches anything on or off" in page
    assert "This page has no switch for it." in page
    assert 'name="dry_run"' not in page and "/settings/dry-run" not in page
    assert ready.client.post("/settings/dry-run", data={"dry_run": "false"}).status_code in (
        404, 405)
    assert ready.controller.settings.dry_run is True


def test_campaign_page_says_window_length_is_set_in_syncpulse(ready: Ui):
    page = ready.client.get(f"/campaigns/{_ui_server.CREF}").text
    assert "Window length is set in SyncPulse." in page


# --- daily chain head --------------------------------------------------------------

async def test_chain_head_is_written_with_the_last_row_id_and_hash(tmp_path: Path, caplog):
    e = Engine(tmp_path / "c.db")
    try:
        await e.map("5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30", "meta", triggered=["111"])
        e.activity.queue(e.activity.make("operator", "x", actor="operator", summary="queued"))
        day = chain_head.utc_day(e.clock.now())
        assert not chain_head.written_on(e.db, day)
        with caplog.at_level(logging.INFO, logger="agent.activity.chain_head"):
            out = chain_head.write(e.db, e.activity, e.clock.now())
        rows = e.activity_rows()
        last_before = rows[-2]  # the queued row was flushed first, then the head was taken
        assert last_before["event"] == "x" and out["id"] == last_before["id"]
        assert out["hash"] == last_before["hash"]
        head_row = rows[-1]
        assert head_row["event"] == "chain_head" and head_row["kind"] == "runtime"
        assert head_row["summary"] == (f"daily chain head: last row {out['id']}, "
                                       f"hash {out['hash']}")
        assert f'"head_hash":"{out["hash"]}"' in head_row["detail"]
        lines = [r.getMessage() for r in caplog.records if r.name == "agent.activity.chain_head"]
        assert lines == [f"activity log chain head (daily): last row id={out['id']} "
                         f"hash={out['hash']} ts={last_before['ts']}"]
        assert chain_head.written_on(e.db, day)
        assert not chain_head.written_on(
            e.db, chain_head.utc_day(e.clock.now() + timedelta(days=1)))
        from agent.activity.chain import verify_db
        assert verify_db(e.db).ok
    finally:
        e.close()


def test_runtime_writes_the_chain_head_once_per_day(ready: Ui, caplog):
    c = ready.controller

    def heads() -> int:
        c.flush_activity()
        return c.db.query("SELECT COUNT(*) AS n FROM activity "
                          "WHERE event = 'chain_head'")[0]["n"]

    from tests.ui_support import wait_until
    wait_until(lambda: heads() == 1, what="the start-up chain head")
    assert c.log_chain_head_if_due() is False  # today's is written
    c._chain_head_day = None  # as after a restart on the same day
    assert c.log_chain_head_if_due() is False and heads() == 1
