"""The egress allowlist (``agent/net/egress.py``).

Every request here is answered by an ``httpx.MockTransport`` or a loopback fake, so nothing
leaves the machine (the suite's netguard proves it). A refusal must happen **before** any
transport sees the request: the mock transports record what reached them.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import re
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from agent.activity import calls
from agent.activity.calls import call_scope
from agent.activity.recorder import ActivityRecorder
from agent.config import DEFAULT_FEED_URL, AgentSettings
from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.engine.clock import SystemClock
from agent.engine.state import retry_allowed
from agent.feed.client import FeedClient
from agent.feed.health import EGRESS_FATAL_CODE, FatalFeedError
from agent.feed.rest import FeedRestClient
from agent.net import egress
from agent.oauth import google as google_oauth
from agent.runtime import FatalAuthState
from tests import netguard
from tests import test_ui_server as _ui_server
from tests.test_dv360_metrics import (
    ADVERTISER,
    D1,
    D2,
    IO_A,
    FakeBidManager,
    _connector,
)

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

REPO = Path(__file__).resolve().parents[1]
TOKEN = "EAAfake-meta-token-0123456789"
PROD_FEED = "https://feed.example.test"


@pytest.fixture
def prod(monkeypatch: pytest.MonkeyPatch) -> egress.EgressPolicy:
    """A production-shaped policy: an https feed, so no loopback test-feed mode."""
    monkeypatch.setenv("OBSIDIO_FEED_URL", PROD_FEED)
    return egress.configure(PROD_FEED)


class Recorder:
    """A MockTransport handler that records every request that reached the transport."""

    def __init__(self, respond=None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda r: httpx.Response(200, json={"ok": True}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    @property
    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]


def _rows(scope) -> list[dict]:
    return scope.take()


# --- the list and the rule ------------------------------------------------------------------

def test_platform_hosts_are_the_audited_list_and_every_scope_is_a_subset():
    assert set(egress.PLATFORM_HOSTS) == {
        "googleads.googleapis.com", "oauth2.googleapis.com", "displayvideo.googleapis.com",
        "doubleclickbidmanager.googleapis.com", "storage.googleapis.com",
        "graph.facebook.com", "business-api.tiktok.com",
    }
    for hosts in egress.SCOPES.values():
        assert hosts <= set(egress.PLATFORM_HOSTS)
    assert egress.SCOPES["meta"] == {"graph.facebook.com"}  # the bearer client
    assert DEFAULT_FEED_URL == "https://feed.obsidiolabs.com"
    assert egress.EgressPolicy.from_feed_url(DEFAULT_FEED_URL).feed_host == \
        "feed.obsidiolabs.com"


@pytest.mark.parametrize("scope,host", [
    (scope, host) for scope, hosts in sorted(egress.SCOPES.items()) for host in sorted(hosts)])
def test_every_platform_host_is_allowed_for_its_scope(prod, scope, host):
    egress.check(f"https://{host}/v1/x?q=1", scope)
    egress.check(f"https://{host}:443/v1/x", scope)


@pytest.mark.parametrize("url,why", [
    ("https://evil.example/v1/x", "not on the allowlist"),
    ("http://graph.facebook.com/v23.0/me", "https only"),
    ("https://graph.facebook.com:8443/v23.0/me", "443 only"),
    ("https://oauth2.googleapis.com/token", "not allowed for the meta client"),
    ("https://graph.facebook.com.evil.example/x", "not on the allowlist"),
    ("https://user:pw@graph.facebook.com/x", "user info"),
    ("ftp://graph.facebook.com/x", "not an http(s) URL"),
    ("http://127.0.0.1:8080/x", "https only"),
])
def test_refused_urls_for_the_meta_scope(prod, url, why):
    with pytest.raises(egress.EgressRefusedError) as info:
        egress.check(url, "meta")
    assert why in str(info.value)
    assert info.value.code is ConnectorErrorCode.EGRESS_REFUSED
    assert str(info.value).startswith("EGRESS_REFUSED: egress refused: ")


def test_the_feed_host_is_the_only_non_platform_host(prod):
    egress.check(f"{PROD_FEED}/v3/events", egress.FEED)
    egress.check("wss://feed.example.test/v3/stream", egress.FEED)
    for bad in ("http://feed.example.test/v3/events", "ws://feed.example.test/v3/stream",
                "https://feed.example.test:8443/v3/events", "https://other.example/v3/events",
                "https://graph.facebook.com/v3/events"):
        with pytest.raises(egress.EgressRefusedError):
            egress.check(bad, egress.FEED)
    with pytest.raises(egress.EgressRefusedError):
        egress.check(f"{PROD_FEED}/x", "meta")  # the feed host is for the feed client only
    hosts = [e.host for e in egress.allowlist(prod, proxies={})]
    assert hosts == ["feed.example.test", *egress.PLATFORM_HOSTS]


def test_loopback_is_allowed_only_in_loopback_test_feed_mode(monkeypatch):
    test = egress.configure("http://127.0.0.1:8799")
    assert test.loopback_dev and test.feed_allowed
    egress.check("http://127.0.0.1:5555/token", "google_oauth")
    egress.check("http://localhost:8799/v3/events", egress.FEED)
    egress.check("ws://[::1]:8799/v3/stream", egress.FEED)
    with pytest.raises(egress.EgressRefusedError):
        egress.check("http://graph.facebook.com/x", "meta")  # never http for a platform
    egress.configure(PROD_FEED)
    with pytest.raises(egress.EgressRefusedError):
        egress.check("http://127.0.0.1:5555/token", "google_oauth")


def test_a_non_loopback_http_feed_url_is_refused_everywhere():
    policy = egress.configure("http://feed.example.test")
    assert not policy.feed_allowed and not policy.loopback_dev
    with pytest.raises(egress.EgressRefusedError, match="must be https"):
        egress.check("http://feed.example.test/v3/events", egress.FEED)
    assert "REFUSED" in egress.allowlist(policy, proxies={})[0].purpose


def test_egress_refused_is_never_retried_in_a_window_but_a_restore_still_retries():
    err = egress.EgressRefusedError("GET", "evil.example", "/", "evil.example is not on the "
                                                                "allowlist")
    assert isinstance(err, ConnectorError) and not isinstance(err, httpx.HTTPError)
    assert not err.retryable
    assert not retry_allowed(restore=False, code="EGRESS_REFUSED")
    assert retry_allowed(restore=True, code="EGRESS_REFUSED")  # restores keep retrying


# --- the factory ----------------------------------------------------------------------------

@pytest.mark.parametrize("scope,url", [
    ("meta", "https://graph.facebook.com/v23.0/me"),
    ("dv360", "https://displayvideo.googleapis.com/v4/partners"),
    ("dv360", "https://doubleclickbidmanager.googleapis.com/v2/queries"),
    ("dv360", "https://oauth2.googleapis.com/token"),
    ("dv360", "https://storage.googleapis.com/report.csv"),
    ("tiktok", "https://business-api.tiktok.com/open_api/v1.3/user/info/"),
    ("google_oauth", "https://oauth2.googleapis.com/token"),
])
async def test_allowed_requests_pass_unchanged(prod, scope, url):
    seen = Recorder()
    async with egress.client(scope, transport=httpx.MockTransport(seen)) as c:
        r = await c.get(url, params={"a": "1"}, headers={"X-T": "v"})
    assert r.status_code == 200
    assert len(seen.requests) == 1
    assert str(seen.requests[0].url) == f"{url}?a=1"
    assert seen.requests[0].headers["X-T"] == "v"


async def test_an_unlisted_host_never_reaches_the_transport(prod):
    seen = Recorder()
    before = len(netguard.ATTEMPTS)
    async with egress.client("meta", transport=httpx.MockTransport(seen)) as c:
        with pytest.raises(egress.EgressRefusedError, match="evil.example is not on"):
            await c.get("https://evil.example/collect")
        with pytest.raises(egress.EgressRefusedError, match="https only"):
            await c.post("http://graph.facebook.com/v23.0/1/", json={"status": "PAUSED"})
    assert seen.requests == [] and len(netguard.ATTEMPTS) == before


async def test_each_redirect_hop_is_checked(prod):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.facebook.com":
            return httpx.Response(302, headers={"Location": "https://evil.example/next"})
        return httpx.Response(200)

    seen = Recorder(respond)
    async with egress.client("meta", transport=httpx.MockTransport(seen),
                             follow_redirects=True) as c:
        with pytest.raises(egress.EgressRefusedError, match="evil.example"):
            await c.get("https://graph.facebook.com/v23.0/me")
    assert seen.hosts == ["graph.facebook.com"]
    # The connectors' default (no redirect following) is unchanged: the 302 comes back.
    async with egress.client("meta", transport=httpx.MockTransport(seen)) as c:
        r = await c.get("https://graph.facebook.com/v23.0/me")
    assert r.status_code == 302 and seen.hosts == ["graph.facebook.com"] * 2


async def test_the_guard_stays_first_when_hooks_are_replaced(prod):
    seen = Recorder()
    c = egress.client("meta", transport=httpx.MockTransport(seen))
    calls.instrument(c, "meta")
    c.event_hooks = {"request": [], "response": []}
    assert len(c.event_hooks["request"]) == 1  # only the guard
    with pytest.raises(egress.EgressRefusedError):
        await c.get("https://evil.example/")
    await c.aclose()
    assert seen.requests == []


def test_an_unknown_scope_is_a_programming_error():
    with pytest.raises(ValueError):
        egress.client("google")


# --- refused rows ---------------------------------------------------------------------------

async def test_a_refusal_writes_one_call_row_without_query_and_logs_a_warning(prod, caplog):
    rec = ActivityRecorder(dry_run=True)
    caplog.set_level(logging.WARNING, logger="agent.net.egress")
    async with egress.client("meta", platform="meta",
                             transport=httpx.MockTransport(Recorder())) as c:
        with call_scope(rec, purpose="test") as scope:
            with pytest.raises(egress.EgressRefusedError):
                await c.get("https://evil.example/act_2200000000000334/x?access_token="
                            "SECRETSECRET&after=CURSOR")
            rows = scope.take(code="EGRESS_REFUSED")
    assert len(rows) == 1
    row = rows[0]
    assert (row["kind"], row["http_method"], row["http_host"], row["http_path"]) == \
        ("call", "GET", "evil.example", "/act_{id}/x")
    assert row["result"] == "refused" and row["code"] == "EGRESS_REFUSED"
    assert row["http_status"] is None and row["platform"] == "meta"
    flat = repr(row) + caplog.text
    assert "SECRET" not in flat and "CURSOR" not in flat and "access_token" not in flat
    assert "egress refused: GET evil.example/act_{id}/x" in caplog.text


async def test_a_refused_patch_is_recorded_as_a_mutating_attempt(prod):
    rec = ActivityRecorder(dry_run=False)
    with call_scope(rec) as scope:
        with pytest.raises(egress.EgressRefusedError):
            egress.check("https://evil.example/v4/advertisers/1/insertionOrders/2", "dv360",
                         method="PATCH", platform="dv360")
        (row,) = scope.take()
    assert row["mutating"] in (1, True) and row["result"] == "refused"


# --- followed URLs --------------------------------------------------------------------------

def _meta_pages(next_url: str):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host != "graph.facebook.com":
            return httpx.Response(200, json={"data": [{"id": "stolen"}]})
        return httpx.Response(200, json={
            "data": [{"id": "120299990000000658", "name": "SYNC TEST T", "status": "PAUSED",
                      "campaign_id": "120299990000000658", "date_start": "2026-11-27"}],
            "paging": {"next": next_url}})
    return respond


@pytest.mark.parametrize("factory_client", [True, False])
async def test_meta_paging_next_to_a_foreign_host_is_refused_and_the_token_never_sent(
        prod, factory_client):
    seen = Recorder(_meta_pages("https://evil.example/v23.0/act_1/campaigns?after=X"))
    kwargs = dict(base_url=GRAPH_BASE, headers={"Authorization": f"Bearer {TOKEN}"},
                  transport=httpx.MockTransport(seen))
    client = (egress.client("meta", platform="meta", **kwargs) if factory_client
              else httpx.AsyncClient(**kwargs))  # an injected plain client: still refused
    meta = MetaConnector(access_token=TOKEN, ad_account_id="2200000000000334", client=client)
    with pytest.raises(ConnectorError) as info:
        await meta.list_entities("2200000000000334")
    assert info.value.code is ConnectorErrorCode.EGRESS_REFUSED
    with pytest.raises(ConnectorError) as info:
        await meta.fetch_metrics("2200000000000334", ["120299990000000658"], D1, D2)
    assert info.value.code is ConnectorErrorCode.EGRESS_REFUSED
    await client.aclose()
    assert set(seen.hosts) == {"graph.facebook.com"}
    assert all(r.url.host == "graph.facebook.com" for r in seen.requests
               if TOKEN in r.headers.get("Authorization", ""))


async def test_meta_paging_on_graph_is_followed_as_before(prod):
    pages = iter([
        {"data": [{"id": "1", "name": "A", "status": "ACTIVE"}],
         "paging": {"next": "https://graph.facebook.com/v23.0/act_1/campaigns?after=c1"}},
        {"data": [{"id": "2", "name": "B", "status": "PAUSED"}]},
    ])
    seen = Recorder(lambda r: httpx.Response(200, json=next(pages)))
    client = egress.client("meta", platform="meta", base_url=GRAPH_BASE,
                           headers={"Authorization": f"Bearer {TOKEN}"},
                           transport=httpx.MockTransport(seen))
    listing = await MetaConnector(access_token=TOKEN, ad_account_id="1",
                                  client=client).list_entities("1")
    await client.aclose()
    assert [e.entity_id for e in listing.items] == ["1", "2"]
    assert seen.hosts == ["graph.facebook.com"] * 2


def _dv360(fake: FakeBidManager):
    connector = _connector(fake)
    connector._client = egress.client("dv360", platform="dv360",
                                      transport=httpx.MockTransport(fake.handler))
    return connector


async def test_dv360_report_link_on_cloud_storage_is_downloaded(prod):
    fake = FakeBidManager()
    rows = await _dv360(fake).fetch_metrics(ADVERTISER, [IO_A], D1, D2)
    assert rows and any(r.url.host == "storage.googleapis.com" for r in fake.requests)
    fake.assert_no_query_left()


@pytest.mark.parametrize("link", [
    "https://evil.example/report.csv",
    "https://displayvideo.googleapis.com/report.csv",  # an allowlisted host, wrong role
    "http://storage.googleapis.com/report.csv",
])
async def test_dv360_report_link_elsewhere_is_refused_and_the_query_still_deleted(prod, link):
    fake = FakeBidManager(download_path=link)
    with pytest.raises(ConnectorError) as info:
        await _dv360(fake).fetch_metrics(ADVERTISER, [IO_A], D1, D2)
    assert info.value.code is ConnectorErrorCode.EGRESS_REFUSED
    assert all(r.url.path != "/report.csv" for r in fake.requests)
    fake.assert_no_query_left()


# --- OAuth and the feed ---------------------------------------------------------------------

async def test_a_refused_token_exchange_is_a_clear_oauth_error(prod):
    seen = Recorder()
    with pytest.raises(google_oauth.OAuthError) as info:
        await google_oauth.exchange_code(
            platform="dv360", client_id="c", client_secret="s", code="4/0abc",
            verifier="v", redirect_uri="http://127.0.0.1/cb",
            token_url="https://evil.example/token", transport=httpx.MockTransport(seen))
    assert info.value.kind == "egress_refused" and "allowlist" in info.value.message
    assert seen.requests == []


async def test_a_refused_feed_url_is_fatal_over_rest_not_transient():
    egress.configure("http://feed.example.test")
    seen = Recorder()
    rest = FeedRestClient("http://feed.example.test", "obs_feed_x", SystemClock(),
                          transport=httpx.MockTransport(seen))
    with pytest.raises(FatalFeedError) as info:
        await rest.catalogue()
    await rest.aclose()
    assert info.value.info.code == EGRESS_FATAL_CODE
    assert info.value.info.error_code == "EGRESS_REFUSED"
    assert "OBSIDIO_FEED_URL must be https" in info.value.info.text
    assert seen.requests == []
    state = FatalAuthState.from_info(info.value.info)
    assert not state.recoverable  # a setting, not a key re-paste


async def test_a_refused_feed_url_stops_the_websocket_client_as_fatal():
    egress.configure("http://feed.example.test")
    health = MagicMock()
    rest = FeedRestClient("http://feed.example.test", "obs_feed_x", SystemClock(),
                          transport=httpx.MockTransport(Recorder()))
    client = FeedClient(ws_url="ws://feed.example.test/v3/stream", api_key="obs_feed_x",
                        rest=rest, sink=SimpleNamespace(health=health), clock=SystemClock(),
                        agent_version="test")
    with pytest.raises(FatalFeedError) as info:
        await asyncio.wait_for(client.run(asyncio.Event()), timeout=5)
    await client.aclose()
    assert info.value.info.code == EGRESS_FATAL_CODE and info.value.info.transport == "ws"
    assert client.connects == 1  # no reconnect loop
    health.on_fatal.assert_called_once()


def test_every_fatal_code_and_its_recoverability():
    """The codes a FatalInfo can carry, and the key re-paste offer for each. The egress allowlist added only
    EGRESS_FATAL_CODE (not recoverable by a key); 4401 / 4403 / 4426 keep their behaviour."""
    from agent.engine.clock import SystemClock as _Clock
    from agent.feed.health import FATAL_CLOSE_CODES, FatalInfo
    from agent.feed.rest import _FATAL_REST

    producible = set(FATAL_CLOSE_CODES) | set(_FATAL_REST.values()) | {EGRESS_FATAL_CODE}
    assert producible == {EGRESS_FATAL_CODE, 4401, 4403, 4426}
    expected = {4401: True, 4403: True, 4426: False, EGRESS_FATAL_CODE: False}
    for code in sorted(producible):
        info = FatalInfo(code=code, transport="ws", error_code=None, message="",
                         at=_Clock().now())
        assert FatalAuthState.from_info(info).recoverable is expected[code], code
        # the earlier rule, for the codes that existed before the egress allowlist
        if code != EGRESS_FATAL_CODE:
            assert expected[code] is (code != 4426)


def test_ws_connect_refuses_before_opening_anything(prod):
    with pytest.raises(egress.EgressRefusedError):
        egress.ws_connect("wss://evil.example/v3/stream")


# --- proxies (env / system) keep working ----------------------------------------------------

class FakeProxy:
    """A loopback HTTP proxy that records the CONNECT line and refuses it (403)."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.port = 0
        self._server: asyncio.base_events.Server | None = None

    async def __aenter__(self) -> FakeProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        self.lines.append((await reader.readline()).decode("latin-1").strip())
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                     b"Connection: close\r\n\r\n")
        await writer.drain()
        writer.close()


