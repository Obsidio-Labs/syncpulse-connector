"""The UI security base: one test (or more) per control.

All in-process (FastAPI TestClient, loopback fakes); nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent.config import load_settings
from agent.runtime import AgentController
from agent.ui.auth import AdminPassword
from agent.ui.security import (
    CONTENT_SECURITY_POLICY,
    LoginThrottle,
    RequestPolicy,
    SetupToken,
)
from agent.ui.server import create_app
from tests.csrf_client import UiClient, csrf_from
from tests.fake_feed import KEY

ADMIN_PW = "admin-password-123"
TEMPLATES = Path(__file__).resolve().parents[1] / "agent" / "ui" / "templates"
PROXY_PEER = ("10.8.0.2", 40000)  # stands in for the Cloud Run proxy


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))
    for var in ("OBSIDIO_FEED_API_KEY", "OBSIDIO_DRY_RUN", "OBSIDIO_UI_BIND",
                "OBSIDIO_UI_PUBLIC_URL", "OBSIDIO_UI_TRUSTED_PROXIES",
                "OBSIDIO_UI_SESSION_HOURS", "OBSIDIO_UI_ALLOWED_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 19, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


def make(clock: Clock | None = None, **client_kw) -> tuple[UiClient, AgentController]:
    controller = AgentController(load_settings(strict=False))
    app = create_app(controller, session_time_source=clock)
    return UiClient(app, follow_redirects=False, **client_kw), controller


def logged_in(clock: Clock | None = None, **client_kw) -> tuple[UiClient, AgentController]:
    client, controller = make(clock, **client_kw)
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    assert r.status_code == 303, r.text
    return client, controller


def second_client(client: UiClient, **kw) -> UiClient:
    return UiClient(client.app, follow_redirects=False, **kw)


def login(client: UiClient, password: str = ADMIN_PW):
    return client.post("/login", data={"password": password})


# --- CSRF token, Origin check -------------------------------------------------------------


def test_cross_origin_post_is_refused_and_changes_nothing(env):
    """The original finding: any website could form-POST /setup to 127.0.0.1:8181."""
    client, controller = make()
    r = client.post("/setup", data={"password": "attacker-pw-123456", "confirm":
                                    "attacker-pw-123456"},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and "did not come from the connector" in r.text
    assert not AdminPassword(controller.settings.store_dir).is_set()


def test_origin_null_and_cross_site_referer_are_refused(env):
    client, _ = logged_in()
    r = client.post("/settings/sign-out-everywhere", headers={"Origin": "null"})
    assert r.status_code == 403
    r = client.post("/settings/sign-out-everywhere",
                    headers={"Referer": "https://evil.example/page"})
    assert r.status_code == 403
    assert client.get("/settings").status_code == 200  # still signed in


def test_same_origin_post_is_accepted(env):
    client, _ = logged_in()
    r = client.post("/settings/sign-out-everywhere",
                    headers={"Origin": "http://127.0.0.1:8181"})
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_post_without_or_with_a_wrong_csrf_token_is_refused(env):
    client, _ = logged_in()
    for token in ("", "wrong-token-" + "x" * 30):
        r = client.post("/auth/new", data={"platform": "meta", "label": "x",
                                           "csrf_token": token})
        assert r.status_code == 403 and "Page expired" in r.text
    # the htmx header form is accepted, the form field form too
    token = csrf_from(client.get("/settings").text)
    r = client.post("/settings/sign-out-everywhere", headers={"X-CSRF-Token": token})
    assert r.status_code == 303


def test_csrf_token_is_per_session(env):
    a, _ = logged_in()
    b = second_client(a)
    assert login(b).status_code == 303
    token_a = csrf_from(a.get("/settings").text)
    token_b = csrf_from(b.get("/settings").text)
    assert token_a and token_b and token_a != token_b
    r = b.post("/settings/sign-out-everywhere", data={"csrf_token": token_a})
    assert r.status_code == 403  # A's token is useless in B's session


def test_login_needs_the_pre_login_cookie_token(env):
    client, _ = logged_in()
    client.post("/logout")
    fresh = second_client(client)  # no cookie at all, e.g. a forged cross-site form
    r = fresh.post("/login", data={"password": ADMIN_PW, "csrf_token": "forged" * 8})
    assert r.status_code == 403
    assert login(fresh).status_code == 303  # after loading the page like a browser


def test_referrer_policy_is_same_origin(env):
    client, _ = make()
    assert client.get("/setup").headers["referrer-policy"] == "same-origin"


# --- Host allowlist (DNS rebinding) -------------------------------------------------------


def test_wrong_host_is_refused(env):
    client, controller = make()
    for host in ("evil.example:8181", "evil.example", "203.0.113.7:8181", ""):
        assert client.get("/setup", headers={"Host": host}).status_code == 400
    r = client.post("/setup", headers={"Host": "rebind.evil.example:8181"},
                    data={"password": ADMIN_PW, "confirm": ADMIN_PW, "csrf_token": "x"})
    assert r.status_code == 400
    assert not AdminPassword(controller.settings.store_dir).is_set()
    # loopback names on any port (tunnels), and the probe path, are fine
    for host in ("127.0.0.1:8181", "localhost:8181", "localhost:9000", "[::1]:8181"):
        assert client.get("/setup", headers={"Host": host}).status_code == 200, host
    assert client.get("/healthz", headers={"Host": "10.0.0.9:8181"}).status_code == 200


def test_public_url_and_bind_hosts_are_allowed(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "https://connector-abc.a.run.app")
    monkeypatch.setenv("OBSIDIO_UI_BIND", "10.128.0.5")
    policy = RequestPolicy(load_settings(strict=False))
    assert policy.host_allowed("connector-abc.a.run.app")
    assert policy.host_allowed("connector-abc.a.run.app:443")
    assert not policy.host_allowed("connector-abc.a.run.app:8443")
    assert policy.host_allowed("10.128.0.5:8181")
    assert not policy.host_allowed("10.128.0.5:9999")
    assert not policy.host_allowed("other.a.run.app")
    assert policy.origin_allowed("https://connector-abc.a.run.app", "10.128.0.5:8181")
    assert not policy.origin_allowed("https://other.a.run.app", "10.128.0.5:8181")
    assert not policy.origin_allowed("null", "10.128.0.5:8181")


def test_allowed_hosts_setting_adds_names_and_strict_subdomains(env, monkeypatch):
    """The Cloud Shell Web preview reaches the UI with its own Host."""
    monkeypatch.setenv("OBSIDIO_UI_ALLOWED_HOSTS", " *.cloudshell.dev , Connector.Example.org ")
    policy = RequestPolicy(load_settings(strict=False))
    host = "8080-cs-1234-default.cs-europe-west1-xyz.cloudshell.dev"
    assert policy.host_allowed(host) and policy.host_allowed(host + ":443")
    assert policy.host_allowed("connector.example.org:8181")
    assert not policy.host_allowed("cloudshell.dev")  # the domain itself: not a subdomain
    assert not policy.host_allowed("evilcloudshell.dev")
    assert not policy.host_allowed("cloudshell.dev.evil.example")
    assert not policy.host_allowed("x.connector.example.org")  # exact names are exact
    # Same-origin POSTs from that host pass; it grants no proxy trust or Secure cookies.
    assert policy.origin_allowed(f"https://{host}", host)
    assert not policy.origin_allowed("https://other.cloudshell.dev", host)
    assert not policy.secure_request(host)
    assert policy.iap_user("10.20.0.5", {"x-goog-authenticated-user-email": "a"}) is None
    client, _ = make()
    assert client.get("/setup", headers={"Host": host}).status_code == 200
    assert client.get("/setup", headers={"Host": "evil.example"}).status_code == 400


@pytest.mark.parametrize("bad", ["*", "*.dev", "https://x.example.org", "x.example.org:8181",
                                 "x.example.org/path", "10.0.0.5", "a.*.example.org",
                                 "-bad.example.org", "1.2.3"])
def test_allowed_hosts_setting_refuses_unsafe_entries(env, monkeypatch, bad):
    monkeypatch.setenv("OBSIDIO_UI_ALLOWED_HOSTS", bad)
    with pytest.raises((ValueError, SystemExit)) as info:
        load_settings(strict=False)
    assert "OBSIDIO_UI_ALLOWED_HOSTS" in str(info.value.__context__ or info.value)


PREVIEW_ORIGIN = "https://8080-cs-1234-default.cs-europe-west1-xyz.cloudshell.dev"
PREVIEW_BASE = "http://127.0.0.1:8080"  # the Web preview rewrites the Host to loopback


def test_preview_origin_rule_is_narrow(env, monkeypatch):
    """An allowed-hosts Origin passes only as https and only with a loopback Host."""
    monkeypatch.setenv("OBSIDIO_UI_ALLOWED_HOSTS", "*.cloudshell.dev")
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "https://syncpulse-ui-1.europe-west1.run.app")
    policy = RequestPolicy(load_settings(strict=False))
    for host in ("127.0.0.1:8080", "localhost:8080", "[::1]:8080", "127.0.0.1:8181"):
        assert policy.origin_allowed(PREVIEW_ORIGIN, host), host
    assert not policy.origin_allowed(PREVIEW_ORIGIN.replace("https:", "http:"), "127.0.0.1:8080")
    assert not policy.origin_allowed(PREVIEW_ORIGIN, "syncpulse-ui-1.europe-west1.run.app")
    assert not policy.origin_allowed("https://cloudshell.dev", "127.0.0.1:8080")
    assert not policy.origin_allowed("https://evilcloudshell.dev", "127.0.0.1:8080")
    assert not policy.origin_allowed("https://x.cloudshell.dev.evil.example", "127.0.0.1:8080")
    assert not policy.origin_allowed(PREVIEW_ORIGIN + "/path", "127.0.0.1:8080")
    assert not policy.origin_allowed(PREVIEW_ORIGIN + ":bad", "127.0.0.1:8080")
    assert not policy.origin_allowed("https://evil.example", "127.0.0.1:8080")
    ok, _ = policy.unsafe_request_origin_ok({"referer": PREVIEW_ORIGIN + "/login"},
                                            "127.0.0.1:8080")
    assert ok
    # Without the setting the preview Origin is refused, as observed live.
    monkeypatch.delenv("OBSIDIO_UI_ALLOWED_HOSTS")
    assert not RequestPolicy(load_settings(strict=False)).origin_allowed(
        PREVIEW_ORIGIN, "127.0.0.1:8080")


@pytest.mark.parametrize("allowed", [True, False])
def test_cloud_shell_preview_login_and_post(env, monkeypatch, allowed):
    """The same over HTTP: Host 127.0.0.1:8080 + Origin https://8080-cs-….cloudshell.dev.
    With the setting, login and an authenticated POST work, and the CSRF token is still
    required; without it the login POST is refused (as observed live)."""
    if allowed:
        monkeypatch.setenv("OBSIDIO_UI_ALLOWED_HOSTS", "*.cloudshell.dev")
    admin, _ = logged_in()
    preview = second_client(admin, base_url=PREVIEW_BASE)
    origin = {"Origin": PREVIEW_ORIGIN}
    assert preview.get("/login").status_code == 200
    r = preview.post("/login", data={"password": ADMIN_PW}, headers=origin)
    if not allowed:
        assert r.status_code == 403 and "did not come from the connector" in r.text
        assert preview.get("/settings").status_code in (302, 303)  # not signed in
        return
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert preview.get("/settings").status_code == 200
    for token in ("", "wrong-token-" + "x" * 30):
        r = preview.post("/auth/new", data={"platform": "meta", "label": "x",
                                            "csrf_token": token}, headers=origin)
        assert r.status_code == 403 and "Page expired" in r.text
    r = preview.post("/settings/sign-out-everywhere", headers=origin)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    # Another site's Origin on the same loopback Host is still refused.
    assert preview.post("/login", data={"password": ADMIN_PW},
                        headers={"Origin": "https://evil.example"}).status_code == 403


# --- the one-time setup token -------------------------------------------------------------


def test_loopback_bind_keeps_first_come_without_a_token(env):
    client, controller = make()
    assert not SetupToken(controller.settings.store_dir).exists()
    assert "setup_token" not in client.get("/setup").text
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
    assert r.status_code == 303


@pytest.mark.parametrize("extra_env", [
    {"OBSIDIO_UI_BIND": "0.0.0.0"},
    {"OBSIDIO_UI_PUBLIC_URL": "https://connector-abc.a.run.app"},
    {"OBSIDIO_UI_TRUSTED_PROXIES": "10.8.0.0/28"},
])
def test_setup_without_the_token_is_refused_off_loopback(env, monkeypatch, caplog, extra_env):
    for k, v in extra_env.items():
        monkeypatch.setenv(k, v)
    with caplog.at_level(logging.WARNING, logger="agent.ui.security"):
        client, controller = make()
        page = client.get("/setup").text
    store = controller.settings.store_dir
    token_file = SetupToken(store)
    assert token_file.exists()
    token = token_file.path.read_text(encoding="utf-8").strip()
    assert token.startswith("obs_setup_") and len(token) == len("obs_setup_") + 32
    # printed once (at creation), with the file path; GET /setup didn't print it again
    printed = [r for r in caplog.records if token in r.getMessage()]
    assert len(printed) == 1 and str(token_file.path) in printed[0].getMessage()
    assert 'name="setup_token"' in page and token not in page

    for bad in ("", "obs_setup_" + "0" * 32):
        r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                        "setup_token": bad})
        assert r.status_code == 403 and "setup token is missing or wrong" in r.text
    assert not AdminPassword(store).is_set()

    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/wizard"
    assert AdminPassword(store).is_set()
    assert not token_file.exists()  # single use: deleted on use


def test_a_pre_written_token_file_is_used_and_never_printed(env, monkeypatch, caplog):
    """The GCP template writes the token itself and shows it as a sensitive output."""
    monkeypatch.setenv("OBSIDIO_UI_BIND", "0.0.0.0")
    store = Path(env / "store")
    store.mkdir()
    (store / "setup_token").write_text("obs_setup_templatewritten0000000000\n")
    with caplog.at_level(logging.INFO):
        client, _ = make()
    assert "obs_setup_templatewritten" not in caplog.text
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": "obs_setup_templatewritten0000000000"})
    assert r.status_code == 303


def test_setup_token_guessing_is_throttled(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_BIND", "0.0.0.0")
    clock = Clock()
    client, controller = make(clock)
    token = SetupToken(controller.settings.store_dir).path.read_text().strip()
    for _ in range(5):
        client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": "obs_setup_guess"})
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": token})
    assert r.status_code == 429  # even the right token waits out the delay
    clock.advance(seconds=2)
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": token})
    assert r.status_code == 303


# --- login throttling ---------------------------------------------------------------------


def test_brute_force_is_throttled_then_released(env):
    clock = Clock()
    client, controller = logged_in(clock)
    client.post("/logout")
    for _ in range(5):  # the first five failures cost nothing
        r = login(client, "wrong-password-x")
        assert r.status_code == 200 and "Incorrect password" in r.text
    r = login(client)  # 6th attempt at once: refused without checking, even if correct
    assert r.status_code == 429 and "Try again in 1 s" in r.text
    clock.advance(seconds=1, milliseconds=1)
    assert login(client, "wrong-password-x").status_code == 200  # failure 6 → 2 s
    r = login(client)
    assert r.status_code == 429 and "Try again in 2 s" in r.text
    for _ in range(12):  # keep failing: the delay doubles up to the 15 min cap
        clock.advance(minutes=16)
        login(client, "wrong-password-x")
    r = login(client)
    assert r.status_code == 429
    wait = int(re.search(r"Try again in (\d+) s", r.text).group(1))
    assert wait <= 15 * 60
    clock.advance(minutes=15, seconds=1)  # never a permanent lockout
    assert login(client).status_code == 303


def test_failed_logins_are_surfaced_on_the_dashboard_and_log(env, caplog):
    clock = Clock()
    client, controller = logged_in(clock)
    other = second_client(client)
    with caplog.at_level(logging.WARNING, logger="agent.ui.server"):
        for _ in range(3):
            login(other, "wrong-password-x")
    assert sum("failed admin login from" in m for m in caplog.messages) == 3
    html = client.get("/api/ui/dashboard").text
    assert 'id="login-failures"' in html and "3 failed admin" in html
    assert any("failed admin login" in a["summary"] for a in controller.recent_activity())


def test_global_cooldown_after_20_failures_then_released():
    clock = Clock()
    t = LoginThrottle(now=clock)
    for i in range(20):  # 20 different clients, 4 failures each would never trip per-client
        t.failure(f"198.51.100.{i}")
    assert t.retry_after("192.0.2.1") is not None  # a brand-new client is refused too
    assert t.stats().cooldown_until is not None
    clock.advance(minutes=15, seconds=1)
    assert t.retry_after("192.0.2.1") is None  # no permanent lockout


def test_at_most_two_concurrent_password_checks():
    t = LoginThrottle()
    gate = threading.Event()

    def slow() -> bool:
        gate.wait(5)
        return True

    async def scenario():
        first = asyncio.create_task(t.check(slow))
        second = asyncio.create_task(t.check(slow))
        await asyncio.sleep(0.05)
        third = await t.check(slow)  # refused at once, not queued
        gate.set()
        return third, await first, await second

    assert asyncio.run(scenario()) == (None, True, True)


# --- CSP, no inline script/style ----------------------------------------------------------


_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)


def test_no_inline_script_or_style_in_any_template():
    for path in TEMPLATES.glob("*.html"):
        text = _JINJA_COMMENT.sub("", path.read_text(encoding="utf-8"))
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text), path.name
        assert "<style" not in text, path.name
        assert not re.search(r"\sstyle\s*=", text), path.name
        assert not re.search(r"\son[a-z]+\s*=", text), path.name
        assert "javascript:" not in text and "hx-on" not in text, path.name


def test_csp_header_on_every_page_and_response(env):
    client, controller = logged_in()
    controller.save_api_key(KEY)  # past the wizard, without a feed (runtime not started)
    pages = ["/", "/campaigns", "/auth", "/monitor", "/settings", "/wizard", "/login",
             "/static/app.css", "/static/app.js", "/static/htmx.min.js", "/healthz",
             "/api/ui/dashboard", "/api/ui/monitor", "/nope-404"]
    for path in pages:
        r = client.get(path)
        assert r.headers.get("content-security-policy") == CONTENT_SECURITY_POLICY, path
        assert r.headers["x-frame-options"] == "DENY", path
        if r.headers.get("content-type", "").startswith("text/html"):
            assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text), path
            assert not re.search(r"\sstyle\s*=", r.text), path
    for r in (client.get("/setup", headers={"Host": "evil.example"}),
              client.post("/logout", headers={"Origin": "https://evil.example"})):
        assert r.headers.get("content-security-policy") == CONTENT_SECURITY_POLICY


def test_htmx_is_configured_for_the_csp(env):
    client, _ = make()
    html = client.get("/setup").text
    meta = re.search(r'<meta name="htmx-config" content=\'([^\']+)\'>', html).group(1)
    for setting in ('"includeIndicatorStyles":false', '"allowEval":false',
                    '"allowScriptTags":false', '"selfRequestsOnly":true'):
        assert setting in meta
    vendored = (TEMPLATES.parent / "static" / "htmx.min.js").read_text(encoding="utf-8")
    assert 'version:"1.9.12"' in vendored and "selfRequestsOnly" in vendored
    assert re.search(r'<body hx-headers=\'\{"X-CSRF-Token": "[^"]+"\}\'>', html)


# --- /healthz -----------------------------------------------------------------------------


def test_healthz_fails_when_the_closer_is_dead_not_when_the_feed_is_down(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_FEED_URL", "http://127.0.0.1:9")  # nothing listens: feed down
    client, controller = logged_in()
    controller.save_api_key(KEY)
    with client:
        assert client.portal.call(controller.start_runtime)
        try:
            r = client.get("/healthz")
            assert r.status_code == 200 and r.json() == {"status": "ok"}
            assert controller.feed_state()["kind"] != "ok"  # the feed really is down
            details = client.get("/api/health").json()
            assert details["closer"] == "running" and details["database"] == "readable"

            closer = next(t for t in controller._rt.tasks if t.get_name() == "closer")
            client.portal.call(closer.cancel)
            for _ in range(100):
                if closer.done():
                    break
                client.portal.call(asyncio.sleep, 0.01)
            r = client.get("/healthz")
            assert r.status_code == 503 and r.json() == {"status": "unhealthy"}
            assert client.get("/api/health").json()["closer"] == "stopped"
        finally:
            client.portal.call(controller.stop_runtime)


def test_healthz_fails_when_connector_db_is_unreadable(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_FEED_URL", "http://127.0.0.1:9")
    client, controller = logged_in()
    controller.save_api_key(KEY)
    with client:
        assert client.portal.call(controller.start_runtime)
        try:
            db = controller.db
            original = db.query
            db.query = lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone"))
            assert client.get("/healthz").status_code == 503
            assert "unreadable" in client.get("/api/health").json()["database"]
            db.query = original
        finally:
            client.portal.call(controller.stop_runtime)


def test_api_health_needs_a_session(env):
    client, _ = make()
    AdminPassword(env / "store").set_password(ADMIN_PW)
    assert client.get("/api/health").status_code == 303


# --- sessions -----------------------------------------------------------------------------


def test_password_change_rotates_every_session(env):
    a, _ = logged_in()
    b = second_client(a)
    assert login(b).status_code == 303
    assert b.get("/settings").status_code == 200
    new_pw = "brand-new-password-456"
    r = a.post("/settings/password", data={"current": ADMIN_PW, "new": new_pw,
                                           "confirm": new_pw})
    assert r.status_code == 200 and "Every other browser was signed out" in r.text
    assert b.get("/settings").status_code == 303  # B is out
    assert a.get("/settings").status_code == 200  # A got a fresh session
    assert login(b, ADMIN_PW).status_code == 200  # old password no longer works
    assert login(b, new_pw).status_code == 303


def test_sign_out_everywhere(env):
    a, _ = logged_in()
    b = second_client(a)
    login(b)
    r = a.post("/settings/sign-out-everywhere")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert a.get("/settings").status_code == 303
    assert b.get("/settings").status_code == 303


def test_polls_do_not_extend_the_session_and_htmx_gets_a_full_redirect(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_SESSION_HOURS", "1")
    clock = Clock()
    client, _ = logged_in(clock)
    hx = {"HX-Request": "true"}
    for _ in range(11):
        clock.advance(minutes=5)
        assert client.get("/api/ui/dashboard", headers=hx).status_code == 200
    clock.advance(minutes=6)  # 61 min without a real click
    r = client.get("/api/ui/dashboard", headers=hx)
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login"


def test_default_idle_timeout_is_2h(env):
    """Idle default 2 h (was 24), under the 12 h absolute cap."""
    assert load_settings(strict=False).ui_session_hours == 2
    clock = Clock()
    client, _ = logged_in(clock)
    clock.advance(minutes=119)
    assert client.get("/settings").status_code == 200  # a real click resets the idle clock
    clock.advance(minutes=121)
    assert client.get("/settings").status_code == 303


def test_absolute_lifetime_12h_over_http(env):
    clock = Clock()
    client, _ = logged_in(clock)
    for _ in range(12):
        clock.advance(minutes=59)
        assert client.get("/settings").status_code == 200
    clock.advance(minutes=13)  # 12 h 01 min after login, active a minute ago
    assert client.get("/settings").status_code == 303


def test_login_issues_a_new_session_id(env):
    client, _ = logged_in()
    before = client.cookies.get("obsidio_ui_session")
    client.post("/logout")
    login(client)
    assert client.cookies.get("obsidio_ui_session") not in (None, before)


# --- Secure cookies + HSTS on the https public URL ------------------------------------


def test_https_public_url_gets_secure_host_cookies_and_hsts(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "https://connector-abc.a.run.app")
    client, controller = make(base_url="https://connector-abc.a.run.app")
    token = SetupToken(controller.settings.store_dir).path.read_text().strip()
    r = client.get("/setup")
    assert r.headers["strict-transport-security"] == "max-age=31536000"
    assert "__Host-obsidio_ui_preauth=" in r.headers["set-cookie"]
    r = client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                    "setup_token": token})
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-obsidio_ui_session=")
    for attr in ("Secure", "HttpOnly", "SameSite=strict", "Path=/"):
        assert attr.lower() in cookie.lower(), attr
    assert "domain" not in cookie.lower()
    assert client.get("/settings").status_code == 200

    local = second_client(client)  # the loopback tunnel path stays plain http
    r = local.get("/login")
    assert "strict-transport-security" not in r.headers
    assert r.headers["set-cookie"].startswith("obsidio_ui_preauth=")


# --- proxy trust, the IAP header ----------------------------------------------------------


def test_iap_header_and_xff_ignored_from_untrusted_peers(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "10.8.0.0/28")
    monkeypatch.setenv("OBSIDIO_UI_BIND", "0.0.0.0")
    policy = RequestPolicy(load_settings(strict=False))
    spoof = {"x-goog-authenticated-user-email": "accounts.google.com:boss@agency.example",
             "x-forwarded-for": "192.0.2.50"}
    assert policy.iap_user("203.0.113.9", spoof) is None
    assert policy.client_ip("203.0.113.9", spoof) == "203.0.113.9"
    assert policy.iap_user("10.8.0.2", spoof) == "boss@agency.example"
    assert policy.client_ip("10.8.0.2", spoof) == "192.0.2.50"
    # the right-most untrusted hop wins: a client can't pick its own address
    assert policy.client_ip("10.8.0.2", {"x-forwarded-for": "6.6.6.6, 192.0.2.50"}) == \
        "192.0.2.50"
    assert policy.client_ip("10.8.0.2", {"x-forwarded-for": "6.6.6.6, 10.8.0.3"}) == "6.6.6.6"


def test_no_trusted_proxies_means_no_header_is_trusted(env):
    policy = RequestPolicy(load_settings(strict=False))
    spoof = {"x-goog-authenticated-user-email": "accounts.google.com:boss@agency.example",
             "x-forwarded-for": "192.0.2.50"}
    assert policy.iap_user("127.0.0.1", spoof) is None
    assert policy.client_ip("127.0.0.1", spoof) == "127.0.0.1"


def test_iap_header_never_authorises(env, monkeypatch):
    """Even from the trusted proxy, the IAP header is a label; the password is the lock."""
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "10.8.0.0/28")
    client, controller = make(client=PROXY_PEER)
    token = SetupToken(controller.settings.store_dir).path.read_text().strip()
    client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                "setup_token": token})
    client.post("/logout")
    iap = {"X-Goog-Authenticated-User-Email": "accounts.google.com:boss@agency.example"}
    for path in ("/", "/settings", "/auth", "/api/health"):
        r = client.get(path, headers=iap)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    r = client.post("/auth/new", headers=iap, data={"platform": "meta", "label": "x"})
    assert r.status_code in (303, 403) and r.headers.get("location", "/login") == "/login"
    assert not controller.auth_slots()
    # after a real login the label is shown (display only) and recorded in the audit trail
    assert client.post("/login", data={"password": ADMIN_PW}, headers=iap).status_code == 303
    assert "boss@agency.example" in client.get("/settings", headers=iap).text
    assert any("IAP user boss@agency.example" in a["summary"]
               for a in controller.recent_activity())


def test_iap_header_from_an_untrusted_peer_is_not_shown(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "10.8.0.0/28")
    client, controller = make(client=("203.0.113.9", 5000))
    token = SetupToken(controller.settings.store_dir).path.read_text().strip()
    client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                "setup_token": token})
    html = client.get("/settings", headers={
        "X-Goog-Authenticated-User-Email": "accounts.google.com:spoof@evil.example"}).text
    assert "spoof@evil.example" not in html


def test_throttle_keys_on_the_forwarded_client_only_behind_a_trusted_proxy(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "10.8.0.0/28")
    clock = Clock()
    client, controller = make(clock, client=PROXY_PEER)
    token = SetupToken(controller.settings.store_dir).path.read_text().strip()
    client.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW,
                                "setup_token": token})
    client.post("/logout")
    attacker = {"X-Forwarded-For": "198.51.100.66"}
    for _ in range(6):
        client.post("/login", data={"password": "wrong-password-x"}, headers=attacker)
    assert client.post("/login", data={"password": ADMIN_PW},
                       headers=attacker).status_code == 429
    # the operator behind the same proxy, from another address, is not locked out
    assert client.post("/login", data={"password": ADMIN_PW},
                       headers={"X-Forwarded-For": "192.0.2.10"}).status_code == 303


# --- config ---------------------------------------------------------------------------------


def test_config_rejects_bad_proxy_ranges_and_public_urls(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "10.8.0.0/28, not-a-range")
    with pytest.raises(SystemExit):
        load_settings(strict=False)
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "")
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "https://host.example/sub/path")
    with pytest.raises(SystemExit):
        load_settings(strict=False)
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "HTTPS://Host.Example/")
    s = load_settings(strict=False)
    assert s.ui_public_url == "https://host.example" and s.ui_public_https
    assert s.ui_proxy_mode and s.ui_setup_token_required


def test_token_requirement_follows_the_bind_and_proxy_settings(env, monkeypatch):
    s = load_settings(strict=False)
    assert s.ui_bind_is_loopback and not s.ui_proxy_mode and not s.ui_setup_token_required
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", "http://127.0.0.1:8181")
    assert not load_settings(strict=False).ui_setup_token_required
    monkeypatch.setenv("OBSIDIO_UI_BIND", "0.0.0.0")  # the Docker image's bind
    assert load_settings(strict=False).ui_setup_token_required
