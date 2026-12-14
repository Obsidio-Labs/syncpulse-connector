"""The egress allowlist: the only hosts this process may contact.

**One list, in code.** The platform API hosts are fixed here and cannot be extended from the
environment. The only other host is the feed host of ``OBSIDIO_FEED_URL``. The operator's
own proxy (``HTTPS_PROXY`` / system settings) is the one extra name the process resolves.

**Rule.** https only, exact host match, port 443. The feed URL keeps its configured scheme,
host and port, and must be https (wss for the stream). ``http://`` is accepted only when the
feed URL itself is loopback http (a local test feed): then loopback on any port is allowed
too ("loopback development mode", tests and the fake feed; the startup log warns).

**Scopes.** Each client is limited to its own platform's hosts, a subset of the allowlist:
the Meta client, which carries the bearer token on every request, can reach
``graph.facebook.com`` only. Followed URLs (Meta ``paging.next``, the DV360 report link) are
checked with :func:`check_followed` before the request is built.

**One factory.** Every httpx client in ``agent/`` is made by :func:`client`, and the feed
WebSocket by :func:`ws_connect` (a test fails on any other client construction). The client
checks each request in ``send()`` and in a request hook that always runs first; httpx runs
request hooks on every redirect hop, so each hop is checked. No transport is replaced, so
environment and system proxies keep working (httpx turns them off when a transport is
passed; ``transport=`` stays a test seam only).

**A refusal** fails closed before any socket: :class:`EgressRefusedError` (a
:class:`~agent.connectors.base.ConnectorError` with the local code ``EGRESS_REFUSED``, never
an ``httpx`` transport error, so it is never handled as a transient failure), one WARNING
line and one ``call`` activity row (method, host, path template, ``result=refused``; never a
query string, header or body).

**DNS backstop** (on by default; ``OBSIDIO_EGRESS_DNS_BACKSTOP=false`` turns off only the
backstop, never the allowlist): a ``socket.getaddrinfo`` wrapper installed by
:mod:`agent.main` that refuses any name outside the allowlist, the proxy hosts, loopback and
the UI bind address. It catches a Python-socket path that bypassed the factory (e.g.
google-auth's ``requests`` session). It does **not** see the Google Ads gRPC channel, whose
DNS runs in gRPC's C core; on Google Cloud the network firewall policy covers that.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from agent.activity.calls import path_template, record_refused
from agent.config import DEFAULT_FEED_URL
from agent.connectors.base import ConnectorError, ConnectorErrorCode

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

# --- the allowlist ------------------------------------------------------------------------

GOOGLE_ADS_HOST = "googleads.googleapis.com"
GOOGLE_OAUTH_HOST = "oauth2.googleapis.com"
DV360_HOST = "displayvideo.googleapis.com"
BID_MANAGER_HOST = "doubleclickbidmanager.googleapis.com"
DV360_REPORT_HOST = "storage.googleapis.com"
META_HOST = "graph.facebook.com"
TIKTOK_HOST = "business-api.tiktok.com"

#: Every platform host, in display order, with what it is used for. Fixed in code: no
#: environment variable extends it. SETUP.md §15 lists exactly these (test-enforced).
PLATFORM_HOSTS: dict[str, str] = {
    GOOGLE_ADS_HOST: "Google Ads API (gRPC)",
    GOOGLE_OAUTH_HOST: "Google sign-in and token refresh (Google Ads, DV360)",
    DV360_HOST: "DV360 API",
    BID_MANAGER_HOST: "DV360 metrics report queries (Bid Manager)",
    DV360_REPORT_HOST: "DV360 metrics report download (signed link)",
    META_HOST: "Meta Graph API",
    TIKTOK_HOST: "TikTok API and sign-in exchange",
}

FEED = "feed"
#: Per-client scopes: the hosts each client may reach (each a subset of PLATFORM_HOSTS).
SCOPES: dict[str, frozenset[str]] = {
    "meta": frozenset({META_HOST}),
    "dv360": frozenset({DV360_HOST, BID_MANAGER_HOST, GOOGLE_OAUTH_HOST, DV360_REPORT_HOST}),
    "dv360_report": frozenset({DV360_REPORT_HOST}),
    "tiktok": frozenset({TIKTOK_HOST}),
    "google_oauth": frozenset({GOOGLE_OAUTH_HOST}),
    # Not made through the factory (gRPC + google-auth inside the google-ads library);
    # listed so the allowlist and the backstop know them.
    "google_ads": frozenset({GOOGLE_ADS_HOST, GOOGLE_OAUTH_HOST}),
}

_LOOPBACK_NAMES = frozenset({"localhost"})
_HTTPS_PORT = 443


def _is_loopback(host: str) -> bool:
    host = host.strip("[]").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class EgressRefusedError(ConnectorError):
    """A request the allowlist refused before any socket. Not an httpx error, so no caller
    treats it as a transient network failure."""

    def __init__(self, method: str, host: str, path: str, reason: str) -> None:
        super().__init__(ConnectorErrorCode.EGRESS_REFUSED, f"egress refused: {reason}")
        self.method = method
        self.host = host
        self.path = path
        self.reason = reason


@dataclass(frozen=True)
class EgressPolicy:
    """The allowlist for one feed URL (built once from the settings)."""

    feed_url: str
    feed_scheme: str
    feed_host: str
    feed_port: int
    #: The feed URL is loopback http: loopback on any port is allowed as well.
    loopback_dev: bool
    #: The feed URL itself may be used (https, or loopback http).
    feed_allowed: bool

    @classmethod
    def from_feed_url(cls, feed_url: str) -> EgressPolicy:
        return _policy_for(feed_url.strip())

    def refusal(self, url: str, scope: str) -> str | None:
        """Why ``url`` may not be requested by a client of ``scope``, or None if it may."""
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return "not a valid URL"
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        if scheme not in ("https", "http", "wss", "ws") or not host:
            return "not an http(s) URL"
        if parts.username or parts.password:
            return "a URL with user info is not allowed"
        if self.loopback_dev and _is_loopback(host):
            return None
        secure = scheme in ("https", "wss")
        if scope == FEED:
            if not self.feed_allowed:
                return ("the feed URL must be https (http is accepted only for a loopback "
                        "test feed)")
            if not secure:
                return f"{scheme}:// is not allowed (https only)"
            if host != self.feed_host:
                return f"{host} is not on the allowlist (not the configured feed host)"
            if (port or _HTTPS_PORT) != self.feed_port:
                return f"port {port} is not the configured feed port"
            return None
        hosts = SCOPES.get(scope)
        if hosts is None:
            return f"unknown egress scope {scope!r}"
        if scheme != "https":
            return f"{scheme}:// is not allowed (https only)"
        if host not in hosts:
            if host in PLATFORM_HOSTS:
                return f"{host} is not allowed for the {scope} client"
            return f"{host} is not on the allowlist"
        if port not in (None, _HTTPS_PORT):
            return f"port {port} is not allowed (443 only)"
        return None


@lru_cache(maxsize=32)
def _policy_for(feed_url: str) -> EgressPolicy:
    try:
        parts = urlsplit(feed_url)
        port = parts.port
    except ValueError:
        parts, port = None, None
    if parts is None or not parts.hostname or parts.scheme.lower() not in ("https", "http"):
        return EgressPolicy(feed_url, "", "", 0, loopback_dev=False, feed_allowed=False)
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    loopback_http = scheme == "http" and _is_loopback(host)
    return EgressPolicy(
        feed_url=feed_url, feed_scheme=scheme, feed_host=host,
        feed_port=port or (_HTTPS_PORT if scheme == "https" else 80),
        loopback_dev=loopback_http,
        feed_allowed=scheme == "https" or loopback_http,
    )


_configured: EgressPolicy | None = None


def configure(feed_url: str) -> EgressPolicy:
    """Fix the process policy from the settings' feed URL (main / AgentController)."""
    global _configured
    _configured = EgressPolicy.from_feed_url(feed_url)
    return _configured


