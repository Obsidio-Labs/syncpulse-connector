"""Sign in with Google (Google Ads, DV360) and the TikTok authorisation, end to end
through the UI against a LOOPBACK fake token server (tests/fake_oauth.py, real sockets).

No live Google or TikTok call is ever made: the browser's trip to accounts.google.com
or TikTok's page is simulated by :class:`FakeOAuth`'s "consent" methods; the connector's own
server-side exchange goes to the fake over 127.0.0.1.

Covered: PKCE S256 + state; the cookie-less callback parking and the same-site finish; state
mismatch, replay, expiry, another session, another slot; a wrong verifier (code injection);
missing granted scope; no refresh token; user refusal; wrong client secret; the paste
fallback; Web vs Desktop redirect URIs; client change drops the token; the Google Ads
manager chooser; TikTok exchange + advertiser ids; activity rows; no secret in HTML or logs.
"""

from __future__ import annotations

import logging
import re
from html import unescape
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from agent.config import load_settings
from agent.connectors.base import ConnectorErrorCode
from agent.connectors.google_ads import GoogleAdsConnector, map_google_ads_exception
from agent.connectors.registry import ConnectorRegistry, auth_slot_key
from agent.connectors.tiktok import TikTokConnector
from agent.oauth import google as google_oauth
from agent.oauth.google import OAuthError
from agent.oauth.state import OAuthStates, Refusal, pkce_challenge
from agent.runtime import AgentController, OAuthEndpoints
from agent.ui.credentials import parse_landing_url, redirect_uri_for
from agent.ui.server import create_app
from tests.csrf_client import UI_BASE, UiClient
from tests.engine_support import FakeConnector, World
from tests.fake_feed import KEY
from tests.fake_oauth import (
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    REFRESH_TOKEN,
    TIKTOK_ADVERTISERS,
    TIKTOK_APP_ID,
    TIKTOK_APP_SECRET,
    TIKTOK_TOKEN,
    FakeOAuth,
)
from tests.test_connectors_google_ads import FakeGoogleAdsError
from tests.test_ui_server import ADMIN_PW, env  # noqa: F401 — the env fixture
from tests.ui_support import ACCOUNT_FIELD, FAST, PLATFORMS, AuthProbe, FeedThread, wait_until

DEV_TOKEN = "DEVTOKEN-s3cr3t-0001"
ALL_SECRETS = (DEV_TOKEN, GOOGLE_CLIENT_SECRET, REFRESH_TOKEN, TIKTOK_APP_SECRET, TIKTOK_TOKEN,
               KEY)
DESKTOP_REDIRECT = f"{UI_BASE}/oauth/google/callback"


class FakeGoogleAds(GoogleAdsConnector):
    """The REAL Google Ads connector logic with its API seams faked (no gRPC, no network):
    two managers and one direct account."""

    ROOTS = {
        "4440009999": [  # manager "Agency MCC" with two clients
            {"id": "4440009999", "descriptive_name": "Agency MCC", "manager": True,
             "status": "ENABLED", "level": 0, "currency_code": "EUR"},
            {"id": "4440001111", "descriptive_name": "Client A", "manager": False,
             "status": "ENABLED", "level": 1, "currency_code": "EUR"},
            {"id": "8000000001", "descriptive_name": "Client B", "manager": False,
             "status": "ENABLED", "level": 1, "currency_code": "RON"},
        ],
        "5555500000": [  # a direct (non-manager) account
            {"id": "5555500000", "descriptive_name": "Own account", "manager": False,
             "status": "ENABLED", "level": 0, "currency_code": "EUR"},
        ],
    }

    def _auth_ping_blocking(self) -> None:
        if self._refresh_token.startswith("bad"):
            raise FakeGoogleAdsError(["authentication_error"], grpc_code="UNAUTHENTICATED")

    async def _list_accessible_customers(self) -> list[str]:
        return [f"customers/{c}" for c in self.ROOTS]

    async def _customer_clients(self, root: str) -> list[dict[str, Any]]:
        return self.ROOTS[root]


def _registry_factory(world: World):
    def factory(store, dry_run: bool) -> ConnectorRegistry:
        auth = {p: (lambda a, p=p: AuthProbe(a, world=world, platform=p)) for p in PLATFORMS}
        auth["google_ads"] = lambda a: FakeGoogleAds(
            developer_token=a.get("developer_token"), client_id=a["client_id"],
            client_secret=a["client_secret"], refresh_token=a["refresh_token"],
            customer_id="", login_customer_id=a.get("login_customer_id"), dry_run=dry_run)
        return ConnectorRegistry(
            store=store, dry_run=dry_run,
            factories={p: (lambda c, p=p: FakeConnector(world, p, c[ACCOUNT_FIELD[p]],
                                                        dry_run=dry_run)) for p in PLATFORMS},
            auth_factories=auth)
    return factory


