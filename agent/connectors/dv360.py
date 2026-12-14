"""DV360 (Display & Video 360) connector — enable/pause Insertion Orders.

The third real platform integration, built to the same :class:`Connector` shape as
``google_ads.py`` / ``meta.py``. DV360's toggle-able entity is the **Insertion Order**
(IO); its id is the ``platform_entity_id`` on the managed mapping (§6.2). The wire-supplied
``account_id`` is the DV360 **advertiser id**, and every API path scopes on it
(``/advertisers/{advertiser_id}/insertionOrders/{io_id}``) — mirroring SyncPulse's own
DV360 integration, which is the live-validated reference.

Transport is the **Display & Video 360 API v4** over raw REST/JSON via ``httpx`` (already a
core dependency), NOT google-api-python-client. The OAuth refresh token is exchanged for a
short-lived access token by a plain ``POST`` to Google's token endpoint (the refresh-token
grant) — behaviourally identical to the backend's google-auth ``Credentials.refresh``, but
async and dependency-light so the whole path is exercisable through ``httpx.MockTransport``
without a network call. (Deliberate deviation from the backend's google-auth/requests stack:
same refresh-token grant, same v4 REST shapes, just httpx — consistent with the Meta
connector's "httpx, no SDK" approach.)

**API conventions mirrored exactly from the backend (the Meta ``act_`` lesson — match the
real API's field/enum convention, don't assume):**

- The IO status field is ``entityStatus`` (camelCase) on the IO resource; its enum values are
  ``ENTITY_STATUS_ACTIVE`` / ``ENTITY_STATUS_PAUSED``. Idempotency compares the read-back
  ``entityStatus`` against the target enum — exactly what the backend ``get_entity_status``
  reads and ``_set_status`` writes.
- A mutation is a ``PATCH`` with query ``updateMask=entityStatus`` and body
  ``{"entityStatus": "<enum>"}``.
- DV360 advertiser ids are **bare numeric** — no ``act_``-style prefix (the Meta gotcha does
  NOT apply here; the IO/advertiser ids go on the wire and into the URL verbatim). Confirmed
  against the backend resolver and a real read during live validation.

Entity-type opacity (same note as the other connectors): the protocol carries only an opaque
``platform_entity_id`` (§6.2); the agent treats every ``dv360`` entity as an Insertion Order.

DRY_RUN mirrors the other connectors: the full read + decision path runs (token exchange,
status GET, error mapping), but the mutating PATCH is replaced with a log line and ``SUCCESS``
is returned — so the enable *direction* is validated without ever serving. ``check_account``
and ``auth_healthcheck`` are read-only and run for real even under DRY_RUN.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import TYPE_CHECKING, Any

from agent.activity.calls import instrument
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
from agent.net import egress

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

# Pinned to Display & Video 360 API v4. v3 is sunset and 404s, so the base URL MUST be v4+
# — asserted in the test suite to catch an accidental downgrade.
API_VERSION = "v4"
DV360_API_BASE = f"https://displayvideo.googleapis.com/{API_VERSION}"
OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"

# DV360 InsertionOrder.entityStatus enum values (mirrors the backend service).
_STATUS_ACTIVE = "ENTITY_STATUS_ACTIVE"
_STATUS_PAUSED = "ENTITY_STATUS_PAUSED"
# Statuses an IO can be GET-readable in but which we cannot enable/pause toward — treated as
# "not a live IO" (§9.1 CAMPAIGN_NOT_FOUND), mirroring Google REMOVED / Meta DELETED.
_TERMINAL_STATUSES = frozenset(
    {"ENTITY_STATUS_DELETED", "ENTITY_STATUS_ARCHIVED", "ENTITY_STATUS_SCHEDULED_FOR_DELETION"}
)
_STATUS_DRAFT = "ENTITY_STATUS_DRAFT"

#: IO entityStatus → normalised EntityStatus. A DRAFT IO has never been activated:
#: enabling it would be its first-ever activation, so mapping validation refuses it.
_ENTITY_STATUS = {
    _STATUS_ACTIVE: EntityStatus.ACTIVE,
    _STATUS_PAUSED: EntityStatus.PAUSED,
    _STATUS_DRAFT: EntityStatus.DRAFT,
    **{status: EntityStatus.ARCHIVED for status in _TERMINAL_STATUSES},
}

#: Mapping pickers: page size (the v4 maximum is 200), a partner cap and the IO
#: filter. DRAFT IOs are listed so the picker can show them greyed.
_LIST_PAGE_SIZE = 100
_MAX_LIST_PAGES = 60
_MAX_PARTNERS = 50
_IO_LIST_FILTER = (
    'entityStatus="ENTITY_STATUS_ACTIVE" OR entityStatus="ENTITY_STATUS_PAUSED" '
    'OR entityStatus="ENTITY_STATUS_DRAFT"'
)
#: Advertiser statuses the picker greys out.
_UNUSABLE_ADVERTISER_STATUSES = _TERMINAL_STATUSES

#: Credential keys required to build a connector via the registry (auth + the wire account).
#: ``partner_id`` is optional/non-secret and unused by any call (every call scopes on the
#: advertiser) — carried for completeness only, mirroring the backend ``DV360Credentials``.
REQUIRED_CREDENTIAL_KEYS = ("refresh_token", "client_id", "client_secret", "advertiser_id")

#: Owner-level AUTH keys (local auth slot) — the per-account ``advertiser_id`` is NOT here; it
#: comes from the local mapping. ``partner_id`` is optional.
REQUIRED_AUTH_KEYS = ("refresh_token", "client_id", "client_secret")

# Google canonical status strings (error.status) that map to each §9.1 code. DV360 REST
# returns ``{"error": {"code", "message", "status"}}`` with an HTTP status that usually
# matches; we key on both the HTTP code and the canonical ``status`` string for robustness.
_CREDENTIALS_STATUSES = frozenset({"UNAUTHENTICATED", "PERMISSION_DENIED"})
_NOT_FOUND_STATUSES = frozenset({"NOT_FOUND"})
_RATE_LIMIT_STATUSES = frozenset({"RESOURCE_EXHAUSTED"})
# OAuth token-endpoint errors that mean the refresh token / client is no longer good.
_OAUTH_CREDENTIAL_ERRORS = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})


def _extract_error(response: httpx.Response) -> dict[str, Any] | None:
    """Best-effort parse of the ``error`` object from a DV360 REST error response."""
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        return None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return error
    return None


def map_dv360_error(response: httpx.Response, entity_id: str | None = None) -> ConnectorError:
    """Map a non-2xx DV360 REST response onto a structured §9.1 ``ConnectorError``.

    Classification keys on the canonical ``error.status`` string when present (e.g.
    ``PERMISSION_DENIED``, ``NOT_FOUND``, ``RESOURCE_EXHAUSTED``) and falls back to the HTTP
    status code:

    - 401 / ``UNAUTHENTICATED``, 403 / ``PERMISSION_DENIED`` → ``CREDENTIALS_EXPIRED``
      (mirrors the Google Ads connector mapping both auth + authorization to expired creds)
    - 404 / ``NOT_FOUND`` (IO or advertiser absent/inaccessible) → ``CAMPAIGN_NOT_FOUND``
    - 429 / ``RESOURCE_EXHAUSTED`` (quota / rate limit) → ``RATE_LIMITED``
    - anything else, incl. 5xx with no parseable error body → ``PLATFORM_ERROR``
    """
    status_code = response.status_code
    error = _extract_error(response)
    status_str = error.get("status") if isinstance(error, dict) else None
    message = (
        error.get("message")
        if isinstance(error, dict)
        else (response.text or "")[:200]
    )
    detail = f"{message} (http={status_code} status={status_str})"

    if status_code in (401, 403) or status_str in _CREDENTIALS_STATUSES:
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"DV360 rejected credentials: {detail}",
            entity_id=entity_id,
        )
    if status_code == 404 or status_str in _NOT_FOUND_STATUSES:
        return ConnectorError(
            ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
            f"DV360 entity not found or inaccessible: {detail}",
            entity_id=entity_id,
        )
    if status_code == 429 or status_str in _RATE_LIMIT_STATUSES:
        return ConnectorError(
            ConnectorErrorCode.RATE_LIMITED,
            f"DV360 throttled the request: {detail}",
            entity_id=entity_id,
        )
    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"DV360 API error: {detail}",
        entity_id=entity_id,
    )


def _map_oauth_error(response: httpx.Response) -> ConnectorError:
    """Map a failed OAuth refresh-token exchange onto §9.1.

    Google's token endpoint returns ``{"error": "invalid_grant", "error_description": …}`` on
    a dead/revoked refresh token (HTTP 400) — the DV360 analog of Google Ads' ``RefreshError``
    → ``CREDENTIALS_EXPIRED``. Anything else degrades to ``PLATFORM_ERROR``.
    """
    err_name = ""
    desc = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            err_name = str(body.get("error", ""))
            desc = str(body.get("error_description", ""))
    except (ValueError, json.JSONDecodeError):
        desc = (response.text or "")[:200]
    if err_name in _OAUTH_CREDENTIAL_ERRORS or response.status_code in (400, 401):
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"DV360 OAuth refresh failed: {err_name or response.status_code} {desc}".strip(),
        )
    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"DV360 OAuth token endpoint error (HTTP {response.status_code}): {desc}",
    )


class DV360Connector(Connector):
    """Idempotent enable/pause for one advertiser's DV360 Insertion Orders via v4 REST."""

    platform = "dv360"

    def __init__(
        self,
        *,
        refresh_token: str,
        client_id: str,
        client_secret: str,
        advertiser_id: str,
        partner_id: str = "",
        dry_run: bool = False,
        client: httpx.AsyncClient | None = None,
        api_base: str = DV360_API_BASE,
        token_uri: str = OAUTH_TOKEN_URI,
        bid_manager_base: str | None = None,
        metrics_poll_interval: float | None = None,
        metrics_poll_timeout: float | None = None,
        metrics_sleep: Any | None = None,
        metrics_monotonic: Any | None = None,
    ) -> None:
        self._refresh_token = refresh_token
        self._client_id = client_id
        self._client_secret = client_secret
        # Advertiser ids are bare numeric on the DV360 API (no act_-style prefix) — kept as a
        # string and used verbatim in the URL, mirroring the backend.
        self._advertiser_id = str(advertiser_id)
        self._partner_id = str(partner_id or "")
        self._dry_run = dry_run
        self._api_base = api_base.rstrip("/")
        self._token_uri = token_uri
        self._client = client  # may be injected (tests); else built lazily
        # Bid Manager (v2) reporting overrides — None means "use the module defaults". These
        # let tests drive the async-report flow (create→poll→done→download) without real
        # sleeps; production uses the backend-mirrored 5s/300s cadence.
        self._bid_manager_base = bid_manager_base
        self._metrics_poll_interval = metrics_poll_interval
        self._metrics_poll_timeout = metrics_poll_timeout
        self._metrics_sleep = metrics_sleep
        self._metrics_monotonic = metrics_monotonic

    @classmethod
    def from_credentials(cls, creds: dict[str, Any], *, dry_run: bool = False) -> DV360Connector:
        """Build from a flat credential dict (registry ``get``/``build_transient`` path)."""
        missing = [k for k in REQUIRED_CREDENTIAL_KEYS if not creds.get(k)]
        if missing:
            raise ValueError(f"dv360 credentials missing required key(s): {', '.join(missing)}")
        return cls(
            refresh_token=creds["refresh_token"],
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            advertiser_id=creds["advertiser_id"],
            partner_id=creds.get("partner_id", ""),
            dry_run=dry_run,
        )

    @classmethod
    def from_auth(cls, auth: dict[str, Any], *, dry_run: bool = False) -> DV360Connector:
        """Build from an owner-level **auth** dict with NO advertiser id (local auth slot).

        Used by the auth-slot "Test connection" path: the operator enters only the OAuth
        credentials (refresh token + client id/secret, optional partner id); the per-account
        ``advertiser_id`` comes from the local mapping and is absent here, so only
        :meth:`auth_healthcheck` (the account-free partner-list probe) is meaningful.
        """
        missing = [k for k in REQUIRED_AUTH_KEYS if not auth.get(k)]
        if missing:
            raise ValueError(f"dv360 auth missing required key(s): {', '.join(missing)}")
        return cls(
            refresh_token=auth["refresh_token"],
            client_id=auth["client_id"],
            client_secret=auth["client_secret"],
            advertiser_id="",  # no account at the auth-slot level — set per mapping
            partner_id=auth.get("partner_id", ""),
            dry_run=dry_run,
        )

    # --- public idempotent operations -------------------------------------------------

    async def enable(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_STATUS_ACTIVE)

    async def pause(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_STATUS_PAUSED)

    async def get_state(self, entity_id: str) -> EntityState:
        """Read one insertion order (status, name, owning advertiser) — read-only, for mapping
        validation.

        The IO is addressed under the bound advertiser, so an IO of another advertiser is
        not found (404 → CAMPAIGN_NOT_FOUND); ``advertiserId`` is read back as the owner.
        """
        if not self._advertiser_id:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no advertiser id bound",
                entity_id=entity_id,
            )
        try:
            data = await self._get_io(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure
            raise self._transport_error(exc, entity_id) from exc
        raw = str(data.get("entityStatus") or "")
        if not raw:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"dv360 insertion order {entity_id} returned no entityStatus",
                entity_id=entity_id,
            )
        return EntityState(
            entity_id=str(entity_id),
            status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER),
            raw_status=raw,
            name=data.get("displayName"),
            account_id=str(data.get("advertiserId") or "").strip(),
        )

    async def healthcheck(self) -> HealthcheckResult:
        """§8 status probe. Account-bound (delegates to :meth:`check_account`).

        Like the Google Ads connector, the ordinary healthcheck is account-bound (it reads the
        advertiser), while :meth:`auth_healthcheck` is the account-free auth-slot probe.
        """
        return await self.check_account()

    async def auth_healthcheck(self) -> HealthcheckResult:
        """Account-free auth probe for an owner-level auth slot.

        Mirrors the backend ``healthcheck_auth``: exchanges the refresh token and ``GET``s the
        partner list (``/partners?pageSize=1``), which needs **no** advertiser id — so it
        validates the OAuth auth alone. Every failure is mapped through §9.1 so the UI shows
        the real reason (a dead refresh token vs. a transport failure).
        """
        try:
            token = await self._get_access_token()
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/partners",
                params={"pageSize": 1},
                headers={"Authorization": f"Bearer {token}"},
            )
        except ConnectorError as exc:
            logger.info("dv360 auth healthcheck failed code=%s: %s", exc.code.value, exc.message)
            return HealthcheckResult(ok=False, detail=exc.message, code=exc.code)
        except Exception as exc:  # noqa: BLE001 — any transport failure = unhealthy
            logger.info("dv360 auth healthcheck failed: %s", exc)
            return HealthcheckResult(
                ok=False, detail=f"could not reach DV360: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if response.is_success and not self._body_has_error(response):
            return HealthcheckResult(ok=True, detail="auth valid")
        err = map_dv360_error(response)
        logger.info(
            "dv360 auth healthcheck failed http=%s code=%s error=%s",
            response.status_code, err.code.value, err.message,
        )
        return HealthcheckResult(ok=False, detail=err.message, code=err.code)

    async def check_account(self) -> HealthcheckResult:
        """Probe that the (auth + wire ``advertiser_id``) pair can reach the advertiser.

        Mirrors the backend ``healthcheck_account``: ``GET /advertisers/{advertiser_id}`` with
        the owner-level OAuth, so a valid token paired with a bogus/inaccessible advertiser id
        fails here rather than letting §8 status go false-green (item 3). Read-only; runs for
        real even under DRY_RUN.
        """
        if not self._advertiser_id:
            return HealthcheckResult(
                ok=False, detail="no advertiser id bound",
                code=ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
            )
        try:
            token = await self._get_access_token()
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/advertisers/{self._advertiser_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except ConnectorError as exc:
            logger.info(
                "dv360 account check failed advertiser=%s code=%s: %s",
                self._advertiser_id, exc.code.value, exc.message,
            )
            return HealthcheckResult(ok=False, detail=exc.message, code=exc.code)
        except Exception as exc:  # noqa: BLE001 — any transport failure = unreachable
            logger.info("dv360 account check failed advertiser=%s: %s", self._advertiser_id, exc)
            return HealthcheckResult(
                ok=False, detail=f"could not reach DV360 advertiser: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if response.is_success and not self._body_has_error(response):
            return HealthcheckResult(ok=True, detail="advertiser reachable")
        err = map_dv360_error(response, self._advertiser_id)
        logger.info(
            "dv360 advertiser unreachable advertiser=%s http=%s code=%s error=%s",
            self._advertiser_id, response.status_code, err.code.value, err.message,
        )
        return HealthcheckResult(
            ok=False, detail=f"advertiser {self._advertiser_id} unreachable: {err.message}",
            code=err.code,
        )

    # --- mapping pickers (read-only) -----------------------------------------

    async def list_accounts(self) -> Listing:
        """Advertisers the auth can reach: ``GET /partners`` then ``GET /advertisers?partnerId=``.

        With a ``partner_id`` in the slot only that partner is listed. A partner whose
        advertisers can't be read is skipped and named in the note; when none can be read,
        the first error is raised.
        """
        try:
            token = await self._get_access_token()
            if self._partner_id:
                partners = [{"partnerId": self._partner_id, "displayName": None}]
                partners_truncated = False
            else:
                partners, partners_truncated = await self._list_paged(
                    f"{self._api_base}/partners", "partners", {}, token, cap=_MAX_PARTNERS)
            accounts: list[AccountInfo] = []
            seen: set[str] = set()
            skipped: list[str] = []
            first_error: ConnectorError | None = None
            truncated = partners_truncated
            for partner in partners:
                partner_id = str(partner.get("partnerId") or "").strip()
                if not partner_id:
                    continue
                partner_name = partner.get("displayName") or f"partner {partner_id}"
                try:
                    rows, cut = await self._list_paged(
                        f"{self._api_base}/advertisers", "advertisers",
                        {"partnerId": partner_id}, token,
                        cap=MAX_LISTED_ACCOUNTS - len(accounts))
                except ConnectorError as exc:
                    if exc.code is ConnectorErrorCode.RATE_LIMITED:
                        raise
                    first_error = first_error or exc
                    skipped.append(f"{partner_name}: {exc.code.value}")
                    continue
                truncated = truncated or cut
                for row in rows:
                    adv = str(row.get("advertiserId") or "").strip()
                    if not adv or adv in seen:
                        continue
                    seen.add(adv)
                    status = str(row.get("entityStatus") or "") or None
                    unusable = status in _UNUSABLE_ADVERTISER_STATUSES
                    accounts.append(AccountInfo(
                        account_id=adv, name=row.get("displayName"), status=status,
                        manager_id=partner_id, selectable=not unusable,
                        note=(f"advertiser {status}" if unusable else partner_name),
                    ))
                if len(accounts) >= MAX_LISTED_ACCOUNTS:
                    truncated = True
                    break
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        if not accounts and first_error is not None:
            raise first_error
        note = ("Not readable: " + "; ".join(skipped)) if skipped else None
        return Listing(tuple(accounts), truncated=truncated, note=note)

    async def list_entities(self, account_id: str) -> Listing:
        """``GET /advertisers/{adv}/insertionOrders`` (ACTIVE, PAUSED and DRAFT), all pages."""
        adv = str(account_id or "").strip()
        if not adv:
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no advertiser id")
        try:
            token = await self._get_access_token()
            rows, truncated = await self._list_paged(
                f"{self._api_base}/advertisers/{adv}/insertionOrders", "insertionOrders",
                {"filter": _IO_LIST_FILTER}, token, cap=MAX_LISTED_ENTITIES)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        items = []
        for row in rows:
            io = str(row.get("insertionOrderId") or "").strip()
            if not io:
                continue
            raw = str(row.get("entityStatus") or "")
            items.append(EntityInfo(
                entity_id=io, name=row.get("displayName"),
                status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER), raw_status=raw,
                kind=row.get("insertionOrderType"),
            ))
        return Listing(tuple(items), truncated=truncated)

    async def _list_paged(self, url: str, key: str, params: dict[str, Any], token: str, *,
                          cap: int) -> tuple[list[dict[str, Any]], bool]:
        """GET a v4 list and follow ``nextPageToken`` up to ``cap`` rows."""
        client = self._get_client()
        rows: list[dict[str, Any]] = []
        page_token: str | None = None
        pages = 0
        while True:
            query = {**params, "pageSize": _LIST_PAGE_SIZE}
            if page_token:
                query["pageToken"] = page_token
            response = await client.get(url, params=query,
                                        headers={"Authorization": f"Bearer {token}"})
            self._raise_for_error(response, None)
            try:
                payload = response.json()
            except ValueError as exc:
                raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                     "DV360 returned a non-JSON list body") from exc
            if not isinstance(payload, dict):
                raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                     "DV360 returned a list body that is not an object")
            rows.extend(r for r in payload.get(key) or [] if isinstance(r, dict))
            pages += 1
            page_token = payload.get("nextPageToken") or None
            if not page_token or len(rows) >= cap or pages >= _MAX_LIST_PAGES:
                break
        return rows[:cap], len(rows) > cap or bool(page_token)

    # --- metrics (Bid Manager v2 offline report; read-only) ------------------------------

    async def fetch_metrics(
        self, account_id: str, entity_ids, date_from: date, date_to: date, *,
        query_tracker=None,
    ) -> list[dict[str, Any]]:
        """Every mapped IO of one advertiser in ONE Bid Manager query (create → run → poll
        → download → parse by header → delete; ``dv360_metrics``).

        Read-only for the ad account, so it runs for real under DRY_RUN (the query is a
        reporting object, deleted again; ``query_tracker`` hears about every id). Any
        failure, including the "token lacks Bid Manager scope" error, maps to §9.1.
        """
        from agent.connectors import dv360_metrics

        try:
            token = await self._get_access_token()
            client = self._get_client()
            return await dv360_metrics.fetch_advertiser_metrics(
                client=client,
                token=token,
                advertiser_id=str(account_id).strip(),
                io_ids=list(entity_ids),
                date_from=date_from,
                date_to=date_to,
                bid_manager_base=self._bid_manager_base or dv360_metrics.BID_MANAGER_API_BASE,
                poll_interval=(self._metrics_poll_interval
                               if self._metrics_poll_interval is not None
                               else dv360_metrics.DEFAULT_POLL_INTERVAL_SECONDS),
                poll_timeout=(self._metrics_poll_timeout
                              if self._metrics_poll_timeout is not None
                              else dv360_metrics.DEFAULT_POLL_TIMEOUT_SECONDS),
                sleep=self._metrics_sleep,
                monotonic=self._metrics_monotonic,
                tracker=query_tracker,
            )
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise ConnectorError(
                ConnectorErrorCode.PLATFORM_ERROR, f"DV360 metrics fetch failed: {exc}",
            ) from exc

    async def delete_report_query(self, query_id: str) -> None:
        """Delete one Bid Manager query this connector created earlier (cleanup retry).
        Only ever called with ids from the connector's own ``report_queries`` records."""
        from agent.connectors import dv360_metrics

        try:
            token = await self._get_access_token()
            await dv360_metrics.delete_query(
                self._get_client(),
                self._bid_manager_base or dv360_metrics.BID_MANAGER_API_BASE,
                token, str(query_id))
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, None) from exc

    async def account_facts(self, account_id: str) -> AccountFacts:
        """``GET /advertisers/{id}`` → ``generalConfig.currencyCode`` + ``timeZone``."""
        try:
            token = await self._get_access_token()
            response = await self._get_client().get(
                f"{self._api_base}/advertisers/{str(account_id).strip()}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, None) from exc
        self._raise_for_error(response, None)
        try:
            data = response.json()
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 "DV360 returned an unreadable advertiser body") from exc
        general = (data or {}).get("generalConfig") or {} if isinstance(data, dict) else {}
        return AccountFacts(currency=general.get("currencyCode") or None,
                            timezone=general.get("timeZone") or None)

    # --- core read-then-act -----------------------------------------------------------------

    async def _reconcile_to(self, entity_id: str, *, target: str) -> ConnectorResult:
        """Read current entityStatus, then mutate only if it differs (idempotent §6.1)."""
        try:
            status = await self._get_status(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise self._transport_error(exc, entity_id) from exc

        if status is None or status in _TERMINAL_STATUSES:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"dv360 insertion order {entity_id} not found or not live (status={status})",
                entity_id=entity_id,
            )

        if status == _STATUS_DRAFT:
            # Defence in depth behind mapping validation: a DRAFT IO has never served, and
            # PATCHing it would be its first-ever activation. Refuse to enable it. A pause is
            # already satisfied (a draft does not serve) and is never PATCHed either, because
            # DRAFT -> PAUSED would make the next enable a legal PAUSED -> ACTIVE.
            if target == _STATUS_ACTIVE:
                logger.error(
                    "dv360 IO=%s is DRAFT (advertiser=%s): refusing to enable it",
                    entity_id, self._advertiser_id,
                )
                raise ConnectorError(
                    ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                    f"dv360 insertion order {entity_id} is DRAFT (never activated); the "
                    "connector refuses to enable a draft",
                    entity_id=entity_id,
                )
            logger.info(
                "dv360 IO=%s is DRAFT (advertiser=%s): not serving, pause skipped without a "
                "PATCH", entity_id, self._advertiser_id,
            )
            return ConnectorResult.SKIPPED

        if status == target:
            logger.info(
                "dv360 IO=%s already %s (advertiser=%s) — skipped",
                entity_id, target, self._advertiser_id,
            )
            return ConnectorResult.SKIPPED

        if self._dry_run:
            logger.warning(
                "DRY RUN: would set dv360 IO %s to %s (advertiser=%s) — no API call made",
                entity_id, target, self._advertiser_id,
            )
            return ConnectorResult.SUCCESS

        try:
            await self._set_status(entity_id, target)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, entity_id) from exc

        logger.info(
            "dv360 IO=%s set %s -> %s (advertiser=%s)",
            entity_id, status, target, self._advertiser_id,
        )
        return ConnectorResult.SUCCESS

    # --- platform seams (overridden / mocked in tests) ----------------------------------

    async def _get_status(self, entity_id: str) -> str | None:
        """Return the IO's configured ``entityStatus`` enum (e.g. ``ENTITY_STATUS_ACTIVE``)."""
        data = await self._get_io(entity_id)
        return data.get("entityStatus")

    async def _get_io(self, entity_id: str) -> dict[str, Any]:
        """GET one insertion order under the bound advertiser (raises a mapped error)."""
        token = await self._get_access_token()
        client = self._get_client()
        response = await client.get(
            f"{self._api_base}/advertisers/{self._advertiser_id}/insertionOrders/{entity_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        self._raise_for_error(response, entity_id)
        data = response.json()
        return data if isinstance(data, dict) else {}

    async def _set_status(self, entity_id: str, target: str) -> None:
        """PATCH the IO's ``entityStatus`` (updateMask=entityStatus), mirroring the backend."""
        token = await self._get_access_token()
        client = self._get_client()
        response = await client.patch(
            f"{self._api_base}/advertisers/{self._advertiser_id}/insertionOrders/{entity_id}",
            params={"updateMask": "entityStatus"},
            json={"entityStatus": target},
            headers={"Authorization": f"Bearer {token}"},
        )
        self._raise_for_error(response, entity_id)

    async def _get_access_token(self) -> str:
        """Exchange the refresh token for a short-lived OAuth access token (httpx).

        Behaviourally identical to the backend's google-auth ``Credentials.refresh`` — the
        standard refresh-token grant against Google's token endpoint — but async and
        mock-transportable. A failure maps to §9.1 (a dead refresh token → CREDENTIALS_EXPIRED).
        """
        client = self._get_client()
        response = await client.post(
            self._token_uri,
            data={
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": self._refresh_token,
            },
        )
        if not response.is_success:
            raise _map_oauth_error(response)
        try:
            token = response.json().get("access_token")
        except (ValueError, json.JSONDecodeError):
            token = None
        if not token:
            raise ConnectorError(
                ConnectorErrorCode.CREDENTIALS_EXPIRED,
                "DV360 OAuth token endpoint returned no access_token",
            )
        return token

    # --- helpers ------------------------------------------------------------------------

    @staticmethod
    def _body_has_error(response: httpx.Response) -> bool:
        """Whether a 2xx body nonetheless carries a top-level ``error`` (defensive, mirrors
        the backend which checks ``"error" in data`` even on a 200)."""
        return _extract_error(response) is not None

    def _raise_for_error(self, response: httpx.Response, entity_id: str | None) -> None:
        """Raise a mapped §9.1 ``ConnectorError`` on any non-2xx (or error-bodied) response."""
        if response.is_success and not self._body_has_error(response):
            return
        raise map_dv360_error(response, entity_id)

    @staticmethod
    def _transport_error(exc: Exception, entity_id: str | None) -> ConnectorError:
        """Map a non-HTTP failure (timeout, connection error) to §9.1 PLATFORM_ERROR. A
        ConnectorError (an egress refusal) keeps its own code."""
        if isinstance(exc, ConnectorError):
            return exc
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"DV360 request failed: {exc}",
            entity_id=entity_id,
        )

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily build the httpx client (10s connect / 30s read). Imported here so a
        DRY-RUN-only deployment and the test suite don't pay the import at module load.

        Unlike the Meta client there is no client-level Authorization header — the bearer
        token is short-lived and refreshed per operation, so it is attached per request (and
        the OAuth token-exchange POST carries no bearer at all). No base_url is set: every
        call uses an absolute URL (DV360 vs. the OAuth endpoint), so the mock transport can
        route by host."""
        if self._client is not None:
            return instrument(self._client, "dv360")
        import httpx

        self._client = egress.client("dv360", platform="dv360",
                                     timeout=httpx.Timeout(30.0, connect=10.0))
        return instrument(self._client, "dv360")


__all__ = ["DV360Connector", "map_dv360_error", "API_VERSION", "DV360_API_BASE"]
