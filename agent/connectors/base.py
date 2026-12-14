"""Base connector interface — per-account, per-platform enable/pause, state read, health.

A connector switches entities inside one platform account. The two mutating operations —
`enable` and `pause` — MUST be idempotent: enabling an already-enabled entity (or pausing an
already-paused one) is a no-op success, surfaced as `SKIPPED`, never an error.

Result model:
- `SUCCESS`  — the entity was mutated to the target state (or, under DRY_RUN, would be).
- `SKIPPED`  — the entity was already in the target state; no API mutation.
- `FAILED`   — never *returned*; a failure raises `ConnectorError` carrying one of the
               structured error codes below, so the caller can record and retry it.

`get_state` (v2) is a read-only lookup of one entity: normalised status, name and
the account the platform says owns it. Mapping validation is built on it
(`agent/connectors/validation.py`). Like every read it runs for real under DRY_RUN.

The error codes are local now (v2 reports no per-action result to Obsidio); every
platform-side exception a connector sees must still be mapped onto one of them so errors keep
their true cause.
"""

from __future__ import annotations

import abc
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any


class ConnectorResult(StrEnum):
    """Outcome of an idempotent enable/pause."""

    SUCCESS = "success"
    SKIPPED = "skipped"
    FAILED = "failed"


class ConnectorErrorCode(StrEnum):
    """Structured platform error codes (the protocol's §9.1 vocabulary, used locally)."""

    CREDENTIALS_EXPIRED = "CREDENTIALS_EXPIRED"
    CAMPAIGN_NOT_FOUND = "CAMPAIGN_NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    PLATFORM_ERROR = "PLATFORM_ERROR"
    #: Local only: the egress allowlist refused the request before any socket
    #: (:mod:`agent.net.egress`). Never retried in a window; a restore still retries.
    EGRESS_REFUSED = "EGRESS_REFUSED"
    #: Local only: the platform refused a change for missing permission (the entity exists:
    #: it was just read). Retried in a window with back-off, so a permission fixed meanwhile
    #: takes effect; shown with the fix in the activity log, the dashboard and an alert.
    NO_PERMISSION = "NO_PERMISSION"


# Codes worth retrying for an in-window enable. Credential, not-found and egress
# refusals are surfaced and left for the operator. (restores at window end retry every
# code.)
_RETRYABLE = frozenset({ConnectorErrorCode.RATE_LIMITED, ConnectorErrorCode.PLATFORM_ERROR,
                        ConnectorErrorCode.NO_PERMISSION})


@dataclass(frozen=True)
class HealthcheckResult:
    """Outcome of a credential probe (`healthcheck`).

    Carries more than a bare bool so the local UI can tell the operator *why* a probe
    failed (e.g. a malformed account ID that never reaches the platform vs. a genuine
    credential rejection). `ok` is the §8-status truth; `code` is the §9.1 code on
    failure (None on success); `detail` is a short human-readable line for the UI.

    `__bool__` returns `ok`, so the historic ``if await connector.healthcheck():`` and
    truthy checks keep working unchanged.
    """

    ok: bool
    detail: str
    code: ConnectorErrorCode | None = None

    def __bool__(self) -> bool:
        return self.ok


class ConnectorError(Exception):
    """A platform failure carrying a structured §9.1 code.

    Raised instead of returning `ConnectorResult.FAILED` so callers must handle it.
    """

    def __init__(
        self,
        code: ConnectorErrorCode,
        message: str,
        *,
        entity_id: str | None = None,
    ) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message
        self.entity_id = entity_id

    @property
    def retryable(self) -> bool:
        """Whether an in-window enable should be retried."""
        return self.code in _RETRYABLE


