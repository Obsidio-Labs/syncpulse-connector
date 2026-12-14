"""The Meta check after a paste (the REAL Meta connector over a Graph fake in a
real test account's shapes) and the setup checklist.

Meta variants: ads_read only (the "can read but not switch" warning, the expected live
case), ads_management, neither, a token with no ad account assigned (the picker hint), and an
invalid token. Every Graph call is a GET to graph.facebook.com, as an activity call row.
"""

from __future__ import annotations

import re

import httpx
import pytest

from agent.checklist import build_checklist, progress
from agent.config import load_settings
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.connectors.registry import ConnectorRegistry
from agent.runtime import AgentController
from agent.ui.server import create_app
from tests import test_ui_server as _ui_server
from tests.csrf_client import UiClient
from tests.fake_feed import CREF, CREF_2, KEY, campaign
from tests.test_ui_server import ADMIN_PW, META_ACCT, SECRETS, Ui
from tests.ui_support import FAST, FeedThread, wait_until

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

TEST_ACCT = "2200000000000334"
TOKEN = "EAA-META-s3cr3t-0004-verify"


class Graph:
    """``/me``, ``/me/permissions`` and ``/me/adaccounts`` as Meta answers them."""

    def __init__(self, permissions: dict[str, str], *, accounts: bool = True,
                 valid: bool = True) -> None:
        self.permissions = permissions
        self.accounts = accounts
        self.valid = valid
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method != "GET":
            return httpx.Response(500, json={"error": {"message": "no writes here"}})
        if not self.valid:
            return httpx.Response(400, json={"error": {
                "message": "Error validating access token: Session has expired",
                "type": "OAuthException", "code": 190, "fbtrace_id": "x"}})
        path = request.url.path
        if path == "/v23.0/me":
            return httpx.Response(200, json={"id": "122100000000000001",
                                             "name": "SyncPulse Connector Test"})
        if path == "/v23.0/me/permissions":
            return httpx.Response(200, json={"data": [
                {"permission": p, "status": s} for p, s in self.permissions.items()]})
        if path == "/v23.0/me/adaccounts":
            data = [{"account_id": TEST_ACCT, "name": "Obsidio Labs", "currency": "EUR",
                     "account_status": 1, "id": f"act_{TEST_ACCT}"}] if self.accounts else []
            return httpx.Response(200, json={"data": data})
        return httpx.Response(400, json={"error": {"message": "Unsupported get request.",
                                                   "code": 100, "error_subcode": 33}})


@pytest.fixture
def meta_ui(env, monkeypatch):
    holder: dict[str, Graph] = {}

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=GRAPH_BASE,
                                 transport=httpx.MockTransport(holder["graph"].handler))

    def factory(store, dry_run: bool) -> ConnectorRegistry:
        return ConnectorRegistry(
            store=store, dry_run=dry_run,
            factories={"meta": lambda c: MetaConnector(
                access_token=c["access_token"], ad_account_id=c["ad_account_id"],
                dry_run=dry_run, client=client())},
            auth_factories={"meta": lambda a: MetaConnector(
                access_token=a["access_token"], ad_account_id="", dry_run=dry_run,
                client=client())})

    with FeedThread() as feed:
        monkeypatch.setenv("OBSIDIO_FEED_URL", feed.url)
        controller = AgentController(load_settings(strict=False), registry_factory=factory,
                                     feed_timings=FAST)
        with UiClient(create_app(controller), follow_redirects=False) as c:
            c.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
            assert c.post("/wizard/step1", data={"api_key": KEY}).status_code == 200
            wait_until(controller.runtime_running, what="runtime")

            def paste(graph: Graph) -> tuple[str, str]:
                holder["graph"] = graph
                r = c.post("/auth/new", data={"platform": "meta", "label": "Test BM"})
                slot = r.headers["location"].rsplit("/", 1)[1]
                r = c.post(f"/auth/{slot}", data={"access_token": TOKEN})
                # Meta: the save goes straight to the check.
                assert r.status_code == 303 and r.headers["location"] == f"/auth/{slot}/check"
                return slot, c.get(r.headers["location"]).text

            try:
                yield c, controller, paste
            finally:
                c.portal.call(controller.stop_runtime)


def _calls(controller) -> list[dict]:
    controller.flush_activity()
    return [dict(r) for r in controller.db.query(
        "SELECT http_method, http_host, http_path, mutating, detail FROM activity "
        "WHERE kind = 'call'")]


def test_ads_read_only_token_shows_name_warning_and_the_test_account(meta_ui):
    client, controller, paste = meta_ui
    graph = Graph({"ads_read": "granted", "business_management": "granted"})
    slot, page = paste(graph)
    assert "SyncPulse Connector Test" in page and 'id="meta-name"' in page
    assert 'id="meta-perm-warning"' in page
    assert "This token can read but not switch" in page and "ads_management" in page
    assert f"Obsidio Labs · act_{TEST_ACCT} · EUR" in page
    assert TOKEN not in page
    # Only GETs to graph.facebook.com: /me (auth check + report), /me/permissions,
    # /me/adaccounts.
    assert {(r.method, r.url.host) for r in graph.requests} == {("GET", "graph.facebook.com")}
    calls = _calls(controller)
    assert {(c["http_method"], c["http_host"], c["mutating"]) for c in calls} == {
        ("GET", "graph.facebook.com", 0)}
    assert {c["http_path"] for c in calls} == {"/v23.0/me", "/v23.0/me/permissions",
                                               "/v23.0/me/adaccounts"}
    purposes = {c["detail"] for c in calls}
    assert any("check access" in d for d in purposes)
    assert any("mapping picker" in d for d in purposes)  # the account list
    controller.flush_activity()
    row = controller.db.query("SELECT summary, detail FROM activity WHERE event = "
                              "'auth_slot_checked'")[-1]
    assert "no ads_management: read only" in row["summary"] and "ads_read" in row["detail"]