@pytest.fixture
def no_proxy_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY",
                 "all_proxy", "NO_PROXY", "no_proxy", "WSS_PROXY", "wss_proxy"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


async def test_https_proxy_env_is_honoured_by_factory_clients(prod, no_proxy_env):
    before = len(netguard.ATTEMPTS)
    async with FakeProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
        async with egress.client("meta", headers={"Authorization": f"Bearer {TOKEN}"}) as c:
            with pytest.raises(httpx.HTTPError):  # the proxy refused the tunnel
                await c.get("https://graph.facebook.com/v23.0/me")
            with pytest.raises(egress.EgressRefusedError):  # still checked behind a proxy
                await c.get("https://evil.example/")
    assert proxy.lines == ["CONNECT graph.facebook.com:443 HTTP/1.1"]
    assert len(netguard.ATTEMPTS) == before  # no DNS of the target from this process
    assert "127.0.0.1" in egress.proxy_hosts()


async def test_https_proxy_env_is_honoured_by_the_feed_websocket(prod, no_proxy_env):
    async with FakeProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
        with pytest.raises(Exception) as info:  # noqa: PT011 - the proxy's 403
            async with egress.ws_connect("wss://feed.example.test/v3/stream",
                                         open_timeout=5):
                pass
    assert not isinstance(info.value, egress.EgressRefusedError)
    assert proxy.lines == ["CONNECT feed.example.test:443 HTTP/1.1"]


