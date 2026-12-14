"""Metric-sharing consent in the UI, and the
traffic test: with metrics ticked but **not confirmed**, the connector makes ZERO
``/v3/metrics`` requests, on the WebSocket path and on the REST fallback (nothing is sent
before the "Confirm and start sharing" page; tests/test_sharing*.py cover what follows).
"""

from __future__ import annotations

import html as html_lib
import re
import time

from agent.consent import CONFIRM_SENTENCE, SHARES_IDS_SENTENCE
from agent.feed.health import FeedMode
from agent.ui.server import create_app
from tests import test_ui_server as _ui_server
from tests.csrf_client import UiClient
from tests.fake_feed import CREF
from tests.test_ui_server import GOOGLE_ACCT, META_ACCT, SECRETS, Ui, _ga_values
from tests.ui_support import FeedThread, open_frame, wait_until

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

PAGE = f"/campaigns/{CREF}"
POST = f"/campaigns/{CREF}/metrics"


def _map(ui: Ui, platform: str, slot: str, account: str, trig: str, untrig: str) -> None:
    r = ui.client.post(f"/campaigns/{CREF}/plan", data={
        "platform": platform, "auth_slot_id": slot, "account_id": account,
        "triggered": trig, "untriggered": untrig})
    token = r.text.split('name="token" value="', 1)[1].split('"', 1)[0]
    r = ui.client.post(f"/campaigns/{CREF}/apply", data={"token": token})
    assert "Mapping applied" in r.text, r.text


def _map_meta(ui: Ui) -> None:
    slot = ui.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    _map(ui, "meta", slot, META_ACCT, "33333", "44444")


def _boxes(page: str) -> dict[str, bool]:
    return {m.group(1): "checked" in m.group(0) for m in re.finditer(
        r'<input type="checkbox" id="metric-\w+" name="metric" value="(\w+)"[^>]*>', page)}


def _consent_rows(ui: Ui, table: str = "metric_consent") -> list[dict]:
    return [dict(r) for r in ui.controller.db.query(f"SELECT * FROM {table} ORDER BY rowid")]


def test_unmapped_campaign_offers_no_metrics(ready: Ui):
    page = ready.client.get(PAGE).text
    assert 'id="metric-sharing"' in page and 'id="consent-none-offered"' in page
    assert _boxes(page) == {}


def test_mapped_platforms_give_the_union_tagged_default_none_with_the_exact_sentences(
        ready: Ui):
    _map_meta(ready)
    page = ready.client.get(PAGE).text
    boxes = _boxes(page)
    assert boxes and not any(boxes.values())  # default: none
    assert "reach" in boxes and "post_engagement" in boxes and "cost" in boxes
    assert "video_trueview_views" not in boxes  # Google Ads only, not mapped yet
    assert "ctr" not in boxes and "frequency" not in boxes  # no rates are offered
    text = html_lib.unescape(page)
    assert SHARES_IDS_SENTENCE in text
    assert ("Sharing metrics also shares the IDs and names of the mapped campaigns."
            in text)
    assert CONFIRM_SENTENCE in text
    assert ("Saving a new metric does not send it yet: you confirm it on the next page "
            "first. Removing a metric takes effect at once.") in text
    assert 'data-note="cost">: currency is sent with it' in page

    g = ready.slot("google_ads", "MCC", _ga_values())
    _map(ready, "google_ads", g, GOOGLE_ACCT, "11111", "22222")
    page = ready.client.get(PAGE).text
    assert "video_trueview_views" in _boxes(page)
    assert "interaction_rate" not in _boxes(page)  # a rate
    label = re.search(r'<label class="metric-option" for="metric-impressions">.*?</label>',
                      page, re.S).group(0)
    assert "Google Ads" in label and "Meta" in label
    label = re.search(r'<label class="metric-option" for="metric-reach">.*?</label>',
                      page, re.S).group(0)
    assert "Meta" in label and "Google Ads" not in label


def test_ticks_are_stored_logged_and_shown_and_withdrawal_too(ready: Ui):
    _map_meta(ready)
    r = ready.client.post(POST, data={"metric": ["impressions", "clicks", "cost"]})
    # An addition goes to the confirm page; nothing is sent before it.
    assert r.status_code == 303 and r.headers["location"] == f"/campaigns/{CREF}/sharing"
    r = ready.client.get(PAGE)
    boxes = _boxes(r.text)
    assert boxes["impressions"] and boxes["clicks"] and boxes["cost"] and not boxes["reach"]
    (row,) = _consent_rows(ready)
    assert row["metrics"] == '["impressions", "clicks", "cost"]'
    assert row["reconfirm_required"] == 1 and row["granted_at"].endswith("Z")
    assert row["confirmed_metrics"] is None
    assert 'id="sharing-unconfirmed"' in r.text and 'id="sharing-off"' in r.text

    r = ready.client.post(POST, data={})  # every box un-ticked
    assert "Metric sharing turned off for this campaign. Nothing had been sent." in r.text
    assert _consent_rows(ready)[0]["metrics"] == "[]"
    log = _consent_rows(ready, "metric_consent_log")
    assert [x["change"] for x in log] == ["grant", "withdraw"]
    assert {x["operator"] for x in log} == {"admin"} and log[0]["client"]
    ready.controller.flush_activity()
    acts = ready.controller.db.query(
        "SELECT actor, campaign_ref, result FROM activity "
        "WHERE event = 'metric_consent_changed' ORDER BY id")
    assert [(a["actor"], a["campaign_ref"], a["result"]) for a in acts] == [
        ("operator", CREF, "grant"), ("operator", CREF, "withdraw")]
    assert "Change history" in ready.client.get(PAGE).text