class EntityStatus(StrEnum):
    """Platform status normalised across the four platforms.

    Only ``ACTIVE`` and ``PAUSED`` entities may be mapped. ``DRAFT`` (DV360 IOs never
    activated) and ``ARCHIVED`` (removed, deleted, archived or scheduled for deletion) are
    refused, as is ``OTHER`` (any status this build does not recognise).
    """

    ACTIVE = "active"
    PAUSED = "paused"
    DRAFT = "draft"
    ARCHIVED = "archived"
    OTHER = "other"

    @property
    def switchable(self) -> bool:
        return self in (EntityStatus.ACTIVE, EntityStatus.PAUSED)


@dataclass(frozen=True)
class EntityState:
    """One entity as the platform reports it (read-only, `Connector.get_state`)."""

    entity_id: str
    status: EntityStatus
    raw_status: str  # the platform's own value, for display and logs
    name: str | None
    account_id: str  # the owning account as reported by the platform, bare form


#: Upper bounds for the mapping pickers: a list stops there and says it was cut
#: (the operator then filters, or pastes ids).
MAX_LISTED_ACCOUNTS = 1000
MAX_LISTED_ENTITIES = 5000


@dataclass(frozen=True)
class AccountInfo:
    """One account an auth slot can see (mapping picker; read-only).

    ``account_id`` is in the form the mapping stores (bare: no ``act_``, no dashes).
    ``selectable`` is False for an account the mapping can't use as it stands, with the
    reason in ``note`` (e.g. a Google Ads account reached through a manager the slot doesn't
    name, or a closed account). ``manager_id`` is the Google Ads manager it was found under.
    """

    account_id: str
    name: str | None = None
    status: str | None = None
    currency: str | None = None
    manager_id: str | None = None
    selectable: bool = True
    note: str | None = None


@dataclass(frozen=True)
class EntityInfo:
    """One entity at the mapped level (campaign; DV360 insertion order) as an account lists
    it (mapping picker).

    A pre-filter only: Check and preview still validates every picked entity with
    :meth:`Connector.get_state`. ``kind`` is display detail (Google Ads channel type,
    Meta objective).
    """

    entity_id: str
    name: str | None
    status: EntityStatus
    raw_status: str
    kind: str | None = None


@dataclass(frozen=True)
class AccountFacts:
    """An account's reporting currency (ISO 4217) and IANA time zone.

    Either may be None when the platform did not say; the collector then stores nothing
    for that account (``MISCONFIGURED``), because a day can't be placed without a zone.
    """

    currency: str | None
    timezone: str | None


@dataclass(frozen=True)
class Listing:
    """A list call's result. ``truncated``: the platform had more than the cap returned."""

    items: tuple[Any, ...]
    truncated: bool = False
    note: str | None = None


