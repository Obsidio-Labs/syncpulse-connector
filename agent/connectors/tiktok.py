"""TikTok Ads connector — the fourth real platform integration.

Implements idempotent enable/pause against the TikTok **Marketing API v1.3** (§6.1) plus
the §9.1 error-code mapping and §7 metrics, built to the same :class:`Connector` shape as
Google Ads / Meta / DV360. SyncPulse's own TikTok
integration (control and metrics) is the working reference — the client conventions below are
mirrored from them (the Meta-``act_`` lesson: match the real API's conventions, don't
assume).

Transport is raw REST/JSON over ``httpx`` (no TikTok SDK — the Meta/DV360 precedent).
**TikTok API quirks, all handled inside this module:**

- **Auth header is ``Access-Token``** — NOT ``Authorization: Bearer`` (unique among our
  platforms). The single long-lived access token is owner-level auth (local auth slot); there is
  no runtime OAuth refresh dance (like Meta, unlike DV360).
- **HTTP 200 even on app-level errors** — success is ``code == 0`` in the JSON body; a
  non-zero ``code`` carries a human ``message`` + ``request_id``. Every response goes
  through the envelope check; classification is body-``code``-driven (HTTP status alone is
  meaningless), exactly like Meta's body-code-driven mapping.
- **JSON-array query params** — list-shaped GET params (``filtering``, ``fields``,
  ``dimensions``, ``metrics``) are JSON-encoded strings (the documented v1.3 convention,
  verified against TikTok's official ``tiktok-business-api-sdk``).

The wire ``account_id`` is the TikTok **advertiser id**; ``platform_entity_id`` is the
**campaign id** (TikTok's ``entity_type`` is always ``campaign``). Statuses: TikTok
distinguishes ``operation_status`` (the configured ENABLE/DISABLE toggle a mutation
writes) from ``secondary_status`` (the computed delivery status). **Idempotency keys on
``operation_status``** — the exact analog of Meta's "``status``, NOT ``effective_status``"
rule (§6.1): the secondary status can read not-delivering for reasons unrelated to the
configured state.

Probes:

- ``auth_healthcheck`` (token-only, local auth slot) = ``GET /user/info/`` — the leanest
  v1.3 call that validates the bare token with **no other inputs**. The backend's
  ``healthcheck_auth`` uses ``/oauth2/advertiser/get/``, which additionally requires the
  developer app's ``app_id``+``secret`` — credentials the agent never holds (they exist
  only in the operator's own TikTok developer app), so it cannot be used here.
  ``/user/info/`` needs only the ``Access-Token`` header (it returns the token owner's
  profile) and is the token-validation probe used by production integrations
  (e.g. singer-io ``tap-tiktok-ads``).
- ``check_account`` = ``GET /campaign/get/`` with ``page_size=1`` on the bound advertiser —
  mirrors the backend ``healthcheck_account``, which deliberately does NOT use
  ``/advertiser/info/`` (tokens routinely lack that scope; TikTok ``code=40001``).

DRY_RUN mirrors the other connectors: the full read + decision path runs (auth, status
read, envelope/error mapping) but the mutating POST is replaced with a log line and
``SUCCESS`` is returned. ``fetch_metrics`` is read-only and always runs for real.

The ``httpx.AsyncClient`` is built lazily with the Meta-precedent **10s connect / 30s
read** timeout; tests inject a client backed by ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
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

# Pinned Marketing API version (the backend reference targets the same v1.3).
API_VERSION = "v1.3"
TIKTOK_API_BASE = f"https://business-api.tiktok.com/open_api/{API_VERSION}"

# Campaign operation_status enum values — what a mutation writes and what the idempotency
# read compares against (the configured toggle, not the computed secondary_status).
_ENABLE = "ENABLE"
_DISABLE = "DISABLE"

# secondary_status values that mean "not a live campaign" — GET-readable but not a valid
# enable/pause target (§9.1 CAMPAIGN_NOT_FOUND), mirroring Google REMOVED / Meta DELETED.
_TERMINAL_SECONDARY_STATUSES = frozenset({"CAMPAIGN_STATUS_DELETE"})

# Campaign fields read back for the idempotency check (mirrors the backend's
# _CAMPAIGN_STATUS_FIELDS): operation_status is the toggle, secondary_status the
# delivery-reflecting status (terminal detection only — never the idempotency key).
_CAMPAIGN_STATUS_FIELDS = (
    "campaign_id",
    "campaign_name",
    "operation_status",
    "secondary_status",
)

#: Fields read by `get_state`: the status fields plus the owning advertiser.
_CAMPAIGN_STATE_FIELDS = (*_CAMPAIGN_STATUS_FIELDS, "advertiser_id")

#: operation_status → normalised EntityStatus. A deleted campaign (secondary_status
#: CAMPAIGN_STATUS_DELETE) is ARCHIVED whatever its operation_status says.
_ENTITY_STATUS = {_ENABLE: EntityStatus.ACTIVE, _DISABLE: EntityStatus.PAUSED}

#: Mapping pickers: fields read per campaign row, page size (the v1.3 maximum
#: is 1000) and a page cap.
_CAMPAIGN_LIST_FIELDS = (*_CAMPAIGN_STATUS_FIELDS, "objective_type")
_LIST_PAGE_SIZE = 1000
_MAX_LIST_PAGES = 10

#: Shown when the slot holds neither the advertiser ids of a token exchange nor the app id +
#: app secret that ``/oauth2/advertiser/get/`` needs (both optional slot fields).
NO_ADVERTISER_LIST_NOTE = (
    "TikTok lists advertisers only with the app ID and app secret, or right after a token "
    "exchange; this auth slot has neither. Enter the advertiser ID below."
)

#: Credential keys required to build a connector (token + the wire account).
REQUIRED_CREDENTIAL_KEYS = ("access_token", "advertiser_id")

#: Owner-level AUTH keys (local auth slot) — just the long-lived token; the
#: ``advertiser_id`` is NOT here, it comes from the local mapping.
REQUIRED_AUTH_KEYS = ("access_token",)

# --- §9.1 mapping inputs (v1.3 body `code` values; HTTP is 200 even on app errors) ------
#
# Sources: the backend reference's live observations (40001 = token lacks the scope for a
# resource), the Airbyte production connector (40100 = QPS limit *inside an HTTP 200*;
# 40104/40105 token errors), and singer-io tap-tiktok-ads. TikTok has no distinct
# body code for "campaign not found" — a filtered /campaign/get/ simply returns an empty
# list — so CAMPAIGN_NOT_FOUND is derived structurally in the read path, not here.
_CREDENTIALS_CODES = frozenset(
    {
        40001,  # no permission / token lacks the scope for the resource (backend-observed)
        40104,  # "Access token is null" — missing/empty Access-Token header
        40105,  # "Access token is incorrect or has been revoked"
    }
)
_RATE_LIMIT_CODES = frozenset({40100})  # QPS limit reached (returned in an HTTP 200 body)


def _parse_body(response: httpx.Response) -> dict[str, Any] | None:
    """Best-effort parse of the v1.3 JSON envelope; None if the body isn't a JSON object."""
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def map_tiktok_error(response: httpx.Response, entity_id: str | None = None) -> ConnectorError:
    """Map a failed v1.3 response (HTTP error OR non-zero body ``code``) onto §9.1.

    TikTok returns HTTP 200 even for app-level errors, so classification is driven by the
    **body's** ``code`` (the Meta precedent), with the HTTP status only as a fallback:

    - ``40104`` (token missing) / ``40105`` (token invalid or revoked) / ``40001`` (no
      permission — the token lacks the scope for the resource) → ``CREDENTIALS_EXPIRED``
    - ``40100`` (QPS limit — arrives inside an HTTP 200) or HTTP 429 → ``RATE_LIMITED``
    - anything else (param errors like ``40002``, ``5xxxx`` server errors, non-JSON
      bodies) → ``PLATFORM_ERROR``

    There is no body code for a missing campaign — that case never reaches this mapper
    (a filtered ``/campaign/get/`` returns ``code=0`` with an empty list; the read
    path derives ``CAMPAIGN_NOT_FOUND`` structurally). The surfaced message carries
    TikTok's own ``message`` and ``request_id`` for support.
    """
    body = _parse_body(response)
    if body is None:
        snippet = (response.text or "")[:200]
        if response.status_code == 429:
            return ConnectorError(
                ConnectorErrorCode.RATE_LIMITED,
                f"TikTok throttled the request (HTTP 429): {snippet!r}",
                entity_id=entity_id,
            )
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"TikTok API HTTP {response.status_code} with no JSON body: {snippet!r}",
            entity_id=entity_id,
        )

    code = body.get("code")
    message = body.get("message", "")
    request_id = body.get("request_id")
    detail = f"{message} (code={code} request_id={request_id} http={response.status_code})"

    if code in _CREDENTIALS_CODES:
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"TikTok rejected the access token or its permissions: {detail}",
            entity_id=entity_id,
        )
    if code in _RATE_LIMIT_CODES or response.status_code == 429:
        return ConnectorError(
            ConnectorErrorCode.RATE_LIMITED,
            f"TikTok throttled the request: {detail}",
            entity_id=entity_id,
        )
    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"TikTok API error: {detail}",
        entity_id=entity_id,
    )


