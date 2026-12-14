# ruff: noqa: F811  (the UI fixtures are imported from tests.test_ui_server)
"""UI: /activity (filters, paging, mutating toggle), the streamed CSV / JSONL export
and the integrity check (both POST: session + CSRF), operator rows (logins incl. failures,
slots by field NAME, mapping plan/apply), the dashboard's storage panel and disk alert, and
the Live Monitor read from the persistent log across a runtime restart."""

from __future__ import annotations

import csv
import io
import json

from agent.activity import query
from agent.activity.chain import coerce_row, verify_rows
from tests.fake_feed import CREF, KEY
from tests.test_ui_server import (  # noqa: F401 - fixtures
    ADMIN_PW,
    META_ACCT,
    SECRETS,
    Ui,
    _plan,
    _token,
    env,
    ready,
    ui,
)
from tests.ui_support import open_frame, wait_until


def _window(ready: Ui) -> str:
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "44444")
    ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    ready.feed.push(open_frame(1, 1, seconds=1.5, campaign_ref=CREF))
    wait_until(lambda: ready.controller.dashboard_snapshot()["open_windows"], what="window")
    wait_until(lambda: not ready.controller.dashboard_snapshot()["open_windows"], timeout=6,
               what="window end")
    wait_until(lambda: any(e["phase"] == "restore"
                           for e in ready.controller.recent_window_events()), what="restore")
    return slot


def _events(ready: Ui) -> set[str]:
    ready.controller.flush_activity()
    return {r["event"] for r in ready.controller.db.query("SELECT event FROM activity")}


def test_activity_page_lists_frames_decisions_and_operator_actions(ready: Ui) -> None:
    _window(ready)
    events = _events(ready)
    assert {"admin_password_set", "feed_key_checked", "wizard_completed", "runtime_started",
            "feed_state", "catalogue", "auth_slot_created", "auth_slot_saved",
            "mapping_planned", "mapping_applied", "window_open", "enable", "pause",
            "d8_gate_passed", "window_closed"} <= events
    html = ready.client.get("/activity").text
    assert 'data-event="window_open"' in html and 'data-event="window_closed"' in html
    assert 'data-event="mapping_applied"' in html and "DRY RUN" in html
    frames = ready.client.get("/activity?kind=frame").text
    assert 'data-kind="frame"' in frames and 'data-kind="decision"' not in frames
    # DRY_RUN is the default: there is no mutating call at all
    mut = ready.client.get("/activity?mutating=1").text
    assert "No activity matches this filter" in mut
    bad = ready.client.get("/activity?from=yesterday")
    assert bad.status_code == 200 and "YYYY-MM-DD" in bad.text


def test_slot_edits_are_logged_by_field_name_only(ready: Ui) -> None:
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    ready.client.post(f"/auth/{slot}/test", data={"access_token": ""})
    ready.controller.flush_activity()
    rows = {r["event"]: dict(r) for r in ready.controller.db.query(
        "SELECT event, detail, summary FROM activity WHERE event LIKE 'auth_slot%'")}
    saved = json.loads(rows["auth_slot_saved"]["detail"])
    assert saved["fields_changed"] == ["access_token"]
    assert "auth_slot_tested" in rows
    dump = json.dumps([dict(r) for r in ready.controller.db.query("SELECT * FROM activity")])
    for value in (*SECRETS.values(), KEY):
        assert value not in dump


def test_failed_and_successful_logins_are_logged(ready: Ui) -> None:
    ready.client.post("/logout")
    ready.client.post("/login", data={"password": "wrong-password-1"})
    ready.client.post("/login", data={"password": ADMIN_PW})
    events = [r["event"] for r in ready.controller.db.query(
        "SELECT event FROM activity WHERE event LIKE 'log%' ORDER BY id")] if \
        ready.controller.flush_activity() is not None else []
    assert events[-3:] == ["logout", "login_failed", "login"]
    row = ready.controller.db.query(
        "SELECT actor, detail FROM activity WHERE event = 'login_failed'")[0]
    assert row["actor"] == "operator" and json.loads(row["detail"])["client"]
    assert "wrong-password-1" not in json.dumps(dict(row))