@pytest.fixture
def flow(env, monkeypatch):  # noqa: F811
    with FakeOAuth() as fake, FeedThread() as feed:
        monkeypatch.setenv("OBSIDIO_FEED_URL", feed.url)
        endpoints = OAuthEndpoints(google_token_url=f"{fake.url}/token",
                                   tiktok_api_base=f"{fake.url}/open_api/v1.3")
        controller = AgentController(load_settings(strict=False),
                                     registry_factory=_registry_factory(World()),
                                     feed_timings=FAST, oauth_endpoints=endpoints)
        app = create_app(controller)
        with UiClient(app, follow_redirects=False) as client:
            client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
            assert client.post("/wizard/step1", data={"api_key": KEY}).status_code == 200
            wait_until(controller.runtime_running, what="runtime")
            try:
                yield SimpleNamespace(client=client, controller=controller, fake=fake, app=app)
            finally:
                client.portal.call(controller.stop_runtime)


# --- helpers ----------------------------------------------------------------------------


def new_slot(f, platform: str, values: dict[str, str], label: str = "Slot") -> str:
    r = f.client.post("/auth/new", data={"platform": platform, "label": label})
    slot = r.headers["location"].rsplit("/", 1)[1]
    r = f.client.post(f"/auth/{slot}", data=values)
    assert r.status_code == 303, r.text
    return slot


def ga_values(**over: str) -> dict[str, str]:
    return {"developer_token": DEV_TOKEN, "client_type": "desktop",
            "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
            "refresh_token": "", "login_customer_id": "", **over}


def dv_values(**over: str) -> dict[str, str]:
    return {"client_type": "desktop", "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET, "refresh_token": "", "partner_id": "",
            **over}


def start(f, slot: str):
    r = f.client.post(f"/auth/{slot}/oauth/start")
    assert r.status_code == 200, r.text
    m = re.search(r'id="provider-link" href="([^"]+)"', r.text)
    assert m, r.text
    return unescape(m.group(1)), r


def callback(f, query: dict[str, str], provider: str = "google"):
    """The provider's cross-site redirect: a browser sends NO SameSite=Strict cookie with it,
    so it is made from a cookie-less client."""
    with UiClient(f.app, follow_redirects=False) as bare:
        return bare.get(f"/oauth/{provider}/callback?{urlencode(query)}")


def finish(f, cb_response, client=None):
    m = re.search(r'id="finish-link" href="([^"]+)"', cb_response.text)
    assert m, cb_response.text
    assert f'content="0;url={m.group(1)}"' in cb_response.text  # the meta refresh
    return (client or f.client).get(unescape(m.group(1)))


def stored(f, slot: str) -> dict[str, Any]:
    return f.controller.store().read(auth_slot_key(slot))


def audits(f, event: str) -> list[dict[str, Any]]:
    f.controller.flush_activity()
    return [dict(r) for r in f.controller.db.query(
        "SELECT * FROM activity WHERE event = ? ORDER BY id", (event,))]


def sign_in_google(f, slot: str, **consent: Any):
    url, _ = start(f, slot)
    query = f.fake.google_consent(url, **consent)
    return finish(f, callback(f, query)), query


# --- Google: the happy path ---------------------------------------------------------------