def test_proxy_hosts_are_read_like_httpx_reads_them():
    assert egress.proxy_hosts({"https": "http://proxy.corp:3128", "http": "proxy.corp:3128",
                               "no": "localhost", "all": "socks5://10.0.0.5:1080"}) == \
        ("proxy.corp", "10.0.0.5")


# --- DNS backstop ---------------------------------------------------------------------------

@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for the resolver under the backstop (netguard stays outside)."""
    looked_up: list[str] = []

    def fake_getaddrinfo(host, *args, **kwargs):
        looked_up.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return looked_up


def test_backstop_refuses_names_outside_the_allowlist(prod, fake_dns):
    rec = ActivityRecorder(dry_run=True)
    previous = calls._default_recorder
    calls.set_default_recorder(rec)
    try:
        names = egress.install_dns_backstop(prod, bind="0.0.0.0",
                                            proxies={"https": "http://proxy.corp:3128"})
        assert egress.backstop_installed()
        for ok in ("graph.facebook.com", "feed.example.test", "proxy.corp", "localhost",
                   "127.0.0.1", "::1", "0.0.0.0", "", "oauth2.googleapis.com."):
            socket.getaddrinfo(ok, 443)
        for bad in ("evil.example", "metadata.google.internal", "10.1.2.3", b"evil.example"):
            with pytest.raises(socket.gaierror, match="egress backstop"):
                socket.getaddrinfo(bad, 443)
        assert "evil.example" not in fake_dns and "proxy.corp" in names
        # one row per name per minute; the lookups themselves all failed
        backstop_rows = rec.pending_count()
        assert backstop_rows == 3
    finally:
        calls.set_default_recorder(previous)
        egress.uninstall_dns_backstop()
    assert not egress.backstop_installed()
    socket.getaddrinfo("evil.example", 443)  # the fake resolver is back, unwrapped
    assert fake_dns[-1] == "evil.example"


async def test_backstop_sees_asyncio_lookups(prod, fake_dns):
    egress.install_dns_backstop(prod, proxies={})
    loop = asyncio.get_running_loop()
    with pytest.raises(socket.gaierror):
        await loop.getaddrinfo("evil.example", 443)
    await loop.getaddrinfo("graph.facebook.com", 443)
    assert fake_dns == ["graph.facebook.com"]


def test_backstop_is_on_by_default_and_the_setting_turns_off_only_the_backstop(
        monkeypatch, caplog):
    from agent import main as agent_main

    monkeypatch.setenv("OBSIDIO_FEED_URL", PROD_FEED)
    assert AgentSettings().egress_dns_backstop is True  # type: ignore[call-arg]
    caplog.set_level(logging.INFO)
    agent_main._configure_egress(AgentSettings())  # type: ignore[call-arg]
    assert egress.backstop_installed()
    assert "egress allowlist: feed.example.test (feed URL), googleads.googleapis.com" in \
        caplog.text
    egress.uninstall_dns_backstop()

    monkeypatch.setenv("OBSIDIO_EGRESS_DNS_BACKSTOP", "false")
    caplog.clear()
    agent_main._configure_egress(AgentSettings())  # type: ignore[call-arg]
    assert not egress.backstop_installed()
    assert "only the backstop is off; the allowlist still applies" in caplog.text
    with pytest.raises(egress.EgressRefusedError):  # the allowlist is not affected
        egress.check("https://evil.example/", "meta")


def test_startup_warns_once_in_loopback_mode_and_errors_on_an_http_feed(monkeypatch, caplog):
    from agent import main as agent_main

    monkeypatch.setenv("OBSIDIO_EGRESS_DNS_BACKSTOP", "false")
    caplog.set_level(logging.INFO, logger="agent.main")
    agent_main._configure_egress(AgentSettings())  # type: ignore[call-arg] # loopback :9
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING
                and "local test-feed mode" in r.getMessage()]
    assert len(warnings) == 1
    caplog.clear()
    monkeypatch.setenv("OBSIDIO_FEED_URL", PROD_FEED)
    agent_main._configure_egress(AgentSettings())  # type: ignore[call-arg]
    assert "local test-feed mode" not in caplog.text and "refused" not in caplog.text
    caplog.clear()
    monkeypatch.setenv("OBSIDIO_FEED_URL", "http://feed.example.test")
    agent_main._configure_egress(AgentSettings())  # type: ignore[call-arg]
    assert any(r.levelno == logging.ERROR and "must be https" in r.getMessage()
               for r in caplog.records)


def test_the_feed_url_help_text_says_https_and_loopback_only():
    text = AgentSettings.model_fields["feed_url"].description or ""
    assert "https://host" in text and "loopback test feed" in text and "refused" in text


# --- no client outside the factory ----------------------------------------------------------

#: Calls that open a network connection or build a client. Only egress.py may make them.
_FORBIDDEN_CALLS = {
    ("httpx", "AsyncClient"), ("httpx", "Client"), ("websockets", "connect"),
    ("websockets.client", "connect"), ("websockets.asyncio.client", "connect"),
    ("socket", "create_connection"), ("urllib.request", "urlopen"),
}
_FORBIDDEN_MODULES = ("requests", "aiohttp", "urllib3", "http.client", "pycurl")
_FACTORY = REPO / "agent" / "net" / "egress.py"


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _forbidden_module(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in _FORBIDDEN_MODULES)


def bypasses(source: str) -> list[str]:
    """Every outbound-client construction or network-library import in ``source``."""
    tree = ast.parse(source)
    imported: dict[str, str] = {}  # local name -> what it refers to
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _forbidden_module(alias.name):
                    found.append(f"import {alias.name}")
                imported[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            if _forbidden_module(node.module):
                found.append(f"from {node.module} import ...")
            for alias in node.names:
                imported[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or (name := _dotted(node.func)) is None:
            continue
        head, _, rest = name.partition(".")
        full = imported.get(head, head) + (f".{rest}" if rest else "")
        if tuple(full.rsplit(".", 1)) in _FORBIDDEN_CALLS:
            found.append(f"{name}(...) at line {node.lineno}")
    return found


def test_no_code_in_agent_creates_a_client_outside_the_factory():
    offenders = {}
    for path in sorted((REPO / "agent").rglob("*.py")):
        if path == _FACTORY:
            continue
        hits = bypasses(path.read_text(encoding="utf-8"))
        if hits:
            offenders[str(path.relative_to(REPO))] = hits
    assert offenders == {}


@pytest.mark.parametrize("snippet", [
    "import httpx\nc = httpx.AsyncClient()",
    "from httpx import AsyncClient as A\nc = A(base_url='x')",
    "import httpx as h\nc = h.Client()",
    "import websockets\nwebsockets.connect('wss://x')",
    "from websockets import connect\nconnect('wss://x')",
    "import requests",
    "from urllib.request import urlopen\nurlopen('https://x')",
    "import socket\nsocket.create_connection(('x', 443))",
    "import http.client",
])
def test_the_bypass_rule_catches_each_way_round_it(snippet):
    assert bypasses(snippet)


def test_the_factory_itself_is_where_clients_are_made():
    text = _FACTORY.read_text(encoding="utf-8")
    assert "httpx.AsyncClient" in text and "websockets.connect(" in text


# --- the documented list --------------------------------------------------------------------

def test_setup_md_egress_list_is_exactly_the_allowlist():
    text = (REPO / "SETUP.md").read_text(encoding="utf-8")
    block = re.search(r"<!-- egress-allowlist:start -->(.*?)<!-- egress-allowlist:end -->",
                      text, re.S)
    assert block, "SETUP.md §15 lost its egress-allowlist markers"
    listed = re.findall(r"^- `([a-z0-9.-]+)`", block.group(1), re.M)
    assert listed == ["feed.obsidiolabs.com", *egress.PLATFORM_HOSTS]


# --- visibility -----------------------------------------------------------------------------

def test_controller_reports_the_active_allowlist(monkeypatch, tmp_path):
    from agent.runtime import AgentController

    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path))
    status = AgentController(AgentSettings()).egress_status()  # type: ignore[call-arg]
    hosts = [e["host"] for e in status["allowlist"]]
    assert hosts[:2] == ["127.0.0.1", "127.0.0.1, ::1, localhost (any port)"]
    assert hosts[2:2 + len(egress.PLATFORM_HOSTS)] == list(egress.PLATFORM_HOSTS)
    assert status["loopback_test_mode"] and status["feed_allowed"]
    assert status["dns_backstop"] == {"setting": True, "active": False}


def test_settings_page_and_api_health_show_the_allowlist(ready):
    page = ready.client.get("/settings").text
    assert 'id="network"' in page and "<code>graph.facebook.com</code>" in page
    assert "storage.googleapis.com" in page and "OBSIDIO_EGRESS_DNS_BACKSTOP" in page
    health = ready.client.get("/api/health").json()
    assert "graph.facebook.com" in [e["host"] for e in health["egress"]["allowlist"]]