def test_ads_management_token_can_switch(meta_ui):
    _, _, paste = meta_ui
    _, page = paste(Graph({"ads_read": "granted", "ads_management": "granted"}))
    assert 'id="meta-perm-ok"' in page and 'id="meta-perm-warning"' not in page


def test_declined_permissions_count_as_missing(meta_ui):
    _, _, paste = meta_ui
    _, page = paste(Graph({"ads_read": "granted", "ads_management": "declined"}))
    assert 'id="meta-perm-warning"' in page


def test_token_without_ads_permissions_is_an_error(meta_ui):
    _, _, paste = meta_ui
    _, page = paste(Graph({"public_profile": "granted"}))
    assert 'id="meta-perm-none"' in page and "can't read or switch" in page


def test_no_ad_account_assigned_shows_the_assign_assets_hint(meta_ui):
    _, _, paste = meta_ui
    _, page = paste(Graph({"ads_read": "granted"}, accounts=False))
    assert 'id="accounts-empty"' in page and "Assign assets" in page
    # The access to give is the one switching needs, not view-only.
    assert "Manage campaigns" in page and "View performance" in page
    assert "view access" not in page


def test_invalid_token_is_reported_and_nothing_else_is_read(meta_ui):
    _, _, paste = meta_ui
    graph = Graph({"ads_read": "granted"}, valid=False)
    _, page = paste(graph)
    assert "Auth not usable: CREDENTIALS_EXPIRED" in page
    assert 'id="check-accounts"' not in page
    assert [r.url.path for r in graph.requests] == ["/v23.0/me"]


# --- setup checklist ------------------------------------------------------------------------


def _items(html: str) -> dict[str, str]:
    return {key: status for status, key in
            re.findall(r'<li class="ck ck-(\w+)" data-item="([^"]+)"', html)}


def test_checklist_on_a_fresh_install(ready: Ui):
    html = ready.client.get("/checklist").text
    items = _items(html)
    assert items["admin"] == "done" and items["feed"] == "done"
    assert items["auth"] == "todo" and items["mapping"] == "todo"
    assert items["dry_run"] == "info" and 'href="/checklist/go-live"' in html
    assert f'href="/campaigns/{CREF}"' in html and 'href="/auth"' in html
    assert "Not mapped" in html
    assert re.search(r"\d of \d steps done", html)
    assert '<a href="/checklist">Setup</a>' in html  # in the nav


def test_checklist_follows_slots_and_mappings(ready: Ui):
    google = ready.client.post("/auth/new", data={"platform": "google_ads", "label": "G"})
    g = google.headers["location"].rsplit("/", 1)[1]
    ready.client.post(f"/auth/{g}", data={"developer_token": "DEV-x", "client_type": "desktop",
                                         "client_id": "cid", "client_secret": "sec",
                                         "refresh_token": "", "login_customer_id": ""})
    m = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    html = ready.client.get("/checklist").text
    items = _items(html)
    assert items["auth-meta"] == "done" and items["auth-google_ads"] == "todo"
    assert f'href="/auth/{g}"' in html and "not ready: sign in" in html
    assert "apply for Explorer access" in html  # the API-access warning for Google Ads
    assert items["auth"] == "todo"
    # Map the first campaign on Meta: it turns done, the other stays to do.
    r = ready.client.post(f"/campaigns/{CREF}/plan", data={
        "platform": "meta", "auth_slot_id": m, "account_id": META_ACCT,
        "triggered": "33333", "untriggered": "44444"})
    token = r.text.split('name="token" value="', 1)[1].split('"', 1)[0]
    ready.client.post(f"/campaigns/{CREF}/apply", data={"token": token})
    html = ready.client.get("/checklist").text
    items = _items(html)
    assert items[f"map-{CREF}"] == "done" and "Mapped on Meta" in html
    assert items["mapping"] == "done" and "1 of 1 mapped" in html  # the only campaign
    # Another registered campaign arrives: it is to do.
    ready.feed.run(lambda: ready.feed.feed.set_catalogue([campaign(), campaign(CREF_2, "Y")]))
    wait_until(lambda: len(ready.controller.campaigns()) == 2, what="catalogue update")
    items = _items(ready.client.get("/checklist").text)
    assert items[f"map-{CREF_2}"] == "todo" and items["mapping"] == "todo"


def test_checklist_unit_progress_and_live_mode(ready: Ui, monkeypatch):
    items = build_checklist(ready.controller)
    done, total = progress(items)
    assert total == len([i for i in items if i.status != "info"]) and done >= 2
    monkeypatch.setattr(ready.controller.settings, "dry_run", False)
    live = {i.key: i for i in build_checklist(ready.controller)}["dry_run"]
    assert live.status == "warn" and "for real" in live.detail


def test_checklist_before_the_feed_key_redirects_to_the_wizard(ui: Ui):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    r = ui.client.get("/checklist")
    assert r.status_code == 303 and r.headers["location"] == "/wizard"


def test_wizard_done_links_to_the_checklist_and_warns_about_the_dev_token(ui: Ui):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    r = ui.client.post("/wizard/step1", data={"api_key": KEY})
    assert 'href="/checklist"' in r.text and "apply for Explorer access" in r.text
    assert "API Center" not in r.text  # the retired token model is gone
