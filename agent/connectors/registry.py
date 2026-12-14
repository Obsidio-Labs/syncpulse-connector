"""Local auth slots and connector instantiation (v2).

Nothing about platform access comes from Obsidio (protocol §10 item 2):

- **Auth slots are local.** The operator creates them in the agent; each gets a random local
  id and is stored in the encrypted store under ``auth_slot:{id}``:

      {
        "platform": "google_ads",
        "label": "Publicis MCC-A",
        "developer_token": "…", "client_id": "…", "client_secret": "…",
        "refresh_token": "…", "login_customer_id": "0987654321"
      }

  The entry holds auth only (plus a manager id such as Google's ``login_customer_id``), never
  a per-account id. Slot ids are random, not sequential, so a deleted slot's id is never
  reused by a new slot that a stale mapping could then silently bind to.
- **The account comes from the local mapping** (``mapping_bindings.account_id``, one account
  per platform per campaign). The registry composes the connector's flat credential dict
  from (slot auth, account id) under the platform's account field name (``_ACCOUNT_FIELD``).
  Account ids are ``.strip()``-ed first (a pasted trailing space once broke ``check_account``).

The cache key is ``(auth_slot_id, account_id)``: one slot (e.g. an MCC) serves many accounts,
and without the account in the key one account's connector could be served for another.
A failed build is never cached, so a corrected retry builds fresh.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from agent.connectors.base import Connector
from agent.connectors.dv360 import DV360Connector
from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import MetaConnector
from agent.connectors.tiktok import TikTokConnector
from agent.storage.encrypted_store import EncryptedStore

logger = logging.getLogger(__name__)

#: Factory per wire platform name. All four agent platforms (google_ads/meta/dv360/tiktok)
#: have built connectors registered below.
ConnectorFactory = Callable[[dict[str, Any]], Connector]

#: Encrypted-store key prefix for one local auth slot.
AUTH_SLOT_KEY_PREFIX = "auth_slot:"

#: Reserved (non-secret) metadata keys in an auth-slot entry — stripped before the remaining
#: auth fields are composed into the connector credential dict.
_AUTH_META_KEYS = frozenset({"platform", "label"})

#: Per-platform name of the connector credential field the mapped ``account_id`` fills.
#: Google Ads' ``customer_id`` is the client account *under* the MCC (``login_customer_id``,
#: which is part of the auth entry); Meta's ``ad_account_id`` is the ad account.
_ACCOUNT_FIELD: dict[str, str] = {
    "google_ads": "customer_id",
    "meta": "ad_account_id",
    "dv360": "advertiser_id",
    "tiktok": "advertiser_id",
}


#: A local slot id: 1–32 lowercase hex/alnum characters (generated ids are 12 hex chars).
_SLOT_ID_RE = re.compile(r"^[a-z0-9]{1,32}$")


def is_valid_auth_slot_id(slot_id: object) -> bool:
    return isinstance(slot_id, str) and _SLOT_ID_RE.match(slot_id) is not None


def new_auth_slot_id() -> str:
    """A fresh random local slot id (48 bits; never derived from anything)."""
    return secrets.token_hex(6)


def auth_slot_key(slot_id: str) -> str:
    if not is_valid_auth_slot_id(slot_id):
        raise ValueError(f"invalid auth slot id {slot_id!r}")
    return AUTH_SLOT_KEY_PREFIX + slot_id


def parse_auth_slot_key(key: str) -> str | None:
    """Return the slot id from an ``auth_slot:{id}`` store key, or None."""
    if not key.startswith(AUTH_SLOT_KEY_PREFIX):
        return None
    slot_id = key[len(AUTH_SLOT_KEY_PREFIX) :]
    return slot_id if is_valid_auth_slot_id(slot_id) else None


def normalize_account_id(account_id: object) -> str:
    """The account id as the registry uses it: a stripped string ('' when missing)."""
    return str(account_id).strip() if account_id is not None else ""


#: Cache / warn-once key: an auth slot paired with a specific account.
CacheKey = tuple[str, str]


class ConnectorUnavailableReason(StrEnum):
    """Why the registry could not produce a connector.

    - ``AWAITING_REGISTRATION`` (benign): no auth slot is stored under that id (never filled,
      or deleted), or the platform has no connector in this build.
    - ``MISCONFIGURED`` (real problem): the slot is for a **different platform**, the
      connector **build failed**, or the binding is **missing** its slot id or account id.
    """

    AWAITING_REGISTRATION = "awaiting_registration"
    MISCONFIGURED = "misconfigured"


class ConnectorRegistry:
    """Loads auth by local ``auth_slot_id`` and pairs it with a mapped account id."""

    def __init__(
        self,
        *,
        store: EncryptedStore,
        dry_run: bool = True,
        factories: dict[str, ConnectorFactory] | None = None,
        auth_factories: dict[str, ConnectorFactory] | None = None,
    ) -> None:
        self._store = store
        self._dry_run = dry_run
        self._factories: dict[str, ConnectorFactory] = factories or {
            "google_ads": lambda creds: GoogleAdsConnector.from_credentials(
                creds, dry_run=dry_run
            ),
            "meta": lambda creds: MetaConnector.from_credentials(creds, dry_run=dry_run),
            "dv360": lambda creds: DV360Connector.from_credentials(creds, dry_run=dry_run),
            "tiktok": lambda creds: TikTokConnector.from_credentials(creds, dry_run=dry_run),
        }
        # Auth-only factories: build from slot auth with NO account (the slot's "Test
        # connection" path). Injectable for tests.
        self._auth_factories: dict[str, ConnectorFactory] = auth_factories or {
            "google_ads": lambda auth: GoogleAdsConnector.from_auth(auth, dry_run=dry_run),
            "meta": lambda auth: MetaConnector.from_auth(auth, dry_run=dry_run),
            "dv360": lambda auth: DV360Connector.from_auth(auth, dry_run=dry_run),
            "tiktok": lambda auth: TikTokConnector.from_auth(auth, dry_run=dry_run),
        }
        self._cache: dict[CacheKey, Connector] = {}
        # Cache keys already warned about, so a missing slot logs once, not on every call.
        self._missing_logged: set[CacheKey] = set()

    def get(
        self, auth_slot_id: str | None, platform: str, account_id: str | None
    ) -> Connector | None:
        """Return a cached/instantiated connector for (slot, account), or None.

        ``None`` means "not configured" and is never an error that should crash a caller.
        :meth:`get_with_reason` says why.
        """
        return self.get_with_reason(auth_slot_id, platform, account_id)[0]

    def get_with_reason(
        self, auth_slot_id: str | None, platform: str, account_id: str | None
    ) -> tuple[Connector | None, ConnectorUnavailableReason | None]:
        """Like :meth:`get`, plus WHY a connector is unavailable. A failed build is never
        cached."""
        account = normalize_account_id(account_id)
        if not auth_slot_id or not account:
            self._warn_once(
                (auth_slot_id or "", account),
                "binding not actionable: missing %s (platform=%s)",
                "account_id" if auth_slot_id else "auth_slot_id",
                platform,
            )
            return None, ConnectorUnavailableReason.MISCONFIGURED

        key: CacheKey = (auth_slot_id, account)
        cached = self._cache.get(key)
        if cached is not None:
            return cached, None

        factory = self._factories.get(platform)
        if factory is None:
            self._warn_once(
                key, "no connector for platform=%s (auth_slot=%s)", platform, auth_slot_id
            )
            return None, ConnectorUnavailableReason.AWAITING_REGISTRATION

        creds, reason = self._compose_credentials(auth_slot_id, platform, account, key)
        if creds is None:
            return None, reason

        try:
            connector = factory(creds)
        except Exception:
            # Not cached: the next attempt rebuilds cleanly (no poisoning state).
            logger.exception(
                "failed to build %s connector for auth_slot=%s account_id=%s",
                platform, auth_slot_id, account,
            )
            return None, ConnectorUnavailableReason.MISCONFIGURED

        self._cache[key] = connector
        logger.info(
            "connector ready auth_slot=%s platform=%s account_id=%s",
            auth_slot_id, platform, account,
        )
        return connector, None

    def build_transient(self, platform: str, creds: dict[str, Any]) -> Connector:
        """Build a connector from explicit flat ``creds`` WITHOUT touching the cache.

        Raises ``ValueError`` if the platform has no factory or the creds are incomplete.
        """
        factory = self._factories.get(platform)
        if factory is None:
            raise ValueError(f"no connector for platform {platform!r}")
        return factory(creds)

    def build_transient_for_account(
        self, platform: str, auth_fields: dict[str, Any], account_id: str
    ) -> Connector:
        """Build an uncached connector from slot auth + an account id.

        The mapping-validation path before a binding is saved. The account id is
        stripped. Raises ``ValueError`` like :meth:`build_transient`.
        """
        creds = {k: v for k, v in auth_fields.items() if k not in _AUTH_META_KEYS}
        account_field = _ACCOUNT_FIELD.get(platform)
        if account_field is None:
            raise ValueError(f"no connector for platform {platform!r}")
        creds[account_field] = normalize_account_id(account_id)
        return self.build_transient(platform, creds)

    def build_transient_auth(self, platform: str, auth_fields: dict[str, Any]) -> Connector:
        """Build an AUTH-ONLY connector (no account) WITHOUT touching the cache.

        The auth slot "Test connection" entry point. Raises ``ValueError`` if the platform
        has no factory or the auth is incomplete.
        """
        builder = self._auth_factories.get(platform)
        if builder is None:
            raise ValueError(f"no connector for platform {platform!r}")
        return builder(auth_fields)

    def invalidate_auth_slot(self, auth_slot_id: str) -> None:
        """Drop every cached connector built from one slot (it changed or was deleted)."""
        stale = [k for k in self._cache if k[0] == auth_slot_id]
        for k in stale:
            self._cache.pop(k, None)
        self._missing_logged = {k for k in self._missing_logged if k[0] != auth_slot_id}

    def clear_cache(self) -> None:
        """Forget every cached connector."""
        self._cache.clear()
        self._missing_logged.clear()

    def read_auth_slot(self, auth_slot_id: str) -> dict[str, Any] | None:
        """The stored slot entry, or None (also None for an invalid id)."""
        if not is_valid_auth_slot_id(auth_slot_id):
            return None
        data = self._store.read(auth_slot_key(auth_slot_id))
        return data if isinstance(data, dict) else None

    # --- internals ----------------------------------------------------------------------

    def _compose_credentials(
        self, auth_slot_id: str, platform: str, account_id: str, key: CacheKey
    ) -> tuple[dict[str, Any] | None, ConnectorUnavailableReason | None]:
        """Flat connector creds from slot auth + account, or ``(None, reason)``."""
        auth = self.read_auth_slot(auth_slot_id)
        if auth is None:
            self._warn_once(
                key, "no local auth slot %s (store key auth_slot:%s)", auth_slot_id,
                auth_slot_id,
            )
            return None, ConnectorUnavailableReason.AWAITING_REGISTRATION
        # A slot is bound to one platform. A mismatch means a mis-made binding: refuse rather
        # than build a Meta client from Google auth.
        registered_platform = auth.get("platform")
        if registered_platform != platform:
            self._warn_once(
                key,
                "auth slot %s is for platform=%s but the binding is platform=%s; not "
                "building a connector",
                auth_slot_id, registered_platform, platform,
            )
            return None, ConnectorUnavailableReason.MISCONFIGURED

        creds = {k: v for k, v in auth.items() if k not in _AUTH_META_KEYS}
        account_field = _ACCOUNT_FIELD.get(platform)
        if account_field is not None:
            creds[account_field] = account_id
        return creds, None

    def _warn_once(self, key: CacheKey, msg: str, *args: Any) -> None:
        if key in self._missing_logged:
            return
        self._missing_logged.add(key)
        logger.warning(msg, *args)


__all__ = [
    "AUTH_SLOT_KEY_PREFIX",
    "ConnectorRegistry",
    "ConnectorUnavailableReason",
    "auth_slot_key",
    "is_valid_auth_slot_id",
    "new_auth_slot_id",
    "normalize_account_id",
    "parse_auth_slot_key",
]
