"""The persistent, hash-chained activity log.

Covered: migration 3 (append-only triggers), the hash chain and its verification (an altered
row fails at exactly that row; a removed row shows as a gap), the CLI, engine decision rows
written in the engine's own transaction (frames, actions and pause gates, window closes,
restores, restart steps), platform calls through the real Meta connector's httpx client
(path template, no query string, mutating flag, the §9.1 code stamped on the failed call),
Google Ads method-level calls, redaction, the savepoint (a failing log write never rolls back
the engine), filters / paging / streamed export with a round trip, the Live Monitor read
from the log (and its dedupe), feed state events, and disk usage.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from agent.activity import calls as calls_mod
from agent.activity import query
from agent.activity.__main__ import main as cli
from agent.activity.calls import call_scope, path_template, platform_call
from agent.activity.chain import GENESIS, coerce_row, row_hash, verify_db, verify_rows
from agent.activity.recorder import (
    ActivityRecorder,
    reset_operator_context,
    set_operator_context,
)
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.db import Database
from agent.engine import state
from agent.engine.restart import restart_reassert
from agent.feed.health import FeedHealth, FeedMode
from tests.engine_support import CREF_A, META_ACCT, Engine, FakeClock, err, wid

TOKEN = "EAAsecretmetatoken0123456789abcdef"


def _db(tmp_path: Path) -> Database:
    return Database(tmp_path / "connector.db")


def _rec(db: Database, clock=None, *, dry_run: bool = True) -> ActivityRecorder:
    rec = ActivityRecorder(dry_run=dry_run, clock=clock or FakeClock())
    rec.attach(db)
    return rec


def _seed(rec: ActivityRecorder, n: int) -> None:
    for i in range(n):
        rec.queue(rec.make("operator", "test", actor="operator", summary=f"row {i}",
                           detail={"i": i}))
    rec.flush()


def _break(db: Database, sql: str, params: tuple = ()) -> None:
    """What someone with write access to the file can do: drop the guard, then edit."""
    with db.transaction() as conn:
        conn.execute("DROP TRIGGER activity_append_only_update")
        conn.execute("DROP TRIGGER activity_append_only_delete")
        conn.execute(sql, params)


# --- migration 3 + chain ------------------------------------------------------------------

def test_migration_3_creates_an_append_only_table(tmp_path: Path) -> None:
    db = _db(tmp_path)
    assert db.schema_version() >= 3  # migration 4 followed
    idx = {r["name"] for r in db.query("PRAGMA index_list(activity)")}
    assert {"activity_ts", "activity_campaign"} <= idx
    rec = _rec(db)
    _seed(rec, 2)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as c:
        c.execute("UPDATE activity SET summary = 'x' WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as c:
        c.execute("DELETE FROM activity WHERE id = 1")


def test_each_row_hashes_its_predecessor(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(_rec(db), 3)
    rows = [dict(r) for r in db.query("SELECT * FROM activity ORDER BY id")]
    assert [r["id"] for r in rows] == [1, 2, 3]
    prev = GENESIS
    for r in rows:
        assert r["hash"] == row_hash(prev, r)
        prev = r["hash"]
    result = verify_db(db)
    assert result.ok and result.rows == 3 and result.head_id == 3


def test_verify_fails_at_exactly_the_altered_row(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(_rec(db), 10)
    _break(db, "UPDATE activity SET summary = 'nothing happened' WHERE id = 6")
    result = verify_db(db)
    assert not result.ok and result.first_bad_id == 6 and result.rows == 5
    assert "row 6" in result.describe()


def test_verify_reports_a_removed_row_as_a_gap(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(_rec(db), 5)
    _break(db, "DELETE FROM activity WHERE id = 3")
    result = verify_db(db)
    assert not result.ok and result.first_bad_id == 4 and "missing" in result.reason


def test_an_empty_log_verifies(tmp_path: Path) -> None:
    result = verify_db(_db(tmp_path))
    assert result.ok and result.rows == 0 and "empty" in result.describe()


def test_cli_verify_exit_codes(tmp_path: Path, capsys) -> None:
    db = _db(tmp_path)
    _seed(_rec(db), 4)
    assert cli(["verify", "--db", str(db.path)]) == 0
    _break(db, "UPDATE activity SET result = 'forged' WHERE id = 2")
    assert cli(["verify", "--store-dir", str(tmp_path)]) == 1
    assert "FAILED at row 2" in capsys.readouterr().out
    assert cli(["verify", "--db", str(tmp_path / "nope.db")]) == 2


def test_rows_are_scrubbed_before_they_are_written(tmp_path: Path) -> None:
    db = _db(tmp_path)
    rec = _rec(db)
    rec.queue(rec.make("operator", "x", actor="operator",
                       summary=f"token {TOKEN} and obs_feed_abcdef123",
                       detail={"note": "Bearer abc.def.ghi", "access_token": "plain-value"},
                       http_path="/v1/x?access_token=zzz"))
    rec.flush()
    raw = json.dumps([dict(r) for r in db.query("SELECT * FROM activity")])
    for secret in (TOKEN, "obs_feed_abcdef123", "abc.def.ghi", "plain-value", "zzz"):
        assert secret not in raw
    assert verify_db(db).ok


def test_operator_rows_carry_the_iap_label_and_client(tmp_path: Path) -> None:
    db = _db(tmp_path)
    rec = _rec(db)
    token = set_operator_context("10.0.0.7", "ana@agency.example")
    try:
        rec.queue(rec.make("operator", "login", actor="operator", summary="admin login"))
    finally:
        reset_operator_context(token)
    rec.flush()
    row = db.query("SELECT actor, actor_label, detail FROM activity")[0]
    assert row["actor"] == "operator" and row["actor_label"] == "ana@agency.example"
    assert json.loads(row["detail"])["client"] == "10.0.0.7"


def test_rows_wait_in_the_queue_until_the_database_is_attached(tmp_path: Path) -> None:
    rec = ActivityRecorder(dry_run=True)
    rec.queue(rec.make("operator", "admin_password_set", actor="operator", summary="set"))
    assert rec.flush() == 0 and rec.pending_count() == 1
    db = _db(tmp_path)
    rec.attach(db)
    assert rec.pending_count() == 0
    assert db.query("SELECT event FROM activity")[0]["event"] == "admin_password_set"


# --- engine decision rows -----------------------------------------------------------------

async def test_a_window_is_logged_frame_by_frame_and_action_by_action(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db", dry_run=True)
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    await eng.extend(2, minutes=12)
    eng.clock.advance(minutes=13)
    await eng.tick()
    rows = eng.activity_rows()
    events = [(r["kind"], r["event"], r["result"]) for r in rows]
    assert ("operator", "mapping_applied", "applied") in events
    assert ("frame", "window_open", "opened") in events
    assert ("frame", "window_extend", "extended") in events
    assert ("decision", "d8_gate_passed", "passed") in events
    assert ("decision", "window_closed", "closed") in events
    acts = [(r["event"], r["entity"], r["actor"], json.loads(r["detail"])["phase"])
            for r in rows if r["kind"] == "decision" and r["event"] in ("enable", "pause")]
    # Pause-gate order in the window, then the restore at ends_at by the closer.
    in_window = [a for a in acts if a[3] == "in_window"]
    assert in_window[:2] == [("enable", "T1", "engine", "in_window"),
                             ("pause", "U1", "engine", "in_window")]
    restores = [a for a in acts if a[3] == "restore"]
    assert {(a[0], a[1], a[2]) for a in restores} == {("pause", "T1", "closer"),
                                                      ("enable", "U1", "closer")}
    frames = [r for r in rows if r["kind"] == "frame"]
    assert [f["event_id"] for f in frames] == [1, 2]
    assert all(f["campaign_ref"] == CREF_A and f["window_id"] == wid(1) for f in frames)
    assert all(r["dry_run"] == 1 for r in rows)
    assert verify_db(eng.db).ok
    eng.close()


async def test_a_duplicate_frame_is_logged_but_changes_nothing(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.open(1)
    await eng.open(1)
    frames = eng.activity_rows(kind="frame")
    assert [f["result"] for f in frames] == ["unmapped", "duplicate"]
    eng.close()


async def test_a_failed_triggered_enable_holds_the_gate_with_its_retry(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    eng.world.fail("meta", "T1", "enable", err("RATE_LIMITED", "slow down"))
    await eng.open(1)
    held = eng.activity_rows(event="d8_gate_held")
    assert len(held) == 1 and held[0]["code"] == "RATE_LIMITED"
    assert json.loads(held[0]["detail"])["retry_at"]
    failed = [r for r in eng.activity_rows(event="enable") if r["result"] == "failed"]
    assert failed and json.loads(failed[0]["detail"])["retry_at"]
    assert eng.world.get("meta", "U1") == "active"  # left running
    eng.close()


async def test_restart_reassert_steps_are_logged(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    eng2 = eng.reopen()
    eng2.clock.advance(minutes=11)
    await restart_reassert(eng2.executor)
    steps = eng2.activity_rows(event="restart_reassert")
    assert [s["result"] for s in steps] == ["started", "done"]
    assert json.loads(steps[0]["detail"])["closed"] == [wid(1)]
    restarted = [r for r in eng2.activity_rows(kind="decision")
                 if json.loads(r["detail"]).get("trigger") == "restart"]
    assert restarted and verify_db(eng2.db).ok
    eng2.close()


async def test_decision_rows_survive_a_crash_with_the_engine_state(tmp_path: Path) -> None:
    """Decision rows commit with the engine transaction; nothing needs a flush."""
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.open(1)
    eng.db.close()  # "hard kill": no flush, no stop
    db = Database(tmp_path / "c.db")
    events = {r["event"] for r in db.query("SELECT event FROM activity")}
    assert {"window_open", "enable", "mapping_applied"} <= events
    assert verify_db(db).ok
    db.close()


async def test_a_failing_log_write_never_rolls_back_the_engine(tmp_path: Path, monkeypatch) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"])

    def boom(conn, rows):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(ActivityRecorder, "_insert", staticmethod(boom))
    await eng.open(1)
    assert eng.window(1)["state"] == "open"  # the intake committed
    assert eng.entity("meta", "T1")["last_result"] == "success"  # the action committed
    assert eng.activity.pending_count() >= 2 and eng.activity.write_failures >= 2
    monkeypatch.undo()
    eng.activity.flush()
    assert eng.activity.pending_count() == 0
    assert {"window_open", "enable"} <= {r["event"] for r in eng.activity_rows()}
    assert verify_db(eng.db).ok
    eng.close()


# --- platform calls -----------------------------------------------------------------------

class _Meta:
    def __init__(self, *, status: str = "PAUSED", post_error: dict | None = None) -> None:
        self.status = status
        self.post_error = post_error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST":
            if self.post_error:
                return httpx.Response(400, json={"error": self.post_error})
            self.status = dict(x.split("=") for x in request.content.decode().split("&"))[
                "status"]
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[1],
                                         "status": self.status, "name": "SYNC TEST T",
                                         "account_id": META_ACCT,
                                         "objective": "OUTCOME_AWARENESS"})


class _MetaSource:
    def __init__(self, graph: _Meta, *, dry_run: bool) -> None:
        self.graph, self.dry_run = graph, dry_run

    def get_with_reason(self, slot, platform, account):
        client = httpx.AsyncClient(base_url=GRAPH_BASE, transport=httpx.MockTransport(
            self.graph.handler), headers={"Authorization": f"Bearer {TOKEN}"})
        return MetaConnector(access_token=TOKEN, ad_account_id=account, dry_run=self.dry_run,
                             client=client), None


def _meta_engine(tmp_path: Path, graph: _Meta, *, dry_run: bool) -> Engine:
    eng = Engine(tmp_path / "c.db", dry_run=dry_run)
    source = _MetaSource(graph, dry_run=dry_run)
    eng.executor._connectors = source
    eng.mappings._connectors = source
    return eng


async def test_every_platform_call_is_a_row_with_its_action(tmp_path: Path,
                                                           monkeypatch) -> None:
    graph = _Meta(status="PAUSED")
    eng = _meta_engine(tmp_path, graph, dry_run=False)
    # The runtime sets the default recorder, so a call made outside any scope (here the
    # validation read, which the controller scopes in production) is still logged.
    monkeypatch.setattr(calls_mod, "_default_recorder", eng.activity)
    await eng.map(CREF_A, "meta", triggered=["120299990000000658"], seed=False)
    await eng.open(1)
    calls = eng.activity_rows(kind="call")
    # the validation read, the baseline read, then the window's read + write
    assert len(calls) == len(graph.requests) == 4
    for c in calls:
        assert c["http_host"] == "graph.facebook.com" and "?" not in c["http_path"]
        assert c["http_path"] == "/v23.0/{id}" and c["platform"] == "meta"
        assert "fields" not in json.dumps(c)  # the query string is never kept
        assert c["duration_ms"] is not None and c["http_status"] == 200
    posts = [c for c in calls if c["http_method"] == "POST"]
    assert len(posts) == 1 and posts[0]["mutating"] == 1
    assert posts[0]["campaign_ref"] == CREF_A and posts[0]["window_id"] == wid(1)
    assert posts[0]["entity"] == "120299990000000658" and posts[0]["account"] == META_ACCT
    gets = [c for c in calls if c["http_method"] == "GET"]
    assert gets and all(g["mutating"] == 0 for g in gets)
    # the call rows come right before their decision, in the same transaction
    rows = eng.activity_rows()
    i = next(n for n, r in enumerate(rows) if r["http_method"] == "POST")
    assert rows[i + 1]["kind"] == "decision" and rows[i + 1]["event"] == "enable"
    raw = json.dumps(rows)
    assert TOKEN not in raw
    eng.close()


async def test_dry_run_logs_reads_only(tmp_path: Path) -> None:
    graph = _Meta(status="PAUSED")
    eng = _meta_engine(tmp_path, graph, dry_run=True)
    await eng.map(CREF_A, "meta", triggered=["120299990000000658"], seed=False)
    await eng.open(1)
    calls = eng.activity_rows(kind="call")
    assert calls and {c["http_method"] for c in calls} == {"GET"}
    assert not eng.activity_rows(mutating=1)
    eng.close()


async def test_a_failed_call_carries_the_section_9_1_code(tmp_path: Path) -> None:
    graph = _Meta(status="PAUSED", post_error={"code": 17, "message": "User request limit"})
    eng = _meta_engine(tmp_path, graph, dry_run=False)
    await eng.map(CREF_A, "meta", triggered=["120299990000000658"], seed=False)
    await eng.open(1)
    post = [c for c in eng.activity_rows(kind="call") if c["http_method"] == "POST"][0]
    assert post["http_status"] == 400 and post["code"] == "RATE_LIMITED"
    assert post["result"] == "error"
    eng.close()


async def test_calls_outside_an_action_are_queued_with_their_scope(tmp_path: Path) -> None:
    db = _db(tmp_path)
    rec = _rec(db)
    graph = _Meta(status="ACTIVE")
    conn = _MetaSource(graph, dry_run=True).get_with_reason("s", "meta", META_ACCT)[0]
    with call_scope(rec, actor="operator", purpose="mapping validation",
                    platform="meta", account=META_ACCT, campaign_ref=CREF_A):
        await conn.get_state("120299990000000658")
    rec.flush()
    row = dict(db.query("SELECT * FROM activity WHERE kind = 'call'")[0])
    assert row["actor"] == "operator" and row["campaign_ref"] == CREF_A
    assert json.loads(row["detail"])["purpose"] == "mapping validation"


async def test_google_ads_calls_are_logged_at_the_method_level(tmp_path: Path) -> None:
    db = _db(tmp_path)
    rec = _rec(db)
    with call_scope(rec, platform="google_ads"):
        async with platform_call("google_ads", "GoogleAdsService/Search"):
            pass
        with pytest.raises(RuntimeError):
            async with platform_call("google_ads", "CampaignService/MutateCampaigns"):
                raise RuntimeError("PERMISSION_DENIED")
    rec.flush()
    rows = [dict(r) for r in db.query("SELECT * FROM activity ORDER BY id")]
    assert [(r["http_method"], r["http_path"], r["mutating"], r["result"]) for r in rows] == [
        ("gRPC", "GoogleAdsService/Search", 0, "ok"),
        ("gRPC", "CampaignService/MutateCampaigns", 1, "error"),
    ]
    assert json.loads(rows[1]["detail"])["error"] == "RuntimeError"


def test_path_templates_drop_ids_and_query() -> None:
    assert path_template("/v23.0/act_2200000000000334/campaigns?access_token=x") == \
        "/v23.0/act_{id}/campaigns"
    assert path_template("/v4/advertisers/900000746/insertionOrders/90000099") == \
        "/v4/advertisers/{id}/insertionOrders/{id}"
    assert path_template("/open_api/v1.3/campaign/get/") == "/open_api/v1.3/campaign/get/"


# --- read side ----------------------------------------------------------------------------

async def _busy(tmp_path: Path) -> Engine:
    eng = Engine(tmp_path / "c.db", dry_run=True)
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    for n in range(3):
        await eng.open(10 + n, window=n + 1, minutes=5)
        eng.clock.advance(minutes=6)
        await eng.tick()
    return eng


async def test_filters_and_paging(tmp_path: Path) -> None:
    eng = await _busy(tmp_path)
    db = eng.db
    total = query.count(db, query.ActivityFilter())
    frames = query.count(db, query.ActivityFilter(kind="frame"))
    assert frames == 3 and total > frames
    assert query.count(db, query.ActivityFilter(platform="meta")) > 0
    assert query.count(db, query.ActivityFilter(campaign_ref=CREF_A)) > 0
    assert query.count(db, query.ActivityFilter(mutating_only=True)) == 0
    seen: list[int] = []
    before = None
    while True:
        rows, before = query.page(db, query.ActivityFilter(), before_id=before, limit=7)
        seen += [r["id"] for r in rows]
        if before is None:
            break
    assert seen == sorted(seen, reverse=True) and len(seen) == total
    # local-day bounds: Romania time
    since, until = query.local_day_bounds("2026-11-17", "2026-11-17")
    assert since == "2026-11-16T22:00:00.000Z" and until == "2026-11-17T22:00:00.000Z"
    assert query.count(db, query.make_filter(day_from="2026-11-17", day_to="2026-11-17")) == total
    assert query.count(db, query.make_filter(day_from="2026-11-18")) == 0
    eng.close()


async def _collect(gen) -> str:
    return "".join([chunk async for chunk in gen])


async def test_export_round_trips_and_verifies(tmp_path: Path, capsys) -> None:
    eng = await _busy(tmp_path)
    db = eng.db
    flt = query.ActivityFilter()
    n = query.count(db, flt)
    text_csv = await _collect(query.stream_csv(db, flt))
    text_jsonl = await _collect(query.stream_jsonl(db, flt))
    csv_rows = [coerce_row(r) for r in csv.DictReader(io.StringIO(text_csv))]
    jsonl_rows = [json.loads(line) for line in text_jsonl.splitlines()]
    assert len(csv_rows) == len(jsonl_rows) == n
    db_rows = [dict(r) for r in db.query(f"SELECT {', '.join(query.COLUMNS)} FROM activity "
                                         "ORDER BY id")]
    for exported in (csv_rows, jsonl_rows):
        assert [{k: r[k] for k in query.COLUMNS} for r in exported] == db_rows
        assert verify_rows(exported, use_row_prev=True).ok
    # a filtered export still verifies row by row (each row carries its prev_hash)
    calls = [json.loads(x) for x in (await _collect(query.stream_jsonl(
        db, query.ActivityFilter(kind="decision")))).splitlines()]
    assert calls and verify_rows(calls, use_row_prev=True).ok
    path = tmp_path / "export.jsonl"
    path.write_text(text_jsonl, encoding="utf-8")
    assert cli(["verify-export", str(path)]) == 0
    forged = jsonl_rows[:]
    forged[3] = {**forged[3], "summary": "forged"}
    path.write_text("\n".join(json.dumps(r) for r in forged), encoding="utf-8")
    assert cli(["verify-export", str(path)]) == 1
    eng.close()


async def test_monitor_events_come_from_the_log_and_survive_a_restart(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db", dry_run=True)
    await eng.map(CREF_A, "meta", triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=5)
    eng.clock.advance(minutes=6)
    await eng.tick()
    eng2 = eng.reopen()
    events = query.monitor_events(eng2.db)
    phases = [(e["kind"], e["phase"]) for e in reversed(events)]
    assert phases[0] == ("action", "baseline")  # the mapping save
    assert ("window", "opened") in phases and ("window", "closed") in phases
    assert ("action", "in_window") in phases and ("action", "restore") in phases
    opened = next(e for e in events if e["phase"] == "opened")
    assert opened["note"] == "2 entities" and opened["window_id"] == wid(1)
    assert any(e["simulated"] for e in events if e["kind"] == "action")
    eng2.close()


async def test_monitor_dedupes_repeated_failures_of_one_restore(tmp_path: Path) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"])
    await eng.open(1, minutes=5)
    eng.world.fail_always("meta", "T1", "pause", err("PLATFORM_ERROR", "500"))
    eng.clock.advance(minutes=6)
    for _ in range(4):  # 10 s, 20 s, 40 s, 80 s backoff: all within the restore window
        await eng.tick()
        eng.clock.advance(minutes=1.5)
    eng.world.heal("meta", "T1", "pause")
    await eng.tick()
    restores = [e for e in query.monitor_events(eng.db) if e["phase"] == "restore"]
    assert [e["result"] for e in reversed(restores)] == ["failed", "success"]
    assert len(eng.activity_rows(event="pause", result="failed")) >= 4  # the log keeps all
    eng.close()


def test_feed_state_changes_are_events_heartbeats_are_not() -> None:
    events: list[tuple[str, str]] = []
    h = FeedHealth(FakeClock(), on_event=lambda e, s, d: events.append((e, d.get("to"))))
    h.on_connecting()
    h.on_connected("ws")
    h.on_connected("ws")  # no change, no event
    h.on_disconnected(code=1006, reason="abnormal", established=True)
    assert events == [("feed_state", "connecting"), ("feed_state", "connected"),
                      ("feed_state", "connecting")]
    assert h.mode is FeedMode.CONNECTING


def test_disk_usage_alerts_at_80_percent(tmp_path: Path, monkeypatch) -> None:
    db = _db(tmp_path)
    _seed(_rec(db), 3)
    monkeypatch.setattr(query.shutil, "disk_usage", lambda p: (100, 79, 21))
    out = query.disk_usage(tmp_path, db.path)
    assert out["db_bytes"] > 0 and not out["alert"]
    monkeypatch.setattr(query.shutil, "disk_usage", lambda p: (100, 80, 20))
    assert query.disk_usage(tmp_path, db.path)["alert"]


def test_gate_passed_follows_the_engine_rule(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with db.transaction() as conn:
        assert state.gate_passed(conn, wid(9), "meta")  # nothing triggered: passes
    db.close()


def test_retry_delay_is_unchanged_by_the_log() -> None:
    assert state.retry_delay(1) == timedelta(seconds=10)


# --- export options and the dashboard's recent activity ------------------------------------

def test_omit_personal_blanks_ips_and_emails_only() -> None:
    text = ("admin login from 10.0.0.7 (IAP user ana@agency.example) at 2026-11-22T12:00:00Z "
            "via ::1 and 2001:db8::5; version 0.1.0, campaign 120299990000000658")
    out, found = query.omit_personal(text)
    assert found == {"ip", "email"}
    for gone in ("10.0.0.7", "ana@agency.example", "::1", "2001:db8::5"):
        assert gone not in out
    for kept in ("2026-11-22T12:00:00Z", "0.1.0", "120299990000000658"):
        assert kept in out


async def test_export_with_omit_personal_has_no_ip_or_email_and_still_verifies(
        tmp_path: Path) -> None:
    eng = await _busy(tmp_path)
    rec = eng.activity
    token = set_operator_context("192.168.1.20", "boss@agency.example")
    try:
        rec.queue(rec.make("operator", "login", actor="operator",
                           summary="admin login from 192.168.1.20 (IAP user "
                                   "boss@agency.example)"))
    finally:
        reset_operator_context(token)
    rec.flush()
    flt = query.ActivityFilter()
    plain = await _collect(query.stream_jsonl(eng.db, flt))
    assert "192.168.1.20" in plain and "boss@agency.example" in plain  # kept by default
    for text in (await _collect(query.stream_jsonl(eng.db, flt, omit_personal=True)),
                 await _collect(query.stream_csv(eng.db, flt, omit_personal=True))):
        assert "192.168.1.20" not in text and "boss@agency.example" not in text
    rows = [json.loads(x) for x in (await _collect(
        query.stream_jsonl(eng.db, flt, omit_personal=True))).splitlines()]
    marked = [r for r in rows if r["omitted"]]
    assert len(marked) == 1 and marked[0]["omitted"] == "email,ip"
    result = verify_rows(rows, use_row_prev=True)
    assert result.ok and result.omitted == 1 and "omitted" in result.describe()
    csv_rows = [coerce_row(r) for r in csv.DictReader(io.StringIO(await _collect(
        query.stream_csv(eng.db, flt, omit_personal=True))))]
    assert verify_rows(csv_rows, use_row_prev=True).ok
    # an unmarked row that was changed still fails
    rows[0] = {**rows[0], "summary": "forged"}
    assert not verify_rows(rows, use_row_prev=True).ok
    eng.close()


async def test_refused_frames_are_not_in_the_monitor_but_stay_in_the_log(tmp_path) -> None:
    eng = Engine(tmp_path / "c.db")
    await eng.map(CREF_A, "meta", triggered=["T1"])
    old = eng.clock.now() - timedelta(minutes=30)
    await eng.open(1, detected_at=old, minutes=10)  # already ended: refused
    await eng.open(2, window=2)
    assert [r["result"] for r in eng.activity_rows(kind="frame")] == ["refused_expired",
                                                                      "opened"]
    phases = [e["phase"] for e in query.monitor_events(eng.db) if e["kind"] == "window"]
    assert phases == ["opened"]
    eng.close()


def test_recent_activity_reads_operator_feed_and_runtime_rows(tmp_path: Path) -> None:
    db = _db(tmp_path)
    rec = _rec(db)
    for kind, actor in (("operator", "operator"), ("feed", "feed"), ("runtime", "engine"),
                        ("decision", "engine"), ("call", "engine")):
        rec.queue(rec.make(kind, f"{kind}_event", actor=actor, summary=kind))
    rec.flush()
    assert [r["kind"] for r in query.recent(db)] == ["runtime", "feed", "operator"]
