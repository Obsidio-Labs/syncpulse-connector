"""Metrics sharing in the UI and the runtime: the "Confirm and start sharing" page, its POST
(clears the re-confirmation, makes the campaign due at once), the campaign page states, the
dashboard alerts, and "Refresh now" (once per account per 15 min, the Google Ads guard,
logged). The fake feed answers ``/v3/metrics`` with 404.
"""

from __future__ import annotations

import html as html_lib
from datetime import timedelta

from agent import consent
from agent.consent import DRY_RUN_SENTENCE, SHARES_IDS_SENTENCE
from agent.sharing import outbox
from tests import test_ui_server as _ui_server
from tests.fake_feed import CREF
from tests.test_ui_consent import POST, _map_meta
from tests.test_ui_server import META_ACCT, Ui
from tests.ui_support import wait_until

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

CONFIRM = f"/campaigns/{CREF}/sharing"


def test_confirm_page_lists_metrics_entities_cost_and_the_dry_run_sentence(ready: Ui):
    _map_meta(ready)
    r = ready.client.post(POST, data={"metric": ["impressions", "clicks", "cost"]})
    assert r.status_code == 303 and r.headers["location"] == CONFIRM
    page = ready.client.get(CONFIRM)
    text = html_lib.unescape(page.text)
    assert page.status_code == 200
    assert DRY_RUN_SENTENCE in text and "Sending starts now, even while DRY RUN is on." in text
    assert SHARES_IDS_SENTENCE in text
    assert 'id="cost-note"' in page.text and "Cost and its currency" in text
    assert "33333" in text and "44444" in text  # the entity ids that go with the rows
    assert 'data-platform-metrics="meta">Metrics: impressions, clicks, cost' in page.text
    assert 'name="expected" value="cost"' in page.text


def test_confirm_clears_reconfirmation_and_makes_the_campaign_due_now(ready: Ui):
    _map_meta(ready)
    ready.client.post(POST, data={"metric": ["impressions", "clicks"]})
    r = ready.client.post(f"{CONFIRM}/confirm", data={"expected": ["impressions", "clicks"]})
    assert r.status_code == 200 and "Sharing confirmed: impressions, clicks" in r.text
    c = consent.get_consent(ready.controller.db, CREF)
    assert not c.reconfirm_required and c.effective == ("impressions", "clicks")
    assert 'id="sharing-active"' in r.text
    sharer = ready.controller._rt.sharer
    wait_until(lambda: any(x.campaign_ref == CREF for x in sharer.results),
               what="the share attempt after the confirm")
    # no stored rows on mapped days yet: nothing to send, so no request
    assert [x.result for x in sharer.results if x.campaign_ref == CREF] == ["skipped"]
    assert ready.feed.feed.http_requests("/v3/metrics") == []
    ready.controller.flush_activity()
    (row,) = ready.controller.db.query(
        "SELECT * FROM activity WHERE event = 'metric_sharing_confirmed'")
    assert row["actor"] == "operator" and row["campaign_ref"] == CREF


def test_a_stale_confirm_page_is_refused(ready: Ui):
    _map_meta(ready)
    ready.client.post(POST, data={"metric": ["impressions", "clicks"]})
    r = ready.client.post(f"{CONFIRM}/confirm", data={"expected": ["impressions"]})
    assert r.status_code == 409 and "Nothing was confirmed" in r.text
    assert consent.get_consent(ready.controller.db, CREF).reconfirm_required


def test_confirm_needs_the_csrf_token(ready: Ui):
    _map_meta(ready)
    ready.client.post(POST, data={"metric": ["impressions"]})
    r = ready.client.post(f"{CONFIRM}/confirm", data={"expected": ["impressions"],
                                                      "csrf_token": "wrong"})
    assert r.status_code == 403
    assert consent.get_consent(ready.controller.db, CREF).reconfirm_required


def test_removal_applies_at_once_and_shows_the_pending_withdrawal(ready: Ui):
    _map_meta(ready)
    db = ready.controller.db
    ready.client.post(POST, data={"metric": ["impressions", "clicks"]})
    ready.client.post(f"{CONFIRM}/confirm", data={"expected": ["impressions", "clicks"]})
    with db.transaction() as conn:  # as if a share had been delivered
        outbox.record_manifest_delivered(conn, CREF, ["impressions", "clicks"],
                                         "2026-11-22T10:00:00.000Z", ready.controller.clock.now())
    r = ready.client.post(POST, data={"metric": ["impressions"]})
    assert r.status_code == 200
    assert "Obsidio is being asked to delete what it received of them" in r.text
    assert consent.get_consent(db, CREF).effective == ("impressions",)
    with db.transaction() as conn:
        w = outbox.get_withdrawal(conn, CREF)
    assert w is None or w.manifest == ("impressions",)  # the sender may have tried already
    wait_until(lambda: ready.feed.feed.http_requests("/v3/metrics"),
               what="the withdrawal request")
    page = ready.client.get(f"/campaigns/{CREF}").text
    assert 'id="sharing-withdrawal"' in page  # the fake feed answers 404: still pending