def test_metrics_not_offered_are_refused_and_nothing_is_stored(ready: Ui):
    _map_meta(ready)
    for bad in (["video_play_actions"], ["impressions", "spend"], ["interaction_rate"]):
        r = ready.client.post(POST, data={"metric": bad})
        assert r.status_code == 400 and 'id="consent-error"' in r.text
        assert "Nothing was saved" in r.text
    assert _consent_rows(ready) == [] and _consent_rows(ready, "metric_consent_log") == []


def test_consent_post_needs_the_csrf_token(ready: Ui):
    _map_meta(ready)
    r = ready.client.post(POST, data={"metric": ["impressions"], "csrf_token": "wrong"})
    assert r.status_code == 403 and "Page expired" in r.text
    assert _consent_rows(ready) == []


# --- the gate's traffic test --------------------------------------------------------------

ALLOWED = {("GET", "/v3/catalogue"), ("GET", "/v3/events"), ("POST", "/v3/agent-heartbeat")}


def _tick_and_run_a_window(u: Ui) -> None:
    _map_meta(u)
    r = u.client.post(POST, data={"metric": ["impressions", "clicks", "reach", "cost"]})
    assert r.status_code == 303  # ticked, not confirmed: nothing may be sent
    u.feed.push(open_frame(1, 1, seconds=1.5, campaign_ref=CREF))
    wait_until(lambda: u.controller.db.query(
        "SELECT COUNT(*) AS n FROM windows WHERE state = 'closed'")[0]["n"] == 1,
        what="the window to open and close")
    time.sleep(1.0)  # several more heartbeat / poll rounds (FAST timings)


def _assert_no_metrics_traffic(feed) -> None:
    reqs = list(feed.requests)
    assert reqs, "the feed saw no traffic at all"
    assert [r for r in reqs if "metrics" in r["path"]] == []
    http = {(r["method"], r["path"]) for r in reqs if r["transport"] == "http"}
    assert http <= ALLOWED, http
    assert {r["path"] for r in reqs if r["transport"] == "ws"} <= {"/v3/stream"}


def test_zero_metrics_requests_with_metrics_ticked_over_websocket(ready: Ui):
    _tick_and_run_a_window(ready)
    feed = ready.feed.feed
    assert feed.ws_requests(), "expected the WebSocket session"
    _assert_no_metrics_traffic(feed)


def test_zero_metrics_requests_with_metrics_ticked_over_rest(env, monkeypatch):
    with FeedThread() as feed:
        feed.feed.ws_default = "refuse"  # REST fallback
        controller, world = _ui_server._make_ui(feed, monkeypatch)
        with UiClient(create_app(controller), follow_redirects=False) as client:
            u = Ui(client, controller, feed, world)
            try:
                u.setup()
                wait_until(lambda: controller.health is not None
                           and controller.health.mode is FeedMode.REST_ONLY, what="REST-only")
                wait_until(lambda: any(c["campaign_ref"] == CREF
                                       for c in controller.campaigns()), what="catalogue")
                _tick_and_run_a_window(u)
                assert feed.feed.http_requests("/v3/events"), "expected REST polling"
                _assert_no_metrics_traffic(feed.feed)
            finally:
                client.portal.call(controller.stop_runtime)


def test_fake_feed_records_unknown_routes(env):
    """The traffic test relies on the fake feed recording a /v3/metrics call if one came."""
    import httpx

    with FeedThread() as feed:
        r = httpx.post(f"{feed.url}/v3/metrics", json={"consent": {}})
        assert r.status_code == 404
        assert [(x["method"], x["path"]) for x in feed.feed.http_requests("/v3/metrics")] == [
            ("POST", "/v3/metrics")]




def test_dashboard_labels_simulated_states_under_dry_run(ready: Ui):
    """Under DRY_RUN entity_state.observed is what the entity would be."""
    _map_meta(ready)
    ready.feed.push(open_frame(1, 1, seconds=30, campaign_ref=CREF))
    wait_until(lambda: any(r["last_result"] == "dry_run" for r in ready.controller.db.query(
        "SELECT last_result FROM entity_state")), what="a simulated action")
    html = ready.client.get("/api/ui/dashboard").text
    entities = html.split('id="entities"', 1)[1].split('id="window-activity"', 1)[0]
    assert "<th>State</th>" in entities
    assert re.search(r'<td class="small observed">enabled <span class="tag sim"[^>]*>simulated'
                     r'</span></td>', entities)
    assert 'id="simulated-note"' in entities and "Nothing was changed on" in entities
    windows = html.split('id="open-windows"', 1)[1].split("</table>", 1)[0]
    assert '<span class="tag sim">simulated</span>' in windows
    assert ready.world.mutations == []