class Connector(abc.ABC):
    """Abstract per-account, per-platform connector.

    `enable`/`pause` are idempotent; `get_state` reads one entity; `healthcheck` reports
    whether the held credentials can currently reach the account. `list_accounts` /
    `list_entities` feed the mapping pickers and are read-only.
    """

    #: Wire platform name this connector serves (`google_ads`, `meta`, …).
    platform: str

    @abc.abstractmethod
    async def enable(self, entity_id: str) -> ConnectorResult:
        """Idempotently bring `entity_id` to the platform's enabled state.

        Returns `SUCCESS` if a mutation was applied, `SKIPPED` if it was already
        enabled. Raises `ConnectorError` (§9.1) on failure.
        """

    @abc.abstractmethod
    async def pause(self, entity_id: str) -> ConnectorResult:
        """Idempotently bring `entity_id` to the platform's paused state.

        Returns `SUCCESS` if a mutation was applied, `SKIPPED` if it was already
        paused. Raises `ConnectorError` (§9.1) on failure.
        """

    @abc.abstractmethod
    async def get_state(self, entity_id: str) -> EntityState:
        """Read one entity: normalised status, name, owning account.

        Read-only, and run for real under DRY_RUN. Raises ``ConnectorError`` with
        ``CAMPAIGN_NOT_FOUND`` when the entity does not exist at this connector's level
        (campaign; insertion order on DV360) inside the bound account, and with the mapped
        code for any other platform failure.
        """

    @abc.abstractmethod
    async def healthcheck(self) -> HealthcheckResult:
        """Probe whether the held credentials are currently valid (§8 status).

        Returns a :class:`HealthcheckResult` (truthy when healthy) so a caller that only
        needs the boolean can keep using it directly, while the UI can surface the §9.1
        code / detail explaining a failure rather than a blanket "rejected by platform".
        """

    async def auth_healthcheck(self) -> HealthcheckResult:
        """Probe whether the held **auth** is valid, WITHOUT touching any one account.

        This is the "Test connection" check for an owner-level **auth slot** — the operator
        enters auth only (no account id, which comes from the local mapping), so there is no
        account to probe yet. It validates the token/OAuth alone (e.g. Meta ``GET /me``,
        Google ``list_accessible_customers``). Account reachability is a *separate* concern
        checked against the mapped ``account_id`` — see :meth:`check_account`.

        The base implementation delegates to :meth:`healthcheck`; a connector whose
        ``healthcheck`` is account-bound (Google Ads pings a specific ``customer_id``)
        overrides this with a genuinely account-free probe.
        """
        return await self.healthcheck()

    async def check_account(self) -> HealthcheckResult:
        """Probe whether the (auth + mapped ``account_id``) pair can actually REACH the account.

        An auth set that is valid in isolation can still be paired with a mapped
        ``account_id`` it has no access to (e.g. ``GET /act_{ad_account_id}`` fails). A
        connector that builds but cannot reach its account must report **not-ok** here
        instead of a false green. The default delegates to :meth:`healthcheck` for
        connectors whose ordinary probe is already account-bound; the Meta connector
        overrides it (its ``/me`` probe is account-free).
        """
        return await self.healthcheck()

    async def list_accounts(self) -> Listing:
        """The accounts the held auth can reach, as :class:`AccountInfo` (read-only).

        Works on an auth-only instance (:meth:`from_auth`). Runs for real under DRY_RUN.
        Raises ``ConnectorError`` (§9.1) on failure; a connector without a list call raises
        ``PLATFORM_ERROR`` and the UI falls back to typed ids.
        """
        raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                             f"{getattr(self, 'platform', '?')} cannot list accounts")

    async def list_entities(self, account_id: str) -> Listing:
        """The mapped-level entities of ``account_id``, as :class:`EntityInfo` (read-only).

        ``account_id`` is explicit, so an auth-only instance can list any account its auth
        reaches. Non-switchable entities (DRAFT, archived) are included where the platform
        returns them, so the picker can show them greyed.
        """
        raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                             f"{getattr(self, 'platform', '?')} cannot list entities")

    @abc.abstractmethod
    async def fetch_metrics(
        self, account_id: str, entity_ids: Sequence[str], date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        """RAW per-day metric rows for ``entity_ids`` of ``account_id``.

        **One batched pull per account**: every entity in one query or report, over the
        inclusive date range (account days). Each returned dict is one (entity, day) row
        carrying ``entity_id``, ``date`` (``YYYY-MM-DD``), ``entity_name`` (the platform's
        current name, or None), optionally ``currency`` / ``timezone`` when the platform
        returns them on the row, and the platform's own metric keys, cost included.

        The canonical names, types and the financial tripwire live in one auditable place,
        ``agent.metrics.normalize``; the connector stays a thin platform-API wrapper.
        Read-only, so it runs for real under DRY_RUN. Raises ``ConnectorError`` (§9.1).
        """

    async def account_facts(self, account_id: str) -> AccountFacts:
        """The account's currency and time zone (read-only, cached by the collector)."""
        raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                             f"{getattr(self, 'platform', '?')} cannot read account facts")


__all__ = [
    "AccountFacts",
    "AccountInfo",
    "Connector",
    "EntityInfo",
    "Listing",
    "MAX_LISTED_ACCOUNTS",
    "MAX_LISTED_ENTITIES",
    "EntityState",
    "EntityStatus",
    "ConnectorError",
    "ConnectorErrorCode",
    "ConnectorResult",
    "HealthcheckResult",
]