def test_dashboard_shows_sharing_alerts(ready: Ui):
    with ready.controller.db.transaction() as conn:
        outbox.set_block(conn, CREF, outbox.BLOCK_STALE, "confirm again",
                         ready.controller.clock.now())
    html = ready.client.get("/api/ui/dashboard").text
    assert "CONSENT_STALE" in html


def test_lapse_a_lapsed_campaign_shows_rows_stopped_and_the_alert(ready: Ui):
    _map_meta(ready)
    db = ready.controller.db
    with db.transaction() as conn:
        outbox.mark_lapsed(conn, CREF, ready.controller.clock.now())
        conn.execute("UPDATE catalogue SET registered = 0 WHERE campaign_ref = ?", (CREF,))
    page = ready.client.get(f"/campaigns/{CREF}").text
    assert 'id="sharing-lapsed"' in page and "no more rows are sent" in page
    assert "METRICS_LAPSED" in ready.client.get("/api/ui/dashboard").text
    with db.transaction() as conn:  # registered again: the lapse no longer applies
        conn.execute("UPDATE catalogue SET registered = 1 WHERE campaign_ref = ?", (CREF,))
    assert 'id="sharing-lapsed"' not in ready.client.get(f"/campaigns/{CREF}").text
    assert "METRICS_LAPSED" not in ready.client.get("/api/ui/dashboard").text


# --- Refresh now ---------------------------------------------------------------------------

def _refresh(ui: Ui, platform: str = "meta", account: str = META_ACCT):
    return ui.client.post(f"/reports/{CREF}/refresh", data={"platform": platform,
                                                            "account": account})


def _refresh_rows(ui: Ui) -> list[dict]:
    ui.controller.flush_activity()
    return [dict(r) for r in ui.controller.db.query(
        "SELECT event, platform, account, result FROM activity WHERE event LIKE "
        "'metrics_refresh_%' ORDER BY id")]


def test_refresh_now_pulls_once_per_account_per_15_minutes(ready: Ui, monkeypatch):
    _map_meta(ready)
    c = ready.controller
    r = _refresh(ready)
    assert r.status_code == 200 and 'id="refresh-notice"' in r.text and "Refresh started" in r.text
    wait_until(lambda: not c._rt.collector.running("meta", META_ACCT), what="the pull")
    pulls = c.db.query("SELECT kind, account_id FROM metric_pulls")
    assert [(p["kind"], p["account_id"]) for p in pulls] == [("tick", META_ACCT)]
    r = _refresh(ready)
    assert r.status_code == 429 and "less than 15 minutes ago" in r.text
    # 15 minutes later it is allowed again
    real_now = c.clock.now
    monkeypatch.setattr(c.clock, "now", lambda: real_now() + timedelta(minutes=15, seconds=1))
    assert _refresh(ready).status_code == 200
    assert [(x["event"], x["result"]) for x in _refresh_rows(ready)] == [
        ("metrics_refresh_requested", "ok"), ("metrics_refresh_refused", "refused"),
        ("metrics_refresh_requested", "ok")]


def test_refresh_now_refuses_unmapped_accounts_and_bad_input(ready: Ui):
    _map_meta(ready)
    r = _refresh(ready, account="999")
    assert r.status_code == 429 and "no mapped entity" in r.text
    assert _refresh(ready, platform="nope").status_code == 400
    assert ready.controller.db.query("SELECT * FROM metric_pulls") == []


def test_refresh_now_respects_the_google_ads_guard(ready: Ui, monkeypatch):
    from tests.test_ui_consent import _map
    from tests.test_ui_server import GOOGLE_ACCT, _ga_values

    g = ready.slot("google_ads", "MCC", _ga_values())
    _map(ready, "google_ads", g, GOOGLE_ACCT, "11111", "22222")
    import agent.runtime as runtime_mod
    monkeypatch.setattr(runtime_mod.metrics_budget, "metrics_pull_allowed",
                        lambda db, now, operations=1: (False, 2000))
    r = _refresh(ready, platform="google_ads", account=GOOGLE_ACCT)
    assert r.status_code == 429 and "Google Ads daily operations guard" in r.text
    assert ready.controller.db.query("SELECT * FROM metric_pulls") == []
    assert ready.controller.db.query("SELECT * FROM metric_refreshes") == []  # not counted


def test_refresh_now_needs_the_csrf_token(ready: Ui):
    _map_meta(ready)
    r = ready.client.post(f"/reports/{CREF}/refresh", data={
        "platform": "meta", "account": META_ACCT, "csrf_token": "wrong"})
    assert r.status_code == 403
    assert ready.controller.db.query("SELECT * FROM metric_refreshes") == []


def test_report_page_offers_refresh_now_per_mapped_account(ready: Ui):
    _map_meta(ready)
    page = ready.client.get(f"/reports/{CREF}").text
    assert f'data-refresh="meta-{META_ACCT}"' in page
