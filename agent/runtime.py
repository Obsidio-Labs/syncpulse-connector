"""Agent controller: the seam between the local UI and the connector runtime.

The controller owns, for one install:

- the **encrypted store** (auto-generated keyfile, no passphrase): the feed key
  (``config:feed_api_key``) and the local **auth slots** (``auth_slot:{id}``);
- the **runtime**, started in this order:

  1. store (opened by :meth:`AgentController.open_store`, before anything else);
  2. ``connector.db`` (:class:`agent.db.Database`);
  3. the **closer** (:class:`agent.engine.closer.Closer`), which restores baseline at every
     ``ends_at`` with or without the feed (§8.2);
  4. the §8.4 **restart re-assert** (:func:`agent.engine.restart.restart_reassert`), before
     any feed connection;
  5. the **feed client** (WebSocket with the REST fallback, :mod:`agent.feed.client`).

  A fatal feed close (4401 / 4403 / 4426, or the REST equivalent) stops only the feed
  client: the closer keeps running, so open windows still end on time. The state is
  surfaced on the dashboard (:attr:`AgentController.fatal_auth`) until the operator pastes a
  new key (4401 / 4403) or updates the connector (4426);
- the **local mapping** flow: a plan names every affected entity, and
  nothing is written or switched until the operator confirms it;
- the views the UI renders (dashboard, campaigns, Live Monitor);
- the **activity log** (:mod:`agent.activity`): one recorder per process. The
  engine writes its decision rows in its own transactions; operator actions, feed state
  changes and platform calls outside an engine action are queued and written by the
  ``activity-flush`` task about once a second. Before ``connector.db`` is open (first setup),
  rows wait in the queue. The Live Monitor reads this log, so it survives a restart.

The only network calls made here are the feed (the wizard's ``GET /v3/catalogue`` key check
and the feed client) and, through the connectors, the ad platforms.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from agent import consent as consent_store
from agent.activity import chain_head
from agent.activity import query as activity_query
from agent.activity.calls import call_scope, set_default_recorder
from agent.activity.chain import VerifyResult, verify_db
from agent.activity.recorder import ActivityRecorder
from agent.config import AgentSettings
from agent.connectors.base import ConnectorError
from agent.connectors.registry import (
    ConnectorRegistry,
    auth_slot_key,
    is_valid_auth_slot_id,
    new_auth_slot_id,
    parse_auth_slot_key,
)
from agent.connectors.validation import normalize_account_id as compare_account_id
from agent.dashboard import (
    campaign_names,
    managed_entities,
    open_window_count_by_campaign,
    open_windows,
    recent_windows,
)
from agent.db import Database, DatabaseError
from agent.engine import dry_run_record
from agent.engine import max_window as max_window_setting
from agent.engine.clock import Clock, SystemClock, parse_ts, ts
from agent.engine.closer import Closer
from agent.engine.executor import Executor
from agent.engine.intake import WindowIntake
from agent.engine.mapping_store import ApplyResult, MappingPlan, MappingStore
from agent.engine.pickers import PickerCache, PickerResult
from agent.engine.restart import RestartReport, restart_reassert
from agent.feed.catalogue import CatalogueStore
from agent.feed.client import FeedTimings, build_feed_client
from agent.feed.health import FatalFeedError, FatalInfo, FeedHealth, FeedMode
from agent.feed.rest import FeedRestClient, RestError
from agent.feed.sink import FeedSink
from agent.host_os import HostOs
from agent.host_os import host_os as host_os_info
from agent.metrics import budget as metrics_budget
from agent.metrics.collector import MetricsCollector, PullOutcome
from agent.metrics.store import MetricsCipher
from agent.net import egress
from agent.oauth.state import OAuthStates
from agent.reports import data as report_data
from agent.sharing import outbox as share_outbox
from agent.sharing import payload as share_payload
from agent.sharing.sender import MetricsSharer, sharing_alerts
from agent.storage.encrypted_store import (
    EncryptedStore,
    StoreError,
    StoreKeyfileMissingError,
)

logger = logging.getLogger(__name__)

#: Encrypted-store key under which the setup UI persists the feed API key.
API_KEY_STORE_KEY = "config:feed_api_key"

#: Feed key prefix (protocol §3).
FEED_KEY_PREFIX = "obs_feed_"

#: "Refresh now": at most once per account per this interval.
REFRESH_INTERVAL = timedelta(minutes=15)

#: Platforms a local auth slot can be created for.
SLOT_PLATFORMS = ("google_ads", "meta", "dv360", "tiktok")

#: The auth fields a slot needs before its connector can be built (a Google or
#: TikTok slot is saved first, then signed in, which fills the token).
AUTH_READY_KEYS: dict[str, tuple[str, ...]] = {
    "google_ads": ("client_id", "client_secret", "refresh_token"),  # no developer token
    "meta": ("access_token",),
    "dv360": ("client_id", "client_secret", "refresh_token"),
    "tiktok": ("access_token",),
}
#: The token an in-UI sign-in fills, per platform.
SIGN_IN_TOKEN_FIELD: dict[str, str] = {
    "google_ads": "refresh_token", "dv360": "refresh_token", "tiktok": "access_token",
}
#: Non-secret facts a sign-in leaves on the slot (never typed in the form).
SIGN_IN_FACT_FIELDS = ("oauth_scopes", "oauth_signed_in_at", "advertiser_ids")


@dataclass(frozen=True)
class OAuthEndpoints:
    """Where the sign-in exchanges go. Production values only; tests inject loopback fakes
    (never configurable from the environment, so a token can't be redirected)."""

    google_token_url: str = "https://oauth2.googleapis.com/token"
    tiktok_api_base: str = "https://business-api.tiktok.com/open_api/v1.3"
    transport: Any = None  # an httpx transport (tests only)

#: Per-close-code operator guidance for the fatal feed close codes (§4.4, §8.5).
FATAL_AUTH_MESSAGES = {
    4401: "The feed did not recognise this key. Paste a valid obs_feed_ key.",
    4403: "This feed key was revoked or the tenant is disabled. Ask Obsidio for a new key.",
    4426: "This connector needs to be updated before it can talk to the feed.",
}
FATAL_CLOSE_CODES = frozenset(FATAL_AUTH_MESSAGES)

#: How long a mapping plan stays confirmable. After that the operator plans again.
PLAN_TTL_S = 15 * 60

#: How long :meth:`AgentController.stop_runtime` waits for in-flight work before cancelling.
STOP_GRACE_S = 10.0

#: How often queued activity rows (operator, feed, calls outside an action) are written.
ACTIVITY_FLUSH_S = 1.0

_ID_SPLIT = re.compile(r"[,\s]+")


@dataclass
class FatalAuthState:
    code: int
    reason: str
    message: str
    recoverable: bool  # 4401/4403 recover with a new key; 4426 needs an update

    @classmethod
    def from_info(cls, info: FatalInfo) -> FatalAuthState:
        return cls(
            code=info.code,
            reason=info.error_code or "",
            message=FATAL_AUTH_MESSAGES.get(info.code, info.text),
            # 4426 needs an update; an egress refusal of the feed URL a setting.
            recoverable=info.code in (4401, 4403),
        )


class KeyValidation:
    """Result of checking a candidate feed key."""

    OK = "ok"
    BAD_FORMAT = "bad_format"  # not an obs_feed_ key: never sent anywhere
    AUTH_REJECTED = "auth_rejected"  # the feed answered 401 / 403
    VERSION_MISMATCH = "version_mismatch"  # the feed answered 426
    UNREACHABLE = "unreachable"  # no feed answer (DNS, TCP, TLS, proxy page, 5xx, timeout)


@dataclass(frozen=True)
class KeyCheck:
    result: str
    detail: str = ""
    campaigns: int | None = None

    @property
    def rejected(self) -> bool:
        return self.result in (
            KeyValidation.BAD_FORMAT, KeyValidation.AUTH_REJECTED, KeyValidation.VERSION_MISMATCH
        )


def slot_ready(platform: str, entry: dict[str, Any]) -> bool:
    """Whether a slot holds every auth field its connector needs."""
    keys = AUTH_READY_KEYS.get(platform)
    return bool(keys) and all(entry.get(k) for k in keys)


def parse_id_list(text: str | None) -> list[str]:
    """Comma- (or whitespace-) separated entity ids, as typed by the operator."""
    return [part for part in _ID_SPLIT.split(text or "") if part]


@dataclass
class _Runtime:
    db: Database
    executor: Executor
    closer: Closer
    intake: WindowIntake
    catalogue: CatalogueStore
    health: FeedHealth
    sink: FeedSink
    mapping: MappingStore
    collector: MetricsCollector | None = None
    cipher: MetricsCipher | None = None
    sharer: MetricsSharer | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    feed_restart: asyncio.Event = field(default_factory=asyncio.Event)
    started_at: datetime | None = None
    restart_report: RestartReport | None = None
    reassert_done: bool = False
    tasks: list[asyncio.Task] = field(default_factory=list)


class AgentController:
    """Owns the store, the auth slots and the connector runtime; feeds the UI."""

    def __init__(
        self,
        settings: AgentSettings,
        *,
        clock: Clock | None = None,
        registry_factory: Callable[[EncryptedStore, bool], ConnectorRegistry] | None = None,
        feed_timings: FeedTimings | None = None,
        oauth_endpoints: OAuthEndpoints | None = None,
    ) -> None:
        self._settings = settings
        #: The egress allowlist follows this process's feed URL.
        egress.configure(settings.feed_url)
        #: Pending sign-ins (memory only) and where their exchanges go.
        self.oauth_states = OAuthStates()
        self.oauth_endpoints = oauth_endpoints or OAuthEndpoints()
        self._clock: Clock = clock or SystemClock()
        self._registry_factory = registry_factory
        self._feed_timings = feed_timings
        #: The persistent, hash-chained activity log of record.
        self.activity = ActivityRecorder(dry_run=settings.dry_run, clock=self._clock)
        self._store: EncryptedStore | None = None
        self._registry: ConnectorRegistry | None = None
        self._rt: _Runtime | None = None
        self._plans: dict[str, tuple[MappingPlan, float]] = {}
        #: Mapping-picker lists: memory only, short TTL, never in the DB.
        self.pickers = PickerCache()
        self.fatal_auth: FatalAuthState | None = None
        #: Why the runtime could not start (e.g. connector.db written by a newer build).
        self.runtime_error: str | None = None
        #: The UTC day of the last daily chain-head line, None until checked.
        self._chain_head_day: str | None = None

    # --- config resolution --------------------------------------------------------------

    @property
    def settings(self) -> AgentSettings:
        return self._settings

    @property
    def clock(self) -> Clock:
        return self._clock

    def open_store(self) -> EncryptedStore | None:
        """Open (once) and cache the encrypted store via its auto-generated keyfile.

        A lost keyfile with existing data raises :class:`StoreKeyfileMissingError` (never
        swallowed). Other store errors are logged and surface as ``None``.
        """
        if self._store is not None:
            return self._store
        try:
            self._store = EncryptedStore(store_dir=self._settings.store_dir)
        except StoreKeyfileMissingError:
            raise
        except StoreError:
            logger.exception("failed to open encrypted store")
            return None
        return self._store

    def store(self) -> EncryptedStore | None:
        return self._store or self.open_store()

    def registry(self) -> ConnectorRegistry | None:
        """The connector registry over the store (built once; dry_run from settings)."""
        if self._registry is None:
            store = self.store()
            if store is None:
                return None
            if self._registry_factory is not None:
                self._registry = self._registry_factory(store, self._settings.dry_run)
            else:
                self._registry = ConnectorRegistry(store=store, dry_run=self._settings.dry_run)
        return self._registry

    def effective_api_key(self) -> str | None:
        """The feed key in force: env/.env wins, else the stored value."""
        if self._settings.has_api_key:
            return self._settings.feed_api_key.get_secret_value()  # type: ignore[union-attr]
        store = self.store()
        if store is None:
            return None
        try:
            data = store.read(API_KEY_STORE_KEY)
        except StoreError:
            logger.exception("failed to read stored feed key")
            return None
        if isinstance(data, dict):
            key = data.get("feed_api_key")
            return key if isinstance(key, str) and key else None
        return None

    def api_key_source(self) -> str:
        if self._settings.has_api_key:
            return "environment"
        return "encrypted store" if self.effective_api_key() else "unset"

    def needs_admin_setup(self) -> bool:
        from agent.ui.auth import AdminPassword

        return not AdminPassword(self._settings.store_dir).is_set()

    def runtime_ready(self) -> bool:
        """Whether the store opens and a feed key is resolvable (setup is complete)."""
        return self.open_store() is not None and bool(self.effective_api_key())

    def runtime_running(self) -> bool:
        return self._rt is not None and not self._rt.stop.is_set()

    def egress_status(self) -> dict[str, Any]:
        """The active egress allowlist for Settings and ``/api/health``."""
        policy = egress.active_policy()
        return {
            "allowlist": [e.as_dict() for e in egress.allowlist(policy)],
            "feed_allowed": policy.feed_allowed,
            "loopback_test_mode": policy.loopback_dev,
            "dns_backstop": {"setting": self._settings.egress_dns_backstop,
                             "active": egress.backstop_installed()},
        }

    def runtime_health(self) -> dict[str, Any]:
        """What ``/healthz`` reports. Healthy = the closer task is alive and
        ``connector.db`` answers a read; a fresh install still in setup is healthy (there is
        nothing to restore yet). The feed state NEVER makes this unhealthy: an auto-heal
        restart would trigger the §8.4 re-assert and override operator changes."""
        out: dict[str, Any] = {"ok": False, "status": "", "closer": "not running",
                               "database": "not open", "runtime_error": self.runtime_error,
                               "reassert_done": False}
        rt = self._rt
        if rt is None:
            if not self.runtime_ready() and self.runtime_error is None:
                out.update(ok=True, status="setup")
            else:
                out["status"] = "runtime not running"
            return out
        closer_task = next((t for t in rt.tasks if t.get_name() == "closer"), None)
        closer_alive = (closer_task is not None and not closer_task.done()
                        and not rt.stop.is_set())
        out["closer"] = "running" if closer_alive else "stopped"
        try:
            rt.db.query("SELECT 1 FROM meta LIMIT 1")
            db_ok = True
            out["database"] = "readable"
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            db_ok = False
            out["database"] = f"unreadable: {type(exc).__name__}"
        out["reassert_done"] = rt.reassert_done
        out["ok"] = closer_alive and db_ok
        out["status"] = "ok" if out["ok"] else (
            "closer stopped" if not closer_alive else "connector.db unreadable")
        return out

    @property
    def db(self) -> Database | None:
        return self._rt.db if self._rt is not None else None

    @property
    def health(self) -> FeedHealth | None:
        return self._rt.health if self._rt is not None else None

    # --- activity log -------------------------------------------------------

    def audit(self, event: str, summary: str, *, category: str = "operator",
              result: str | None = None, platform: str | None = None,
              campaign_ref: str | None = None, account: str | None = None,
              detail: dict[str, Any] | None = None, kind: str = "operator",
              actor: str = "operator") -> None:
        """Record an operator (or runtime) action as a persistent activity row (queued,
        written by the flusher). ``category`` groups it for display. Never raises."""
        try:
            self.activity.queue(self.activity.make(
                kind, event, actor=actor, summary=summary, result=result, platform=platform,
                campaign_ref=campaign_ref, account=account,
                detail={"category": category, **(detail or {})}))
        except Exception:  # noqa: BLE001 - the log must never break an operator action
            logger.exception("could not queue an activity row")

    def recent_activity(self, limit: int = 50) -> list[dict[str, Any]]:
        """The dashboard's "Recent activity": the newest operator, feed and runtime
        rows of the persistent log, newest first. Before ``connector.db`` is open (first
        setup), the rows still waiting in the queue."""
        if self.db is None:
            rows = [dict(r) for r in self.activity.pending_rows()
                    if r["kind"] in activity_query.RECENT_KINDS]
            return list(reversed(rows))[:limit]
        self.activity.flush()
        return activity_query.recent(self.db, limit=limit)

    def _on_feed_event(self, event: str, summary: str, detail: dict[str, Any]) -> None:
        self.activity.queue(self.activity.make("feed", event, actor="feed", summary=summary,
                                               detail=detail))

    def flush_activity(self) -> int:
        return self.activity.flush()

    def verify_activity(self) -> VerifyResult | None:
        """Walk the hash chain. None when ``connector.db`` is not open."""
        if self.db is None:
            return None
        self.activity.flush()
        return verify_db(self.db)

    # --- local auth slots ---------------------------------------------------------------

    def auth_slots(self, platform: str | None = None) -> list[dict]:
        """Every stored slot: ``{slot_id, platform, label, configured}``, sorted by label."""
        out = []
        for slot_id, entry in self._stored_auth_slots().items():
            if platform is not None and entry.get("platform") != platform:
                continue
            auth_fields = {k for k in entry if k not in ("platform", "label")}
            slot_platform = entry.get("platform", "")
            out.append(
                {
                    "slot_id": slot_id,
                    "platform": slot_platform,
                    "label": entry.get("label", ""),
                    "configured": bool(auth_fields),
                    "ready": slot_ready(slot_platform, entry),
                    "signed_in_at": entry.get("oauth_signed_in_at"),
                }
            )
        return sorted(out, key=lambda s: (s["label"].lower(), s["slot_id"]))

    def create_auth_slot(self, platform: str, label: str) -> str:
        """Create an empty slot for ``platform`` and return its new random id."""
        if platform not in SLOT_PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}")
        store = self.store()
        if store is None:
            raise StoreError("encrypted store is not open")
        slot_id = new_auth_slot_id()
        while store.read(auth_slot_key(slot_id)) is not None:  # pragma: no cover - 2^-48
            slot_id = new_auth_slot_id()
        store.write(auth_slot_key(slot_id), {"platform": platform, "label": label.strip()})
        self.audit("auth_slot_created", f"auth slot created ({label or platform} / {platform})",
                   category="auth", platform=platform, result="ok",
                   detail={"slot_id": slot_id, "label": label.strip()})
        return slot_id

    def read_auth_slot(self, slot_id: str) -> dict:
        """The stored entry (``{platform, label, <auth fields>}``) or ``{}``. Contains
        secrets: never render it."""
        if not is_valid_auth_slot_id(slot_id):
            return {}
        store = self.store()
        if store is None:
            return {}
        data = store.read(auth_slot_key(slot_id))
        return data if isinstance(data, dict) else {}

    def resolve_auth_slot(self, slot_id: str) -> dict | None:
        """``{slot_id, platform, label, configured, stored_fields}`` (no values), or None."""
        stored = self.read_auth_slot(slot_id)
        if not stored:
            return None
        names = sorted(k for k in stored if k not in ("platform", "label"))
        platform = stored.get("platform", "")
        return {
            "slot_id": slot_id,
            "platform": platform,
            "label": stored.get("label", ""),
            "configured": bool(names),
            "ready": slot_ready(platform, stored),
            "stored_fields": names,
            # Non-secret sign-in facts, safe to show.
            "signed_in_at": stored.get("oauth_signed_in_at"),
            "oauth_scopes": str(stored.get("oauth_scopes") or "").split(),
            "advertiser_ids": list(stored.get("advertiser_ids") or []),
            "login_customer_id": stored.get("login_customer_id") or "",
            "client_type": stored.get("client_type") or "",
        }

    def save_auth_slot(self, slot_id: str, fields: dict[str, str]) -> None:
        """Replace a slot's auth fields; platform and label are kept from the stored entry.

        Blank values are dropped (an optional field such as a missing MCC is not stored as
        ""). The UI merges the "blank secret = keep the stored value" before calling this.
        Invalidates any connector built from the slot.
        """
        stored = self.read_auth_slot(slot_id)
        if not stored:
            raise StoreError(f"unknown auth slot {slot_id!r}")
        store = self.store()
        assert store is not None
        cleaned = {k: v for k, v in fields.items() if v != "" and k not in ("platform", "label")}
        entry = {"platform": stored.get("platform", ""), "label": stored.get("label", ""),
                 **cleaned}
        store.write(auth_slot_key(slot_id), entry)
        self._invalidate_slot(slot_id)
        # Field NAMES only, never values (secrets are write-only).
        before = {k: v for k, v in stored.items() if k not in ("platform", "label")}
        changed = sorted(k for k in set(before) | set(cleaned) if before.get(k) != cleaned.get(k))
        self.audit(
            "auth_slot_saved",
            f"auth saved for slot {entry['label'] or slot_id} ({entry['platform']}); fields "
            f"changed: {', '.join(changed) or 'none'}",
            category="auth", platform=entry["platform"], result="ok",
            detail={"slot_id": slot_id, "fields_changed": changed,
                    "fields_set": sorted(cleaned)},
        )

    def update_auth_slot(self, slot_id: str, set_fields: dict[str, Any], *,
                         drop: tuple[str, ...] = (), event: str = "auth_slot_updated",
                         summary: str | None = None) -> None:
        """Merge ``set_fields`` into a slot (and remove ``drop``), keeping everything else.

        The sign-in flows' write path: a token and its non-secret facts land
        on the slot without the form's other fields. Field NAMES only are logged.
        Invalidates the slot's connectors and picker lists.
        """
        stored = self.read_auth_slot(slot_id)
        if not stored:
            raise StoreError(f"unknown auth slot {slot_id!r}")
        store = self.store()
        assert store is not None
        entry = {k: v for k, v in stored.items() if k not in drop}
        entry.update({k: v for k, v in set_fields.items() if k not in ("platform", "label")})
        entry = {k: v for k, v in entry.items() if v not in ("", None, [], ())}
        entry["platform"], entry["label"] = stored.get("platform", ""), stored.get("label", "")
        store.write(auth_slot_key(slot_id), entry)
        self._invalidate_slot(slot_id)
        changed = sorted(k for k in set(stored) | set(entry)
                         if k not in ("platform", "label") and stored.get(k) != entry.get(k))
        self.audit(event, summary or (
            f"auth slot {entry['label'] or slot_id} ({entry['platform']}) updated; fields "
            f"changed: {', '.join(changed) or 'none'}"), category="auth",
            platform=entry["platform"], result="ok",
            detail={"slot_id": slot_id, "fields_changed": changed})

    def transient_auth_connector(self, slot_id: str):
        """An uncached auth-only connector for a slot's stored auth, or ``(None, reason)``."""
        return self._picker_connector(slot_id)

    def delete_auth_slot(self, slot_id: str) -> bool:
        """Remove one slot and invalidate its connectors. False if nothing was stored."""
        if not self.read_auth_slot(slot_id):
            return False
        store = self.store()
        assert store is not None
        stored = self.read_auth_slot(slot_id)
        store.delete(auth_slot_key(slot_id))
        self._invalidate_slot(slot_id)
        self.audit("auth_slot_deleted", f"auth slot {stored.get('label') or slot_id} removed",
                   category="auth", platform=stored.get("platform") or None, result="ok",
                   detail={"slot_id": slot_id, "in_use_by": self.slot_in_use(slot_id)})
        return True

    def slot_in_use(self, slot_id: str) -> list[str]:
        """Campaign refs whose mapping binds this slot (shown before a delete)."""
        if self.db is None:
            return []
        return [r["campaign_ref"] for r in self.db.query(
            "SELECT DISTINCT campaign_ref FROM mapping_bindings WHERE auth_slot_id = ? "
            "ORDER BY campaign_ref", (slot_id,))]

    def _stored_auth_slots(self) -> dict[str, dict]:
        store = self.store()
        if store is None:
            return {}
        out: dict[str, dict] = {}
        for key in store.keys():
            slot_id = parse_auth_slot_key(key)
            if slot_id is None:
                continue
            data = store.read(key)
            if isinstance(data, dict):
                out[slot_id] = data
        return out

    def _invalidate_slot(self, slot_id: str) -> None:
        if self._registry is not None:
            self._registry.invalidate_auth_slot(slot_id)
        self.pickers.drop_slot(slot_id)

    # --- mapping pickers (read-only) -----------------------------------------

    def _picker_connector(self, slot_id: str):
        """An uncached auth-only connector for a slot, or ``(None, reason)``."""
        slot = self.resolve_auth_slot(slot_id) if slot_id else None
        if slot is None:
            return None, "unknown auth slot"
        if not slot["configured"]:
            return None, "this auth slot has no auth yet: fill it on the Auth page"
        if not slot["ready"]:
            if slot["platform"] in SIGN_IN_TOKEN_FIELD:
                return None, ("this auth slot is not signed in yet: open it on the Auth page "
                              "and finish the sign-in")
            return None, "this auth slot is missing required auth: complete it on the Auth page"
        registry = self.registry()
        if registry is None:
            return None, "the encrypted store is not open"
        auth = {k: v for k, v in self.read_auth_slot(slot_id).items()
                if k not in ("platform", "label")}
        try:
            return registry.build_transient_auth(slot["platform"], auth), None
        except ValueError as exc:
            return None, f"could not build a {slot['platform']} connector: {exc}"

    async def _picker_fetch(self, slot_id: str, account: str, *, refresh: bool,
                            call) -> PickerResult:
        if refresh:
            self.pickers.drop_slot(slot_id)
        cached = self.pickers.get(slot_id, account)
        if cached is not None:
            return PickerResult(True, cached.listing, fetched_at=cached.fetched_at,
                                cached=True)
        connector, reason = self._picker_connector(slot_id)
        if connector is None:
            return PickerResult(False, error=reason)
        platform = getattr(connector, "platform", None)
        with call_scope(self.activity, actor="operator", purpose="mapping picker",
                        platform=platform, account=account or None):
            try:
                listing = await call(connector)
            except ConnectorError as exc:
                return PickerResult(False, error=exc.message, code=exc.code.value)
            except Exception as exc:  # noqa: BLE001 — fail soft, report the type
                logger.exception("mapping picker list failed (%s)", platform)
                return PickerResult(False, error=f"unexpected error: {type(exc).__name__}",
                                    code="PLATFORM_ERROR")
        fetched_at = self._clock.now()
        # Only a successful list is kept: a failure leaves nothing behind.
        self.pickers.put(slot_id, account, listing, fetched_at)
        return PickerResult(True, listing, fetched_at=fetched_at)

    async def picker_accounts(self, slot_id: str, *, refresh: bool = False) -> PickerResult:
        """The accounts a slot's auth reaches (cached per slot for a few minutes)."""
        return await self._picker_fetch(slot_id, "", refresh=refresh,
                                        call=lambda c: c.list_accounts())

    async def picker_entities(self, slot_id: str, account_id: str, *,
                              refresh: bool = False) -> PickerResult:
        """One account's mapped-level entities (cached per (slot, account))."""
        slot = self.resolve_auth_slot(slot_id) if slot_id else None
        account = compare_account_id(slot["platform"], account_id) if slot else ""
        if not account:
            return PickerResult(False, error="choose an account first")
        return await self._picker_fetch(slot_id, account, refresh=refresh,
                                        call=lambda c: c.list_entities(account))

    def refresh_pickers(self, slot_id: str, *, platform: str | None = None,
                        campaign_ref: str | None = None) -> None:
        """Forget a slot's cached lists (the "Refresh" button)."""
        dropped = self.pickers.drop_slot(slot_id)
        self.audit("picker_refreshed", f"mapping picker lists refreshed for slot {slot_id}",
                   category="mapping", platform=platform, campaign_ref=campaign_ref,
                   result="ok", detail={"slot_id": slot_id, "lists_dropped": dropped})

    def mapped_elsewhere(self, campaign_ref: str, platform: str,
                         account_id: str) -> dict[str, list[tuple[str, str]]]:
        """``entity_id → [(campaign_ref, role)]`` of the same platform + account in other
        campaigns (picker hints)."""
        if self.db is None:
            return {}
        out: dict[str, list[tuple[str, str]]] = {}
        for r in self.db.query(
            "SELECT e.entity_id, e.role, b.campaign_ref FROM mapping_entities e "
            "JOIN mapping_bindings b ON b.id = e.binding_id "
            "WHERE e.platform = ? AND e.account_id = ? AND b.campaign_ref <> ? "
            "ORDER BY b.campaign_ref",
            (platform, compare_account_id(platform, account_id), campaign_ref),
        ):
            out.setdefault(r["entity_id"], []).append((r["campaign_ref"], r["role"]))
        return out

    # --- feed key -----------------------------------------------------------------------

    async def validate_api_key(self, key: str) -> KeyCheck:
        """Check a candidate feed key: its format, then ``GET /v3/catalogue`` against the
        configured feed URL with that key (the protocol headers, no redirects). Nothing is
        stored."""
        key = key.strip()
        if (not key.startswith(FEED_KEY_PREFIX) or len(key) <= len(FEED_KEY_PREFIX)
                or any(ch.isspace() for ch in key)):
            return KeyCheck(KeyValidation.BAD_FORMAT, f"not an {FEED_KEY_PREFIX}… key")
        check = await self._check_api_key(key)
        self.audit("feed_key_checked", f"feed key checked with the feed: {check.result}"
                   + (f" ({check.detail})" if check.detail and not check.result == "ok" else ""),
                   category="config", result=check.result,
                   detail={"result": check.result, "campaigns": check.campaigns})
        return check

    async def _check_api_key(self, key: str) -> KeyCheck:
        rest = FeedRestClient(self._settings.feed_http_base, key, self._clock)
        try:
            cat = await rest.catalogue()
        except FatalFeedError as exc:
            if exc.info.code == 4426:
                return KeyCheck(KeyValidation.VERSION_MISMATCH, exc.info.text)
            return KeyCheck(KeyValidation.AUTH_REJECTED,
                            f"{exc.info.error_code or exc.info.code}: {exc.info.text}")
        except RestError as exc:
            return KeyCheck(KeyValidation.UNREACHABLE, str(exc))
        except Exception as exc:  # noqa: BLE001 - a wizard check must never crash the UI
            logger.exception("feed key check failed unexpectedly")
            return KeyCheck(KeyValidation.UNREACHABLE, f"{type(exc).__name__}: {exc}")
        finally:
            await rest.aclose()
        return KeyCheck(KeyValidation.OK, "accepted by the feed", campaigns=len(cat.campaigns))

    def save_api_key(self, key: str) -> None:
        store = self.store()
        if store is None:
            raise StoreError("encrypted store is not open")
        store.write(API_KEY_STORE_KEY, {"feed_api_key": key.strip()})

    async def configure_from_wizard(self, *, api_key: str) -> None:
        """Persist the wizard's feed key (unless env defines one), then start the runtime."""
        if self.open_store() is None:
            raise StoreError("could not open the encrypted store")
        if not self._settings.has_api_key:
            self.save_api_key(api_key)
        self.audit("wizard_completed", "setup wizard completed: feed key saved"
                   if not self._settings.has_api_key else
                   "setup wizard completed (the feed key comes from the environment)",
                   category="config", result="ok")
        await self.start_runtime()

    async def repaste_api_key(self, key: str) -> KeyCheck:
        """Validate a replacement key against the feed; save it unless the feed rejected it,
        then reconnect the feed client with it (clears a fatal state)."""
        check = await self.validate_api_key(key)
        if check.rejected:
            self.audit("feed_key_repasted",
                       f"re-pasted key rejected ({check.result}); keeping previous key",
                       category="fatal_auth", result="rejected")
            return check
        if self._settings.has_api_key:
            raise StoreError(
                "OBSIDIO_FEED_API_KEY is set in the environment/.env and takes precedence; "
                "update it there instead of via the UI."
            )
        self.save_api_key(key)
        self.audit("feed_key_saved", "new feed key saved; reconnecting the feed",
                   category="config", result="ok")
        if self._rt is None:
            await self.start_runtime()
        else:
            self.restart_feed()
        return check

    # --- lifecycle ----------------------------------------------------------------------

    async def start_runtime(self) -> bool:
        """Open ``connector.db`` and start the closer, the restart re-assert and the feed
        client (in that order). Returns False, with the reason in :attr:`runtime_error` /
        the log, when it cannot start. Idempotent."""
        if self._rt is not None:
            return True
        if not self.runtime_ready():
            logger.info("runtime not started: configuration incomplete")
            return False
        registry = self.registry()
        if registry is None:
            self.runtime_error = "the encrypted store could not be opened"
            return False
        try:
            db = Database.open_in_store(self._settings.store_dir)
        except (DatabaseError, sqlite3.Error, OSError) as exc:
            self.runtime_error = f"connector.db cannot be used: {exc}"
            logger.error("runtime not started: %s", self.runtime_error)
            self.audit("runtime_not_started", self.runtime_error, category="runtime",
                       kind="runtime", actor="engine", result="failed")
            return False
        self.runtime_error = None
        clock = self._clock
        dry_run = self._settings.dry_run
        activity = self.activity
        activity.attach(db)  # writes what was queued before connector.db was open
        set_default_recorder(activity)
        health = FeedHealth(clock, db, on_event=self._on_feed_event)
        executor = Executor(db, registry, clock, dry_run=dry_run, activity=activity)
        closer = Closer(db, executor, clock)
        intake = WindowIntake(db, clock, max_window=timedelta(
            seconds=self._settings.max_window_seconds), hand_off=closer.wake,
            activity=activity)
        catalogue = CatalogueStore(db, clock)
        sink = FeedSink(intake, catalogue, health, clock)
        mapping = MappingStore(db, registry, clock, dry_run=dry_run, executor=executor,
                               on_applied=closer.wake, activity=activity)
        # Daily metrics, encrypted with a subkey of the store keyfile.
        cipher = MetricsCipher.from_store(self.store())
        collector = MetricsCollector(db, registry, clock, cipher, activity=activity)
        # Consented sharing, triggered only by local events (§10 item 6).
        sharer = MetricsSharer(db, cipher, clock, rest_factory=self._metrics_client,
                               activity=activity, on_fatal=self._on_sharing_fatal)
        collector.on_pulled = self._make_after_pull(sharer)
        rt = _Runtime(db=db, executor=executor, closer=closer, intake=intake,
                      catalogue=catalogue, health=health, sink=sink, mapping=mapping,
                      collector=collector, cipher=cipher, sharer=sharer,
                      started_at=clock.now())
        self._rt = rt
        self.fatal_auth = None
        self._chain_head_day = None
        # One dry_run_changed row when the mode differs from the last start.
        try:
            changed = dry_run_record.record_mode(db, activity, dry_run, clock.now())
        except Exception:  # noqa: BLE001 - the log must never stop the runtime (restores)
            logger.exception("could not record the DRY_RUN mode at start-up")
            changed = None
        if changed is not None:
            log = logger.warning if changed["to"] == "dry_run" and changed["from"] == "live" \
                else logger.info
            log("DRY_RUN mode recorded: %s -> %s (open windows %d)", changed["from"] or "-",
                changed["to"], changed["open_windows"])
        window = self.max_window()
        self.audit("runtime_started",
                   f"connector runtime started (version {self._settings.agent_version}, "
                   f"DRY_RUN={'on' if dry_run else 'off'}, cursor {intake.cursor()}, max window "
                   f"{window.minutes} min from {window.source_label})", category="runtime",
                   kind="runtime", actor="engine", result="ok",
                   detail={"version": self._settings.agent_version, "dry_run": dry_run,
                           "cursor": intake.cursor(), "schema": db.schema_version(),
                           "max_window_minutes": window.minutes,
                           "max_window_source": window.source})
        activity.flush()
        # 3. the closer, independent of the feed (§8.2) …
        rt.tasks.append(asyncio.create_task(closer.run(rt.stop), name="closer"))
        # 4. … then the §8.4 re-assert, then 5. the feed client.
        rt.tasks.append(asyncio.create_task(self._run_main(rt), name="runtime-main"))
        # The activity flusher (queued operator / feed / call rows, about once a second).
        rt.tasks.append(asyncio.create_task(self._flush_loop(rt), name="activity-flush"))
        # Metrics collection: first tick 2 min after start, then UTC 00/06/12/18.
        rt.tasks.append(asyncio.create_task(collector.run(rt.stop), name="metrics"))
        # Metrics sharing: withdrawals (retried across restarts), then shares
        # after each successful pull, a confirm or a "Refresh now".
        rt.tasks.append(asyncio.create_task(sharer.run(rt.stop), name="sharing"))
        logger.info(
            "runtime started: connector.db schema %d, cursor %d, DRY_RUN=%s, max window %d min "
            "(%s)", db.schema_version(), intake.cursor(), dry_run, window.minutes,
            window.source_label,
        )
        return True

    def _metrics_client(self) -> FeedRestClient:
        """A REST client for ``POST /v3/metrics`` with the effective key (raises without)."""
        key = self.effective_api_key()
        if not key:
            raise ValueError("no feed key")
        return FeedRestClient(self._settings.feed_http_base, key, self._clock)

    def _on_sharing_fatal(self, info: FatalInfo) -> None:
        # 401 / revoked / 426 on /v3/metrics: the same key fails the feed client too, so it
        # reconnects and owns the fatal alert.
        logger.error("metrics sharing: the feed answered %s (%s); reconnecting the feed "
                     "client, which reports it", info.code, info.error_code)
        self.restart_feed()

    @staticmethod
    def _make_after_pull(sharer: MetricsSharer):
        def after_pull(outcomes: list[PullOutcome], reason: str) -> None:
            fresh = {(o.platform, o.account_id) for o in outcomes
                     if o.kind == "tick" and o.result == "ok"}
            if fresh:
                sharer.kick(accounts=fresh, reason=reason)
        return after_pull

    async def _flush_loop(self, rt: _Runtime) -> None:
        while not rt.stop.is_set():
            try:
                self.log_chain_head_if_due()
            except Exception:  # noqa: BLE001 - never let the log take the runtime down
                logger.exception("daily chain-head line failed")
            await _wait_any(rt.stop, timeout=ACTIVITY_FLUSH_S)
            try:
                self.activity.flush()
            except Exception:  # noqa: BLE001 - never let the log take the runtime down
                logger.exception("activity flush failed")

    def log_chain_head_if_due(self) -> bool:
        """Once per UTC day (:mod:`agent.activity.chain_head`): the activity log's head
        to stderr and as a ``chain_head`` row. A restart on the same day does not repeat it.
        Returns True when a line was written."""
        db = self.db
        if db is None:
            return False
        now = self._clock.now()
        day = chain_head.utc_day(now)
        if self._chain_head_day == day:
            return False
        if self._chain_head_day is None and chain_head.written_on(db, day):
            self._chain_head_day = day
            return False
        chain_head.write(db, self.activity, now)
        self._chain_head_day = day
        return True

    async def _run_main(self, rt: _Runtime) -> None:
        try:
            report = await restart_reassert(rt.executor)
        except Exception:  # noqa: BLE001 - the closer still runs and retries
            logger.exception("restart re-assert failed; the closer retries due entities")
            report = None
        rt.restart_report = report
        rt.reassert_done = True
        if report is not None:
            logger.info(
                "restart re-assert: closed %s, open %s, %d action(s), %d failed",
                report.closed_windows, report.open_windows, len(report.actions),
                len(report.failed),
            )
        if rt.stop.is_set():
            return
        await self._feed_loop(rt)

    async def _feed_loop(self, rt: _Runtime) -> None:
        while not rt.stop.is_set():
            if rt.health.mode in (FeedMode.STOPPED, FeedMode.FATAL):
                rt.health.clear_fatal()
            self.fatal_auth = None
            rt.feed_restart.clear()
            key = self.effective_api_key()
            if not key:
                logger.error("no feed key: the feed client is not running")
                await _wait_any(rt.stop, rt.feed_restart)
                continue
            session_stop = asyncio.Event()
            relay = asyncio.create_task(_relay(session_stop, rt.stop, rt.feed_restart))
            client = build_feed_client(self._settings, api_key=key, sink=rt.sink,
                                       clock=self._clock, timings=self._feed_timings)
            try:
                await client.run(session_stop)
            except FatalFeedError as exc:
                self.fatal_auth = FatalAuthState.from_info(exc.info)
                logger.error(
                    "feed client stopped (code %d): %s The closer keeps running: open "
                    "windows still end on time.", exc.info.code, self.fatal_auth.message,
                )
                # The persistent row comes from FeedHealth (feed_fatal).
                await _wait_any(rt.stop, rt.feed_restart)
            except Exception:  # noqa: BLE001 - never let the feed take the runtime down
                logger.exception("feed client crashed; restarting it in 5 s")
                await _wait_any(rt.stop, rt.feed_restart, timeout=5.0)
            finally:
                relay.cancel()
                await asyncio.gather(relay, return_exceptions=True)
                await client.aclose()

    def restart_feed(self) -> None:
        """Reconnect the feed client (e.g. with a new key). The closer is not touched."""
        if self._rt is not None:
            self._rt.feed_restart.set()

    async def stop_runtime(self) -> None:
        rt = self._rt
        if rt is None:
            return
        rt.stop.set()
        rt.closer.wake()
        done, pending = await asyncio.wait(rt.tasks, timeout=STOP_GRACE_S)
        for task in pending:
            logger.warning("runtime task %s did not stop within %.0fs; cancelling",
                           task.get_name(), STOP_GRACE_S)
            task.cancel()
        await asyncio.gather(*rt.tasks, return_exceptions=True)
        rt.health.on_stopped()
        self.audit("runtime_stopped", "connector runtime stopped", category="runtime",
                   kind="runtime", actor="engine", result="ok")
        self.activity.detach()  # the last flush, before connector.db closes
        set_default_recorder(None)
        rt.db.close()
        self._rt = None
        logger.info("runtime stopped")

    async def restart_runtime(self) -> bool:
        await self.stop_runtime()
        return await self.start_runtime()

    # --- local settings -------------------------------------------------------

    def host_os(self) -> HostOs:
        """The VM's operating-system age (Google Cloud install; display only)."""
        return host_os_info(self._settings, self._clock.now())

    def mode_since(self) -> str | None:
        """When the runtime first started in the current DRY_RUN mode, or None."""
        db = self.db
        if db is None:
            return None
        value, since = dry_run_record.recorded(db)
        return since if value is self._settings.dry_run else None

    def max_window(self) -> max_window_setting.MaxWindow:
        """The active maximum window length and its source (always shown)."""
        stored = max_window_setting.read_stored(self.db) if self.db is not None else None
        return max_window_setting.resolve(
            stored, self._settings.max_window_minutes,
            "max_window_minutes" in self._settings.model_fields_set)

    def set_max_window(self, raw: str | None) -> max_window_setting.MaxWindow:
        """Save the Settings value (1-60 min) or, with None, clear it. Raises ValueError
        (plain-language message) for a refused value. Applies to new frames only."""
        db = self.db
        if db is None:
            raise ValueError("The connector is not running yet, so this can't be saved.")
        before = self.max_window()
        minutes = None if raw is None else max_window_setting.parse_ui_value(raw)
        max_window_setting.store(db, minutes)
        after = self.max_window()
        what = (f"set to {minutes} min" if minutes is not None
                else "cleared (back to the configured value)")
        self.audit("max_window_changed",
                   f"maximum window length {what}; active {after.minutes} min from "
                   f"{after.source_label} (was {before.minutes} min); applies to new frames",
                   category="settings", result="ok",
                   detail={"stored_before": before.stored, "stored_after": after.stored,
                           "active_before": before.minutes, "active_after": after.minutes,
                           "source": after.source})
        logger.info("maximum window length %s: active %d min (%s), new frames only",
                    what, after.minutes, after.source_label)
        return after

    # --- metric consent + sharing --------------------------------------

    def metric_consent(self, campaign_ref: str) -> dict[str, Any] | None:
        """What the campaign page shows: the offered metrics for the mapped platforms, the
        stored tick set, stored names no longer offered, and the recent change log."""
        rt = self._rt
        if rt is None:
            return None
        platforms = list(rt.mapping.bindings(campaign_ref))
        offered = consent_store.offered_metrics(platforms)
        stored = consent_store.get_consent(rt.db, campaign_ref)
        ticked = set(stored.metrics) if stored else set()
        offered_names = {o.name for o in offered}
        return {
            "platforms": platforms,
            "offered": offered,
            "ticked": ticked,
            "stored": stored,
            "not_offered": [m for m in (stored.metrics if stored else ())
                            if m not in offered_names],
            "log": consent_store.consent_log(rt.db, campaign_ref, limit=10),
            "sharing": self.sharing_status(campaign_ref),
        }

    def sharing_status(self, campaign_ref: str) -> dict[str, Any] | None:
        """What is shared now, what waits for a confirm, the last result, a pending
        withdrawal and a block (campaign page)."""
        rt = self._rt
        if rt is None:
            return None
        stored = consent_store.get_consent(rt.db, campaign_ref)
        with rt.db.transaction() as conn:
            state = share_outbox.get_state(conn, campaign_ref)
            withdrawal = share_outbox.get_withdrawal(conn, campaign_ref)
            held = sorted(share_outbox.held_metrics(conn, campaign_ref))
            lapsed = share_outbox.lapsed_since(conn, campaign_ref)
        offered = {o.name for o in consent_store.offered_metrics(
            rt.mapping.bindings(campaign_ref))}
        return {
            "shared": share_payload.wire_manifest(stored.effective) if stored else [],
            "unconfirmed": [m for m in (stored.unconfirmed if stored else ()) if m in offered],
            "confirmed_at": stored.confirmed_at if stored else None,
            "state": state,
            "withdrawal": withdrawal,
            "held": held,
            "lapsed": lapsed,  # row sends stopped (no longer registered + 403)
        }

    def sharing_preview(self, campaign_ref: str) -> dict[str, Any] | None:
        """The "Confirm and start sharing" page: per mapped platform the metrics that will be
        sent and every entity (id, name, role) whose ids and names go with them."""
        rt = self._rt
        if rt is None:
            return None
        stored = consent_store.get_consent(rt.db, campaign_ref)
        ticked = list(stored.metrics) if stored else []
        entities = share_payload.current_mapping(rt.db, campaign_ref)
        platforms = []
        for platform in SLOT_PLATFORMS:
            mine = [e for e in entities if e.platform == platform]
            if not mine:
                continue
            platforms.append({
                "platform": platform,
                "account_id": mine[0].account_id,
                "metrics": list(share_payload.wire_metrics(ticked, platform)),
                "entities": [{"entity_id": e.entity_id, "entity_name": e.name,
                              "role": e.role} for e in mine],
            })
        fstart, fend, known = share_payload.flight(rt.db, campaign_ref)
        return {
            "ticked": ticked,
            "manifest": share_payload.wire_manifest(ticked),
            "cost": consent_store.COST in ticked,
            "platforms": platforms,
            "flight": {"start": fstart.isoformat() if fstart else None,
                       "end": fend.isoformat() if fend else None, "known": known},
            "reconfirm_required": bool(stored and stored.reconfirm_required),
            "dry_run": self._settings.dry_run,
        }

    def confirm_metric_sharing(self, campaign_ref: str,
                               expected: list[str]) -> consent_store.Consent:
        """The operator confirmed: the tick set is shared from now on and the
        stored rows are sent at once. Raises :class:`agent.consent.ConsentError`."""
        rt = self._require_runtime()
        confirmed = consent_store.confirm_sharing(
            rt.db, campaign_ref, expected=expected, now=self._clock.now(),
            activity=self.activity, campaign_name=self._campaign_name(campaign_ref))
        logger.info("metric sharing confirmed for campaign %s: %s; sending starts now",
                    campaign_ref, ",".join(confirmed.effective))
        if rt.sharer is not None:
            rt.sharer.kick(campaigns=[campaign_ref], reason="confirm")
        return confirmed

    def refresh_account(self, platform: str, account_id: str) -> tuple[bool, str]:
        """Refresh now: one account's pull, then (consented + confirmed) the share.
        At most once per account per 15 min; the Google Ads guard applies. Logged."""
        rt = self._require_runtime()
        collector = rt.collector
        now = self._clock.now()

        def refused(reason: str) -> tuple[bool, str]:
            self.audit("metrics_refresh_refused", f"Refresh now refused for {platform} "
                       f"account {account_id}: {reason}", category="metrics", result="refused",
                       platform=platform, account=account_id, detail={"reason": reason})
            return False, reason

        if collector is None or collector.target(platform, account_id) is None:
            return refused("no mapped entity in this account")
        if collector.running(platform, account_id):
            return refused("a pull of this account is still running")
        last = rt.db.query("SELECT requested_at FROM metric_refreshes WHERE platform = ? AND "
                           "account_id = ?", (platform, account_id))
        if last:
            wait = parse_ts(last[0]["requested_at"]) + REFRESH_INTERVAL - now
            if wait.total_seconds() > 0:
                minutes = int(wait.total_seconds() // 60) + 1
                return refused(f"refreshed less than 15 minutes ago; try again in about "
                               f"{minutes} min")
        if platform == "google_ads":
            self.activity.flush()
            allowed, used = metrics_budget.metrics_pull_allowed(rt.db, now, operations=1)
            if not allowed:
                return refused(f"the Google Ads daily operations guard is reached ({used} "
                               "today); metrics wait for the next quota day")
        with rt.db.transaction() as conn:
            conn.execute(
                "INSERT INTO metric_refreshes (platform, account_id, requested_at) VALUES "
                "(?, ?, ?) ON CONFLICT(platform, account_id) DO UPDATE SET "
                "requested_at = excluded.requested_at", (platform, account_id, ts(now)))
        task = collector.refresh_account(platform, account_id)
        if task is None:
            return refused("no mapped entity in this account")
        self.audit("metrics_refresh_requested", f"Refresh now: {platform} account "
                   f"{account_id} pull started (shared afterwards if consented)",
                   category="metrics", result="ok", platform=platform, account=account_id)
        return True, "Refresh started; the figures update when the pull finishes."

    def save_metric_consent(self, campaign_ref: str,
                            metrics: list[str]) -> consent_store.ConsentChange | None:
        """Store the tick set (validated against what the page offers). Raises
        :class:`agent.consent.ConsentError`. Additions wait for a confirm; a removal applies
        at once and wakes the sender when it queued a withdrawal."""
        rt = self._require_runtime()
        offered = [o.name for o in consent_store.offered_metrics(
            rt.mapping.bindings(campaign_ref))]
        change = consent_store.save_consent(
            rt.db, campaign_ref, metrics, offered=offered, now=self._clock.now(),
            activity=self.activity, campaign_name=self._campaign_name(campaign_ref))
        if change is not None:
            logger.info("metric sharing for campaign %s: %s (added %s, removed %s)%s",
                        campaign_ref, change.change, ",".join(change.added) or "-",
                        ",".join(change.removed) or "-",
                        "; withdrawal queued" if change.withdrawal_queued else "")
            if change.withdrawal_queued and rt.sharer is not None:
                rt.sharer.wake()
        return change

    # --- local reports (read-only) ------------------------------------------

    def _report_campaign(self, ref: str) -> dict[str, Any] | None:
        rt = self._rt
        if rt is None:
            return None
        return next((c for c in rt.catalogue.campaigns() if c["campaign_ref"] == ref), None)

    def campaign_report(self, ref: str, *, platform: str | None = None,
                        date_from: str | None = None,
                        date_to: str | None = None) -> report_data.CampaignReport | None:
        """The /reports/{ref} figures (decrypted in memory; nothing is written)."""
        rt = self._rt
        if rt is None or rt.cipher is None:
            return None
        return report_data.campaign_report(
            rt.db, rt.cipher, ref, mode=self._settings.rate_definitions,
            now=self._clock.now(), platform=platform, date_from=date_from,
            date_to=date_to, campaign=self._report_campaign(ref))

    def report_list(self) -> list[dict[str, Any]]:
        """/reports: every catalogue campaign plus any campaign that has (or had) a mapping,
        with the headline uplift per platform over every stored day."""
        rt = self._rt
        if rt is None or rt.cipher is None:
            return []
        catalogue = {c["campaign_ref"]: c for c in rt.catalogue.campaigns()}
        refs = list(catalogue) + [r for r in report_data.report_refs(rt.db)
                                  if r not in catalogue]
        out = []
        for ref in refs:
            report = report_data.campaign_report(
                rt.db, rt.cipher, ref, mode=self._settings.rate_definitions,
                now=self._clock.now(), campaign=catalogue.get(ref))
            out.append({"campaign_ref": ref, "campaign": catalogue.get(ref),
                        "report": report})
        return out

    def _campaign_name(self, ref: str | None) -> str | None:
        if ref is None or self.db is None:
            return None
        return campaign_names(self.db).get(ref, {}).get("campaign_name")

    # --- mapping ---------------------------------------------------

    def campaigns(self) -> list[dict[str, Any]]:
        """The catalogue (registered first), with mapped platforms and open windows."""
        rt = self._rt
        if rt is None:
            return []
        counts = open_window_count_by_campaign(rt.db)
        bound: dict[str, list[str]] = {}
        for r in rt.db.query("SELECT campaign_ref, platform FROM mapping_bindings "
                             "ORDER BY platform"):
            bound.setdefault(r["campaign_ref"], []).append(r["platform"])
        out = []
        for c in rt.catalogue.campaigns():
            c["open_windows"] = counts.get(c["campaign_ref"], 0)
            c["platforms"] = bound.get(c["campaign_ref"], [])
            out.append(c)
        return out

    def campaign(self, campaign_ref: str) -> dict[str, Any] | None:
        rt = self._rt
        if rt is None:
            return None
        found = next((c for c in self.campaigns() if c["campaign_ref"] == campaign_ref), None)
        if found is None:
            return None
        found["bindings"] = {
            platform: {
                "auth_slot_id": b.auth_slot_id, "account_id": b.account_id,
                "triggered": list(b.triggered), "untriggered": list(b.untriggered),
                "names": dict(b.names),
                "slot": self.resolve_auth_slot(b.auth_slot_id),
            }
            for platform, b in rt.mapping.bindings(campaign_ref).items()
        }
        found["windows"] = [w for w in open_windows(rt.db, self._clock.now())
                            if w["campaign_ref"] == campaign_ref]
        return found

    def _remember_plan(self, plan: MappingPlan) -> str | None:
        now = time.monotonic()
        for token, (_, created) in list(self._plans.items()):
            if now - created > PLAN_TTL_S:
                self._plans.pop(token, None)
        if not plan.ok:
            return None
        token = secrets.token_urlsafe(16)
        self._plans[token] = (plan, now)
        return token

    async def plan_mapping(
        self, campaign_ref: str, platform: str, *, auth_slot_id: str, account_id: str,
        triggered: str, untriggered: str,
    ) -> tuple[str | None, MappingPlan]:
        """Validate a binding against the platform and list what saving it changes.
        Writes nothing. Returns a one-time confirmation token when the plan is ok."""
        rt = self._require_runtime()
        slot = self.resolve_auth_slot(auth_slot_id) if auth_slot_id else None
        # Validation reads the platform: those calls are logged as the operator's.
        with call_scope(self.activity, actor="operator", purpose="mapping validation",
                        platform=platform, account=account_id.strip() or None,
                        campaign_ref=campaign_ref):
            plan = await rt.mapping.plan_save(
                campaign_ref, platform, auth_slot_id=auth_slot_id, account_id=account_id,
                triggered=parse_id_list(triggered), untriggered=parse_id_list(untriggered),
            )
        if auth_slot_id and slot is None:
            plan.errors.insert(0, f"auth slot {auth_slot_id} does not exist")
        elif slot is not None and slot["platform"] != platform:
            plan.errors.insert(0, f"auth slot {slot['label'] or auth_slot_id} is a "
                                  f"{slot['platform']} slot, not {platform}")
        elif slot is not None and not slot["configured"]:
            plan.errors.insert(0, f"auth slot {slot['label'] or auth_slot_id} has no auth yet")
        if campaign_ref not in {c["campaign_ref"] for c in self.campaigns()}:
            plan.errors.insert(0, "this campaign is not in the feed catalogue")
        self._audit_plan(plan)
        return self._remember_plan(plan), plan

    def _audit_plan(self, plan: MappingPlan) -> None:
        what = "removal" if plan.kind == "delete" else "change"
        self.audit(
            "mapping_planned",
            f"mapping {what} planned for {plan.platform}: "
            + (f"{len(plan.changes)} change(s) to confirm" if plan.ok
               else f"refused: {'; '.join(plan.errors)}"),
            category="mapping", platform=plan.platform, campaign_ref=plan.campaign_ref,
            account=plan.account_id or None, result="ok" if plan.ok else "rejected",
            detail={"kind": plan.kind, "auth_slot_id": plan.auth_slot_id,
                    "triggered": list(plan.triggered), "untriggered": list(plan.untriggered),
                    "errors": plan.errors,
                    "validations": [f"{v.entity_id}: {v.outcome.value}"
                                    for v in plan.validations],
                    "changes": [c.describe(plan.platform, plan.account_id)
                                for c in plan.changes],
                    "open_windows": plan.open_windows},
        )

    async def plan_mapping_delete(self, campaign_ref: str,
                                  platform: str) -> tuple[str | None, MappingPlan]:
        rt = self._require_runtime()
        plan = await rt.mapping.plan_delete(campaign_ref, platform)
        self._audit_plan(plan)
        return self._remember_plan(plan), plan

    async def apply_mapping(self, token: str) -> tuple[MappingPlan | None, ApplyResult]:
        """Apply a confirmed plan. A token is single-use and expires."""
        rt = self._require_runtime()
        entry = self._plans.pop(token, None)
        if entry is None or time.monotonic() - entry[1] > PLAN_TTL_S:
            self.audit("mapping_not_applied", "mapping confirmation refused: expired or "
                       "already used", category="mapping", result="rejected")
            return None, ApplyResult(False, "this confirmation expired or was already used; "
                                            "plan the change again")
        plan = entry[0]
        result = await rt.mapping.apply(plan, confirmed=True)
        verb = "saved" if plan.kind == "save" else "deleted"
        name = self._campaign_name(plan.campaign_ref) or plan.campaign_ref
        if result.applied:  # the persistent row was written in the apply transaction
            logger.info("mapping %s: %s / %s", verb, name, plan.platform)
        else:
            self.audit("mapping_not_applied",
                       f"mapping not applied ({plan.platform}): {result.reason}",
                       category="mapping", platform=plan.platform,
                       campaign_ref=plan.campaign_ref, result="rejected",
                       detail={"reason": result.reason})
        return plan, result

    def _require_runtime(self) -> _Runtime:
        if self._rt is None:
            raise RuntimeError("the connector runtime is not running")
        return self._rt

    # --- dashboard ----------------------------------------------------------------------

    def acknowledge_gap(self) -> bool:
        if self._rt is None:
            return False
        self._rt.health.acknowledge_gap()
        self.audit("replay_gap_acknowledged", "replay gap warning acknowledged",
                   category="feed", result="ok")
        return True

    def feed_state(self) -> dict[str, str]:
        rt = self._rt
        if rt is None:
            if self.runtime_error:
                return {"label": "Not running", "kind": "error", "detail": self.runtime_error}
            return {"label": "Not started", "kind": "neutral",
                    "detail": "Finish setup to connect to the feed."}
        h = rt.health
        if h.mode is FeedMode.CONNECTED:
            since = ts(h.connected_at) if h.connected_at else ""
            return {"label": "Connected", "kind": "ok", "detail": f"WebSocket since {since}"}
        if h.mode is FeedMode.REST_ONLY:
            return {"label": "Degraded: REST-only, up to 30 s delay", "kind": "warn",
                    "detail": "The WebSocket is unavailable; polling the feed over REST."}
        if h.mode is FeedMode.FATAL:
            text = self.fatal_auth.message if self.fatal_auth else (
                h.fatal.text if h.fatal else "fatal feed error")
            return {"label": "Stopped: action needed", "kind": "error", "detail": text}
        if h.mode is FeedMode.STOPPED:
            return {"label": "Stopped", "kind": "neutral", "detail": ""}
        last = (h.last_failure or {}).get("reason", "")
        return {"label": "Connecting…", "kind": "warn",
                "detail": f"last attempt: {last}" if last else ""}

    def dashboard_snapshot(self) -> dict[str, Any]:
        rt = self._rt
        now = self._clock.now()
        snap: dict[str, Any] = {
            "now": ts(now),
            "runtime_running": self.runtime_running(),
            "runtime_ready": self.runtime_ready(),
            "runtime_error": self.runtime_error,
            "agent_version": self._settings.agent_version,
            "dry_run": self._settings.dry_run,
            "feed_url": self._settings.feed_url,
            "max_window_minutes": self.max_window().minutes,
            "feed_state": self.feed_state(),
            "feed": None,
            "alerts": [],
            "open_windows": [],
            "recent_windows": [],
            "catalogue": [],
            "entities": [],
            "restart": None,
            "window_events": [],
            "storage": None,
            "activity": [],
            "fatal_auth": (
                {"code": self.fatal_auth.code, "message": self.fatal_auth.message,
                 "recoverable": self.fatal_auth.recoverable}
                if self.fatal_auth else None
            ),
        }
        try:
            snap["activity"] = self.recent_activity()
        except Exception:  # noqa: BLE001 - a display read must never break the page
            logger.exception("recent activity read failed")
        if rt is None:
            return snap
        feed = rt.health.snapshot(now)
        snap["feed"] = feed
        snap["alerts"] = list(feed["alerts"])
        try:
            snap["alerts"].extend(sharing_alerts(rt.db))
        except Exception:  # noqa: BLE001 - a display read must never break the page
            logger.exception("sharing alerts read failed")
        try:
            storage = self.storage()
            snap["storage"] = storage
            if storage["alert"]:
                snap["alerts"].append({
                    "level": "warning", "code": "DISK_SPACE",
                    "message": f"The disk holding connector.db is "
                               f"{storage['used_fraction'] * 100:.0f}% full "
                               f"({storage['disk_free_h']} free). Nothing is deleted by age "
                               "(the activity log and windows are kept); free space or grow "
                               "the disk before it fills.",
                })
        except Exception:  # noqa: BLE001 - a display read must never break the page
            logger.exception("storage read failed")
        notice = self.host_os().notice()
        if notice is not None:
            snap["alerts"].append(notice)
        try:
            snap["window_events"] = self.recent_window_events(limit=15)
            snap["open_windows"] = open_windows(rt.db, now)
            snap["recent_windows"] = recent_windows(rt.db, limit=5)
            snap["catalogue"] = self.campaigns()
            snap["entities"] = managed_entities(rt.db)
        except Exception:  # noqa: BLE001 - a display read must never break the page
            logger.exception("dashboard read failed")
        if rt.restart_report is not None:
            r = rt.restart_report
            snap["restart"] = {"closed": len(r.closed_windows), "open": len(r.open_windows),
                               "actions": len(r.actions), "failed": len(r.failed)}
        return snap

    def recent_window_events(self, limit: int = activity_query.MONITOR_SIZE) -> list[dict]:
        """The Live Monitor feed (newest first), read from the persistent activity log, so
        it survives a restart."""
        if self.db is None:
            return []
        self.activity.flush()
        return activity_query.monitor_events(self.db, limit=limit,
                                             names=campaign_names(self.db))

    def storage(self) -> dict[str, Any]:
        """``connector.db`` size, activity rows and the store disk's usage (dashboard)."""
        db_path = self.db.path if self.db is not None else None
        out = activity_query.disk_usage(self._settings.store_dir, db_path)
        out["db_h"] = activity_query.human_bytes(out["db_bytes"])
        out["disk_free_h"] = activity_query.human_bytes(out["disk_free"])
        out["disk_total_h"] = activity_query.human_bytes(out["disk_total"])
        head = activity_query.head(self.db) if self.db is not None else None
        out["activity_rows"] = head["id"] if head else 0
        out["activity_head"] = head
        return out


async def _wait_any(*events: asyncio.Event, timeout: float | None = None) -> None:
    waiters = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()


async def _relay(target: asyncio.Event, *sources: asyncio.Event) -> None:
    await _wait_any(*sources)
    target.set()


__all__ = [
    "AgentController",
    "FatalAuthState",
    "KeyCheck",
    "KeyValidation",
    "API_KEY_STORE_KEY",
    "FATAL_AUTH_MESSAGES",
    "FATAL_CLOSE_CODES",
    "FEED_KEY_PREFIX",
    "PLAN_TTL_S",
    "SLOT_PLATFORMS",
    "parse_id_list",
]
