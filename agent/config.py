"""Runtime configuration loading.

Reads agent settings from environment variables and an optional `.env` file in the working
directory. Everything here is **local-only** configuration: the feed can never change any of
it (protocol §10 item 3).

- ``OBSIDIO_FEED_URL`` is the feed's https base URL. The agent derives the feed's WebSocket
  (``wss://…/v3/stream``) and REST (``https://…/v3/…``) endpoints from it.
- ``OBSIDIO_MAX_WINDOW_MINUTES`` is the local maximum window length (§8.1): default 60.
- ``OBSIDIO_DRY_RUN`` defaults to **true** (§8.9), and the connector ships with that default.
  Going live is an env change made together with Obsidio; there is no UI switch.

The feed API key (``obs_feed_…``) normally lives only in the encrypted store (put there by
the setup UI). ``OBSIDIO_FEED_API_KEY`` exists for headless deployments; when set it wins over
the stored key, so it must not be left in a `.env` by accident (it would silently
override every key pasted in the UI).

The encrypted local store takes no operator passphrase: its key is derived from an
auto-generated machine-local keyfile (``agent/storage/encrypted_store.py``).
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from agent import __version__

#: Protocol-v3 path prefix and the WebSocket stream path (§2).
FEED_PATH_PREFIX = "/v3"
FEED_STREAM_PATH = "/v3/stream"

#: Default and bounds of the local maximum window length, in minutes (§8.1).
DEFAULT_MAX_WINDOW_MINUTES = 60
MAX_WINDOW_MINUTES_CEILING = 24 * 60

#: The production feed (the only non-platform host on the egress allowlist).
DEFAULT_FEED_URL = "https://feed.obsidiolabs.com"


class AgentSettings(BaseSettings):
    """Process-level configuration loaded once at startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    feed_url: str = Field(
        default=DEFAULT_FEED_URL,
        alias="OBSIDIO_FEED_URL",
        description=(
            "Base URL of the Obsidio detection feed: https://host[:port]. The WebSocket URL "
            "(wss + /v3/stream) and REST paths (/v3/…) are derived from it, and its host is "
            "the only non-platform host on the egress allowlist. http:// is "
            "accepted only for a loopback test feed (127.0.0.1, ::1, localhost); any other "
            "http:// URL is refused by the allowlist: the feed client stops with an alert "
            "while the closer keeps restoring."
        ),
    )
    feed_api_key: SecretStr | None = Field(
        default=None,
        alias="OBSIDIO_FEED_API_KEY",
        description=(
            "Feed bearer key (`obs_feed_…`, protocol §3). Optional: the setup UI stores it "
            "in the encrypted store (`config:feed_api_key`). An env/.env value, when present, "
            "takes precedence over the stored one."
        ),
    )
    max_window_minutes: int = Field(
        default=DEFAULT_MAX_WINDOW_MINUTES,
        alias="OBSIDIO_MAX_WINDOW_MINUTES",
        gt=0,
        le=MAX_WINDOW_MINUTES_CEILING,
        description=(
            "Local maximum window length (§8.1). For every window_open/window_extend, "
            "an `ends_at − detected_at` above this is clamped to it and logged. Local only: "
            "the feed can never change it."
        ),
    )
    agent_version: str = Field(
        default=__version__,
        alias="AGENT_VERSION",
        description="Reported in the agent heartbeat (§7.2).",
    )
    store_dir: str = Field(
        default="config/store",
        alias="OBSIDIO_STORE_DIR",
        description=(
            "Directory for the encrypted store (.keyfile, .salt, per-key .enc files) and the "
            "local engine database (connector.db)."
        ),
    )
    dry_run: bool = Field(
        default=True,
        alias="OBSIDIO_DRY_RUN",
        description=(
            "When true (the development default), connectors run the full read and "
            "decision path but make no mutating call, logging `DRY RUN: would …` and "
            "returning success."
        ),
    )
    log_level: str = Field(
        default="INFO",
        alias="LOG_LEVEL",
    )
    # --- the VM's operating system (Google Cloud install; display only) --------------------
    # Written by deploy/gcp/install.sh / update.sh into the VM's start-up file. Plain strings,
    # parsed leniently by agent/host_os.py: a malformed value must never stop the connector.
    host_os_image: str | None = Field(
        default=None,
        alias="OBSIDIO_HOST_OS_IMAGE",
        description="The VM's boot image (e.g. cos-stable-…). Display only; unset off GCP.",
    )
    host_os_image_date: str | None = Field(
        default=None,
        alias="OBSIDIO_HOST_OS_IMAGE_DATE",
        description="When Google published that boot image (YYYY-MM-DD). Display only.",
    )
    host_os_checked_date: str | None = Field(
        default=None,
        alias="OBSIDIO_HOST_OS_CHECKED_DATE",
        description=(
            "When update.sh last refreshed the boot image or found it current (YYYY-MM-DD). "
            "The dashboard asks for update.sh --os-only when this is more than 30 days old."
        ),
    )
    rate_definitions: str = Field(
        default="exact",
        alias="OBSIDIO_RATE_DEFINITIONS",
        description=(
            "View / engagement rate definitions for local reports: `exact` (the "
            "default, as production SyncPulse) or `legacy` (the backend's old formulas, for "
            "comparison only). See agent/metrics/exact_rates.py."
        ),
    )

    egress_dns_backstop: bool = Field(
        default=True,
        alias="OBSIDIO_EGRESS_DNS_BACKSTOP",
        description=(
            "The DNS backstop of the egress allowlist: refuse a DNS "
            "lookup of any name outside the allowlist, the proxy hosts, loopback and the UI "
            "bind address. Set false ONLY if it conflicts with your proxy set-up: this turns "
            "off the backstop alone; the allowlist on every request always applies."
        ),
    )

    # --- local setup/monitoring UI ------------------------------------------------------
    ui_enabled: bool = Field(
        default=True,
        alias="OBSIDIO_UI_ENABLED",
        description=(
            "Serve the local browser setup/monitoring UI. Set false for a headless, "
            "pre-configured deployment (an incomplete config is then fatal)."
        ),
    )
    ui_port: int = Field(
        default=8181,
        alias="OBSIDIO_UI_PORT",
        gt=0,
        lt=65536,
        description="Port the local UI binds to (default 8181).",
    )
    ui_bind: str = Field(
        default="127.0.0.1",
        alias="OBSIDIO_UI_BIND",
        description=(
            "Address the local UI binds to. Defaults to 127.0.0.1 (loopback only). The UI has "
            "no transport TLS of its own, so only widen this behind a trusted reverse proxy."
        ),
    )
    ui_session_hours: float = Field(
        default=2.0,
        alias="OBSIDIO_UI_SESSION_HOURS",
        gt=0,
        description=(
            "Idle timeout for a UI login session, in hours (default 2). Every session "
            "also ends 12 h after login, whatever this says, and the "
            "dashboard's 5-second polls never count as activity."
        ),
    )
    ui_public_url: str | None = Field(
        default=None,
        alias="OBSIDIO_UI_PUBLIC_URL",
        description=(
            "The URL operators open in their browser when the UI is reached through a reverse "
            "proxy (e.g. the Cloud Run IAP proxy): https://host[:port]. Its host is added "
            "to the Host allowlist and its origin to the Origin check; with https, cookies are "
            "Secure (__Host- prefix) and HSTS is sent. Unset = loopback use only."
        ),
    )
    ui_trusted_proxies: str = Field(
        default="",
        alias="OBSIDIO_UI_TRUSTED_PROXIES",
        description=(
            "Comma-separated IP ranges (CIDR) of the reverse proxy in front of the UI, e.g. the "
            "Cloud Run proxy's internal source range. Only a request whose TCP peer is in "
            "these ranges may set the client IP (X-Forwarded-For) or the IAP user label "
            "(X-Goog-Authenticated-User-Email). The IAP label is display/audit only, never "
            "authorisation. Empty = no proxy is trusted."
        ),
    )
    ui_allowed_hosts: str = Field(
        default="",
        alias="OBSIDIO_UI_ALLOWED_HOSTS",
        description=(
            "Comma-separated extra host names for a front end the UI is reached through, on "
            "any port: an exact name, or '*.' + a domain of at least two labels (e.g. "
            "'*.cloudshell.dev' for the Cloud Shell Web preview fallback). "
            "A matching Host is allowed (DNS-rebinding allowlist), and a matching https "
            "Origin is accepted on a POST whose Host is a loopback name (the Web preview "
            "rewrites the Host to 127.0.0.1:8080); the CSRF token is still required. Names "
            "only: no scheme, port, path or IP address. Grants no proxy trust and no Secure "
            "cookies. Empty = none."
        ),
    )

    @field_validator("rate_definitions")
    @classmethod
    def _check_rate_definitions(cls, value: str) -> str:
        from agent.metrics.exact_rates import resolve_mode

        return resolve_mode(value)

    @field_validator("ui_public_url")
    @classmethod
    def _check_public_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        parts = urlsplit(value.strip())
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("OBSIDIO_UI_PUBLIC_URL must be an http(s)://host URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("OBSIDIO_UI_PUBLIC_URL must not carry a query, fragment or userinfo")
        if parts.path not in ("", "/"):
            raise ValueError("OBSIDIO_UI_PUBLIC_URL must be the site root (no path)")
        return f"{parts.scheme}://{parts.netloc.lower()}"

    @field_validator("ui_trusted_proxies")
    @classmethod
    def _check_trusted_proxies(cls, value: str) -> str:
        for item in _split_csv(value):
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"OBSIDIO_UI_TRUSTED_PROXIES: {item!r} is not an IP range (CIDR)") from exc
        return value

    @field_validator("ui_allowed_hosts")
    @classmethod
    def _check_allowed_hosts(cls, value: str) -> str:
        for item in _split_csv(value):
            _allowed_host_pattern(item)  # raises ValueError with the reason
        return value

    @property
    def ui_allowed_host_patterns(self) -> tuple[str, ...]:
        """Lower-case names; a leading ``*.`` means "any subdomain of" (not the domain)."""
        return tuple(_allowed_host_pattern(i) for i in _split_csv(self.ui_allowed_hosts))

    @property
    def ui_trusted_networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        return tuple(ipaddress.ip_network(i, strict=False)
                     for i in _split_csv(self.ui_trusted_proxies))

    @property
    def ui_public_https(self) -> bool:
        return bool(self.ui_public_url and self.ui_public_url.startswith("https://"))

    @property
    def ui_bind_is_loopback(self) -> bool:
        bind = self.ui_bind.strip().strip("[]").lower()
        if bind == "localhost":
            return True
        try:
            return ipaddress.ip_address(bind).is_loopback
        except ValueError:
            return False

    @property
    def ui_proxy_mode(self) -> bool:
        """The UI is reached through a reverse proxy (IAP mode): trusted proxy ranges are
        configured, or the public URL names a host other than loopback."""
        if self.ui_trusted_networks:
            return True
        if self.ui_public_url:
            host = (urlsplit(self.ui_public_url).hostname or "").lower()
            if host == "localhost":
                return False
            try:
                return not ipaddress.ip_address(host).is_loopback
            except ValueError:
                return True
        return False

    @property
    def ui_setup_token_required(self) -> bool:
        """The first-admin setup needs the one-time setup token whenever the UI bind is
        not loopback or the UI is behind a proxy. Plain loopback keeps first-come, protected
        by the Host/Origin checks."""
        return not self.ui_bind_is_loopback or self.ui_proxy_mode

    @field_validator("feed_url")
    @classmethod
    def _check_feed_url(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError("OBSIDIO_FEED_URL must be an http(s)://host URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("OBSIDIO_FEED_URL must not carry a query, fragment or userinfo")
        return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"

    @property
    def feed_http_base(self) -> str:
        """`feed_url` without a trailing slash; REST paths are `{base}/v3/…`."""
        return self.feed_url

    @property
    def feed_ws_url(self) -> str:
        """The WebSocket stream URL: https→wss / http→ws, plus `/v3/stream` (§2)."""
        base = self.feed_url
        if base.startswith("https://"):
            base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://") :]
        return base + FEED_STREAM_PATH

    def feed_rest_url(self, path: str) -> str:
        """Absolute REST URL for a `/v3/…` path (e.g. `feed_rest_url("/v3/events")`)."""
        if not path.startswith(FEED_PATH_PREFIX + "/"):
            raise ValueError(f"feed REST path must start with {FEED_PATH_PREFIX}/: {path!r}")
        return self.feed_url + path

    @property
    def max_window_seconds(self) -> int:
        return self.max_window_minutes * 60

    @property
    def bearer_header(self) -> str:
        if self.feed_api_key is None:
            raise RuntimeError("no feed API key configured")
        return f"Bearer {self.feed_api_key.get_secret_value()}"

    @property
    def has_api_key(self) -> bool:
        return self.feed_api_key is not None and bool(self.feed_api_key.get_secret_value())


_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def _allowed_host_pattern(item: str) -> str:
    """Validate one OBSIDIO_UI_ALLOWED_HOSTS entry; return it lower-cased."""
    name = item.strip().lower().rstrip(".")
    wildcard = name.startswith("*.")
    labels = (name[2:] if wildcard else name).split(".")
    if any(not _HOST_LABEL.match(label) for label in labels):
        raise ValueError(f"OBSIDIO_UI_ALLOWED_HOSTS: {item!r} is not a host name (names "
                         "only; no scheme, port, path or other '*')")
    try:
        ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        raise ValueError(f"OBSIDIO_UI_ALLOWED_HOSTS: {item!r} is an IP address; use a name")
    if wildcard and len(labels) < 2:
        raise ValueError(f"OBSIDIO_UI_ALLOWED_HOSTS: {item!r} is too broad: a wildcard needs "
                         "a domain of at least two labels (e.g. *.cloudshell.dev)")
    if labels[-1].isdigit():
        raise ValueError(f"OBSIDIO_UI_ALLOWED_HOSTS: {item!r} is not a host name")
    return name


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def load_settings(*, strict: bool = True) -> AgentSettings:
    """Load and validate settings.

    With ``strict=True`` the agent refuses to start unless ``OBSIDIO_FEED_API_KEY`` is
    present, raising ``SystemExit`` with a clear message. With ``strict=False`` (the UI path)
    a missing key is tolerated: the setup UI starts in setup mode and stores the key in the
    encrypted store.
    """
    try:
        settings = AgentSettings()  # type: ignore[call-arg]
    except Exception as exc:  # pydantic ValidationError or env parse errors
        raise SystemExit(
            "FATAL: agent configuration invalid.\n"
            f"  underlying error: {exc}"
        ) from exc

    if strict:
        blockers = runtime_blockers(settings)
        if blockers:
            raise SystemExit("FATAL: agent cannot start:\n  - " + "\n  - ".join(blockers))
    return settings


def runtime_blockers(settings: AgentSettings) -> list[str]:
    """Human-readable reasons the runtime cannot start, from environment-level config only.

    The effective key may also come from the encrypted store (UI wizard); the runtime layer
    re-resolves it from both sources. This is the env-only baseline for the strict CLI path.
    """
    blockers: list[str] = []
    if not settings.has_api_key:
        blockers.append(
            "OBSIDIO_FEED_API_KEY is not set — paste the obs_feed_… key into the local "
            "setup UI, or set it in the environment for a headless deployment."
        )
    return blockers
