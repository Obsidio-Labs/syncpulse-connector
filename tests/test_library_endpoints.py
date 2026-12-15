"""Every endpoint a platform library can reach on its own is on the egress allowlist.

The egress allowlist (agent/net/egress.py) checks every httpx client the connector builds,
but two paths are made inside third-party libraries and only the DNS backstop and the
install's firewall see them: the Google Ads gRPC channel and google-auth's token refresh.
Their *library defaults* therefore matter. The google-ads library defaults its refresh to
``https://accounts.google.com/o/oauth2/token``, which is not allowed, so the connector
builds the credentials itself with ``https://oauth2.googleapis.com/token``.

These tests run the real libraries offline: google-auth's HTTP call is replaced by a
recorder (the network guard stays on), and no gRPC call is made.
"""

from __future__ import annotations

import ast
import json
import re
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from agent.connectors import dv360, dv360_metrics, google_ads, meta, tiktok
from agent.connectors.google_ads import GOOGLE_TOKEN_URI, GoogleAdsConnector
from agent.net import egress
from agent.oauth import google as google_oauth
from agent.oauth import tiktok as tiktok_oauth
from agent.runtime import OAuthEndpoints

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "GOCSPX-x",
        "refresh_token": "1//r"}
PROD_FEED = "https://feed.example.test"


@pytest.fixture
def prod(monkeypatch: pytest.MonkeyPatch) -> egress.EgressPolicy:
    """A production-shaped policy: an https feed, so no loopback test-feed mode."""
    monkeypatch.setenv("OBSIDIO_FEED_URL", PROD_FEED)
    return egress.configure(PROD_FEED)


class _TokenResponse:
    status = 200
    headers: dict[str, str] = {}
    data = json.dumps({"access_token": "ya29.test", "expires_in": 3600}).encode()


@pytest.fixture
def token_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Replace google-auth's requests transport with a recorder of (method, url)."""
    requests_transport = pytest.importorskip("google.auth.transport.requests")
    calls: list[tuple[str, str]] = []

    def fake_call(self, url, method="GET", body=None, headers=None, timeout=None, **kw):
        calls.append((method, url))
        return _TokenResponse()

    monkeypatch.setattr(requests_transport.Request, "__call__", fake_call)
    return calls


# --- the Google Ads token refresh ------------------------------------------------------------


def test_the_token_uri_is_on_the_allowlist_for_the_google_ads_client(prod):
    assert urlsplit(GOOGLE_TOKEN_URI).hostname == egress.GOOGLE_OAUTH_HOST
    assert egress.GOOGLE_OAUTH_HOST in egress.SCOPES["google_ads"]
    egress.check(GOOGLE_TOKEN_URI, "google_ads", method="POST")


def test_the_library_default_is_the_reason_for_the_override(prod):
    """Documents the finding: the library's own default is off the allowlist. If a future
    google-ads release moves it to an allowed host, the override is still harmless."""
    lib_oauth2 = pytest.importorskip("google.ads.googleads.oauth2")
    default = lib_oauth2._DEFAULT_TOKEN_URI
    if urlsplit(default).hostname != egress.GOOGLE_OAUTH_HOST:
        with pytest.raises(egress.EgressRefusedError):
            egress.check(default, "google_ads", method="POST")


@pytest.mark.parametrize("auth", [
    AUTH,
    {**AUTH, "developer_token": "LEGACY-tok"},
    {**AUTH, "login_customer_id": "444-000-1111"},
])
def test_the_real_client_refreshes_against_the_allowed_token_uri(prod, token_calls, auth):
    pytest.importorskip("google.ads.googleads.client")
    client = GoogleAdsConnector.from_auth(auth)._get_client()

    # Built once, refreshed once at construction (as load_from_dict did), at our URI.
    assert token_calls == [("POST", GOOGLE_TOKEN_URI)]
    assert client.credentials.token_uri == GOOGLE_TOKEN_URI
    assert client.credentials.token == "ya29.test"
    # Every later refresh (the gRPC auth plugin) reuses this credentials object.
    from google.auth.transport.requests import Request
    client.credentials.refresh(Request())
    assert token_calls == [("POST", GOOGLE_TOKEN_URI)] * 2
    for _method, url in token_calls:
        egress.check(url, "google_ads", method="POST")