# --- metrics (§7.4) --------------------------------------------------------------------
#
# The v1.3 synchronous integrated report (GET /report/integrated/get/), mirroring the
# backend's tiktok_metrics.py mechanics: report_type=BASIC, data_level=AUCTION_CAMPAIGN,
# one row per (campaign_id, stat_time_day), paged via data.page_info.total_page, and a
# HARD 30-day max span whenever the stat_time_day dimension is used (TikTok 40002 "max
# time span is 30 days") — so long ranges are chunked into ≤30-day windows with every day
# covered by exactly one window.

_REPORT_DIMENSIONS = ("campaign_id", "stat_time_day")

# Metrics requested from the BASIC report. One invalid name fails the WHOLE
# report (40002), so only names proven by live report pulls are requested: the backend's
# `tiktok_metrics.py` (`spend`, impressions, clicks, the video_* family) and `tiktok_rates.py`
# (`engagements`, the exact engagement-rate numerator), plus `ctr` and
# `campaign_name`. `reach` / `frequency` stay out (not proven at AUCTION_CAMPAIGN; hidden in
# the consent list). Values arrive as strings; the normaliser types them. `spend` is the
# cost (collected locally; shared only with consent).
_REPORT_METRICS = (
    "spend",
    "impressions",
    "clicks",
    "ctr",
    "engagements",
    "video_play_actions",
    "video_watched_2s",
    "video_watched_6s",
    "video_views_p25",
    "video_views_p50",
    "video_views_p75",
    "video_views_p100",
    "campaign_name",
)