def test_google_ads_sign_in_desktop_end_to_end(flow, caplog):
    caplog.set_level(logging.DEBUG)
    slot = new_slot(flow, "google_ads", ga_values(), "Agency")
    page = flow.client.get(f"/auth/{slot}").text
    assert "Sign in with Google" in page and "not signed in" in page
    assert "Google Ads API access." in page and "apply for Explorer access" in page
    assert "same Google Cloud project where you" in page  # the slot OAuth guide
    assert "API Center" not in page
    assert "Desktop app" in page and DESKTOP_REDIRECT in page
    assert "Internal" in page and "In production" in page  # the consent-screen guide

    url, start_page = start(flow, slot)
    parts = urlsplit(url)
    q = dict(parse_qsl(parts.query))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == google_oauth.GOOGLE_AUTH_URL
    assert q["client_id"] == GOOGLE_CLIENT_ID and q["redirect_uri"] == DESKTOP_REDIRECT
    assert q["scope"] == google_oauth.ADWORDS_SCOPE
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["access_type"] == "offline" and q["prompt"] == "consent"
    assert len(q["state"]) >= 40
    assert "paste" in start_page.text.lower() and 'name="landing_url"' in start_page.text
    # The verifier never leaves the connector: only its S256 is in the URL.
    pending = flow.controller.oauth_states._pending[q["state"]]
    assert pkce_challenge(pending.verifier) == q["code_challenge"]
    assert pending.verifier not in start_page.text

    query = flow.fake.google_consent(url)
    cb = callback(flow, query)
    assert cb.status_code == 200 and "Finishing the sign-in" in cb.text
    assert query["code"] not in cb.text  # the code is never put in another URL
    done = finish(flow, cb)
    assert done.status_code == 200 and "Google Ads sign-in complete" in done.text, done.text
    assert "auth valid" in done.text and "choose the manager account" in done.text

    entry = stored(flow, slot)
    assert entry["refresh_token"] == REFRESH_TOKEN
    assert entry["oauth_scopes"] == google_oauth.ADWORDS_SCOPE and entry["oauth_signed_in_at"]
    assert entry["client_secret"] == GOOGLE_CLIENT_SECRET  # untouched
    # The token request: authorization_code + the PKCE verifier, at the fake (loopback).
    token_calls = [r for r in flow.fake.requests if r["path"] == "/token"]
    assert len(token_calls) == 1
    assert token_calls[0]["fields"] == sorted(["grant_type", "code", "client_id",
                                               "client_secret", "redirect_uri",
                                               "code_verifier"])
    # Activity: every step, and the exchange as a call row (path only, no query).
    for event in ("oauth_started", "oauth_callback", "oauth_token_stored", "oauth_completed"):
        assert audits(flow, event), event
    calls = [r for r in audits(flow, "http") if r["http_path"] == "/token"]
    assert calls and calls[0]["http_method"] == "POST" and calls[0]["platform"] == "google_ads"
    assert "google sign-in" in calls[0]["detail"]
    # The edit page now says signed in; the slot is ready.
    page = flow.client.get(f"/auth/{slot}").text
    assert "signed in" in page and "Sign in with Google again" in page
    assert flow.controller.resolve_auth_slot(slot)["ready"]
    _assert_no_secrets(flow, [start_page.text, cb.text, done.text, page], _connector_log(caplog),
                       extra=(query["code"], pending.verifier))


def test_google_ads_slot_without_developer_token_signs_in_and_is_ready(flow):
    """A new customer has no developer token: save, sign in and use the slot without."""
    slot = new_slot(flow, "google_ads", ga_values(developer_token=""), "NoToken")
    assert "developer_token" not in stored(flow, slot)
    done, _ = sign_in_google(flow, slot)
    assert "Google Ads sign-in complete" in done.text, done.text
    assert flow.controller.resolve_auth_slot(slot)["ready"]
    page = flow.client.get(f"/auth/{slot}").text
    assert "Developer token (legacy, optional)" in page
    assert 'name="clear_developer_token"' not in page  # nothing stored, nothing to remove


def test_a_stored_legacy_token_can_be_removed(flow):
    slot = new_slot(flow, "google_ads", ga_values(), "Legacy")
    assert stored(flow, slot)["developer_token"] == DEV_TOKEN
    page = flow.client.get(f"/auth/{slot}").text
    assert 'name="clear_developer_token"' in page and "Remove the stored value" in page
    # Blank without the box keeps it ...
    flow.client.post(f"/auth/{slot}", data=ga_values(developer_token=""))
    assert stored(flow, slot)["developer_token"] == DEV_TOKEN
    # ... the box removes it; the client secret stays.
    r = flow.client.post(f"/auth/{slot}", data={**ga_values(developer_token="", client_secret=""),
                                               "clear_developer_token": "1"})
    assert r.status_code == 303
    entry = stored(flow, slot)
    assert "developer_token" not in entry and entry["client_secret"] == GOOGLE_CLIENT_SECRET
    changed = audits(flow, "auth_slot_saved")[-1]
    assert DEV_TOKEN not in str(changed)  # names only, never the value


def test_dv360_sign_in_asks_for_both_scopes(flow):
    slot = new_slot(flow, "dv360", dv_values(), "DV")
    url, _ = start(flow, slot)
    assert dict(parse_qsl(urlsplit(url).query))["scope"].split() == [
        google_oauth.DV360_SCOPE, google_oauth.BID_MANAGER_SCOPE]
    done, _ = sign_in_google(flow, slot)
    assert "DV360 sign-in complete" in done.text
    assert set(stored(flow, slot)["oauth_scopes"].split()) == {
        google_oauth.DV360_SCOPE, google_oauth.BID_MANAGER_SCOPE}


# --- Google: everything that must be refused ------------------------------------------------


def test_missing_granted_scope_is_refused_and_nothing_stored(flow):
    slot = new_slot(flow, "dv360", dv_values(), "DV")
    done, _ = sign_in_google(flow, slot, grant=(google_oauth.DV360_SCOPE,))
    assert done.status_code == 400
    assert "without this permission: Bid Manager" in done.text
    assert "every box must stay ticked" in done.text
    assert "refresh_token" not in stored(flow, slot)
    row = audits(flow, "oauth_scope_missing")[-1]
    assert google_oauth.BID_MANAGER_SCOPE in row["detail"] and row["result"] == "failed"


