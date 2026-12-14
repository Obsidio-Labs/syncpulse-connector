"""Security controls of the local UI.

Everything here is self-contained policy that :mod:`agent.ui.server` wires in:

- :class:`RequestPolicy`: the **Host allowlist** (DNS-rebinding defence), the **Origin check**
  on unsafe methods, whether a request is on the https public URL (Secure ``__Host-``
  cookies + HSTS), and the **proxy trust** for the client address and the IAP user label.
  The IAP label (``X-Goog-Authenticated-User-Email``) is read only from a TCP peer in
  ``OBSIDIO_UI_TRUSTED_PROXIES`` and is a display/audit label only: no authorisation decision
  ever depends on it. The app password is the lock.
- :class:`LoginThrottle`: per-client exponential delay after repeated failures, a global
  15-minute cool-down after 20 failures, never a permanent lockout, at most two concurrent
  scrypt checks. Failures are counted for the dashboard and logged.
- :class:`SetupToken`: the one-time first-admin setup token, stored in the store
  directory, deleted on use.
- :data:`CONTENT_SECURITY_POLICY` and the other response headers.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import secrets
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from agent.config import AgentSettings

logger = logging.getLogger(__name__)

#: No inline script or style anywhere: scripts and styles come from /static only.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'"
)
#: Sent only on the https public URL.
HSTS = "max-age=31536000"
#: Same-origin requests keep their Origin/Referer (no-referrer made browsers send
#: ``Origin: null`` on same-origin POSTs); nothing leaks to other sites.
REFERRER_POLICY = "same-origin"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: The header Google IAP sets (``accounts.google.com:user@example.com``).
IAP_EMAIL_HEADER = "x-goog-authenticated-user-email"

_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_WILDCARD_BINDS = frozenset({"0.0.0.0", "::", ""})

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _split_host(value: str) -> tuple[str, int | None] | None:
    """``host[:port]`` / ``[v6][:port]`` → (lowercase host without brackets, port)."""
    value = value.strip().lower()
    if not value or any(c in value for c in "/@ \t"):
        return None
    try:
        parts = urlsplit("//" + value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    return host, port


def _ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None


class RequestPolicy:
    """Host/Origin/proxy rules derived from the settings (immutable for the process)."""

    def __init__(self, settings: AgentSettings) -> None:
        self._port = settings.ui_port
        bind = settings.ui_bind.strip().strip("[]").lower()
        self._bind = None if bind in _WILDCARD_BINDS else bind
        self._trusted: tuple[Network, ...] = settings.ui_trusted_networks
        self.public_url = settings.ui_public_url
        self.public_https = settings.ui_public_https
        self._public: tuple[str, int] | None = None
        if self.public_url:
            p = urlsplit(self.public_url)
            default = 443 if p.scheme == "https" else 80
            self._public = ((p.hostname or "").lower(), p.port or default)
        self._public_origin = self.public_url.rstrip("/").lower() if self.public_url else None
        self._extra_hosts: tuple[str, ...] = settings.ui_allowed_host_patterns

    # --- Host allowlist (DNS rebinding) ---------------------------------------------------

    def host_allowed(self, host_header: str | None) -> bool:
        """Loopback names on any port (local use, SSH/IAP tunnels on another local port), the
        bind address on the UI port, and the public URL's host. Anything else (a rebound
        attacker domain, a raw public IP) is refused."""
        split = _split_host(host_header or "")
        if split is None:
            return False
        host, port = split
        if host in _LOOPBACK_NAMES:
            return True
        if self._bind is not None and host == self._bind and (port or 80) == self._port:
            return True
        if self._public is not None:
            pub_host, pub_port = self._public
            default = 443 if self.public_https else 80
            if host == pub_host and (port or default) == pub_port:
                return True
        return self._extra_host(host)

    def _extra_host(self, host: str) -> bool:
        """OBSIDIO_UI_ALLOWED_HOSTS: exact names, or ``*.domain`` for a
        strict subdomain of ``domain``."""
        for pattern in self._extra_hosts:
            if pattern.startswith("*."):
                if host.endswith(pattern[1:]) and len(host) > len(pattern) - 1:
                    return True
            elif host == pattern:
                return True
        return False

    def is_public_host(self, host_header: str | None) -> bool:
        if self._public is None:
            return False
        split = _split_host(host_header or "")
        if split is None:
            return False
        default = 443 if self.public_https else 80
        return split[0] == self._public[0] and (split[1] or default) == self._public[1]

    def secure_request(self, host_header: str | None) -> bool:
        """Secure/__Host- cookies and HSTS only on the https public URL; loopback http
        (local use, tunnels) keeps plain cookies."""
        return self.public_https and self.is_public_host(host_header)

    # --- Origin check (CSRF) ----------------------------------------------------------

    def origin_allowed(self, origin: str, host_header: str | None) -> bool:
        """``origin`` must be the origin the browser is on: same host[:port] as the (already
        allowlisted) Host header, or the configured public URL. ``null`` is refused.

        A rewriting front end such as the Cloud Shell Web preview delivers a
        **loopback** Host (``127.0.0.1:8080``) while the browser's Origin stays
        ``https://8080-cs-….cloudshell.dev``. Such an Origin is accepted only when it is
        https, its host matches ``OBSIDIO_UI_ALLOWED_HOSTS``, and the Host is a loopback name.
        The CSRF token is still required on every POST (the Origin check is the second line).
        """
        origin = origin.strip().lower().rstrip("/")
        if not origin or origin == "null":
            return False
        if self._public_origin is not None and origin == self._public_origin:
            return True
        try:
            parts = urlsplit(origin)
            _ = parts.port  # raises ValueError on a malformed port
        except ValueError:
            return False
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return False
        if parts.path or parts.query or parts.fragment or parts.username:
            return False
        if parts.netloc == (host_header or "").strip().lower():
            return True
        return (parts.scheme == "https" and bool(parts.hostname)
                and self._extra_host(parts.hostname) and self._loopback_host(host_header))

    @staticmethod
    def _loopback_host(host_header: str | None) -> bool:
        split = _split_host(host_header or "")
        return split is not None and split[0] in _LOOPBACK_NAMES

    def unsafe_request_origin_ok(self, headers, host_header: str | None) -> tuple[bool, str]:
        """For a POST: (ok, reason). Browsers always send ``Origin`` on a cross-site POST;
        when it is absent the ``Referer`` origin is checked instead; when both are absent
        (non-browser clients) the CSRF token alone decides."""
        origin = headers.get("origin")
        if origin is not None:
            if self.origin_allowed(origin, host_header):
                return True, ""
            return False, f"Origin {origin!r} is not this site"
        referer = headers.get("referer")
        if referer:
            try:
                p = urlsplit(referer)
                ref_origin = f"{p.scheme}://{p.netloc}"
            except ValueError:
                return False, "malformed Referer"
            if self.origin_allowed(ref_origin, host_header):
                return True, ""
            return False, "Referer is not this site"
        return True, ""

    # --- proxy trust ------------------------------------------------------------

    def _peer_trusted(self, peer: str | None) -> bool:
        ip = _ip(peer)
        return ip is not None and any(ip in net for net in self._trusted)

    def client_ip(self, peer: str | None, headers) -> str:
        """The client address: the TCP peer, unless the peer is a trusted proxy, in which
        case the right-most X-Forwarded-For entry that is not itself a trusted proxy."""
        peer = peer or "unknown"
        if not self._trusted or not self._peer_trusted(peer):
            return peer
        chain = [h.strip() for h in (headers.get("x-forwarded-for") or "").split(",")
                 if h.strip()]
        for hop in reversed(chain):
            if _ip(hop) is None:
                break
            if not self._peer_trusted(hop):
                return hop
        return peer

    def iap_user(self, peer: str | None, headers) -> str | None:
        """The IAP user email, as a display/audit LABEL only, and only when the TCP peer
        is a trusted proxy. Never used for any authorisation decision."""
        if not self._trusted or not self._peer_trusted(peer):
            return None
        raw = (headers.get(IAP_EMAIL_HEADER) or "").strip()
        if not raw:
            return None
        label = raw.split(":", 1)[1] if raw.startswith("accounts.google.com:") else raw
        return label[:254] or None


# --- login throttling ----------------------------------------------------------------


@dataclass
class _ClientRecord:
    failures: int = 0
    last_failure: datetime | None = None


@dataclass
class ThrottleStats:
    """What the dashboard shows about failed admin logins."""

    failures_24h: int
    last_at: datetime | None
    last_client: str | None
    last_iap_user: str | None
    cooldown_until: datetime | None


@dataclass
class LoginThrottle:
    """Per-client exponential delay + a global cool-down. No permanent lockout.

    - per client: the first ``free_failures`` failures cost nothing; after that each attempt
      must wait ``2 ** (failures - free_failures)`` s since the last failure, capped at
      ``max_delay`` (15 min). A success clears the client's record; a record with no failure
      for ``forget_after`` is dropped.
    - global: ``global_limit`` failures within ``global_window`` start a cool-down of
      ``global_cooldown`` during which every attempt is refused without checking the
      password. Then the count starts again.
    - at most ``max_concurrent`` password checks (scrypt, ~32 MiB each) run at once, in a
      worker thread; more are refused at once (a CPU/memory DoS guard).
    """

    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    free_failures: int = 5
    max_delay: timedelta = timedelta(minutes=15)
    global_limit: int = 20
    global_window: timedelta = timedelta(minutes=15)
    global_cooldown: timedelta = timedelta(minutes=15)
    forget_after: timedelta = timedelta(hours=24)
    max_concurrent: int = 2
    max_clients: int = 10_000

    def __post_init__(self) -> None:
        self._clients: dict[str, _ClientRecord] = {}
        self._recent: deque[datetime] = deque()
        self._history: deque[datetime] = deque()  # for the 24 h dashboard count
        self._cooldown_until: datetime | None = None
        self._last: tuple[datetime, str, str | None] | None = None
        self._checks = asyncio.Semaphore(self.max_concurrent)
        self._running = 0

    def retry_after(self, client: str) -> float | None:
        """Seconds the client must still wait, or None if an attempt is allowed now."""
        now = self.now()
        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                return (self._cooldown_until - now).total_seconds()
            self._cooldown_until = None
        rec = self._clients.get(client)
        if rec is None or rec.last_failure is None:
            return None
        if now - rec.last_failure > self.forget_after:
            self._clients.pop(client, None)
            return None
        if rec.failures < self.free_failures:
            return None
        delay = min(timedelta(seconds=2 ** (rec.failures - self.free_failures)), self.max_delay)
        wait = (rec.last_failure + delay - now).total_seconds()
        return wait if wait > 0 else None

    def failure(self, client: str, *, iap_user: str | None = None) -> None:
        now = self.now()
        rec = self._clients.get(client)
        if rec is None:
            if len(self._clients) >= self.max_clients:
                oldest = min(self._clients, key=lambda k: self._clients[k].last_failure or now)
                self._clients.pop(oldest, None)
            rec = self._clients[client] = _ClientRecord()
        rec.failures += 1
        rec.last_failure = now
        self._last = (now, client, iap_user)
        self._history.append(now)
        self._recent.append(now)
        while self._recent and now - self._recent[0] > self.global_window:
            self._recent.popleft()
        if len(self._recent) >= self.global_limit:
            self._cooldown_until = now + self.global_cooldown
            self._recent.clear()
            logger.warning(
                "%d failed admin logins within %d min: every login is refused for %d min "
                "(no permanent lockout)", self.global_limit,
                int(self.global_window.total_seconds() // 60),
                int(self.global_cooldown.total_seconds() // 60),
            )

    def success(self, client: str) -> None:
        self._clients.pop(client, None)

    async def check(self, verify: Callable[[], bool]) -> bool | None:
        """Run the (blocking) password check in a worker thread, at most
        ``max_concurrent`` at once. None = refused because the checks are busy."""
        if self._running >= self.max_concurrent:
            return None
        self._running += 1
        try:
            async with self._checks:
                return await asyncio.to_thread(verify)
        finally:
            self._running -= 1

    def stats(self) -> ThrottleStats:
        now = self.now()
        while self._history and now - self._history[0] > timedelta(hours=24):
            self._history.popleft()
        cooldown = self._cooldown_until if (self._cooldown_until and
                                            now < self._cooldown_until) else None
        last = self._last if self._history else None
        return ThrottleStats(
            failures_24h=len(self._history),
            last_at=last[0] if last else None,
            last_client=last[1] if last else None,
            last_iap_user=last[2] if last else None,
            cooldown_until=cooldown,
        )


# --- one-time setup token -------------------------------------------------------

SETUP_TOKEN_FILENAME = "setup_token"
SETUP_TOKEN_PREFIX = "obs_setup_"


class SetupToken:
    """The first-admin setup token: ``<store_dir>/setup_token``, single use.

    Generated (and printed in the log once) on the first start with no admin password when
    it is required (see ``AgentSettings.ui_setup_token_required``); a token file written
    beforehand (e.g. by the GCP install template, shown there as a sensitive output) is used
    as is and never printed. Deleted when the admin password is set. Any token file present is
    enforced, even on loopback."""

    def __init__(self, store_dir: str | Path) -> None:
        self.path = Path(store_dir) / SETUP_TOKEN_FILENAME

    def exists(self) -> bool:
        return self.path.is_file()

    def _read(self) -> str | None:
        try:
            value = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    def ensure(self) -> str | None:
        """Make sure a token exists. Returns the NEW token if one was generated now (the
        caller prints it once), else None."""
        if self._read() is not None:
            return None
        token = SETUP_TOKEN_PREFIX + secrets.token_hex(16)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover - platform dependent
            pass
        os.replace(tmp, self.path)
        return token

    def matches(self, candidate: str) -> bool:
        expected = self._read()
        if expected is None or not candidate:
            return False
        return hmac.compare_digest(candidate.strip().encode(), expected.encode())

    def consume(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def log_setup_token(token: str, settings: AgentSettings, path: Path) -> None:
    """Print a newly generated setup token once, with plain instructions."""
    logger.warning(
        "\n================ SETUP TOKEN (needed once, to set the admin password) "
        "================\n"
        "  %s\n"
        "  Open the connector's page and enter this token together with the new admin "
        "password.\n"
        "  It works once and is deleted when the password is set. It is also saved in:\n"
        "    %s\n"
        "  (Docker: docker compose exec syncpulse-connector cat /data/store/%s)\n"
        "  Asked for because the UI is reachable beyond this machine (bind %s%s).\n"
        "=============================================================================",
        token, path, SETUP_TOKEN_FILENAME, settings.ui_bind,
        ", behind a proxy" if settings.ui_proxy_mode else "",
    )


__all__ = [
    "CONTENT_SECURITY_POLICY",
    "HSTS",
    "REFERRER_POLICY",
    "SAFE_METHODS",
    "IAP_EMAIL_HEADER",
    "RequestPolicy",
    "LoginThrottle",
    "ThrottleStats",
    "SetupToken",
    "SETUP_TOKEN_FILENAME",
    "log_setup_token",
]