def reset() -> None:
    """Forget the configured policy (tests)."""
    global _configured
    _configured = None


def active_policy() -> EgressPolicy:
    """The configured policy, else the one for ``OBSIDIO_FEED_URL`` (or the default)."""
    if _configured is not None:
        return _configured
    return EgressPolicy.from_feed_url(os.environ.get("OBSIDIO_FEED_URL") or DEFAULT_FEED_URL)


# --- checks -------------------------------------------------------------------------------

def check(url: Any, scope: str, *, method: str = "GET", platform: str | None = None) -> None:
    """Raise :class:`EgressRefusedError` (logged + recorded) unless ``url`` is allowed for
    ``scope``."""
    text = str(url)
    reason = active_policy().refusal(text, scope)
    if reason is None:
        return
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "?").lower()
        path = path_template(parts.path or "/")
    except ValueError:
        host, path = "?", "/"
    method = method.upper()
    logger.warning("egress refused: %s %s%s (%s)", method, host, path, reason)
    record_refused(method, host, path, platform)
    raise EgressRefusedError(method, host, path, reason)


def check_followed(url: str, scope: str, *, platform: str | None = None) -> None:
    """Check a URL taken from a platform response (paging link, report link) before it is
    requested. Raises :class:`EgressRefusedError`; the request is never built."""
    check(url, scope, method="GET", platform=platform)


