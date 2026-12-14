# ruff: noqa: F811  (the UI fixtures are imported from tests.test_ui_server)
"""DV360 Bid Manager report-query calls are their own activity kind, ``report_query``.

"Mutating calls only" on /activity means entity status changes; report-query create / run /
delete calls are never mutating, are logged as ``report_query`` rows, and have their own
entry in the Kind filter. Migration 6 rebuilds the activity table for the new kind without
touching any existing row (the hash chain still verifies)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent.activity import query
from agent.activity.calls import call_scope, is_mutating, report_query_event
from agent.activity.chain import verify_db
from agent.activity.recorder import KINDS, ActivityRecorder
from agent.connectors.dv360 import DV360Connector
from agent.db import Database
from agent.db.schema import MIGRATIONS
from tests.test_dv360_metrics import ADVERTISER, IO_A, FakeBidManager
from tests.test_ui_server import (  # noqa: F401 - fixtures
    Ui,
    env,
    ready,
    ui,
)

BM = "doubleclickbidmanager.googleapis.com"


@pytest.mark.parametrize("method, host, path, event", [
    ("POST", BM, "/v2/queries", "report_query_create"),
    ("POST", BM, "/v2/queries/{id}:run", "report_query_run"),
    ("DELETE", BM, "/v2/queries/{id}", "report_query_delete"),
    ("GET", BM, "/v2/queries/{id}/reports/{id}", None),
    ("PATCH", "displayvideo.googleapis.com", "/v4/advertisers/{id}/insertionOrders/{id}", None),
    ("POST", "graph.facebook.com", "/v23.0/{id}", None),
])
def test_classification(method, host, path, event):
    assert report_query_event(method, host, path) == event
    if event is not None:
        assert not is_mutating(method, host, path)
    assert "report_query" in KINDS


def test_migration_6_rebuilds_activity_keeping_every_row_and_the_chain(tmp_path: Path):
    path = tmp_path / "connector.db"
    with Database(path, migrations=MIGRATIONS[:5]) as v5:
        rec = ActivityRecorder(dry_run=True)
        rec.attach(v5)
        rec.queue(*[rec.make("runtime", f"e{i}", actor="engine", summary=f"row {i}")
                    for i in range(5)])
        rec.flush()
        before = [tuple(r) for r in v5.query("SELECT * FROM activity ORDER BY id")]
        with pytest.raises(sqlite3.IntegrityError), v5.transaction() as c:
            c.execute("INSERT INTO activity (ts, kind, event, actor, dry_run, summary, detail, "
                      "hash) VALUES ('t', 'report_query', 'x', 'engine', 1, 's', '{}', ?)",
                      ("0" * 64,))
    with Database(path, migrations=MIGRATIONS[:6]) as v6:
        assert v6.schema_version() == 6
        assert [tuple(r) for r in v6.query("SELECT * FROM activity ORDER BY id")] == before
        assert verify_db(v6).ok
        rec = ActivityRecorder(dry_run=True)
        rec.attach(v6)
        rec.queue(rec.make("report_query", "report_query_create", actor="engine",
                           summary="POST", platform="dv360"))
        rec.flush()
        assert verify_db(v6).ok
        for sql in ("UPDATE activity SET summary = 'x'", "DELETE FROM activity"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"), \
                    v6.transaction() as c:
                c.execute(sql)
        with pytest.raises(sqlite3.IntegrityError), v6.transaction() as c:
            c.execute("INSERT INTO activity (ts, kind, event, actor, dry_run, summary, detail, "
                      "hash) VALUES ('t', 'bogus', 'x', 'engine', 1, 's', '{}', ?)",
                      ("0" * 64,))
        indexes = {r["name"] for r in v6.query(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'activity'")}
        assert {"activity_ts", "activity_campaign"} <= indexes


async def _dv360_pull(recorder: ActivityRecorder) -> FakeBidManager:
    fake = FakeBidManager()

    async def no_sleep(_s):
        return None

    connector = DV360Connector(
        refresh_token="1//r", client_id="c", client_secret="s", advertiser_id=ADVERTISER,
        dry_run=True, client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        metrics_poll_interval=0.0, metrics_sleep=no_sleep)
    with call_scope(recorder, actor="engine", purpose="metrics_tick", platform="dv360",
                    account=ADVERTISER):
        await connector.fetch_metrics(ADVERTISER, [IO_A], date(2026, 11, 20),
                                      date(2026, 11, 27))
    return fake


async def test_a_dv360_pull_logs_report_query_rows_and_no_mutating_call(tmp_path: Path):
    db = Database(tmp_path / "connector.db")
    rec = ActivityRecorder(dry_run=True)
    rec.attach(db)
    await _dv360_pull(rec)
    rec.flush()
    rows = [dict(r) for r in db.query("SELECT * FROM activity ORDER BY id")]
    rq = [(r["event"], r["http_method"]) for r in rows if r["kind"] == "report_query"]
    assert rq == [("report_query_create", "POST"), ("report_query_run", "POST"),
                  ("report_query_delete", "DELETE")]
    assert all(r["mutating"] == 0 for r in rows)
    calls = {(r["http_method"], r["http_host"]) for r in rows if r["kind"] == "call"}
    assert ("GET", BM) in calls  # polls stay ordinary read calls
    assert ("POST", "oauth2.googleapis.com") in calls
    mutating, _ = query.page(db, query.make_filter(mutating_only=True))
    assert mutating == []
    only, _ = query.page(db, query.make_filter(kind="report_query"))
    assert len(only) == 3 and {r["kind"] for r in only} == {"report_query"}
    db.close()


def test_activity_page_has_its_own_report_query_filter(ready: Ui) -> None:
    asyncio.run(_dv360_pull(ready.controller.activity))
    ready.controller.flush_activity()
    page = ready.client.get("/activity").text
    assert '<option value="report_query"' in page
    assert "DV360 report queries, not campaign changes" in page
    assert "Mutating calls only (campaign status changes)" in page
    only = ready.client.get("/activity?kind=report_query").text
    assert only.count('data-kind="report_query"') == 3
    assert 'data-kind="call"' not in only
    assert "report object, not a campaign change" in only
    assert 'data-event="report_query_delete"' in only
    mut = ready.client.get("/activity?mutating=1").text
    assert "No activity matches this filter" in mut
