"""Google Ads connector — the first real platform integration.

Implements idempotent enable/pause against the Google Ads API (§6.1) for one
advertiser, plus the §9.1 exception → error-code mapping.

Entity type: every mapped `google_ads` entity is a **campaign** (the mapped level).
Google Ads campaigns, ad groups and ads all use bare numeric IDs, so the level is a
property of the local mapping, not of the id. The status read/mutate are isolated in
`_get_status` / `_set_status`, so ad-group / ad handling is a localized add later.

The google-ads library is imported lazily (only when a real API client is built),
so unit tests can mock the connector without the package installed. DRY_RUN runs
the full path — auth, status read, exception mapping — but replaces the mutation
with a log line, returning SUCCESS (lets the whole path be exercised without
touching real ad accounts).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date
from typing import Any

from agent.activity.calls import platform_call
from agent.connectors.base import (
    MAX_LISTED_ACCOUNTS,
    MAX_LISTED_ENTITIES,
    AccountFacts,
    AccountInfo,
    Connector,
    ConnectorError,
    ConnectorErrorCode,
    ConnectorResult,
    EntityInfo,
    EntityState,
    EntityStatus,
    HealthcheckResult,
    Listing,
)

logger = logging.getLogger(__name__)

# Pinned API version (the version this protocol targets, §7.4). Pinning keeps the
# service/type bindings deterministic across google-ads library upgrades.
API_VERSION = "v23"

#: Every Google Ads token refresh goes to this endpoint, the one Google OAuth host on the
#: egress allowlist (also reached through Private Google Access on the GCP install). The
#: google-ads library's own default is ``https://accounts.google.com/o/oauth2/token``,
#: which is NOT allowed, so the credentials are always built here with this URI.
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"

# Google Ads campaign.status enum names (CampaignStatusEnum).
_ENABLED = "ENABLED"
_PAUSED = "PAUSED"
_REMOVED = "REMOVED"

#: campaign.status → normalised EntityStatus. UNKNOWN/UNSPECIFIED → OTHER.
_ENTITY_STATUS = {
    _ENABLED: EntityStatus.ACTIVE,
    _PAUSED: EntityStatus.PAUSED,
    _REMOVED: EntityStatus.ARCHIVED,
}

#: Mapping pickers. The account hierarchy is read from each accessible customer
#: (``customer_client``, ``level <= 1``: the customer itself and its direct children), with
#: that customer as the login customer. Campaigns come from ``search_stream``.
_MAX_ACCOUNT_ROOTS = 50
CUSTOMER_CLIENT_QUERY = (
    "SELECT customer_client.id, customer_client.descriptive_name, customer_client.manager, "
    "customer_client.status, customer_client.level, customer_client.currency_code "
    "FROM customer_client WHERE customer_client.level <= 1"
)
CAMPAIGN_LIST_QUERY = (
    "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type "
    "FROM campaign WHERE campaign.status IN ('ENABLED', 'PAUSED')"
)

#: Credential keys required to build a real client. The developer token is NOT required:
#: Google sunset developer tokens on 2026-09-09 and grants API access per
#: Google Cloud project (the one that owns the OAuth client). A legacy token is still sent
#: when the slot has one; without one, no ``developer-token`` header is sent at all.
REQUIRED_CREDENTIAL_KEYS = (
    "client_id",
    "client_secret",
    "refresh_token",
    "customer_id",
)

#: Owner-level AUTH keys (local auth slot) — the account ``customer_id`` is NOT here; it
#: comes from the local mapping. ``login_customer_id`` (the MCC) is part of the auth, optional.
REQUIRED_AUTH_KEYS = (
    "client_id",
    "client_secret",
    "refresh_token",
)

# GoogleAdsFailure error_code oneof names (§9.1 mapping).
_AUTH_ONEOFS = frozenset({"authentication_error", "authorization_error"})
_RATE_ONEOFS = frozenset({"quota_error"})

# Metrics: raw row key → GAQL select field. The row is keyed by the LEFT side
# (the §4.3 names, plus ``cost_micros`` and the two local-only exact-rate inputs);
# ``agent.metrics.normalize`` turns them into canonical values (micros → major units,
# fractions → percent). Cost is collected locally (shared only with consent).
#
# NOTE(verify-live): one invalid GAQL field fails the whole query; the v23 paths below
# are to be checked in a live read session against a test customer.
_METRIC_FIELD_MAP: dict[str, str] = {
    "impressions": "metrics.impressions",
    "clicks": "metrics.clicks",
    "ctr": "metrics.ctr",
    "engagements": "metrics.engagements",
    "interaction_rate": "metrics.interaction_rate",
    "video_trueview_views": "metrics.video_trueview_views",
    "video_quartile_p25_rate": "metrics.video_quartile_p25_rate",
    "video_quartile_p50_rate": "metrics.video_quartile_p50_rate",
    "video_quartile_p75_rate": "metrics.video_quartile_p75_rate",
    "video_quartile_p100_rate": "metrics.video_quartile_p100_rate",
    "view_through_conversions": "metrics.view_through_conversions",
    "conversions": "metrics.conversions",
    "all_conversions": "metrics.all_conversions",
    "cost_micros": "metrics.cost_micros",
    "engagement_rate": "metrics.engagement_rate",
    "video_trueview_view_rate": "metrics.video_trueview_view_rate",
}

#: Campaign ids per GAQL ``IN (...)`` list (a query stays far below Google's size limit).
_METRICS_IDS_PER_QUERY = 1000

ACCOUNT_FACTS_QUERY = "SELECT customer.currency_code, customer.time_zone FROM customer LIMIT 1"


def build_metrics_query(entity_ids: list[str], date_from: date, date_to: date) -> str:
    """The batched GAQL for one account: every mapped campaign, one row per campaign-day.

    Ids are validated numeric and the dates come from the local clock, so nothing untrusted
    reaches the query text."""
    if not entity_ids or not all(_looks_like_campaign_id(e) for e in entity_ids):
        raise ValueError("metrics query needs numeric campaign ids")
    select = ", ".join([
        "campaign.id", "campaign.name", "segments.date", "customer.currency_code",
        "customer.time_zone", *_METRIC_FIELD_MAP.values(),
    ])
    ids = ", ".join(str(int(e)) for e in entity_ids)
    return (
        f"SELECT {select} FROM campaign WHERE campaign.id IN ({ids}) "
        f"AND segments.date BETWEEN '{date_from.isoformat()}' AND '{date_to.isoformat()}'"
    )


def _looks_like_campaign_id(entity_id: str) -> bool:
    """Whether `entity_id` could be a real Google Ads campaign id (numeric int64)."""
    return isinstance(entity_id, str) and entity_id.isdigit()


def _normalize_account_id(value: Any) -> str | None:
    """Strip dashes/whitespace from a Google Ads account id (customer / login customer).

    Google Ads account IDs are ten-digit numbers operators conventionally write with
    dashes (``123-456-7890``), but the API — and `GoogleAdsClient.load_from_dict`'s own
    `login_customer_id` validator — require the bare digits (``1234567890``). A dashed
    `login_customer_id` makes client construction raise `ValueError` *before any network
    call*, which is the instant "credentials rejected" the operator UI reported. We
    normalize at the connector boundary so a pasted-with-dashes id Just Works regardless
    of how the credentials arrived (UI form, migrated file, etc.). Returns None for an
    empty value so an absent optional id stays absent.
    """
    if value is None:
        return None
    cleaned = "".join(ch for ch in str(value) if ch not in "- \t")
    return cleaned or None


def _grpc_code_name(exc: Exception) -> str | None:
    """Best-effort gRPC status name for an exception (real or test double).

    `GoogleAdsException` wraps the failing RPC on `.error`; a bare `grpc.RpcError`
    exposes `.code()` directly. Returns the status name (e.g. ``RESOURCE_EXHAUSTED``)
    or None.
    """
    candidate = getattr(exc, "error", exc)
    code_fn = getattr(candidate, "code", None)
    if not callable(code_fn):
        return None
    try:
        code = code_fn()
    except Exception:  # noqa: BLE001 — defensive; a misbehaving double must not mask the error
        return None
    return getattr(code, "name", None) or str(code)


def _error_oneofs(errors: Any) -> set[str]:
    """Collect the set `error_code` oneof names from a GoogleAdsFailure's errors.

    Mirrors the real proto access `error.error_code.WhichOneof("error_code")`.
    """
    names: set[str] = set()
    try:
        iterator = iter(errors)
    except TypeError:
        return names
    for err in iterator:
        code = getattr(err, "error_code", None)
        if code is None:
            continue
        # Raw protobuf (and our test doubles) expose `WhichOneof` directly. The real
        # google-ads library with use_proto_plus=True wraps `error_code` in a proto-plus
        # message whose `WhichOneof` lives on the underlying `._pb` — without this the
        # oneof is invisible and every real auth/quota error degrades to PLATFORM_ERROR.
        which_target = code
        if not hasattr(code, "WhichOneof") and hasattr(code, "_pb"):
            which_target = code._pb
        which = getattr(which_target, "WhichOneof", None)
        if callable(which):
            try:
                name = which("error_code")
            except Exception:  # noqa: BLE001
                name = None
            if name:
                names.add(name)
    return names


#: Access-level failures → what the operator should do (per-project access model).
#: Since 2026-09-09 Google grants Google Ads API access per **Google Cloud project** (the
#: project that owns the OAuth client): Test access (test accounts only) is automatic when
#: the API is enabled; real accounts need Explorer (or higher), applied for on the project's
#: Google Ads API Overview page. v25+ returns CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION for
#: a Test-access project, v24 and earlier ACTION_NOT_PERMITTED. The DEVELOPER_TOKEN_* codes
#: only appear for a slot that still sends a legacy token.
APPLY_FOR_EXPLORER_HINT = (
    "Your Google Cloud project only has Test access to the Google Ads API, which works with "
    "Google Ads test accounts only. Apply for Explorer access in your Cloud project: open "
    "the Google Ads API Overview page (console.cloud.google.com/google/ads-apis/overview) of "
    "the project that owns this slot's OAuth client and, under Upgrade access level, apply "
    "for Explorer. Google usually approves it within minutes; then try again."
)
_LEGACY_TOKEN_HINT = (
    "Google Ads rejected the developer token stored on this slot. Developer tokens were "
    "retired on 9 September 2026: clear the Developer token field on the slot, Save, and "
    "try again. Access now comes from your Google Cloud project (Explorer access)."
)
_DEVELOPER_TOKEN_HINTS = (
    ("CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION", APPLY_FOR_EXPLORER_HINT),
    ("ACTION_NOT_PERMITTED", APPLY_FOR_EXPLORER_HINT),
    ("DEVELOPER_TOKEN_NOT_APPROVED", APPLY_FOR_EXPLORER_HINT),
    ("developer token is not approved", APPLY_FOR_EXPLORER_HINT),
    ("DEVELOPER_TOKEN_PROHIBITED", _LEGACY_TOKEN_HINT),
    ("DEVELOPER_TOKEN_NOT_ON_ALLOWLIST", _LEGACY_TOKEN_HINT),
    ("DEVELOPER_TOKEN_INVALID", _LEGACY_TOKEN_HINT),
)


def developer_token_hint(text: str) -> str | None:
    """The plain-language explanation when ``text`` names an API-access problem (a
    Test-access Cloud project, or a legacy developer token Google refuses)."""
    low = text.lower()
    for needle, hint in _DEVELOPER_TOKEN_HINTS:
        if needle.lower() in low:
            return hint
    return None


def map_google_ads_exception(exc: Exception, entity_id: str | None = None) -> ConnectorError:
    """Map a Google Ads / auth exception onto a structured §9.1 ConnectorError.

    Detection is structural (duck-typed) so it works against both the real library
    classes and lightweight test doubles shaped like them:
    - OAuth refresh failure (`google.auth.exceptions.RefreshError`) → CREDENTIALS_EXPIRED
    - `GoogleAdsException` auth/authorization error → CREDENTIALS_EXPIRED
    - `quota_error` / gRPC RESOURCE_EXHAUSTED → RATE_LIMITED
    - gRPC NOT_FOUND → CAMPAIGN_NOT_FOUND
    - anything else → PLATFORM_ERROR
    """
    if isinstance(exc, ConnectorError):
        return exc

    type_name = type(exc).__name__
    if "RefreshError" in type_name:
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"OAuth refresh token rejected: {exc}",
            entity_id=entity_id,
        )

    failure = getattr(exc, "failure", None)
    errors = getattr(failure, "errors", None) if failure is not None else None
    grpc_name = _grpc_code_name(exc)

    # API-access problems are plain-language whatever error family carries them; the
    # code is CREDENTIALS_EXPIRED (not retryable: an access level does not fix itself).
    access_hint = developer_token_hint(str(exc)) if (errors is not None or grpc_name) else None
    if access_hint:
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"{access_hint} (Google Ads: {exc})",
            entity_id=entity_id,
        )

    if errors is not None:
        oneofs = _error_oneofs(errors)
        if oneofs & _AUTH_ONEOFS or grpc_name in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            hint = developer_token_hint(str(exc))
            return ConnectorError(
                ConnectorErrorCode.CREDENTIALS_EXPIRED,
                f"{hint} (Google Ads: {exc})" if hint
                else f"Google Ads rejected credentials: {exc}",
                entity_id=entity_id,
            )
        if oneofs & _RATE_ONEOFS or grpc_name == "RESOURCE_EXHAUSTED":
            return ConnectorError(
                ConnectorErrorCode.RATE_LIMITED,
                f"Google Ads throttled the request: {exc}",
                entity_id=entity_id,
            )
        if grpc_name == "NOT_FOUND":
            return ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"Google Ads entity not found: {exc}",
                entity_id=entity_id,
            )
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"Google Ads error: {exc}",
            entity_id=entity_id,
        )

    if grpc_name is not None:
        mapping = {
            "UNAUTHENTICATED": ConnectorErrorCode.CREDENTIALS_EXPIRED,
            "PERMISSION_DENIED": ConnectorErrorCode.CREDENTIALS_EXPIRED,
            "RESOURCE_EXHAUSTED": ConnectorErrorCode.RATE_LIMITED,
            "NOT_FOUND": ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
        }
        code = mapping.get(grpc_name, ConnectorErrorCode.PLATFORM_ERROR)
        return ConnectorError(
            code, f"Google Ads RPC failed ({grpc_name}): {exc}", entity_id=entity_id
        )

    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"Unexpected Google Ads failure: {exc}",
        entity_id=entity_id,
    )


def _map_google_ads_import_error(exc: ImportError) -> ConnectorError:
    """Classify a failed ``import google.ads.googleads.client`` (§9.1 PLATFORM_ERROR).

    Distinguishes two very different causes so the operator isn't sent chasing a phantom
    ``pip install``:

    - The google-ads **package itself is absent** (the import couldn't find ``google`` or
      any ``google.ads*`` module) → the helpful install hint.
    - The package is present but **failed to load** — a conflicting/broken dependency
      (e.g. a missing/incompatible ``grpc``/``protobuf``), or a bare ``ImportError`` with
      no module name (e.g. "cannot import name …") → surface the underlying error instead
      of mislabeling it "not installed".

    The split is driven by ``ImportError.name`` (the module Python couldn't import):
    ``google`` / ``google.ads*`` means our package is missing; anything else (or no name)
    means it loaded far enough to fail on something else.
    """
    missing = getattr(exc, "name", None) or ""
    package_absent = missing == "google" or missing.startswith("google.ads")
    if package_absent:
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            "google-ads library not installed; `pip install .[connectors]`",
        )
    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"google-ads import failed: {exc}",
    )


@dataclass(frozen=True)
class AccessRoot:
    """One customer a Google sign-in reaches directly (``ListAccessibleCustomers``)."""

    customer_id: str
    name: str | None = None
    manager: bool = False
    status: str | None = None
    client_accounts: int = 0
    sub_managers: int = 0
    error: str | None = None  # its hierarchy could not be read


class GoogleAdsConnector(Connector):
    """Idempotent enable/pause for one advertiser's Google Ads campaigns."""

    platform = "google_ads"

    def __init__(
        self,
        *,
        developer_token: str | None = None,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        customer_id: str,
        login_customer_id: str | None = None,
        dry_run: bool = False,
        client: Any | None = None,
    ) -> None:
        # Legacy only: sent when filled, never when blank.
        self._developer_token = (developer_token or "").strip() or None
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        # Normalize to bare digits: operators paste dashed IDs (123-456-7890), but the
        # API and the client's own login_customer_id validator require 1234567890.
        self._customer_id = _normalize_account_id(customer_id) or str(customer_id)
        self._login_customer_id = _normalize_account_id(login_customer_id)
        self._dry_run = dry_run
        self._client = client  # may be injected (tests); else built lazily from creds

    @classmethod
    def from_credentials(
        cls, creds: dict[str, Any], *, dry_run: bool = False
    ) -> GoogleAdsConnector:
        """Build from a per-advertiser credential dict (registry entry point)."""
        missing = [k for k in REQUIRED_CREDENTIAL_KEYS if not creds.get(k)]
        if missing:
            raise ValueError(
                f"google_ads credentials missing required key(s): {', '.join(missing)}"
            )
        return cls(
            developer_token=creds.get("developer_token"),
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            refresh_token=creds["refresh_token"],
            customer_id=creds["customer_id"],
            login_customer_id=creds.get("login_customer_id"),
            dry_run=dry_run,
        )

    @classmethod
    def from_auth(cls, auth: dict[str, Any], *, dry_run: bool = False) -> GoogleAdsConnector:
        """Build from an owner-level **auth** dict with NO account id (local auth slot).

        Used by the auth-slot "Test connection" path: the operator enters only the OAuth
        credentials + optional MCC ``login_customer_id``; the per-account ``customer_id``
        comes from the local mapping and is absent here, so only :meth:`auth_healthcheck` (which
        does not need a ``customer_id``) is meaningful on the returned instance.
        """
        missing = [k for k in REQUIRED_AUTH_KEYS if not auth.get(k)]
        if missing:
            raise ValueError(
                f"google_ads auth missing required key(s): {', '.join(missing)}"
            )
        return cls(
            developer_token=auth.get("developer_token"),
            client_id=auth["client_id"],
            client_secret=auth["client_secret"],
            refresh_token=auth["refresh_token"],
            customer_id="",  # no account at auth-slot level — set per mapping
            login_customer_id=auth.get("login_customer_id"),
            dry_run=dry_run,
        )

    # --- public idempotent operations -------------------------------------------------

    async def enable(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_ENABLED)

    async def pause(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_PAUSED)

    async def get_state(self, entity_id: str) -> EntityState:
        """Read one campaign (status, name, owning customer) — read-only, for mapping validation.

        The GAQL query is ``FROM campaign`` under the bound ``customer_id``, so only a
        campaign inside that customer is found; ``customer.id`` is read back as the owner.
        """
        if not self._customer_id:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no customer id bound", entity_id=entity_id
            )
        if not _looks_like_campaign_id(entity_id):
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"google_ads entity id {entity_id!r} is not a numeric campaign id",
                entity_id=entity_id,
            )
        try:
            async with platform_call("google_ads", "GoogleAdsService/Search"):
                row = await self._get_state_row(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every platform exception
            raise map_google_ads_exception(exc, entity_id) from exc
        if row is None:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"campaign {entity_id} not found in customer {self._customer_id}",
                entity_id=entity_id,
            )
        raw = str(row.get("status") or "")
        return EntityState(
            entity_id=str(entity_id),
            status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER),
            raw_status=raw,
            name=row.get("name"),
            account_id=_normalize_account_id(row.get("customer_id")) or "",
        )

    async def healthcheck(self) -> HealthcheckResult:
        """Lightweight credential probe for §8 status reporting.

        Every failure is run through `map_google_ads_exception` so the §9.1 code is
        preserved — in particular a client-*construction* error (e.g. a malformed account
        id that the library rejects before any RPC) maps to PLATFORM_ERROR, NOT
        CREDENTIALS_EXPIRED. The previous bool-only version collapsed both into the same
        "rejected" signal, which the UI then rendered as the misleading "credentials
        rejected by platform" even when nothing had ever reached Google.
        """
        try:
            async with platform_call("google_ads", "GoogleAdsService/Search"):
                await self._ping()
        except Exception as exc:  # noqa: BLE001 — map then report unhealthy
            err = map_google_ads_exception(exc)
            logger.info(
                "google_ads healthcheck failed customer=%s code=%s: %s",
                self._customer_id,
                err.code.value,
                err.message,
            )
            return HealthcheckResult(ok=False, detail=err.message, code=err.code)
        return HealthcheckResult(ok=True, detail="credentials valid")

    async def auth_healthcheck(self) -> HealthcheckResult:
        """Account-FREE auth probe for an owner-level auth slot.

        The ordinary :meth:`healthcheck` pings a specific ``customer_id``; an auth slot has
        no account yet, so this calls ``CustomerService.list_accessible_customers`` instead,
        which validates the OAuth credentials (and the MCC ``login_customer_id`` if set)
        without naming any one account. Every failure is mapped through
        :func:`map_google_ads_exception` so a construction error (e.g. a malformed MCC id)
        surfaces as ``PLATFORM_ERROR`` with the real reason, not a blanket "rejected".
        """
        try:
            async with platform_call("google_ads",
                                     "CustomerService/ListAccessibleCustomers"):
                await asyncio.to_thread(self._auth_ping_blocking)
        except Exception as exc:  # noqa: BLE001 — map then report unhealthy
            err = map_google_ads_exception(exc)
            logger.info(
                "google_ads auth healthcheck failed code=%s: %s", err.code.value, err.message
            )
            return HealthcheckResult(ok=False, detail=err.message, code=err.code)
        return HealthcheckResult(ok=True, detail="auth valid")

    # --- mapping pickers (read-only) -----------------------------------------

    async def list_accounts(self) -> Listing:
        """Client accounts the auth reaches, with the manager each is reached through.

        ``CustomerService.ListAccessibleCustomers``, then ``customer_client`` (level <= 1)
        under each accessible customer (and under the slot's ``login_customer_id``). Manager
        accounts are not listed (they hold no campaigns). An account is selectable only when
        this slot can reach it as configured: through the slot's manager when it names one,
        directly when it names none (a wrong or missing MCC is the USER_PERMISSION_DENIED
        trap). A customer whose hierarchy can't be read is skipped and named in the note.
        """
        try:
            async with platform_call("google_ads", "CustomerService/ListAccessibleCustomers"):
                names = await self._list_accessible_customers()
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every platform exception
            raise map_google_ads_exception(exc) from exc
        roots: list[str] = []
        login = self._login_customer_id
        for name in ([login] if login else []) + [str(n).rsplit("/", 1)[-1] for n in names]:
            cid = _normalize_account_id(name)
            if cid and cid.isdigit() and cid not in roots:
                roots.append(cid)

        found: dict[str, AccountInfo] = {}
        skipped: list[str] = []
        first_error: ConnectorError | None = None
        for root in roots[:_MAX_ACCOUNT_ROOTS]:
            try:
                async with platform_call("google_ads", "GoogleAdsService/SearchStream"):
                    rows = await self._customer_clients(root)
            except Exception as exc:  # noqa: BLE001 — map, then skip this customer
                err = map_google_ads_exception(exc)
                if err.code is ConnectorErrorCode.RATE_LIMITED:
                    raise err from exc
                first_error = first_error or err
                skipped.append(f"{root}: {err.code.value}")
                continue
            for row in rows:
                if row.get("manager"):
                    continue
                cid = _normalize_account_id(row.get("id")) or ""
                if not cid:
                    continue
                via = root if int(row.get("level") or 0) >= 1 else None
                info = self._account_info(row, cid, via)
                current = found.get(cid)
                if current is None or (info.selectable and not current.selectable):
                    found[cid] = info
            if len(found) >= MAX_LISTED_ACCOUNTS:
                break
        if not found and first_error is not None:
            raise first_error
        accounts = list(found.values())
        note = ("Not readable: " + "; ".join(skipped)) if skipped else None
        return Listing(tuple(accounts[:MAX_LISTED_ACCOUNTS]),
                       truncated=len(accounts) > MAX_LISTED_ACCOUNTS
                       or len(roots) > _MAX_ACCOUNT_ROOTS, note=note)

    async def list_access_roots(self) -> list[AccessRoot]:
        """How this sign-in reaches accounts: every accessible customer, with
        whether it is a manager (MCC) and how many client accounts sit directly under it.

        Shown after "Sign in with Google" so the operator picks the manager to use (or
        none) instead of guessing the Manager (MCC) customer ID. Read-only.
        """
        try:
            async with platform_call("google_ads", "CustomerService/ListAccessibleCustomers"):
                names = await self._list_accessible_customers()
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every platform exception
            raise map_google_ads_exception(exc) from exc
        out: list[AccessRoot] = []
        for name in names[:_MAX_ACCOUNT_ROOTS]:
            cid = _normalize_account_id(str(name).rsplit("/", 1)[-1]) or ""
            if not cid.isdigit() or any(r.customer_id == cid for r in out):
                continue
            try:
                async with platform_call("google_ads", "GoogleAdsService/SearchStream"):
                    rows = await self._customer_clients(cid)
            except Exception as exc:  # noqa: BLE001 — shown as unreadable, not fatal
                err = map_google_ads_exception(exc)
                if err.code is ConnectorErrorCode.RATE_LIMITED:
                    raise err from exc
                out.append(AccessRoot(customer_id=cid, error=err.message))
                continue
            me = next((r for r in rows if int(r.get("level") or 0) == 0), {})
            clients = [r for r in rows if int(r.get("level") or 0) >= 1]
            out.append(AccessRoot(
                customer_id=cid, name=me.get("descriptive_name") or None,
                manager=bool(me.get("manager")), status=str(me.get("status") or "") or None,
                client_accounts=sum(1 for r in clients if not r.get("manager")),
                sub_managers=sum(1 for r in clients if r.get("manager")),
            ))
        out.sort(key=lambda r: (not r.manager, (r.name or "").lower(), r.customer_id))
        return out

    def _account_info(self, row: dict[str, Any], cid: str, via: str | None) -> AccountInfo:
        login = self._login_customer_id
        status = str(row.get("status") or "") or None
        if login:
            reachable = via == login or (via is None and cid == login)
        else:
            reachable = via is None
        note: str | None = None
        if status and status != _ENABLED:
            note = f"account status {status}"
        elif not reachable and login:
            how = "directly" if via is None else f"through manager {via}"
            note = f"reached {how}, but this auth slot uses manager {login}"
        elif not reachable:
            note = (f"reached through manager {via}: enter {via} as the auth slot's "
                    "Manager (MCC) customer ID, or choose it on the slot's Check access page")
        elif via:
            note = f"through manager {via}"
        return AccountInfo(
            account_id=cid, name=row.get("descriptive_name") or None, status=status,
            currency=row.get("currency_code") or None, manager_id=via,
            selectable=reachable and (status in (None, _ENABLED)), note=note,
        )

    async def list_entities(self, account_id: str) -> Listing:
        """ENABLED and PAUSED campaigns of one customer (GAQL via ``search_stream``)."""
        cid = _normalize_account_id(account_id) or ""
        if not cid.isdigit():
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                                 f"google_ads customer id {account_id!r} is not numeric")
        try:
            async with platform_call("google_ads", "GoogleAdsService/SearchStream"):
                rows = await self._campaign_rows(cid)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every platform exception
            raise map_google_ads_exception(exc) from exc
        items = []
        for row in rows[:MAX_LISTED_ENTITIES]:
            raw = str(row.get("status") or "")
            items.append(EntityInfo(
                entity_id=str(row.get("id")), name=row.get("name"),
                status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER), raw_status=raw,
                kind=row.get("channel") or None,
            ))
        return Listing(tuple(items), truncated=len(rows) > MAX_LISTED_ENTITIES)

    # Picker seams (mocked in tests; the blocking calls below reach the real API).
    async def _list_accessible_customers(self) -> list[str]:
        """Resource names, e.g. ``customers/4440001111``."""
        return await asyncio.to_thread(self._list_accessible_blocking)

    async def _customer_clients(self, root: str) -> list[dict[str, Any]]:
        """``customer_client`` rows under ``root`` (with ``root`` as login customer)."""
        return await asyncio.to_thread(self._customer_clients_blocking, root)

    async def _campaign_rows(self, customer_id: str) -> list[dict[str, Any]]:
        """``{id, name, status, channel}`` per ENABLED/PAUSED campaign (cap + 1 rows)."""
        return await asyncio.to_thread(self._campaign_rows_blocking, customer_id)

    def _list_accessible_blocking(self) -> list[str]:
        client = self._get_client()
        customer_service = client.get_service("CustomerService", version=API_VERSION)
        return list(customer_service.list_accessible_customers().resource_names)

    def _customer_clients_blocking(self, root: str) -> list[dict[str, Any]]:
        config = self._client_config()
        config["login_customer_id"] = root
        client = _build_client(config)
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        out: list[dict[str, Any]] = []
        for batch in ga_service.search_stream(customer_id=root, query=CUSTOMER_CLIENT_QUERY):
            for row in batch.results:
                cc = row.customer_client
                out.append({
                    "id": str(cc.id), "descriptive_name": cc.descriptive_name,
                    "manager": bool(cc.manager), "status": cc.status.name,
                    "level": int(cc.level), "currency_code": cc.currency_code,
                })
        return out

    def _campaign_rows_blocking(self, customer_id: str) -> list[dict[str, Any]]:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        out: list[dict[str, Any]] = []
        for batch in ga_service.search_stream(customer_id=customer_id,
                                              query=CAMPAIGN_LIST_QUERY):
            for row in batch.results:
                out.append({
                    "id": str(row.campaign.id), "name": row.campaign.name,
                    "status": row.campaign.status.name,
                    "channel": row.campaign.advertising_channel_type.name,
                })
                if len(out) > MAX_LISTED_ENTITIES:
                    return out
        return out

    # --- metrics (read-only) -----------------------------------------------

    async def fetch_metrics(
        self, account_id: str, entity_ids, date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        """Every mapped campaign of one customer in ONE ``SearchStream`` (1 operation per
        1000 campaigns, counted by the Google Ads budget guard), with cost and the customer's
        currency and time zone.

        Read-only, so it runs for real under DRY_RUN. Non-numeric ids can't name a
        campaign and are left out (logged). Maps every failure to §9.1.
        """
        cid = _normalize_account_id(account_id) or ""
        if not cid.isdigit():
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                                 f"google_ads customer id {account_id!r} is not numeric")
        ids = [str(e).strip() for e in entity_ids]
        bad = [e for e in ids if not _looks_like_campaign_id(e)]
        if bad:
            logger.warning("google_ads metrics: non-numeric campaign id(s) left out: %s", bad)
        ids = list(dict.fromkeys(e for e in ids if _looks_like_campaign_id(e)))
        if not ids or date_from > date_to:
            return []
        rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), _METRICS_IDS_PER_QUERY):
            chunk = ids[start:start + _METRICS_IDS_PER_QUERY]
            try:
                async with platform_call("google_ads", "GoogleAdsService/SearchStream"):
                    rows.extend(await self._fetch_metrics(cid, chunk, date_from, date_to))
            except ConnectorError:
                raise
            except Exception as exc:  # noqa: BLE001 — map every platform exception to §9.1
                raise map_google_ads_exception(exc) from exc
        return rows

    async def _fetch_metrics(
        self, customer_id: str, entity_ids: list[str], date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        """Platform seam — mocked in tests. Defaults to the blocking GAQL stream."""
        return await asyncio.to_thread(
            self._fetch_metrics_blocking, customer_id, entity_ids, date_from, date_to
        )

    async def account_facts(self, account_id: str) -> AccountFacts:
        """``customer.currency_code`` + ``customer.time_zone`` (1 operation; cached 24 h)."""
        cid = _normalize_account_id(account_id) or ""
        if not cid.isdigit():
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                                 f"google_ads customer id {account_id!r} is not numeric")
        try:
            async with platform_call("google_ads", "GoogleAdsService/SearchStream"):
                data = await self._account_facts(cid)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise map_google_ads_exception(exc) from exc
        return AccountFacts(currency=data.get("currency") or None,
                            timezone=data.get("timezone") or None)

    async def _account_facts(self, customer_id: str) -> dict[str, Any]:
        """Platform seam — mocked in tests."""
        return await asyncio.to_thread(self._account_facts_blocking, customer_id)

    # --- core read-then-act -----------------------------------------------------------------

    async def _reconcile_to(self, entity_id: str, *, target: str) -> ConnectorResult:
        """Fetch current status, then mutate only if it differs (idempotent)."""
        # Google Ads campaign IDs are numeric int64. A non-numeric mapped id can't name
        # a real campaign — surface it as CAMPAIGN_NOT_FOUND (§9.1: "Mapped platform ID
        # invalid → flag the PlatformMapping") rather than letting int() crash into a
        # confusing PLATFORM_ERROR. Short-circuits before any API/auth call.
        if not _looks_like_campaign_id(entity_id):
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"google_ads entity id {entity_id!r} is not a numeric campaign id",
                entity_id=entity_id,
            )
        try:
            async with platform_call("google_ads", "GoogleAdsService/Search"):
                status = await self._get_status(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every platform exception to §9.1
            raise map_google_ads_exception(exc, entity_id) from exc

        if status is None or status == _REMOVED:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"campaign {entity_id} not found (status={status})",
                entity_id=entity_id,
            )

        if status == target:
            logger.info(
                "google_ads entity=%s already %s (customer=%s) — skipped",
                entity_id,
                target,
                self._customer_id,
            )
            return ConnectorResult.SKIPPED

        if self._dry_run:
            logger.warning("DRY RUN: would mutate entity %s to %s", entity_id, target)
            return ConnectorResult.SUCCESS

        try:
            async with platform_call("google_ads", "CampaignService/MutateCampaigns"):
                await self._set_status(entity_id, target)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise map_google_ads_exception(exc, entity_id) from exc

        logger.info(
            "google_ads entity=%s set %s -> %s (customer=%s)",
            entity_id,
            status,
            target,
            self._customer_id,
        )
        return ConnectorResult.SUCCESS

    # --- platform seams (overridden / mocked in tests) ----------------------------------

    async def _get_status(self, entity_id: str) -> str | None:
        """Return the campaign.status enum name (e.g. ``ENABLED``) or None if absent."""
        return await asyncio.to_thread(self._get_status_blocking, entity_id)

    async def _set_status(self, entity_id: str, target: str) -> None:
        await asyncio.to_thread(self._set_status_blocking, entity_id, target)

    async def _get_state_row(self, entity_id: str) -> dict[str, Any] | None:
        """``{status, name, customer_id}`` of one campaign, or None if absent."""
        return await asyncio.to_thread(self._get_state_row_blocking, entity_id)

    async def _ping(self) -> None:
        await asyncio.to_thread(self._ping_blocking)

    # --- blocking google-ads calls (real API; not exercised in unit tests) --------------

    def _get_status_blocking(self, entity_id: str) -> str | None:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        query = (
            "SELECT campaign.id, campaign.status FROM campaign "
            f"WHERE campaign.id = {int(entity_id)}"
        )
        response = ga_service.search(customer_id=self._customer_id, query=query)
        for row in response:
            return row.campaign.status.name
        return None

    def _get_state_row_blocking(self, entity_id: str) -> dict[str, Any] | None:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        query = (
            "SELECT campaign.id, campaign.name, campaign.status, customer.id FROM campaign "
            f"WHERE campaign.id = {int(entity_id)}"
        )
        response = ga_service.search(customer_id=self._customer_id, query=query)
        for row in response:
            return {
                "status": row.campaign.status.name,
                "name": row.campaign.name,
                "customer_id": str(row.customer.id),
            }
        return None

    def _set_status_blocking(self, entity_id: str, target: str) -> None:
        from google.protobuf import field_mask_pb2

        client = self._get_client()
        campaign_service = client.get_service("CampaignService", version=API_VERSION)
        status_enum = client.get_type("CampaignStatusEnum", version=API_VERSION).CampaignStatus
        operation = client.get_type("CampaignOperation", version=API_VERSION)
        campaign = operation.update
        campaign.resource_name = campaign_service.campaign_path(self._customer_id, entity_id)
        campaign.status = getattr(status_enum, target)
        # Mask only `status` — including the immutable `resource_name` identity field
        # in the mask can trip FIELD_MASK validation.
        client.copy_from(operation.update_mask, field_mask_pb2.FieldMask(paths=["status"]))
        campaign_service.mutate_campaigns(
            customer_id=self._customer_id, operations=[operation]
        )

    def _fetch_metrics_blocking(
        self, customer_id: str, entity_ids: list[str], date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        query = build_metrics_query(entity_ids, date_from, date_to)
        rows: list[dict[str, Any]] = []
        for batch in ga_service.search_stream(customer_id=customer_id, query=query):
            for row in batch.results:
                out: dict[str, Any] = {
                    "entity_id": str(row.campaign.id),
                    "entity_name": row.campaign.name,
                    "date": row.segments.date,
                    "currency": row.customer.currency_code,
                    "timezone": row.customer.time_zone,
                }
                for out_key, field in _METRIC_FIELD_MAP.items():
                    out[out_key] = getattr(row.metrics, field.split(".", 1)[1])
                rows.append(out)
        return rows

    def _account_facts_blocking(self, customer_id: str) -> dict[str, Any]:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        for batch in ga_service.search_stream(customer_id=customer_id,
                                              query=ACCOUNT_FACTS_QUERY):
            for row in batch.results:
                return {"currency": row.customer.currency_code,
                        "timezone": row.customer.time_zone}
        return {}

    def _ping_blocking(self) -> None:
        client = self._get_client()
        ga_service = client.get_service("GoogleAdsService", version=API_VERSION)
        ga_service.search(
            customer_id=self._customer_id,
            query="SELECT customer.id FROM customer LIMIT 1",
        )

    def _auth_ping_blocking(self) -> None:
        """Account-free auth probe: list the customers the credentials can access.

        ``CustomerService.list_accessible_customers`` needs no ``customer_id`` — it returns
        the resource names the authenticated user (under the configured ``login_customer_id``
        if any) can reach — so it validates auth alone for an owner-level slot.
        """
        client = self._get_client()
        customer_service = client.get_service("CustomerService", version=API_VERSION)
        customer_service.list_accessible_customers()

    def _client_config(self) -> dict[str, Any]:
        """Build the `GoogleAdsClient.load_from_dict` config (extracted so it is testable).

        `login_customer_id` is included **only** when set (an over-set/wrong MCC yields
        USER_PERMISSION_DENIED); when absent the key is omitted so
        a directly-accessed account is reached without a manager.
        """
        config: dict[str, Any] = {
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "refresh_token": self._refresh_token,
            "use_proto_plus": True,
        }
        if self._developer_token:
            # A legacy token from before the 2026-09-09 sunset: still sent, until a
            # future API version rejects it.
            config["developer_token"] = self._developer_token
        else:
            # No token: the library still requires the key to exist, and
            # ``use_cloud_org_for_api_access`` makes it send NO developer-token header
            # (access then comes from the OAuth client's Cloud project).
            config["developer_token"] = ""
            config["use_cloud_org_for_api_access"] = True
        if self._login_customer_id:
            config["login_customer_id"] = self._login_customer_id
        return config

    def _get_client(self) -> Any:
        """Lazily build the real GoogleAdsClient. Imported here so tests need no package."""
        if self._client is not None:
            return self._client
        self._client = _build_client(self._client_config())
        return self._client


def _build_client(config: dict[str, Any]) -> Any:
    """Build a real ``GoogleAdsClient`` from a :meth:`GoogleAdsConnector._client_config` dict.

    Equivalent to ``GoogleAdsClient.load_from_dict(config)``, except for the credentials:
    ``load_from_dict`` gives the library's default token URI (``accounts.google.com``, not
    on the egress allowlist) and has no setting to change it, so the installed-app
    credentials are built with the library's own helper and :data:`GOOGLE_TOKEN_URI`.
    That helper refreshes once at construction, as ``load_from_dict`` does; every later
    refresh (the gRPC auth plugin) uses the same credentials object, so the same URI.
    Imported here so tests need no package.
    """
    try:
        from google.ads.googleads import oauth2
        from google.ads.googleads.client import GoogleAdsClient
    except ImportError as exc:
        raise _map_google_ads_import_error(exc) from exc
    credentials = oauth2.get_installed_app_credentials(
        config["client_id"],
        config["client_secret"],
        config["refresh_token"],
        token_uri=GOOGLE_TOKEN_URI,
    )
    return GoogleAdsClient(
        credentials=credentials,
        developer_token=config["developer_token"],
        login_customer_id=config.get("login_customer_id"),
        use_proto_plus=config["use_proto_plus"],
        use_cloud_org_for_api_access=config.get("use_cloud_org_for_api_access"),
    )


__all__ = [
    "AccessRoot",
    "GOOGLE_TOKEN_URI",
    "build_metrics_query",
    "GoogleAdsConnector",
    "developer_token_hint",
    "map_google_ads_exception",
    "_map_google_ads_import_error",
]