# --- the factory --------------------------------------------------------------------------

_client_class: type | None = None


def _egress_client_class() -> type:
    global _client_class
    if _client_class is not None:
        return _client_class
    import httpx

    class EgressAsyncClient(httpx.AsyncClient):
        """An ``httpx.AsyncClient`` whose every request (and redirect hop) is checked."""

        def __init__(self, scope: str, *, platform: str | None = None, **kwargs: Any) -> None:
            if scope != FEED and scope not in SCOPES:
                raise ValueError(f"unknown egress scope {scope!r}")
            self._egress_scope = scope
            self._egress_platform = platform
            super().__init__(**kwargs)
            self.event_hooks = self._event_hooks  # puts the guard first

        @property
        def egress_scope(self) -> str:
            return self._egress_scope

        @property
        def event_hooks(self) -> dict[str, list]:
            return httpx.AsyncClient.event_hooks.fget(self)

        @event_hooks.setter
        def event_hooks(self, hooks: Mapping[str, list]) -> None:
            guard = self._egress_guard
            request = [h for h in hooks.get("request", []) if h != guard]
            httpx.AsyncClient.event_hooks.fset(
                self, {"request": [guard, *request],
                       "response": list(hooks.get("response", []))})

        async def _egress_guard(self, request: httpx.Request) -> None:
            check(request.url, self._egress_scope, method=request.method,
                  platform=self._egress_platform)

        async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            check(request.url, self._egress_scope, method=request.method,
                  platform=self._egress_platform)
            return await super().send(request, **kwargs)

    _client_class = EgressAsyncClient
    return _client_class


def client(scope: str, *, platform: str | None = None, **kwargs: Any) -> httpx.AsyncClient:
    """The only way ``agent/`` makes an httpx client. ``kwargs`` go to
    ``httpx.AsyncClient`` unchanged (``transport=`` is a test seam: it also turns off
    environment proxies, as in httpx)."""
    return _egress_client_class()(scope, platform=platform, **kwargs)


def ws_connect(url: str, **kwargs: Any) -> Any:
    """``websockets.connect`` for the feed stream, after the feed check (env / system proxy
    support unchanged: websockets' ``proxy=True`` default)."""
    check(url, FEED, method="GET")
    import websockets

    return websockets.connect(url, **kwargs)


# --- what is allowed (display, startup line, backstop) ------------------------------------

@dataclass(frozen=True)
class AllowEntry:
    host: str
    source: str  # built-in | feed URL | proxy | loopback
    purpose: str

    def as_dict(self) -> dict[str, str]:
        return {"host": self.host, "source": self.source, "purpose": self.purpose}