#: Campaign ids per report ``filtering`` IN list (TikTok's limit is 100).
_REPORT_IDS_PER_FILTER = 100

#: Hard v1.3 limit: a stat_time_day report may span at most 30 inclusive days.
_MAX_SPAN_DAYS = 30

_REPORT_PAGE_SIZE = 1000

# Defensive cap on report pagination — bounds a misbehaving/looping API (Meta precedent).
_MAX_REPORT_PAGES = 200


def _stat_day(value: Any) -> str:
    """Normalize TikTok's ``stat_time_day`` (``"2026-06-01 00:00:00"``) to ``YYYY-MM-DD``.

    The date-part strip is a platform quirk handled here (the backend's ``_parse_stat_day``
    does the same); the collector's ``normalize_row_dates`` then renames the field to the
    canonical ``date`` (§7.4) — it copies the value verbatim, so it must already be a bare
    ISO date by the time it leaves the connector.
    """
    return (str(value) if value is not None else "").strip().split(" ")[0]


class TikTokConnector(Connector):
    """Idempotent enable/pause for one advertiser's TikTok campaigns via Marketing API v1.3."""

    platform = "tiktok"

    def __init__(
        self,
        *,
        access_token: str,
        advertiser_id: str,
        dry_run: bool = False,
        client: httpx.AsyncClient | None = None,
        api_base: str = TIKTOK_API_BASE,
        app_id: str = "",
        app_secret: str = "",
        advertiser_ids: Any = None,
    ) -> None:
        self._access_token = access_token
        # Picker inputs only: the advertiser list needs the developer app's id +
        # secret or the ids a token exchange returned. Never used by a mutation.
        self._app_id = str(app_id or "").strip()
        self._app_secret = str(app_secret or "").strip()
        self._advertiser_ids = _id_list(advertiser_ids)
        # Advertiser ids are bare numeric strings on the TikTok API (no prefix); used
        # verbatim as a query/body param, mirroring the backend.
        self._advertiser_id = str(advertiser_id)
        self._dry_run = dry_run
        self._api_base = api_base.rstrip("/")
        self._client = client  # may be injected (tests); else built lazily

    @classmethod
    def from_credentials(cls, creds: dict[str, Any], *, dry_run: bool = False) -> TikTokConnector:
        """Build from a flat credential dict (registry ``get``/``build_transient`` path)."""
        missing = [k for k in REQUIRED_CREDENTIAL_KEYS if not creds.get(k)]
        if missing:
            raise ValueError(f"tiktok credentials missing required key(s): {', '.join(missing)}")
        return cls(
            access_token=creds["access_token"],
            advertiser_id=creds["advertiser_id"],
            dry_run=dry_run,
        )

    @classmethod
    def from_auth(cls, auth: dict[str, Any], *, dry_run: bool = False) -> TikTokConnector:
        """Build from an owner-level **auth** dict with NO advertiser id (local auth slot).

        Used by the auth-slot "Test connection" path: the operator enters only the
        long-lived ``access_token``; the per-account ``advertiser_id`` comes from the
        local mapping and is absent here, so only :meth:`auth_healthcheck` (the token-only
        ``GET /user/info/`` probe) is meaningful on the returned instance.
        """
        missing = [k for k in REQUIRED_AUTH_KEYS if not auth.get(k)]
        if missing:
            raise ValueError(f"tiktok auth missing required key(s): {', '.join(missing)}")
        return cls(access_token=auth["access_token"], advertiser_id="", dry_run=dry_run,
                   app_id=auth.get("app_id", ""), app_secret=auth.get("app_secret", ""),
                   advertiser_ids=auth.get("advertiser_ids"))

    # --- public idempotent operations -------------------------------------------------

    async def enable(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_ENABLE)

    async def pause(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_DISABLE)

    async def get_state(self, entity_id: str) -> EntityState:
        """Read one campaign (status, name, owning advertiser) — read-only, for mapping validation.

        ``/campaign/get/`` is scoped by the bound ``advertiser_id``; a campaign of another
        advertiser comes back as an empty list (CAMPAIGN_NOT_FOUND).
        """
        if not self._advertiser_id:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no advertiser id bound",
                entity_id=entity_id,
            )
        try:
            row = await self._get_campaign(entity_id, fields=_CAMPAIGN_STATE_FIELDS)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure
            raise self._transport_error(exc, entity_id) from exc
        if row is None:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"tiktok campaign {entity_id} not found in advertiser {self._advertiser_id}",
                entity_id=entity_id,
            )
        operation = str(row.get("operation_status") or "")
        secondary = str(row.get("secondary_status") or "")
        if secondary in _TERMINAL_SECONDARY_STATUSES:
            status = EntityStatus.ARCHIVED
        else:
            status = _ENTITY_STATUS.get(operation, EntityStatus.OTHER)
        return EntityState(
            entity_id=str(entity_id),
            status=status,
            raw_status=f"{operation}/{secondary}" if secondary else operation,
            name=row.get("campaign_name"),
            account_id=str(row.get("advertiser_id") or "").strip(),
        )

    async def healthcheck(self) -> HealthcheckResult:
        """§8 status probe. Account-bound (delegates to :meth:`check_account`).

        Like Google Ads / DV360, the ordinary healthcheck is account-bound (it reads the
        bound advertiser), while :meth:`auth_healthcheck` is the account-free auth-slot probe.
        """
        return await self.check_account()

    async def auth_healthcheck(self) -> HealthcheckResult:
        """Token-only probe (``GET /user/info/``) for an owner-level auth slot.

        Validates the bare long-lived token with no other inputs — the backend's
        ``healthcheck_auth`` endpoint (``/oauth2/advertiser/get/``) additionally requires
        the developer app's ``app_id``+``secret``, which the agent never holds, so
        ``/user/info/`` (which needs only the ``Access-Token`` header) is the correct
        agent-side probe. Account reachability is :meth:`check_account`'s job.
        """
        try:
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/user/info/", headers=self._headers()
            )
        except Exception as exc:  # noqa: BLE001 — any transport failure = unhealthy
            logger.info("tiktok auth healthcheck failed: %s", exc)
            return HealthcheckResult(
                ok=False, detail=f"could not reach TikTok: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if self._envelope_ok(response):
            return HealthcheckResult(ok=True, detail="auth valid")
        err = map_tiktok_error(response)
        logger.info(
            "tiktok auth healthcheck failed http=%s code=%s error=%s",
            response.status_code, err.code.value, err.message,
        )
        return HealthcheckResult(ok=False, detail=err.message, code=err.code)

    async def check_account(self) -> HealthcheckResult:
        """Probe that the (token + wire ``advertiser_id``) pair can reach the advertiser.

        Mirrors the backend ``healthcheck_account``: ``GET /campaign/get/`` with
        ``page_size=1`` on the bound advertiser — deliberately NOT ``/advertiser/info/``,
        which tokens routinely lack the scope for (TikTok ``code=40001``). A valid token
        paired with a bogus/ungranted advertiser id fails here rather than letting §8
        status go false-green (item 3). Read-only; runs for real even under DRY_RUN.
        """
        if not self._advertiser_id:
            return HealthcheckResult(
                ok=False, detail="no advertiser id bound",
                code=ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
            )
        try:
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/campaign/get/",
                params={"advertiser_id": self._advertiser_id, "page_size": 1},
                headers=self._headers(),
            )
        except Exception as exc:  # noqa: BLE001 — any transport failure = unreachable
            logger.info(
                "tiktok account check failed advertiser=%s: %s", self._advertiser_id, exc
            )
            return HealthcheckResult(
                ok=False, detail=f"could not reach TikTok advertiser: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if self._envelope_ok(response):
            return HealthcheckResult(ok=True, detail="advertiser reachable")
        err = map_tiktok_error(response, self._advertiser_id)
        logger.info(
            "tiktok advertiser unreachable advertiser=%s http=%s code=%s error=%s",
            self._advertiser_id, response.status_code, err.code.value, err.message,
        )
        return HealthcheckResult(
            ok=False,
            detail=f"advertiser {self._advertiser_id} unreachable: {err.message}",
            code=err.code,
        )

    # --- mapping pickers (read-only) -----------------------------------------

    async def list_accounts(self) -> Listing:
        """The advertisers the token was granted.

        From the slot's ``advertiser_ids`` (a token exchange's ``advertiser_ids``)
        when there is no app id + secret, else ``GET /oauth2/advertiser/get/`` with them.
        With neither, an empty listing whose note asks for a typed advertiser id. The
        secret travels as a query parameter (the API's own shape): the activity log never
        keeps a query string and the log scrubber redacts ``secret=``.
        """
        if self._advertiser_ids and not (self._app_id and self._app_secret):
            return Listing(tuple(AccountInfo(account_id=a) for a in self._advertiser_ids))
        if not (self._app_id and self._app_secret):
            return Listing((), note=NO_ADVERTISER_LIST_NOTE)
        try:
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/oauth2/advertiser/get/",
                params={"app_id": self._app_id, "secret": self._app_secret},
                headers=self._headers(),
            )
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        data = self._envelope(response, None)
        accounts: list[AccountInfo] = []
        for row in data.get("list") or []:
            if not isinstance(row, dict):
                continue
            adv = str(row.get("advertiser_id") or "").strip()
            if adv and all(a.account_id != adv for a in accounts):
                accounts.append(AccountInfo(account_id=adv, name=row.get("advertiser_name")))
        truncated = len(accounts) > MAX_LISTED_ACCOUNTS
        return Listing(tuple(accounts[:MAX_LISTED_ACCOUNTS]), truncated=truncated)

    async def list_entities(self, account_id: str) -> Listing:
        """``GET /campaign/get/`` for one advertiser, paged by ``page_info.total_page``.

        Deleted campaigns (``CAMPAIGN_STATUS_DELETE``) are left out of the list.
        """
        adv = str(account_id or "").strip()
        if not adv:
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no advertiser id")
        items: list[EntityInfo] = []
        page, total_page = 1, 1
        try:
            client = self._get_client()
            while True:
                response = await client.get(
                    f"{self._api_base}/campaign/get/",
                    params={
                        "advertiser_id": adv,
                        "fields": json.dumps(list(_CAMPAIGN_LIST_FIELDS)),
                        "page": page,
                        "page_size": _LIST_PAGE_SIZE,
                    },
                    headers=self._headers(),
                )
                data = self._envelope(response, None)
                for row in data.get("list") or []:
                    if not isinstance(row, dict):
                        continue
                    campaign = str(row.get("campaign_id") or "").strip()
                    secondary = str(row.get("secondary_status") or "")
                    if not campaign or secondary in _TERMINAL_SECONDARY_STATUSES:
                        continue
                    operation = str(row.get("operation_status") or "")
                    items.append(EntityInfo(
                        entity_id=campaign, name=row.get("campaign_name"),
                        status=_ENTITY_STATUS.get(operation, EntityStatus.OTHER),
                        raw_status=f"{operation}/{secondary}" if secondary else operation,
                        kind=row.get("objective_type"),
                    ))
                page_info = data.get("page_info") or {}
                try:
                    total_page = int(page_info.get("total_page") or 1)
                except (TypeError, ValueError):
                    total_page = 1
                if (page >= total_page or len(items) >= MAX_LISTED_ENTITIES
                        or page >= _MAX_LIST_PAGES):
                    break
                page += 1
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        truncated = len(items) > MAX_LISTED_ENTITIES or page < total_page
        return Listing(tuple(items[:MAX_LISTED_ENTITIES]), truncated=truncated)

    # --- metrics (read-only) -----------------------------------------------

    async def fetch_metrics(
        self, account_id: str, entity_ids, date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        """Every mapped campaign of one advertiser: the v1.3 integrated report
        (``AUCTION_CAMPAIGN``, ``campaign_id`` × ``stat_time_day``), ≤ 100 campaign ids per
        filter, ≤ 30-day windows (TikTok's limit), paged by ``page_info.total_page``.

        Read-only, so it runs for real under DRY_RUN. Rows carry ``entity_id``, ``date``
        (bare ISO), ``entity_name`` and TikTok's raw (string) metrics. Maps to §9.1.
        """
        ids = list(dict.fromkeys(str(e).strip() for e in entity_ids if str(e).strip()))
        if not ids or date_from > date_to:
            return []
        advertiser = str(account_id).strip()
        try:
            rows: list[dict[str, Any]] = []
            for start in range(0, len(ids), _REPORT_IDS_PER_FILTER):
                chunk = ids[start:start + _REPORT_IDS_PER_FILTER]
                window_start = date_from
                while window_start <= date_to:
                    window_end = min(window_start + timedelta(days=_MAX_SPAN_DAYS - 1),
                                     date_to)
                    rows.extend(await self._fetch_report_window(
                        advertiser, chunk, window_start, window_end))
                    window_start = window_end + timedelta(days=1)
            return rows
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise ConnectorError(
                ConnectorErrorCode.PLATFORM_ERROR, f"TikTok report fetch failed: {exc}",
            ) from exc

    async def _fetch_report_window(
        self, advertiser: str, ids: list[str], window_start: date, window_end: date
    ) -> list[dict[str, Any]]:
        """Fetch + parse one ≤30-day report window for ≤100 campaigns, every page."""
        client = self._get_client()
        wanted = set(ids)
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= _MAX_REPORT_PAGES:
            params = {
                "advertiser_id": advertiser,
                "report_type": "BASIC",
                "data_level": "AUCTION_CAMPAIGN",
                "dimensions": json.dumps(list(_REPORT_DIMENSIONS)),
                "metrics": json.dumps(list(_REPORT_METRICS)),
                "start_date": window_start.isoformat(),
                "end_date": window_end.isoformat(),
                # Backend-verified filtering shape: filter_value is itself a JSON array
                # string.
                "filtering": json.dumps([{
                    "field_name": "campaign_ids",
                    "filter_type": "IN",
                    "filter_value": json.dumps(ids),
                }]),
                "page": page,
                "page_size": _REPORT_PAGE_SIZE,
            }
            response = await client.get(
                f"{self._api_base}/report/integrated/get/",
                params=params,
                headers=self._headers(),
            )
            data = self._envelope(response, None)
            for item in data.get("list") or []:
                dims = item.get("dimensions") or {}
                mets = item.get("metrics") or {}
                entity = str(dims.get("campaign_id") or "")
                if entity not in wanted:
                    continue
                row = dict(mets)
                row["entity_id"] = entity
                row["date"] = _stat_day(dims.get("stat_time_day"))
                row["entity_name"] = mets.get("campaign_name")
                rows.append(row)
            page_info = data.get("page_info") or {}
            total_page = page_info.get("total_page") or 1
            if page >= total_page:
                return rows
            page += 1
        raise ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"TikTok report paging passed the {_MAX_REPORT_PAGES}-page cap (advertiser "
            f"{advertiser}, {window_start}..{window_end}); nothing stored from this pull",
        )

    async def account_facts(self, account_id: str) -> AccountFacts:
        """``GET /advertiser/info/`` ``currency`` + ``timezone`` (cached 24 h).

        The token's scope for this endpoint is not proven live; a missing value comes back
        as None and the collector stores nothing for the account (``MISCONFIGURED``)."""
        advertiser = str(account_id).strip()
        try:
            client = self._get_client()
            response = await client.get(
                f"{self._api_base}/advertiser/info/",
                params={"advertiser_ids": json.dumps([advertiser]),
                        "fields": json.dumps(["currency", "timezone"])},
                headers=self._headers(),
            )
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, None) from exc
        data = self._envelope(response, None)
        for item in data.get("list") or []:
            if isinstance(item, dict) and str(item.get("advertiser_id") or advertiser) == \
                    advertiser:
                return AccountFacts(currency=item.get("currency") or None,
                                    timezone=item.get("timezone") or None)
        return AccountFacts(currency=None, timezone=None)

    # --- core read-then-act -----------------------------------------------------------------

    async def _reconcile_to(self, entity_id: str, *, target: str) -> ConnectorResult:
        """Read current operation_status, then mutate only if it differs (idempotent §6.1)."""
        try:
            campaign = await self._get_campaign(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise self._transport_error(exc, entity_id) from exc

        status = campaign.get("operation_status") if campaign is not None else None
        secondary = campaign.get("secondary_status") if campaign is not None else None
        if campaign is None or status is None or secondary in _TERMINAL_SECONDARY_STATUSES:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"tiktok campaign {entity_id} not found or not live "
                f"(operation_status={status} secondary_status={secondary})",
                entity_id=entity_id,
            )

        if status == target:
            logger.info(
                "tiktok campaign=%s already %s (advertiser=%s) — skipped",
                entity_id, target, self._advertiser_id,
            )
            return ConnectorResult.SKIPPED

        if self._dry_run:
            logger.warning(
                "DRY RUN: would set tiktok campaign %s to %s (advertiser=%s) — "
                "no API call made",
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
            "tiktok campaign=%s set %s -> %s (advertiser=%s)",
            entity_id, status, target, self._advertiser_id,
        )
        return ConnectorResult.SUCCESS

    # --- platform seams (overridden / mocked in tests) ----------------------------------

    async def _get_campaign(
        self, entity_id: str, *, fields: tuple[str, ...] = _CAMPAIGN_STATUS_FIELDS
    ) -> dict[str, Any] | None:
        """Return the campaign's status row from ``GET /campaign/get/``, or None if absent.

        Filters to the one campaign id (JSON-array filtering, the v1.3 convention) and
        requests ``operation_status`` + ``secondary_status`` — mirroring the backend's
        ``get_campaign_status``. A missing campaign is NOT an error envelope: TikTok
        returns ``code=0`` with an empty list, hence the ``None`` return (the caller maps
        it to §9.1 ``CAMPAIGN_NOT_FOUND`` structurally).
        """
        client = self._get_client()
        response = await client.get(
            f"{self._api_base}/campaign/get/",
            params={
                "advertiser_id": self._advertiser_id,
                "filtering": json.dumps({"campaign_ids": [str(entity_id)]}),
                "fields": json.dumps(list(fields)),
                "page_size": 1,
            },
            headers=self._headers(),
        )
        data = self._envelope(response, entity_id)
        for row in data.get("list") or []:
            if str(row.get("campaign_id")) == str(entity_id):
                return row
        return None

    async def _set_status(self, entity_id: str, target: str) -> None:
        """POST /campaign/status/update/ (verified v1.3 ``CampaignStatusUpdateBody`` shape)."""
        client = self._get_client()
        response = await client.post(
            f"{self._api_base}/campaign/status/update/",
            json={
                "advertiser_id": self._advertiser_id,
                "campaign_ids": [str(entity_id)],
                "operation_status": target,
            },
            headers=self._headers(),
        )
        self._envelope(response, entity_id)

    # --- helpers ------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        """The v1.3 auth header — ``Access-Token``, NOT ``Authorization: Bearer``."""
        return {"Access-Token": self._access_token}

    @staticmethod
    def _envelope_ok(response: httpx.Response) -> bool:
        """Whether the response is an HTTP success AND a ``code == 0`` envelope."""
        if not response.is_success:
            return False
        body = _parse_body(response)
        return body is not None and body.get("code") == 0

    def _envelope(self, response: httpx.Response, entity_id: str | None) -> dict[str, Any]:
        """Return the envelope's ``data`` dict, raising a mapped §9.1 error otherwise.

        Both failure shapes route through :func:`map_tiktok_error`: a non-2xx HTTP status
        AND the far more common app-error-in-a-200 (non-zero body ``code``).
        """
        if not self._envelope_ok(response):
            raise map_tiktok_error(response, entity_id)
        body = _parse_body(response)
        data = body.get("data") if body is not None else None
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _transport_error(exc: Exception, entity_id: str | None) -> ConnectorError:
        """Map a non-HTTP failure (timeout, connection error) to §9.1 PLATFORM_ERROR. A
        ConnectorError (an egress refusal) keeps its own code."""
        if isinstance(exc, ConnectorError):
            return exc
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"TikTok request failed: {exc}",
            entity_id=entity_id,
        )

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily build the httpx client (10s connect / 30s read). Imported here so a
        DRY-RUN-only deployment and the test suite don't pay the import at module load.

        The ``Access-Token`` header is attached per request (:meth:`_headers`) rather than
        at the client level so an injected test client sees the exact header convention on
        every captured request. No base_url — absolute URLs via ``self._api_base``."""
        if self._client is not None:
            return instrument(self._client, "tiktok")
        import httpx

        self._client = egress.client("tiktok", platform="tiktok",
                                     timeout=httpx.Timeout(30.0, connect=10.0))
        return instrument(self._client, "tiktok")


def _id_list(value: Any) -> tuple[str, ...]:
    """Advertiser ids from a list or a comma/space-separated string, de-duplicated."""
    if value is None:
        return ()
    parts = value if isinstance(value, (list, tuple)) else str(value).replace(",", " ").split()
    out: list[str] = []
    for part in parts:
        text = str(part).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


__all__ = ["TikTokConnector", "map_tiktok_error", "API_VERSION", "TIKTOK_API_BASE"]