def test_refresh_token_absent_is_explained(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    done, _ = sign_in_google(flow, slot, refresh=False)
    assert done.status_code == 400 and "did not return a refresh token" in done.text
    assert "myaccount.google.com/permissions" in done.text
    assert "refresh_token" not in stored(flow, slot)


def test_state_mismatch_at_the_callback_is_refused(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    query = flow.fake.google_consent(url)
    r = callback(flow, {**query, "state": "not-a-state-we-issued"})
    assert r.status_code == 400 and "was not started by this connector" in r.text
    r = callback(flow, {k: v for k, v in query.items() if k != "state"})
    assert r.status_code == 400 and "no sign-in state" in r.text
    assert "refresh_token" not in stored(flow, slot)
    reasons = [r["detail"] for r in audits(flow, "oauth_refused")]
    assert any(Refusal.UNKNOWN in d for d in reasons) and any(Refusal.MISSING in d
                                                               for d in reasons)
    # The genuine redirect still works afterwards.
    assert "sign-in complete" in finish(flow, callback(flow, query)).text


def test_replayed_state_is_refused(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    query = flow.fake.google_consent(url)
    cb = callback(flow, query)
    assert "sign-in complete" in finish(flow, cb).text
    again = callback(flow, query)
    assert again.status_code == 400 and "already used" in again.text
    assert finish_direct(flow, query["state"]).status_code == 400
    # A second redirect before finishing is a replay too: the state dies.
    url, _ = start(flow, slot)
    q2 = flow.fake.google_consent(url)
    callback(flow, q2)
    assert "already used" in callback(flow, q2).text
    assert "already used" in finish_direct(flow, q2["state"]).text


def finish_direct(f, state: str, client=None):
    return (client or f.client).get(f"/oauth/finish?state={state}")


def test_expired_state_is_refused(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    query = flow.fake.google_consent(url)
    flow.controller.oauth_states._pending[query["state"]].created -= 601
    r = callback(flow, query)
    assert r.status_code == 400 and "expired" in r.text
    assert "refresh_token" not in stored(flow, slot)


def test_finish_from_another_session_is_refused_without_consuming(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    cb = callback(flow, flow.fake.google_consent(url))
    with UiClient(flow.app, follow_redirects=False) as other:
        other.post("/login", data={"password": ADMIN_PW})
        r = finish(flow, cb, client=other)
        assert r.status_code == 400 and "another browser session" in r.text
    assert "refresh_token" not in stored(flow, slot)
    assert "sign-in complete" in finish(flow, cb).text  # the right browser still finishes


def test_finish_needs_a_session(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    cb = callback(flow, flow.fake.google_consent(url))
    with UiClient(flow.app, follow_redirects=False) as bare:
        r = finish(flow, cb, client=bare)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "refresh_token" not in stored(flow, slot)


def test_wrong_pkce_verifier_is_refused_by_the_token_endpoint(flow):
    """Code injection: a code obtained by sign-in A, presented with sign-in B's state. The
    connector sends B's verifier, which does not match A's challenge."""
    slot = new_slot(flow, "google_ads", ga_values())
    url_a, _ = start(flow, slot)
    url_b, _ = start(flow, slot)
    code_a = flow.fake.google_consent(url_a)["code"]
    state_b = dict(parse_qsl(urlsplit(url_b).query))["state"]
    landing = f"{DESKTOP_REDIRECT}?{urlencode({'state': state_b, 'code': code_a})}"
    r = flow.client.post(f"/auth/{slot}/oauth/paste", data={"landing_url": landing})
    assert r.status_code == 400 and "refused the sign-in code" in r.text
    assert "Invalid code verifier" in r.text
    assert "refresh_token" not in stored(flow, slot)
    assert "invalid_grant" in audits(flow, "oauth_failed")[-1]["detail"]


def test_user_refusal_on_the_consent_screen(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    state = dict(parse_qsl(urlsplit(url).query))["state"]
    r = finish(flow, callback(flow, {"state": state, "error": "access_denied"}))
    assert r.status_code == 400 and "cancelled or refused" in r.text and "access_denied" in r.text
    assert audits(flow, "oauth_refused_by_user")
    assert [x for x in flow.fake.requests if x["path"] == "/token"] == []  # no exchange


def test_wrong_client_secret_is_explained(flow):
    slot = new_slot(flow, "google_ads", ga_values(client_secret="GOCSPX-wrong-secret-xx"))
    done, _ = sign_in_google(flow, slot)
    assert done.status_code == 400 and "did not accept the OAuth client" in done.text
    assert "GOCSPX-wrong-secret-xx" not in done.text


def test_paste_fallback_completes_and_is_bound_to_its_slot(flow):
    slot = new_slot(flow, "google_ads", ga_values(), "A")
    other = new_slot(flow, "google_ads", ga_values(), "B")
    url, _ = start(flow, slot)
    query = flow.fake.google_consent(url)
    landing = f"{DESKTOP_REDIRECT}?{urlencode(query)}"
    r = flow.client.post(f"/auth/{other}/oauth/paste", data={"landing_url": landing})
    assert r.status_code == 400 and "another auth slot" in r.text
    r = flow.client.post(f"/auth/{slot}/oauth/paste", data={"landing_url": landing})
    assert r.status_code == 200 and "sign-in complete" in r.text
    assert stored(flow, slot)["refresh_token"] == REFRESH_TOKEN
    assert "refresh_token" not in stored(flow, other)
    assert audits(flow, "oauth_pasted")


def test_parse_landing_url_variants():
    url = "http://127.0.0.1:8181/oauth/google/callback?state=s1&code=c1&scope=a%20b&x=y#frag"
    assert parse_landing_url(url) == {"state": "s1", "code": "c1", "scope": "a b"}
    assert parse_landing_url("state=s1&code=c1") == {"state": "s1", "code": "c1"}
    assert parse_landing_url("  ") == {}


def test_start_needs_the_saved_client_but_no_developer_token(flow):
    r = flow.client.post("/auth/new", data={"platform": "google_ads", "label": "G"})
    slot = r.headers["location"].rsplit("/", 1)[1]
    r = flow.client.post(f"/auth/{slot}/oauth/start")
    assert r.status_code == 400 and "Save these first" in r.text
    assert "OAuth client ID" in r.text and "OAuth client secret" in r.text
    assert "Developer token" not in r.text.split("Save these first", 1)[1].split("<", 1)[0]
    assert flow.controller.oauth_states.pending_count() == 0


def test_web_client_needs_the_public_url(flow):
    slot = new_slot(flow, "google_ads", ga_values(client_type="web"))
    page = flow.client.get(f"/auth/{slot}").text
    assert "OBSIDIO_UI_PUBLIC_URL" in page and "disabled" in page
    r = flow.client.post(f"/auth/{slot}/oauth/start")
    assert r.status_code == 400 and "Desktop app client type" in r.text


def test_client_type_hint_without_a_public_url_and_only_for_google(flow):
    """Without OBSIDIO_UI_PUBLIC_URL the hint says why a Web client can't work;
    Meta and TikTok slots have no client-type hint."""
    r = flow.client.post("/auth/new", data={"platform": "dv360", "label": "DV"})
    page = flow.client.get(r.headers["location"]).text
    hint = page.split('id="client-type-redirect"', 1)[1].split("</div>", 1)[0]
    assert 'id="web-redirect-error"' in hint and "OBSIDIO_UI_PUBLIC_URL" in hint
    assert 'id="web-redirect-uri"' not in hint
    for platform in ("meta", "tiktok"):
        r = flow.client.post("/auth/new", data={"platform": platform, "label": platform})
        assert 'id="client-type-redirect"' not in flow.client.get(r.headers["location"]).text


def test_redirect_uris_web_desktop_and_tiktok():
    s = SimpleNamespace(ui_public_url="https://obsidio-ui-abc.a.run.app", ui_port=8181)
    assert redirect_uri_for(s, "127.0.0.1:8181", "google", "web") == \
        "https://obsidio-ui-abc.a.run.app/oauth/google/callback"
    # Desktop: the loopback name the browser is on (so the session cookie matches) ...
    assert redirect_uri_for(s, "localhost:9000", "google", "desktop") == \
        "http://localhost:9000/oauth/google/callback"
    # ... or 127.0.0.1 and the UI port when the browser is elsewhere (then: paste).
    assert redirect_uri_for(s, "obsidio-ui-abc.a.run.app", "google", "desktop") == \
        "http://127.0.0.1:8181/oauth/google/callback"
    assert redirect_uri_for(s, "127.0.0.1:8181", "tiktok", "") == \
        "https://obsidio-ui-abc.a.run.app/oauth/tiktok/callback"
    plain = SimpleNamespace(ui_public_url="http://10.0.0.5:8181", ui_port=8181)
    with pytest.raises(OAuthError, match="https"):
        redirect_uri_for(plain, "10.0.0.5:8181", "google", "web")
    none = SimpleNamespace(ui_public_url=None, ui_port=8181)
    assert redirect_uri_for(none, "127.0.0.1:8181", "tiktok", "") == \
        "http://127.0.0.1:8181/oauth/tiktok/callback"


def test_web_client_redirect_uses_the_public_url_end_to_end(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "https://localhost:8443")
    with FakeOAuth() as fake, FeedThread() as feed:
        monkeypatch.setenv("OBSIDIO_FEED_URL", feed.url)
        controller = AgentController(
            load_settings(strict=False), registry_factory=_registry_factory(World()),
            feed_timings=FAST,
            oauth_endpoints=OAuthEndpoints(google_token_url=f"{fake.url}/token"))
        app = create_app(controller)
        with UiClient(app, base_url="https://localhost:8443", follow_redirects=False) as c:
            c.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
            assert c.post("/wizard/step1", data={"api_key": KEY}).status_code == 200
            f = SimpleNamespace(client=c, controller=controller, fake=fake, app=app)
            try:
                # The Web redirect URI is next to the client-type choice before
                # the first save (the stored type is still the default, desktop).
                r = c.post("/auth/new", data={"platform": "google_ads", "label": "New"})
                page = c.get(r.headers["location"]).text
                hint = page.split('id="client-type-redirect"', 1)[1].split("</div>", 1)[0]
                assert ('<code id="web-redirect-uri">'
                        'https://localhost:8443/oauth/google/callback</code>') in hint
                assert "Desktop app:</strong> no redirect URI" in hint
                assert page.index('id="client_type"') < page.index('id="client-type-redirect"')
                assert page.index('id="client-type-redirect"') < page.index(
                    "</form>", page.index('id="cred-form"'))  # inside the slot form
                slot = new_slot(f, "google_ads", ga_values(client_type="web"))
                assert "https://localhost:8443/oauth/google/callback" in c.get(
                    f"/auth/{slot}").text
                url, _ = start(f, slot)
                assert dict(parse_qsl(urlsplit(url).query))["redirect_uri"] == \
                    "https://localhost:8443/oauth/google/callback"
                query = fake.google_consent(url)
                with UiClient(app, base_url="https://localhost:8443",
                              follow_redirects=False) as bare:
                    cb = bare.get(f"/oauth/google/callback?{urlencode(query)}")
                assert "sign-in complete" in finish(f, cb).text
            finally:
                c.portal.call(controller.stop_runtime)


def test_changing_the_client_id_drops_the_token_a_new_secret_keeps_it(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    sign_in_google(flow, slot)
    assert stored(flow, slot)["refresh_token"] == REFRESH_TOKEN
    flow.client.post(f"/auth/{slot}", data=ga_values(client_secret="GOCSPX-rotated-secret"))
    assert stored(flow, slot)["refresh_token"] == REFRESH_TOKEN  # rotation keeps it
    assert stored(flow, slot)["oauth_signed_in_at"]
    flow.client.post(f"/auth/{slot}", data=ga_values(client_id="other.apps.googleusercontent"))
    entry = stored(flow, slot)
    assert "refresh_token" not in entry and "oauth_signed_in_at" not in entry
    assert not flow.controller.resolve_auth_slot(slot)["ready"]
    assert "not signed in" in flow.client.get(f"/auth/{slot}").text


def test_unsigned_slot_explains_itself_in_the_picker(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    result = flow.client.portal.call(flow.controller.picker_accounts, slot)
    assert not result.ok and "not signed in yet" in result.error
    assert "configured, not signed in" in flow.client.get("/auth").text


# --- Google Ads: the manager chooser (removes the wrong-MCC trap) --------------------------


def test_google_ads_check_access_lists_managers_and_direct_accounts(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    sign_in_google(flow, slot)
    page = flow.client.get(f"/auth/{slot}/check").text
    assert "How this sign-in reaches accounts" in page
    assert re.search(r'data-root="4440009999".*?manager \(MCC\).*?2 client account', page, re.S)
    assert re.search(r'data-root="5555500000".*?direct account', page, re.S)
    assert 'value="4440009999"' in page and 'value="5555500000"' not in page  # managers only
    # Before choosing: the clients under the manager are greyed with the fix.
    assert "choose it on the slot&#39;s Check access page" in page
    r = flow.client.post(f"/auth/{slot}/google/manager", data={"login_customer_id": "4440009999"})
    assert r.status_code == 303
    assert stored(flow, slot)["login_customer_id"] == "4440009999"
    page = flow.client.get(f"/auth/{slot}/check").text
    assert "In use now: manager 4440009999" in page
    accounts = flow.client.portal.call(flow.controller.picker_accounts, slot)
    usable = {a.account_id for a in accounts.items if a.selectable}
    assert usable == {"4440001111", "8000000001"}
    assert audits(flow, "google_manager_set")
    # Back to direct.
    flow.client.post(f"/auth/{slot}/google/manager", data={"login_customer_id": ""})
    assert "login_customer_id" not in stored(flow, slot)
    assert stored(flow, slot)["refresh_token"] == REFRESH_TOKEN  # the rest is kept


def test_developer_token_not_approved_is_plain_language():
    exc = FakeGoogleAdsError(["authorization_error"], grpc_code="PERMISSION_DENIED")
    exc.args = ("errors { error_code { authorization_error: DEVELOPER_TOKEN_NOT_APPROVED } "
                "message: 'The developer token is not approved.' }",)
    err = map_google_ads_exception(exc)
    assert err.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    assert err.message.startswith("Your Google Cloud project only has Test access")
    assert "test accounts only" in err.message and "apply for Explorer" in err.message
    plain = map_google_ads_exception(FakeGoogleAdsError(["authentication_error"]))
    assert plain.message.startswith("Google Ads rejected credentials")


# --- TikTok --------------------------------------------------------------------------------


def tt_values(**over: str) -> dict[str, str]:
    return {"app_id": TIKTOK_APP_ID, "app_secret": TIKTOK_APP_SECRET, "access_token": "",
            **over}


def test_tiktok_authorise_exchange_and_advertiser_ids(flow, caplog):
    caplog.set_level(logging.DEBUG)
    slot = new_slot(flow, "tiktok", tt_values(), "TT")
    page = flow.client.get(f"/auth/{slot}").text
    assert "Authorise advertisers" in page and "/oauth/tiktok/callback" in page
    url, start_page = start(flow, slot)
    parts = urlsplit(url)
    q = dict(parse_qsl(parts.query))
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == \
        "https://business-api.tiktok.com/portal/auth"
    assert q["app_id"] == TIKTOK_APP_ID and q["redirect_uri"] == \
        f"{UI_BASE}/oauth/tiktok/callback"
    query = flow.fake.tiktok_consent(url)
    done = finish(flow, callback(flow, query, "tiktok"))
    assert done.status_code == 200 and "TikTok sign-in complete" in done.text, done.text
    assert all(a in done.text for a in TIKTOK_ADVERTISERS)
    entry = stored(flow, slot)
    assert entry["access_token"] == TIKTOK_TOKEN
    assert entry["advertiser_ids"] == list(TIKTOK_ADVERTISERS)
    assert entry["app_secret"] == TIKTOK_APP_SECRET
    exchange = [r for r in flow.fake.requests if "access_token" in r["path"]]
    assert exchange and exchange[0]["fields"] == ["app_id", "auth_code", "secret"]
    calls = [r for r in audits(flow, "http") if r["http_path"] == "/open_api/v1.3/oauth2/"
             "access_token/"]
    assert calls and calls[0]["platform"] == "tiktok"
    # The advertiser list now works: the real connector from the stored auth.
    real = TikTokConnector.from_auth({k: v for k, v in entry.items()
                                      if k not in ("platform", "label")})
    assert real._advertiser_ids == TIKTOK_ADVERTISERS
    assert real._app_id == TIKTOK_APP_ID and real._app_secret == TIKTOK_APP_SECRET
    _assert_no_secrets(flow, [start_page.text, done.text, page], _connector_log(caplog),
                       extra=(query["auth_code"],))


def test_tiktok_exchange_errors_and_reused_code(flow):
    slot = new_slot(flow, "tiktok", tt_values(app_secret="wrong-secret-value"), "TT")
    url, _ = start(flow, slot)
    r = finish(flow, callback(flow, flow.fake.tiktok_consent(url), "tiktok"))
    assert r.status_code == 400 and "TikTok refused the authorisation (code 40001" in r.text
    assert "access_token" not in stored(flow, slot)
    flow.client.post(f"/auth/{slot}", data=tt_values())
    url, _ = start(flow, slot)
    query = flow.fake.tiktok_consent(url)
    assert "complete" in finish(flow, callback(flow, query, "tiktok")).text
    # The same auth_code pasted into a fresh sign-in: TikTok refuses a used code.
    url2, _ = start(flow, slot)
    state2 = dict(parse_qsl(urlsplit(url2).query))["state"]
    landing = f"{UI_BASE}/oauth/tiktok/callback?state={state2}&auth_code={query['auth_code']}"
    r = flow.client.post(f"/auth/{slot}/oauth/paste", data={"landing_url": landing})
    assert r.status_code == 400 and "40102" in r.text
    assert stored(flow, slot)["access_token"] == TIKTOK_TOKEN  # the good token stays


def test_tiktok_slot_needs_the_app_or_a_token(flow):
    r = flow.client.post("/auth/new", data={"platform": "tiktok", "label": "T"})
    slot = r.headers["location"].rsplit("/", 1)[1]
    r = flow.client.post(f"/auth/{slot}", data={"app_id": TIKTOK_APP_ID, "app_secret": "",
                                                "access_token": ""})
    assert r.status_code == 400 and "Developer app ID + Developer app secret or Access token" \
        in r.text
    r = flow.client.post(f"/auth/{slot}", data={"app_id": "", "app_secret": "",
                                                "access_token": TIKTOK_TOKEN})
    assert r.status_code == 303  # a pasted long-lived token still works alone


def test_tiktok_callback_state_cannot_finish_a_google_sign_in(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, _ = start(flow, slot)
    query = flow.fake.google_consent(url)
    r = callback(flow, query, "tiktok")
    assert r.status_code == 400 and "not started by this connector" in r.text
    assert "complete" in finish(flow, callback(flow, query)).text


# --- CSRF / CSP / secrets ------------------------------------------------------------------


def test_new_posts_need_the_csrf_token(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    for path, data in ((f"/auth/{slot}/oauth/start", {}),
                       (f"/auth/{slot}/oauth/paste", {"landing_url": "state=x&code=y"}),
                       (f"/auth/{slot}/google/manager", {"login_customer_id": "1"})):
        r = flow.client.post(path, data={**data, "csrf_token": "wrong"})
        assert r.status_code == 403 and "Page expired" in r.text, path
    assert flow.controller.oauth_states.pending_count() == 0
    assert "login_customer_id" not in stored(flow, slot)


def test_new_pages_carry_the_csp(flow):
    slot = new_slot(flow, "google_ads", ga_values())
    url, start_page = start(flow, slot)
    cb = callback(flow, flow.fake.google_consent(url))
    for r in (start_page, cb, finish(flow, cb), flow.client.get(f"/auth/{slot}/check"),
              flow.client.get("/checklist")):
        assert "script-src 'self'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY"


def test_state_store_unit_rules():
    clock = [1000.0]
    states = OAuthStates(now=lambda: clock[0])
    a = states.start(session_id="s1", slot_id="x", platform="google_ads", provider="google",
                     redirect_uri="r", pkce=True)
    assert a.verifier and 43 <= len(a.verifier) <= 128
    assert states.take(a.state, "s1")[1] == Refusal.NOT_RETURNED  # not consumed
    assert states.park(a.state, {"code": "c"})[0] is a
    assert states.take(a.state, "s2")[1] == Refusal.OTHER_SESSION
    assert states.take(a.state, "s1", slot_id="y")[1] == Refusal.OTHER_SLOT
    assert states.take(a.state, "s1")[0] is a
    assert states.take(a.state, "s1")[1] == Refusal.USED
    b = states.start(session_id="s1", slot_id="x", platform="tiktok", provider="tiktok",
                     redirect_uri="r", pkce=False)
    assert b.verifier is None
    clock[0] += 601
    assert states.park(b.state, {"code": "c"})[1] == Refusal.EXPIRED
    assert states.take("", "s1")[1] == Refusal.MISSING
    assert states.take("never", "s1")[1] == Refusal.UNKNOWN


def _connector_log(caplog) -> str:
    """The captured log minus the TEST CLIENT's own request lines: those stand in for the
    browser (which carries the callback address); the connector logs no incoming request
    (uvicorn runs with access_log=False)."""
    return "\n".join(r.getMessage() for r in caplog.records
                     if not (r.name == "httpx" and UI_BASE in r.getMessage()))


def _assert_no_secrets(f, bodies: list[str], log_text: str, *, extra: tuple[str, ...] = ()):
    f.controller.flush_activity()
    rows = "\n".join(str(dict(r)) for r in f.controller.db.query("SELECT * FROM activity"))
    for value in (*ALL_SECRETS, *extra):
        for body in bodies:
            assert value not in body, f"{value[:12]}… in a page"
        assert value not in log_text, f"{value[:12]}… in the log"
        assert value not in rows, f"{value[:12]}… in the activity log"



def test_scrub_masks_oauth_codes_but_not_error_codes():
    from agent.ui.activity_log import REDACTED, scrub
    landing = "http://127.0.0.1:8181/oauth/google/callback?state=s&code=abc123XYZ&scope=x"
    assert scrub(landing) == landing.replace("abc123XYZ", REDACTED)
    assert REDACTED in scrub("pasted 4/0AeanS0ZabcdefghijklmnopqrstuvwxYZ here")
    assert scrub("auth_code=0d7bf4d83eb1cadf95e554c2030fcf6d87723316") == f"auth_code={REDACTED}"
    assert scrub("meta failed http=400 code=CREDENTIALS_EXPIRED") == \
        "meta failed http=400 code=CREDENTIALS_EXPIRED"