def proxy_hosts(proxies: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Host names of the configured proxies (env + system settings, as httpx and websockets
    read them)."""
    if proxies is None:
        from urllib.request import getproxies

        proxies = getproxies()
    out: list[str] = []
    for key, value in proxies.items():
        if key.lower() == "no" or not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if "://" not in value:
            value = "http://" + value
        try:
            host = (urlsplit(value).hostname or "").lower()
        except ValueError:
            continue
        if host and host not in out:
            out.append(host)
    return tuple(out)


def allowlist(policy: EgressPolicy | None = None, *,
              proxies: Mapping[str, str] | None = None) -> list[AllowEntry]:
    policy = policy or active_policy()
    entries: list[AllowEntry] = []
    if policy.feed_host:
        entries.append(AllowEntry(
            policy.feed_host, "feed URL",
            "Obsidio feed" if policy.feed_allowed
            else "Obsidio feed: REFUSED, the feed URL must be https"))
    if policy.loopback_dev:
        entries.append(AllowEntry("127.0.0.1, ::1, localhost (any port)", "loopback",
                                  "local test feed mode (the feed URL is loopback http)"))
    entries.extend(AllowEntry(h, "built-in", p) for h, p in PLATFORM_HOSTS.items())
    entries.extend(AllowEntry(h, "proxy", "your proxy (HTTPS_PROXY / system settings)")
                   for h in proxy_hosts(proxies))
    return entries


# --- DNS backstop -------------------------------------------------------------------------

#: Seconds between two activity rows for the same refused name (the WARNING is per lookup).
BACKSTOP_ROW_INTERVAL_S = 60.0

_backstop_lock = threading.Lock()
_backstop_real: Callable[..., Any] | None = None
_backstop_names: frozenset[str] = frozenset()
_backstop_last_row: dict[str, float] = {}


def backstop_names(policy: EgressPolicy | None = None, *, bind: str | None = None,
                   proxies: Mapping[str, str] | None = None) -> frozenset[str]:
    policy = policy or active_policy()
    names = set(PLATFORM_HOSTS)
    if policy.feed_host and policy.feed_allowed:
        names.add(policy.feed_host)
    names.update(proxy_hosts(proxies))
    if bind:
        names.add(bind.strip().strip("[]").lower())
    return frozenset(names)


def _name_allowed(name: str, names: Iterable[str]) -> bool:
    n = name.strip().strip("[]").rstrip(".").lower()
    if not n or n in names:  # "" = any address (a bind)
        return True
    if n in _LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(n)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _record_backstop(name: str) -> None:
    from agent.activity import calls

    now = time.monotonic()
    with _backstop_lock:
        last = _backstop_last_row.get(name)
        if last is not None and now - last < BACKSTOP_ROW_INTERVAL_S:
            return
        _backstop_last_row[name] = now
    recorder = calls._default_recorder
    if recorder is None:
        return
    try:
        recorder.queue(recorder.make(
            "runtime", "egress_backstop_refused", actor="engine",
            summary=f"DNS lookup of {name} refused: not on the egress allowlist",
            http_host=name, result="refused"))
    except Exception:  # noqa: BLE001 - the refusal itself must never fail differently
        logger.exception("could not record the DNS backstop refusal")


def _backstop_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    real = _backstop_real
    assert real is not None
    if host is not None:
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
        if not _name_allowed(name, _backstop_names):
            logger.warning("egress backstop: DNS lookup of %s refused (not on the allowlist)",
                           name)
            _record_backstop(name)
            raise socket.gaierror(socket.EAI_NONAME,
                                  f"egress backstop: {name} is not on the allowlist")
    return real(host, *args, **kwargs)


def install_dns_backstop(policy: EgressPolicy | None = None, *, bind: str | None = None,
                         proxies: Mapping[str, str] | None = None) -> frozenset[str]:
    """Wrap ``socket.getaddrinfo`` (process-wide; idempotent). Returns the allowed names."""
    global _backstop_real, _backstop_names
    names = backstop_names(policy, bind=bind, proxies=proxies)
    with _backstop_lock:
        _backstop_names = names
        if _backstop_real is None:
            _backstop_real = socket.getaddrinfo
            socket.getaddrinfo = _backstop_getaddrinfo  # type: ignore[assignment]
    return names


def uninstall_dns_backstop() -> None:
    global _backstop_real
    with _backstop_lock:
        if _backstop_real is not None:
            socket.getaddrinfo = _backstop_real  # type: ignore[assignment]
            _backstop_real = None
        _backstop_last_row.clear()


def backstop_installed() -> bool:
    return _backstop_real is not None


__all__ = [
    "AllowEntry", "BID_MANAGER_HOST", "DV360_HOST", "DV360_REPORT_HOST", "EgressPolicy",
    "EgressRefusedError", "FEED", "GOOGLE_ADS_HOST", "GOOGLE_OAUTH_HOST", "META_HOST",
    "PLATFORM_HOSTS", "SCOPES", "TIKTOK_HOST", "active_policy", "allowlist",
    "backstop_installed", "backstop_names", "check", "check_followed", "client", "configure",
    "install_dns_backstop", "proxy_hosts", "reset", "uninstall_dns_backstop", "ws_connect",
]