def test_the_client_keeps_every_other_setting_of_the_config(token_calls):
    pytest.importorskip("google.ads.googleads.client")
    blank = GoogleAdsConnector.from_auth({**AUTH, "login_customer_id": "4440001111"})
    client = blank._get_client()
    assert client.developer_token == ""
    assert client.use_cloud_org_for_api_access is True
    assert client.login_customer_id == "4440001111"
    assert client.use_proto_plus is True
    assert client.endpoint is None  # the services' default endpoint, checked below
    legacy = GoogleAdsConnector.from_auth({**AUTH, "developer_token": "LEGACY"})._get_client()
    assert legacy.developer_token == "LEGACY"
    assert legacy.use_cloud_org_for_api_access is None


def test_the_manager_listing_client_uses_the_same_builder(token_calls, monkeypatch):
    """``list_access_roots`` builds one client per manager root: same token URI."""
    pytest.importorskip("google.ads.googleads.client")
    built: list = []
    real = google_ads._build_client

    def spy(config):
        client = real(config)
        built.append(client)
        raise RuntimeError("stop before any gRPC call")

    monkeypatch.setattr(google_ads, "_build_client", spy)
    with pytest.raises(RuntimeError):
        GoogleAdsConnector.from_auth(AUTH)._customer_clients_blocking("4440001111")
    assert built[0].credentials.token_uri == GOOGLE_TOKEN_URI
    assert built[0].login_customer_id == "4440001111"


def test_no_code_builds_a_google_ads_client_with_the_library_default():
    """``load_from_dict`` / ``_env`` / ``_storage`` / ``_string`` all take the library's
    default token URI; only ``google_ads._build_client`` may make the client."""
    banned = {"load_from_dict", "load_from_env", "load_from_storage", "load_from_string",
              "get_credentials"}
    offenders = []
    for path in sorted((ROOT / "agent").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in banned):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_user_credentials_make_no_access_boundary_lookup():
    """google-auth's Regional Access Boundary lookup (another googleapis host) runs for
    service-account and workload credentials, never for the user credentials we use."""
    creds_mod = pytest.importorskip("google.oauth2.credentials")
    creds = creds_mod.Credentials(None, refresh_token="1//r", client_id="c",
                                  client_secret="s", token_uri=GOOGLE_TOKEN_URI)
    assert creds._is_regional_access_boundary_lookup_required() is False
    assert creds._build_regional_access_boundary_lookup_url() is None


# --- the Google Ads gRPC endpoint ------------------------------------------------------------


def _google_ads_services() -> list[str]:
    source = (ROOT / "agent" / "connectors" / "google_ads.py").read_text(encoding="utf-8")
    names = sorted(set(re.findall(r'get_service\(\s*"(\w+)"', source)))
    assert names, "no get_service call found"
    return names


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


@pytest.mark.parametrize("service", _google_ads_services())
def test_every_google_ads_service_defaults_to_the_allowed_endpoint(prod, service):
    pytest.importorskip("google.ads.googleads.client")
    module = import_module(f"google.ads.googleads.{google_ads.API_VERSION}.services."
                           f"services.{_snake(service)}.client")
    endpoint = getattr(module, f"{service}Client").DEFAULT_ENDPOINT
    assert endpoint == egress.GOOGLE_ADS_HOST
    egress.check(f"https://{endpoint}/", "google_ads")


# --- every endpoint the connector's own code is configured with ------------------------------


ENDPOINTS = [
    ("google_ads", GOOGLE_TOKEN_URI),
    ("dv360", dv360.OAUTH_TOKEN_URI),
    ("dv360", dv360.DV360_API_BASE + "/partners"),
    ("dv360", dv360_metrics.BID_MANAGER_API_BASE + "/queries"),
    ("meta", meta.GRAPH_BASE + "/v23.0/me"),
    ("tiktok", tiktok.TIKTOK_API_BASE + "/user/info/"),
    ("tiktok", tiktok_oauth.TIKTOK_API_BASE + "/oauth2/access_token/"),
    ("google_oauth", google_oauth.GOOGLE_TOKEN_URL),
    ("google_oauth", OAuthEndpoints().google_token_url),
    ("tiktok", OAuthEndpoints().tiktok_api_base + "/oauth2/access_token/"),
]


@pytest.mark.parametrize("scope,url", ENDPOINTS)
def test_every_configured_endpoint_is_allowed_for_its_client(prod, scope, url):
    egress.check(url, scope)


def test_the_browser_only_sign_in_pages_are_not_connector_egress():
    """The Google and TikTok authorisation pages are opened by the operator's browser,
    never by the connector, so they are not (and need not be) on the allowlist."""
    for url in (google_oauth.GOOGLE_AUTH_URL, tiktok_oauth.TIKTOK_AUTH_URL):
        host = urlsplit(url).hostname
        assert host == "accounts.google.com" or host == egress.TIKTOK_HOST
    assert "accounts.google.com" not in egress.PLATFORM_HOSTS