def test_export_needs_the_csrf_token_and_round_trips(ready: Ui) -> None:
    _window(ready)
    refused = ready.client.post("/activity/export", data={"format": "csv", "csrf_token": "x"})
    assert refused.status_code == 403
    db = ready.controller.db
    ready.controller.flush_activity()
    n_before = query.count(db, query.ActivityFilter())
    r_csv = ready.client.post("/activity/export", data={"format": "csv"})
    assert r_csv.status_code == 200 and r_csv.headers["content-type"].startswith("text/csv")
    assert "attachment;" in r_csv.headers["content-disposition"]
    r_jsonl = ready.client.post("/activity/export", data={"format": "jsonl"})
    csv_rows = [coerce_row(r) for r in csv.DictReader(io.StringIO(r_csv.text))]
    jsonl_rows = [json.loads(x) for x in r_jsonl.text.splitlines()]
    # an export is pinned to the rows that existed when it started, and logs itself after
    assert int(r_csv.headers["x-activity-rows"]) == len(csv_rows) == n_before
    assert int(r_jsonl.headers["x-activity-rows"]) == len(jsonl_rows) == n_before + 1
    assert [r["id"] for r in jsonl_rows[:-1]] == [r["id"] for r in csv_rows]
    assert jsonl_rows[-1]["event"] == "activity_exported"
    assert verify_rows(csv_rows, use_row_prev=True).ok
    assert verify_rows(jsonl_rows, use_row_prev=True).ok
    for body in (r_csv.text, r_jsonl.text):
        for value in (*SECRETS.values(), KEY, ADMIN_PW):
            assert value not in body
    frames = ready.client.post("/activity/export", data={"format": "jsonl", "kind": "frame"})
    assert {json.loads(x)["kind"] for x in frames.text.splitlines()} == {"frame"}


def test_verify_button_reports_the_chain(ready: Ui) -> None:
    _window(ready)
    r = ready.client.post("/activity/verify", data={})
    assert r.status_code == 200 and 'id="verify-result"' in r.text
    assert "Integrity verified" in r.text
    assert ready.client.post("/activity/verify", data={"csrf_token": "nope"}).status_code == 403


def test_monitor_and_activity_survive_a_runtime_restart(ready: Ui) -> None:
    _window(ready)
    before = ready.controller.recent_window_events()
    assert any(e["phase"] == "opened" for e in before)
    ready.client.portal.call(ready.controller.restart_runtime)
    after = ready.controller.recent_window_events()
    assert {e["id"] for e in before} <= {e["id"] for e in after}
    assert "Window opened" in ready.client.get("/api/ui/monitor").text
    assert {"runtime_stopped", "runtime_started"} <= _events(ready)


def test_dashboard_storage_panel_and_disk_alert(ready: Ui, monkeypatch) -> None:
    html = ready.client.get("/api/ui/dashboard").text
    assert 'id="storage"' in html and "connector.db" in html
    assert 'data-code="DISK_SPACE"' not in html or "% full" in html
    monkeypatch.setattr(query.shutil, "disk_usage", lambda p: (1000, 850, 150))
    html = ready.client.get("/api/ui/dashboard").text
    assert 'data-code="DISK_SPACE"' in html and "85% full" in html


def test_export_can_omit_ip_addresses_and_emails(ready: Ui) -> None:
    from agent.activity.recorder import reset_operator_context, set_operator_context

    _window(ready)
    token = set_operator_context("203.0.113.9", "boss@agency.example")
    try:
        ready.controller.audit("login", "admin login from 203.0.113.9 (IAP user "
                               "boss@agency.example)", category="login", result="ok")
    finally:
        reset_operator_context(token)
    for fmt in ("csv", "jsonl"):
        full = ready.client.post("/activity/export", data={"format": fmt})
        assert "203.0.113.9" in full.text and "boss@agency.example" in full.text  # default
        r = ready.client.post("/activity/export", data={"format": fmt, "omit_personal": "1"})
        assert r.status_code == 200 and "[omitted]" in r.text
        assert "203.0.113.9" not in r.text and "boss@agency.example" not in r.text
    assert 'name="omit_personal"' in ready.client.get("/activity").text


def test_dashboard_recent_activity_comes_from_the_log(ready: Ui) -> None:
    ready.client.post("/logout")
    ready.client.post("/login", data={"password": ADMIN_PW})
    html = ready.client.get("/api/ui/dashboard").text
    assert 'id="recent-activity"' in html and 'data-event="login"' in html
    assert 'data-event="admin_password_set"' in html  # written before the runtime started
    assert not hasattr(ready.controller, "activity_log")
