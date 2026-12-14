"""The local UI, driven through FastAPI's TestClient.

The feed is the scriptable fake feed on 127.0.0.1 (real sockets, in a background thread);
platforms are fake connectors behind the REAL connector registry. Covered: the auth flow,
the wizard's feed-key check (GET /v3/catalogue), local auth slots with write-only secrets
, the campaign mapping confirm flow, the dashboard (feed state incl.
REST-only, alerts, gap acknowledge, open windows, catalogue), the Live Monitor, settings,
and a crawl asserting that no secret ever appears in any HTML response.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.csrf_client import UiClient

from agent.config import load_settings
from agent.connectors.registry import auth_slot_key
from agent.feed.health import FeedMode
from agent.runtime import API_KEY_STORE_KEY, AgentController
from agent.ui.server import create_app
from tests.engine_support import World
from tests.fake_feed import CREF, CREF_2, KEY, campaign
from tests.ui_support import FAST, FeedThread, fake_registry_factory, open_frame, wait_until

ADMIN_PW = "admin-password-123"
GOOGLE_ACCT = "4440001111"
META_ACCT = "101000000000001"

# Distinctive secret values: none of them may ever appear in an HTML response.
SECRETS = {
    "developer_token": "DEVTOKEN-s3cr3t-0001",
    "client_secret": "CLIENTSECRET-s3cr3t-0002",
    "refresh_token": "REFRESH-s3cr3t-0003",
    "access_token": "EAA-META-s3cr3t-0004",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A fresh install: tmp cwd, store dir, no secrets set."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))
    for var in ("OBSIDIO_FEED_API_KEY", "OBSIDIO_AGENT_API_KEY", "OBSIDIO_STORE_PASSPHRASE",
                "OBSIDIO_DRY_RUN"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@dataclass
class Ui:
    client: UiClient
    controller: AgentController
    feed: FeedThread
    world: World

    def setup(self, key: str = KEY) -> None:
        self.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
        r = self.client.post("/wizard/step1", data={"api_key": key})
        assert r.status_code == 200, r.text

    def connected(self) -> None:
        wait_until(lambda: self.controller.health is not None
                   and self.controller.health.mode is FeedMode.CONNECTED, what="connected")
        wait_until(lambda: any(c["campaign_ref"] == CREF for c in self.controller.campaigns()),
                   what="catalogue")

    def slot(self, platform: str, label: str, values: dict[str, str]) -> str:
        r = self.client.post("/auth/new", data={"platform": platform, "label": label})
        slot_id = r.headers["location"].rsplit("/", 1)[1]
        r = self.client.post(f"/auth/{slot_id}", data=values)
        assert r.status_code == 303, r.text
        return slot_id


def _ga_values() -> dict[str, str]:
    return {"developer_token": SECRETS["developer_token"], "client_id": "cid.apps",
            "client_secret": SECRETS["client_secret"], "refresh_token": SECRETS["refresh_token"],
            "login_customer_id": ""}


def _make_ui(feed: FeedThread, monkeypatch) -> tuple[AgentController, World]:
    monkeypatch.setenv("OBSIDIO_FEED_URL", feed.url)
    world = World()
    world.add("google_ads", "11111", "paused", account=GOOGLE_ACCT, name="GA trig")
    world.add("google_ads", "22222", "active", account=GOOGLE_ACCT, name="GA untrig")
    world.add("meta", "33333", "paused", account=META_ACCT, name="Meta trig")
    world.add("meta", "44444", "active", account=META_ACCT, name="Meta untrig")
    world.add("meta", "55555", "draft", account=META_ACCT, name="never served")
    controller = AgentController(load_settings(strict=False),
                                 registry_factory=fake_registry_factory(world),
                                 feed_timings=FAST)
    return controller, world


@pytest.fixture
def ui(env, monkeypatch):
    with FeedThread() as feed:
        controller, world = _make_ui(feed, monkeypatch)
        with UiClient(create_app(controller), follow_redirects=False) as client:
            u = Ui(client, controller, feed, world)
            try:
                yield u
            finally:
                client.portal.call(controller.stop_runtime)


@pytest.fixture
def ready(ui: Ui) -> Ui:
    ui.setup()
    ui.connected()
    return ui


def _plain_client(controller: AgentController, clock=None) -> UiClient:
    return UiClient(create_app(controller, session_time_source=clock), follow_redirects=False)


# --- auth flow (no runtime) ---------------------------------------------------------------


def test_unauthenticated_routes_redirect_to_setup_then_login(env):
    controller = AgentController(load_settings(strict=False))
    client = _plain_client(controller)
    for path in ("/", "/auth", "/settings", "/monitor", "/wizard", "/campaigns"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/setup"
    assert client.get("/setup").status_code == 200
    assert client.get("/static/htmx.min.js").status_code == 200
    # A fresh install in setup has nothing to restore yet, so it is healthy.
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "setup"}

    from agent.ui.auth import AdminPassword

    AdminPassword(controller.settings.store_dir).set_password(ADMIN_PW)
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_setup_then_login_then_authenticated_then_expired(env):
    controller = AgentController(load_settings(strict=False))
    clock = {"t": datetime(2026, 6, 17, 9, 0, tzinfo=UTC)}
    client = _plain_client(controller, clock=lambda: clock["t"])

    assert client.post("/setup", data={"password": ADMIN_PW, "confirm": "x"}).status_code == 200
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    assert r.status_code == 303 and r.headers["location"] == "/wizard"
    assert client.get("/wizard").status_code == 200

    clock["t"] += timedelta(hours=25)
    r = client.get("/wizard")
    assert r.status_code == 303 and r.headers["location"] == "/login"

    assert client.post("/login", data={"password": "wrong"}).status_code == 200
    r = client.post("/login", data={"password": ADMIN_PW})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/wizard").status_code == 200


def test_security_headers_on_every_page(env):
    controller = AgentController(load_settings(strict=False))
    r = _plain_client(controller).get("/setup")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"


def test_v1_stored_agent_key_is_not_a_feed_key(env):
    controller = AgentController(load_settings(strict=False))
    controller.store().write("config:agent_api_key", {"agent_api_key": "obs_agent_old"})
    assert controller.effective_api_key() is None
    assert not controller.runtime_ready()


# --- wizard: format check, then GET /v3/catalogue against the feed ------------------------


def test_wizard_bad_format_never_reaches_the_feed(ui: Ui):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    for bad in ("garbage", "obs_agent_v1_key_value", "obs_feed_", "obs_feed_a b"):
        r = ui.client.post("/wizard/step1", data={"api_key": bad})
        assert r.status_code == 200 and "doesn" in r.text and "obs_feed_" in r.text
    assert not ui.feed.feed.http_requests("/v3/catalogue")
    assert not ui.controller.runtime_ready()


def test_wizard_key_rejected_by_the_feed_is_not_saved(ui: Ui):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    wrong = "obs_feed_" + "w" * 43
    r = ui.client.post("/wizard/step1", data={"api_key": wrong})
    assert "The feed rejected this key" in r.text and "UNAUTHORIZED" in r.text
    assert ui.controller.store().read(API_KEY_STORE_KEY) is None
    req = ui.feed.feed.http_requests("/v3/catalogue")[-1]
    assert req["headers"]["authorization"] == f"Bearer {wrong}"
    assert req["headers"]["user-agent"].startswith("obsidio-sync-connector/")
    assert wrong not in r.text  # the key is never echoed back


def test_wizard_key_accepted_starts_the_runtime_without_a_restart(ui: Ui):
    ui.setup()
    assert ui.controller.store().read(API_KEY_STORE_KEY) == {"feed_api_key": KEY}
    ui.connected()
    assert ui.controller.runtime_running()
    assert ui.feed.feed.sessions  # the feed client subscribed
    assert not (Path(ui.controller.settings.store_dir).parent / ".env").exists()
    r = ui.client.get("/wizard")
    assert "Already configured" in r.text


def test_wizard_done_page_reports_the_catalogue_size(ui: Ui):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    ui.feed.run(lambda: ui.feed.feed.set_catalogue([campaign(), campaign(CREF_2, "Other")]))
    r = ui.client.post("/wizard/step1", data={"api_key": KEY})
    assert "The feed accepted the key: 2" in r.text


def test_wizard_unreachable_feed_offers_save_anyway(ui: Ui, monkeypatch):
    ui.client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    # An HTML 403 from a proxy or CDN is not the feed answering: "unreachable".
    ui.feed.run(lambda: setattr(ui.feed.feed, "rest_override",
                                (403, "<html>blocked</html>", "text/html")))
    r = ui.client.post("/wizard/step1", data={"api_key": KEY})
    assert "Could not reach the feed" in r.text and 'name="save_anyway"' in r.text
    assert ui.controller.store().read(API_KEY_STORE_KEY) is None
    r = ui.client.post("/wizard/step1", data={"api_key": KEY, "save_anyway": "1"})
    assert "saved without a check" in r.text
    assert ui.controller.effective_api_key() == KEY


# --- auth slots: create / test / delete, write-only secrets -------------------------


def test_create_fill_list_and_delete_slots(ready: Ui):
    c = ready.controller
    a = ready.slot("google_ads", "Agency MCC", _ga_values())
    r = ready.client.post("/auth/new", data={"platform": "meta", "label": "BM"})
    b = r.headers["location"].rsplit("/", 1)[1]
    assert a != b
    assert ready.client.post("/auth/new", data={"platform": "gam", "label": "x"}).headers[
        "location"] == "/auth"
    stored = c.store().read(auth_slot_key(a))
    assert stored == {"platform": "google_ads", "label": "Agency MCC", "client_id": "cid.apps",
                      **{k: SECRETS[k] for k in ("developer_token", "client_secret",
                                                 "refresh_token")}}
    html = ready.client.get("/auth").text
    assert "Agency MCC" in html and "BM" in html and "not configured" in html
    assert "Delete auth slot" in ready.client.get(f"/auth/{a}/delete").text
    assert ready.client.post(f"/auth/{a}/delete").status_code == 303
    assert c.store().read(auth_slot_key(a)) is None


def test_form_platform_and_label_are_server_side(ready: Ui):
    slot = ready.slot("google_ads", "MCC", _ga_values())
    ready.client.post(f"/auth/{slot}", data={**_ga_values(), "platform": "meta",
                                             "label": "evil"})
    stored = ready.controller.store().read(auth_slot_key(slot))
    assert stored["platform"] == "google_ads" and stored["label"] == "MCC"


def test_secrets_are_write_only_and_blank_keeps_the_stored_value(ready: Ui):
    slot = ready.slot("google_ads", "MCC", _ga_values())
    html = ready.client.get(f"/auth/{slot}").text
    for value in SECRETS.values():
        assert value not in html
    assert 'value="cid.apps"' in html  # non-secret fields are shown
    assert "stored: leave blank to keep" in html
    # Blank secrets keep the stored values; a non-secret change is saved.
    r = ready.client.post(f"/auth/{slot}", data={"developer_token": "", "client_id": "cid2",
                                                 "client_secret": "", "refresh_token": "",
                                                 "login_customer_id": "4440009999"})
    assert r.status_code == 303
    stored = ready.controller.store().read(auth_slot_key(slot))
    assert stored["developer_token"] == SECRETS["developer_token"]
    assert stored["client_id"] == "cid2" and stored["login_customer_id"] == "4440009999"
    # A typed secret replaces the stored one.
    ready.client.post(f"/auth/{slot}", data={**_ga_values(), "refresh_token": "REFRESH-new"})
    assert ready.controller.store().read(auth_slot_key(slot))["refresh_token"] == "REFRESH-new"


def test_missing_required_secret_on_a_new_slot_is_an_error_without_echo(ready: Ui):
    r = ready.client.post("/auth/new", data={"platform": "google_ads", "label": "G"})
    slot = r.headers["location"].rsplit("/", 1)[1]
    # The refresh token comes from Sign in with Google, so it is not required on
    # save; the OAuth client secret still is.
    r = ready.client.post(f"/auth/{slot}", data={**_ga_values(), "client_secret": ""})
    assert r.status_code == 400 and "Required: OAuth client secret" in r.text
    assert SECRETS["developer_token"] not in r.text  # typed secrets are not echoed either
    assert SECRETS["refresh_token"] not in r.text
    assert ready.controller.store().read(auth_slot_key(slot)) == {"platform": "google_ads",
                                                                  "label": "G"}


def test_test_connection_uses_typed_values_then_falls_back_to_stored(ready: Ui):
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    r = ready.client.post(f"/auth/{slot}/test", data={"access_token": "bad-token"})
    assert "fake auth rejected" in r.text
    r = ready.client.post(f"/auth/{slot}/test", data={"access_token": ""})
    assert "auth valid" in r.text  # stored value used
    assert ready.controller.store().read(auth_slot_key(slot))["access_token"] == SECRETS[
        "access_token"]  # a test never saves
    empty = ready.client.post("/auth/new", data={"platform": "meta", "label": "x"})
    empty_id = empty.headers["location"].rsplit("/", 1)[1]
    r = ready.client.post(f"/auth/{empty_id}/test", data={"access_token": ""})
    assert "Missing: System-user access token" in r.text


def test_unknown_or_invalid_slot_ids_redirect(ready: Ui):
    for slot in ("0123456789ab", "UPPERCASE", "x" * 40):
        assert ready.client.get(f"/auth/{slot}").headers["location"] == "/auth"
        assert ready.client.post(f"/auth/{slot}", data={"access_token": "t"}).status_code == 303
    assert ready.controller.delete_auth_slot("0123456789ab") is False


# --- campaigns + mapping ---------------------------------------------


def _plan(ui: Ui, platform: str, slot: str, account: str, trig: str, untrig: str):
    return ui.client.post(f"/campaigns/{CREF}/plan", data={
        "platform": platform, "auth_slot_id": slot, "account_id": account,
        "triggered": trig, "untriggered": untrig})


def _token(html: str) -> str:
    marker = 'name="token" value="'
    return html.split(marker, 1)[1].split('"', 1)[0]


def test_campaign_list_and_page_from_the_catalogue(ready: Ui):
    html = ready.client.get("/campaigns").text
    assert "Brand X Winter" in html and "not mapped" in html
    page = ready.client.get(f"/campaigns/{CREF}").text
    assert "Pro TV" in page and "bx_30s" in page
    assert "No Meta auth slot yet" in page
    assert ready.client.get(f"/campaigns/{CREF_2}").headers["location"] == "/campaigns"


def test_mapping_is_validated_planned_and_applied_only_on_confirm(ready: Ui):
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    # Unknown and DRAFT entities are refused; nothing written.
    r = _plan(ready, "meta", slot, META_ACCT, "33333, 99999", "55555")
    assert "can't be saved" in r.text and "99999" in r.text and "55555" in r.text
    assert 'name="token"' not in r.text
    assert ready.controller.db.query("SELECT COUNT(*) AS n FROM mapping_bindings")[0]["n"] == 0
    # Entity in both lists.
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "33333")
    assert "in both lists" in r.text
    # Wrong-platform slot.
    g = ready.slot("google_ads", "MCC", _ga_values())
    r = _plan(ready, "meta", g, META_ACCT, "33333", "44444")
    assert "is a google_ads slot, not meta" in r.text

    calls_before = len(ready.world.calls)
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "44444")
    assert "What happens when you confirm" in r.text
    assert "PAUSE: meta 101000000000001/33333 (Meta trig), add as triggered" in r.text
    assert "ENABLE: meta 101000000000001/44444 (Meta untrig), add as untriggered" in r.text
    assert "DRY RUN" in r.text
    # Planning only read the platform (get_state); nothing switched, nothing written.
    assert {op for _, _, op in ready.world.calls[calls_before:]} == {"get_state"}
    assert ready.controller.db.query("SELECT COUNT(*) AS n FROM mapping_bindings")[0]["n"] == 0

    token = _token(r.text)
    r = ready.client.post(f"/campaigns/{CREF}/apply", data={"token": token})
    assert "Mapping applied" in r.text and "Baseline applied" in r.text
    assert ready.controller.db.query("SELECT COUNT(*) AS n FROM mapping_bindings")[0]["n"] == 1
    assert ready.world.mutations == []  # DRY_RUN: no mutating call
    # A token is single-use.
    r = ready.client.post(f"/campaigns/{CREF}/apply", data={"token": token})
    assert "expired or was already used" in r.text
    page = ready.client.get(f"/campaigns/{CREF}").text
    assert "Mapped through <strong>BM</strong>" in page


def test_saving_during_an_open_window_warns_and_delete_is_planned(ready: Ui):
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "44444")
    ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    ready.feed.push(open_frame(1, 1, seconds=30, campaign_ref=CREF))
    wait_until(lambda: ready.controller.dashboard_snapshot()["open_windows"], what="window")
    assert "A window of this campaign is open" in ready.client.get(f"/campaigns/{CREF}").text
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "")
    assert "window(s) of this campaign are open" in r.text
    assert "leaves the open window of this campaign now" in r.text
    r = ready.client.post(f"/campaigns/{CREF}/delete-plan", data={"platform": "meta"})
    assert "Remove Meta mapping" in r.text and "remove as triggered" in r.text


# --- dashboard ----------------------------------------------------------------------------


def test_dashboard_shows_feed_window_entities_and_catalogue(ready: Ui):
    slot = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    r = _plan(ready, "meta", slot, META_ACCT, "33333", "44444")
    ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    ready.feed.push(open_frame(1, 1, seconds=1.5, campaign_ref=CREF))
    wait_until(lambda: ready.controller.dashboard_snapshot()["open_windows"], what="window")
    html = ready.client.get("/api/ui/dashboard").text
    assert 'id="feed-state">Connected' in html
    assert "c3a1e6f2-8b4d-4e7a-9c2f-000000000001" in html  # window id
    assert 'data-entity="meta/33333"' in html and "enabled" in html
    assert "Brand X Winter" in html and "registered" in html
    assert "Capture health" in html
    wait_until(lambda: not ready.controller.dashboard_snapshot()["open_windows"], timeout=6,
               what="window end")
    html = ready.client.get("/api/ui/dashboard").text
    assert "No window is open" in html
    mon = ready.client.get("/api/ui/monitor").text
    assert "Window opened" in mon and "Window closed" in mon
    assert "DRY RUN: simulated" in mon


def test_dashboard_rest_only_is_shown_as_degraded(env, monkeypatch):
    with FeedThread() as feed:
        feed.feed.ws_default = "refuse"  # a proxy blocking WebSockets
        controller, _ = _make_ui(feed, monkeypatch)
        with UiClient(create_app(controller), follow_redirects=False) as client:
            u = Ui(client, controller, feed, World())
            try:
                u.setup()
                wait_until(lambda: controller.health is not None
                           and controller.health.mode is FeedMode.REST_ONLY, what="REST-only")
                html = client.get("/api/ui/dashboard").text
                assert "Degraded: REST-only, up to 30 s delay" in html
            finally:
                client.portal.call(controller.stop_runtime)


def test_fatal_close_shows_banner_and_a_new_key_recovers(ready: Ui):
    ready.feed.run(lambda: setattr(ready.feed.feed, "ws_default", "close:4403"))
    ready.feed.run(lambda: ready.feed.feed.drop())
    wait_until(lambda: ready.controller.fatal_auth is not None, what="fatal")
    html = ready.client.get("/api/ui/dashboard").text
    assert "Feed connection stopped (code 4403)" in html and "/api/ui/repaste-key" in html
    assert "Stopped: action needed" in html
    assert ready.controller.runtime_running()  # the closer still runs
    ready.feed.run(lambda: setattr(ready.feed.feed, "ws_default", "normal"))
    html = ready.client.post("/api/ui/repaste-key", data={"api_key": "nope"}).text
    assert "left unchanged" in html
    html = ready.client.post("/api/ui/repaste-key", data={"api_key": KEY}).text
    assert "Key accepted by the feed" in html
    wait_until(lambda: ready.controller.health.mode is FeedMode.CONNECTED, what="reconnect")
    assert ready.controller.fatal_auth is None


def test_gap_warning_persists_until_acknowledged(ready: Ui):
    ready.client.portal.call(lambda: _gap(ready.controller))
    html = ready.client.get("/api/ui/dashboard").text
    assert 'data-code="REPLAY_GAP"' in html and "Acknowledge" in html
    html = ready.client.post("/api/ui/ack-gap").text
    assert 'data-code="REPLAY_GAP"' not in html


async def _gap(controller: AgentController) -> None:
    controller.health.on_gap(transport="ws", requested_since=5, oldest_event_id=40, exact=True)


def test_runtime_error_is_shown(ui: Ui):
    from agent.db import Database

    db = Database.open_in_store(ui.controller.settings.store_dir)
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 999")
    db.close()
    ui.setup()
    html = ui.client.get("/api/ui/dashboard").text
    assert "The connector runtime is not running" in html and "connector.db" in html


def test_dry_run_banner_on_by_default_and_off_when_disabled(env, monkeypatch):
    controller = AgentController(load_settings(strict=False))
    client = _plain_client(controller)
    assert "DRY RUN: simulation only" in client.get("/setup").text
    monkeypatch.setenv("OBSIDIO_DRY_RUN", "false")
    controller2 = AgentController(load_settings(strict=False))
    assert "DRY RUN: simulation only" not in _plain_client(controller2).get("/setup").text


def test_settings_shows_masked_key_and_local_config(ready: Ui):
    html = ready.client.get("/settings").text
    assert KEY not in html and KEY[-4:] in html
    assert "OBSIDIO_MAX_WINDOW_MINUTES" in html and "Change admin password" in html


def test_v1_views_are_gone(ready: Ui):
    for path in ("/accounts", "/metrics", "/logs", "/api/ui/logs"):
        assert ready.client.get(path).status_code == 404
    html = ready.client.get("/").text
    assert "sync_state" not in html and "backend" not in html.lower()


def test_ro_time_renders_known_utc_in_bucharest():
    from agent.ui.timefmt import to_ro

    assert "15:00:00" in to_ro("2026-06-17T12:00:00.000Z")
    assert "14:00:00" in to_ro("2026-01-15T12:00:00+00:00")
    assert to_ro(None) == "—"


# --- no secret in any HTML response -------------------------------------------------------


def test_no_secret_ever_appears_in_any_html_response(ready: Ui, caplog):
    caplog.set_level(logging.DEBUG)
    g = ready.slot("google_ads", "MCC", _ga_values())
    m = ready.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    bodies: dict[str, str] = {}

    def keep(label: str, r) -> None:
        bodies[label] = r.text

    r = _plan(ready, "meta", m, META_ACCT, "33333", "44444")
    keep("plan", r)
    keep("apply", ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)}))
    ready.feed.push(open_frame(1, 1, seconds=20, campaign_ref=CREF))
    wait_until(lambda: ready.controller.dashboard_snapshot()["open_windows"], what="window")
    for path in ("/", "/api/ui/dashboard", "/campaigns", f"/campaigns/{CREF}", "/auth",
                 f"/auth/{g}", f"/auth/{m}", f"/auth/{g}/delete", f"/auth/{m}/delete",
                 "/monitor", "/api/ui/monitor", "/settings", "/wizard", "/activity"):
        r = ready.client.get(path)
        assert r.status_code == 200, path
        keep(path, r)
    keep("save-error", ready.client.post(f"/auth/{g}", data={**_ga_values(), "client_id": ""}))
    keep("test-g", ready.client.post(f"/auth/{g}/test", data={k: "" for k in _ga_values()}))
    keep("test-m", ready.client.post(f"/auth/{m}/test", data={"access_token": ""}))
    keep("repaste", ready.client.post("/api/ui/repaste-key", data={"api_key": "obs_feed_x"}))
    for label, body in bodies.items():
        for name, value in SECRETS.items():
            assert value not in body, f"{name} leaked in {label}"
        assert KEY not in body, f"feed key leaked in {label}"
    keep("export", ready.client.post("/activity/export", data={"format": "jsonl"}))
    assert len(bodies) >= 20
    # And the log never carried them either.
    for value in (*SECRETS.values(), KEY):
        assert value not in caplog.text
