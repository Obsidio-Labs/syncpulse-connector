"""The ``dry_run_changed`` start-up row, ``python -m agent.db mode`` and the VM
operating-system age notice."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent.activity.chain import verify_db
from agent.config import AgentSettings
from agent.db.__main__ import main as db_main
from agent.db.__main__ import mode_report
from agent.engine import dry_run_record
from agent.host_os import MAX_AGE_DAYS, NOTICE_CODE, host_os
from tests import test_runtime as _rt
from tests.engine_support import CREF_A, Engine
from tests.test_runtime import _controller, _world, until

env = _rt.env
feed = _rt.feed


def _rows(e: Engine) -> list[dict]:
    return e.activity_rows(event=dry_run_record.EVENT)


async def test_first_start_records_the_initial_mode(tmp_path: Path):
    e = Engine(tmp_path / "c.db", dry_run=True)
    detail = dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    assert detail is not None and detail["from"] is None and detail["to"] == "dry_run"
    rows = _rows(e)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "runtime" and row["actor"] == "engine" and row["result"] == "ok"
    assert row["dry_run"] == 1
    assert "first start: DRY RUN" in row["summary"]
    d = json.loads(row["detail"])
    # a timestamp with its offset, besides the row's own UTC ts
    assert d["at"].endswith("+00:00") and datetime.fromisoformat(d["at"]).tzinfo is not None
    assert dry_run_record.recorded(e.db)[0] is True


async def test_an_unchanged_mode_writes_nothing(tmp_path: Path):
    e = Engine(tmp_path / "c.db", dry_run=True)
    dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    e.clock.advance(seconds=60)
    assert dry_run_record.record_mode(e.db, e.activity, True, e.clock.now()) is None
    assert len(_rows(e)) == 1


async def test_each_change_writes_exactly_one_chained_row(tmp_path: Path):
    e = Engine(tmp_path / "c.db", dry_run=True)
    dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    e.clock.advance(seconds=60)
    live = dry_run_record.record_mode(e.db, e.activity, False, e.clock.now())
    assert live == {**live, "from": "dry_run", "to": "live"}
    e.clock.advance(seconds=60)
    back = dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    assert back["from"] == "live" and back["to"] == "dry_run"
    rows = _rows(e)
    assert [r["summary"].split(";")[0] for r in rows] == [
        "mode recorded at first start: DRY RUN",
        "mode changed: DRY RUN → LIVE",
        "mode changed: LIVE → DRY RUN",
    ]
    assert [r["dry_run"] for r in rows] == [1, 0, 1]  # the row carries the NEW mode
    assert verify_db(e.db).ok
    value, since = dry_run_record.recorded(e.db)
    assert value is True and since == rows[-1]["ts"]


async def test_live_to_dry_run_with_real_window_states_warns(tmp_path: Path):
    e = Engine(tmp_path / "c.db", dry_run=False)
    await e.map(CREF_A, "meta", triggered=["111"], untriggered=["222"])
    dry_run_record.record_mode(e.db, e.activity, False, e.clock.now())
    await e.open(1)  # a real (not simulated) window: 111 enabled, 222 paused
    detail = dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    assert detail["open_windows"] == 1 and detail["windowed_real_entities"] == 2
    row = _rows(e)[-1]
    assert row["result"] == "warn" and "only simulated" in row["summary"]


async def test_going_live_with_an_open_window_is_recorded_without_a_warning(tmp_path: Path):
    e = Engine(tmp_path / "c.db", dry_run=True)
    await e.map(CREF_A, "meta", triggered=["111"])
    dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    await e.open(1)
    detail = dry_run_record.record_mode(e.db, e.activity, False, e.clock.now())
    assert detail["open_windows"] == 1 and "windowed_real_entities" not in detail
    assert _rows(e)[-1]["result"] == "ok"


async def test_a_failed_log_write_still_stores_nothing_half(tmp_path: Path, monkeypatch):
    # the row and the stored mode share one transaction: if the transaction fails, neither
    # is written, and the next start records the change again (exactly once).
    e = Engine(tmp_path / "c.db", dry_run=True)
    dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(e.db, "set_meta", boom)
    with pytest.raises(RuntimeError):
        dry_run_record.record_mode(e.db, e.activity, False, e.clock.now())
    monkeypatch.undo()
    assert dry_run_record.recorded(e.db)[0] is True and len(_rows(e)) == 1
    dry_run_record.record_mode(e.db, e.activity, False, e.clock.now())
    assert len(_rows(e)) == 2


async def test_the_runtime_records_the_mode_at_start_and_again_after_a_change(env, feed,
                                                                              monkeypatch):
    c = await _controller(_world(), dry_run=True, monkeypatch=monkeypatch)
    assert await c.start_runtime()
    await until(lambda: c.health is not None, what="runtime")
    since = c.mode_since()
    assert since is not None
    c.flush_activity()
    rows = c.db.query("SELECT summary, result FROM activity WHERE event = 'dry_run_changed'")
    assert [r["summary"] for r in rows] == ["mode recorded at first start: DRY RUN"]
    await c.stop_runtime()
    # restart with the same mode: nothing new
    c2 = await _controller(_world(), dry_run=True, monkeypatch=monkeypatch)
    assert await c2.start_runtime()
    c2.flush_activity()
    assert len(c2.db.query("SELECT 1 FROM activity WHERE event = 'dry_run_changed'")) == 1
    await c2.stop_runtime()
    # restart live (the deployment changed OBSIDIO_DRY_RUN): one row
    c3 = await _controller(_world(), dry_run=False, monkeypatch=monkeypatch)
    assert await c3.start_runtime()
    c3.flush_activity()
    rows = c3.db.query("SELECT summary FROM activity WHERE event = 'dry_run_changed' "
                       "ORDER BY id")
    assert [r["summary"] for r in rows][-1] == "mode changed: DRY RUN → LIVE"
    assert c3.mode_since() is not None
    await c3.stop_runtime()


# --- python -m agent.db mode -------------------------------------------------------------


def test_mode_cli_without_a_database_reports_the_configured_mode(tmp_path, capsys,
                                                                 monkeypatch):
    monkeypatch.setenv("OBSIDIO_DRY_RUN", "false")
    assert db_main(["mode", "--store-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "dry_run_configured=false", "dry_run_recorded=-", "recorded_at=-"]


async def test_mode_cli_reports_the_recorded_mode_read_only(tmp_path, capsys, monkeypatch):
    e = Engine(tmp_path / "connector.db", dry_run=True)
    dry_run_record.record_mode(e.db, e.activity, True, e.clock.now())
    before = (tmp_path / "connector.db").read_bytes()
    monkeypatch.delenv("OBSIDIO_DRY_RUN", raising=False)
    assert db_main(["mode", "--db", str(tmp_path / "connector.db")]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "dry_run_configured=true" and out[1] == "dry_run_recorded=true"
    assert out[2].startswith("recorded_at=20")
    assert mode_report(tmp_path / "connector.db", True)["dry_run_recorded"] == "true"
    assert (tmp_path / "connector.db").read_bytes() == before


# --- the VM's operating-system age (display only) ----------------------------------------

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _settings(monkeypatch, **env) -> AgentSettings:
    for k in ("OBSIDIO_HOST_OS_IMAGE", "OBSIDIO_HOST_OS_IMAGE_DATE",
              "OBSIDIO_HOST_OS_CHECKED_DATE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return AgentSettings()


def test_no_notice_off_google_cloud(monkeypatch):
    info = host_os(_settings(monkeypatch), NOW)
    assert not info.known and info.notice() is None


def test_the_notice_counts_from_the_last_refresh_or_check(monkeypatch):
    # an image published long ago that update.sh found current recently: no notice
    info = host_os(_settings(monkeypatch, OBSIDIO_HOST_OS_IMAGE="cos-stable-1",
                             OBSIDIO_HOST_OS_IMAGE_DATE="2026-08-01",
                             OBSIDIO_HOST_OS_CHECKED_DATE="2026-12-01"), NOW)
    assert info.notice() is None and info.days_since_check == 9
    edge = host_os(_settings(monkeypatch, OBSIDIO_HOST_OS_CHECKED_DATE="2026-11-10"), NOW)
    assert edge.days_since_check == MAX_AGE_DAYS and edge.notice() is None
    old = host_os(_settings(monkeypatch, OBSIDIO_HOST_OS_CHECKED_DATE="2026-11-09"), NOW)
    notice = old.notice()
    assert notice["code"] == NOTICE_CODE and "31 days ago" in notice["message"]
    assert "update.sh --os-only" in notice["message"]


def test_a_malformed_date_never_stops_the_connector(monkeypatch):
    info = host_os(_settings(monkeypatch, OBSIDIO_HOST_OS_IMAGE="cos",
                             OBSIDIO_HOST_OS_CHECKED_DATE="unknown"), NOW)
    assert info.known and info.checked_date is None and info.notice() is None
