"""Meta (Facebook/Instagram) Ads connector — the second real platform integration.

Implements idempotent enable/pause against Meta's **Graph API** (§6.1) for one
advertiser, plus the §9.1 error-code mapping. Built to the same shape as the
Google Ads connector (`agent/connectors/google_ads.py`), which is the template.

Transport is the Graph API (REST/JSON over HTTPS at https://graph.facebook.com),
**not** the Facebook Business SDK — that is overkill for this scope, so the only
dependency is ``httpx`` (already a core dependency). Authentication is a single
long-lived system-user access token; there is no runtime OAuth refresh dance.

Entity type (same opacity note as `google_ads.py`): the protocol carries only an
**opaque** ``platform_entity_id`` (§6.2); ``entity_type`` lives on the backend and
is *not* on the wire. This connector treats every ``meta`` entity as a **campaign**
and acts on the campaign's configured ``status`` (the field the mutation controls).

  IDEMPOTENCY uses ``status``, NOT ``effective_status`` (§6.1). ``status`` is what a
  mutation writes; ``effective_status`` is a *computed* rollup that can read
  ``PAUSED`` / ``CAMPAIGN_PAUSED`` for reasons unrelated to the configured state
  (parent paused, billing hold, natural end), so it is not a reliable equality
  check for "is this already in the desired state?".

DRY_RUN mirrors the Google Ads connector: the full read + decision path runs
(token auth, status GET, error mapping), but the mutating POST is replaced with a
log line and ``SUCCESS`` is returned. ``fetch_metrics`` is read-only and always
runs for real (no account state is touched), even under DRY_RUN.

The ``httpx.AsyncClient`` is built lazily and pinned to a **10s connect / 30s read**
timeout — Meta's Graph API has been known to hang on rare occasions, and an
unbounded read would stall the engine. Tests inject a client backed by
``httpx.MockTransport`` so the real request-building path is exercised without a
network call.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

# Pinned Graph API version. Meta deprecates versions on a rolling ~2-year window;
# pinning keeps field availability and error shapes deterministic. v23.0 is the
# current stable version targeted by this protocol revision (mirrors the Google Ads
# connector's v23 pin). Bumping it is a deliberate, reviewed change.
API_VERSION = "v23.0"

GRAPH_BASE = "https://graph.facebook.com"

# Meta campaign.status enum values. `status` is the configured/editable state the
# mutation controls (cf. the read-only computed `effective_status`).
_ACTIVE = "ACTIVE"
_PAUSED = "PAUSED"
# Terminal states a campaign can be GET-readable in but which we cannot enable/pause
# toward — treated as "not a live campaign" (§9.1 CAMPAIGN_NOT_FOUND), mirroring how
# the Google Ads connector treats REMOVED.
_TERMINAL_STATUSES = frozenset({"DELETED", "ARCHIVED"})

#: Configured campaign `status` → normalised EntityStatus.
_ENTITY_STATUS = {
    _ACTIVE: EntityStatus.ACTIVE,
    _PAUSED: EntityStatus.PAUSED,
    "DELETED": EntityStatus.ARCHIVED,
    "ARCHIVED": EntityStatus.ARCHIVED,
}

#: Fields read by `get_state`. `objective` exists on campaigns only, so an ad set or ad id
#: fails the read ("nonexisting field … on node type …") instead of passing as a campaign
#: (Meta is mapped at campaign level).
_STATE_FIELDS = "id,name,status,account_id,objective"

# Insights fields, requested at ``level=campaign`` on the ad account. `date_start`
# / `date_stop` come back on every row with `time_increment=1`. `spend` + `account_currency`
# are the cost (collected locally; shared only with consent). `post_engagement` is not
# an insights field: it is read from `actions` (action type `post_engagement`), which is
# also the exact engagement-rate numerator. `inline_post_engagement` is the
# backend's legacy engagement count (local only, comparison). The video `*_watched_actions`
# are action lists, flattened to the `video_view` integer by the normaliser.
_INSIGHTS_FIELDS: tuple[str, ...] = (
    "campaign_id",
    "campaign_name",
    "account_currency",
    "spend",
    "impressions",
    "clicks",
    "inline_link_clicks",
    "ctr",
    "reach",
    "frequency",
    "video_thruplay_watched_actions",
    "video_p25_watched_actions",
    "video_p50_watched_actions",
    "video_p75_watched_actions",
    "video_p100_watched_actions",
    "actions",
    "inline_post_engagement",
)

#: Campaign ids per insights ``filtering`` IN list.
_INSIGHTS_IDS_PER_REQUEST = 100

# Defensive cap on Insights pagination — a multi-month campaign at `time_increment=1`
# spans many daily rows across several pages; this bounds a misbehaving/looping API.
_MAX_INSIGHT_PAGES = 200

#: Mapping pickers: fields read, page size, and a page cap per list.
_ADACCOUNT_FIELDS = "account_id,name,currency,account_status"
#: The login's own tasks on an ad account (AdAccount ``user_tasks``). Business settings'
#: "Manage campaigns" is the ADVERTISE task; "Manage ad account" (MANAGE) includes it.
_TASKS_FIELD = "user_tasks"
SWITCH_TASKS = frozenset({"ADVERTISE", "MANAGE"})
NO_SWITCH_NOTE = "this login can't switch campaigns here (needs Manage campaigns)"


def can_switch_tasks(tasks: tuple[str, ...] | None) -> bool | None:
    """True / False from an ad account's ``user_tasks``; None when Meta didn't say."""
    if tasks is None:
        return None
    return bool(SWITCH_TASKS & set(tasks))


def _tasks(row: dict) -> tuple[str, ...] | None:
    value = row.get(_TASKS_FIELD)
    if not isinstance(value, list):
        return None
    return tuple(str(t).upper() for t in value)


def _tasks_field_refused(exc: ConnectorError) -> bool:
    """Meta refused the ``user_tasks`` field itself (e.g. "nonexisting field"): read again
    without it rather than failing the whole read."""
    return exc.code is ConnectorErrorCode.PLATFORM_ERROR and _TASKS_FIELD in exc.message
_CAMPAIGN_LIST_FIELDS = "id,name,status,objective"
_LIST_PAGE_SIZE = 100
_MAX_LIST_PAGES = 60

#: Ad account ``account_status`` codes (Graph AdAccount reference) → display name.
_ACCOUNT_STATUS = {
    1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW",
    8: "PENDING_SETTLEMENT", 9: "IN_GRACE_PERIOD", 100: "PENDING_CLOSURE", 101: "CLOSED",
    201: "ANY_ACTIVE", 202: "ANY_CLOSED",
}
#: Account statuses the picker greys out (the account can no longer run campaigns).
_CLOSED_ACCOUNT_STATUSES = frozenset({100, 101, 202})

#: Credential keys required to build a connector (single long-lived system-user token).
REQUIRED_CREDENTIAL_KEYS = ("access_token", "ad_account_id")

#: Owner-level AUTH keys (local auth slot) — just the system-user token; the
#: ``ad_account_id`` is NOT here, it comes from the local mapping.
REQUIRED_AUTH_KEYS = ("access_token",)

# §9.1 mapping inputs (Meta error codes — https://developers.facebook.com/docs/graph-api/guides/error-handling).
_CREDENTIALS_CODES = frozenset({190})  # OAuth access token invalid/expired/revoked
_RATE_LIMIT_CODES = frozenset({4, 17, 80004})  # app- / user- / ads-level throttling
# Permission errors: 10 (permission denied) and the 200-299 "Permissions error" family.
_PERMISSION_CODES = frozenset({10, *range(200, 300)})

#: The fix for a refused change, named wherever NO_PERMISSION is shown.
PERMISSION_HINT = (
    "Check that the connector's system user has Manage campaigns on the ad account (Business "
    "settings > Users > System users > Assign assets) and that its token has ads_management."
)


def map_meta_error(response: httpx.Response, entity_id: str | None = None, *,
                   write: bool = False, account_id: str | None = None) -> ConnectorError:
    """Map a non-2xx Graph API response onto a structured §9.1 ``ConnectorError``.

    Meta wraps API errors as ``{"error": {"code", "error_subcode", "message",
    "fbtrace_id"}}`` and frequently returns HTTP 400 even for auth failures, so the
    classification is driven by the **body's** ``code`` / ``error_subcode``, not the
    HTTP status. The mapping:

    - ``190`` (OAuth token invalid/expired/revoked) → ``CREDENTIALS_EXPIRED``
    - ``100`` with ``error_subcode == 33`` or an "Unsupported get/post request" message
      ("does not exist, cannot be loaded due to missing permissions, or does not support
      this operation"): on a read → ``CAMPAIGN_NOT_FOUND`` ("not found, or no access"); on a
      **write** (``write=True``, made only after the same object was just read) the object
      exists, so → ``NO_PERMISSION`` with :data:`PERMISSION_HINT`
    - ``10`` / ``200``–``299`` (permission errors) → ``NO_PERMISSION``
    - ``4`` / ``17`` / ``80004`` (app / user / ads request-limit throttling) → ``RATE_LIMITED``
    - anything else, including 5xx with no parseable error body → ``PLATFORM_ERROR``

    The surfaced message carries Meta's own ``message`` and ``fbtrace_id`` for support.
    """
    status_code = response.status_code
    error = _extract_error(response)

    if not isinstance(error, dict):
        # No parseable Graph error body (e.g. an HTML 502 from an edge proxy).
        snippet = (response.text or "")[:200]
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"Meta Graph API HTTP {status_code} with no error body: {snippet!r}",
            entity_id=entity_id,
        )

    code = error.get("code")
    subcode = error.get("error_subcode")
    message = error.get("message", "")
    fbtrace_id = error.get("fbtrace_id")
    detail = f"{message} (code={code} subcode={subcode} fbtrace_id={fbtrace_id})"

    if code in _CREDENTIALS_CODES:
        return ConnectorError(
            ConnectorErrorCode.CREDENTIALS_EXPIRED,
            f"Meta rejected the access token: {detail}",
            entity_id=entity_id,
        )
    where = f"ad account {account_id}" if account_id else "the ad account"
    lowered = str(message).lower()
    unsupported = "unsupported get request" in lowered or "unsupported post request" in lowered
    if code == 100 and (subcode == 33 or unsupported):
        if write:
            return ConnectorError(
                ConnectorErrorCode.NO_PERMISSION,
                f"Meta refused the change: campaign {entity_id} exists but this login may not "
                f"change it on {where}. {PERMISSION_HINT} ({detail})",
                entity_id=entity_id,
            )
        return ConnectorError(
            ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
            f"Meta object not found, or this login has no access to it: {detail}",
            entity_id=entity_id,
        )
    if code in _PERMISSION_CODES:
        return ConnectorError(
            ConnectorErrorCode.NO_PERMISSION,
            f"Meta refused the request for missing permission on {where}. "
            f"{PERMISSION_HINT} ({detail})",
            entity_id=entity_id,
        )
    if code in _RATE_LIMIT_CODES:
        return ConnectorError(
            ConnectorErrorCode.RATE_LIMITED,
            f"Meta throttled the request: {detail}",
            entity_id=entity_id,
        )
    return ConnectorError(
        ConnectorErrorCode.PLATFORM_ERROR,
        f"Meta Graph API error (HTTP {status_code}): {detail}",
        entity_id=entity_id,
    )


def _extract_error(response: httpx.Response) -> dict[str, Any] | None:
    """Best-effort parse of the ``error`` object from a Graph error response."""
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        return None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return error
    return None


#: Permissions the connector needs: ``ads_read`` to read and list, ``ads_management`` to
#: switch campaigns (the token check).
READ_PERMISSION = "ads_read"
WRITE_PERMISSION = "ads_management"


@dataclass(frozen=True)
class MetaTokenReport:
    """Who a token belongs to and what it was granted (``/me`` + ``/me/permissions``)."""

    user_id: str
    name: str | None
    granted: tuple[str, ...]
    declined: tuple[str, ...]

    @property
    def can_switch(self) -> bool:
        return WRITE_PERMISSION in self.granted

    @property
    def can_read(self) -> bool:
        return READ_PERMISSION in self.granted or self.can_switch


class MetaConnector(Connector):
    """Idempotent enable/pause for one advertiser's Meta campaigns via the Graph API."""

    platform = "meta"

    def __init__(
        self,
        *,
        access_token: str,
        ad_account_id: str,
        dry_run: bool = False,
        client: httpx.AsyncClient | None = None,
        api_version: str = API_VERSION,
    ) -> None:
        self._access_token = access_token
        self._ad_account_id = str(ad_account_id)
        self._dry_run = dry_run
        self._api_version = api_version
        self._client = client  # may be injected (tests); else built lazily

    @classmethod
    def from_credentials(cls, creds: dict[str, Any], *, dry_run: bool = False) -> MetaConnector:
        """Build from a per-advertiser credential dict (registry entry point)."""
        missing = [k for k in REQUIRED_CREDENTIAL_KEYS if not creds.get(k)]
        if missing:
            raise ValueError(f"meta credentials missing required key(s): {', '.join(missing)}")
        return cls(
            access_token=creds["access_token"],
            ad_account_id=creds["ad_account_id"],
            dry_run=dry_run,
        )

    @classmethod
    def from_auth(cls, auth: dict[str, Any], *, dry_run: bool = False) -> MetaConnector:
        """Build from an owner-level **auth** dict with NO ad account id (local auth slot).

        Used by the auth-slot "Test connection" path: the operator enters only the
        system-user ``access_token``; the per-account ``ad_account_id`` comes from the
        local mapping and is absent here, so only :meth:`auth_healthcheck` (the account-free
        ``GET /me`` token probe) is meaningful on the returned instance.
        """
        missing = [k for k in REQUIRED_AUTH_KEYS if not auth.get(k)]
        if missing:
            raise ValueError(f"meta auth missing required key(s): {', '.join(missing)}")
        return cls(access_token=auth["access_token"], ad_account_id="", dry_run=dry_run)

    # --- public idempotent operations -------------------------------------------------

    async def enable(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_ACTIVE)

    async def pause(self, entity_id: str) -> ConnectorResult:
        return await self._reconcile_to(entity_id, target=_PAUSED)

    async def get_state(self, entity_id: str) -> EntityState:
        """Read one campaign (status, name, owning ad account) — read-only, for mapping validation.

        The mutation path addresses the campaign node directly and never names the ad
        account, so the owning ``account_id`` read here is what ties an entity to the
        mapped account. Meta returns it bare (no ``act_``).
        """
        try:
            client = self._get_client()
            response = await client.get(
                f"/{self._api_version}/{entity_id}", params={"fields": _STATE_FIELDS}
            )
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, entity_id) from exc
        if not response.is_success:
            err = map_meta_error(response, entity_id)
            if "node type" in err.message.lower():
                raise ConnectorError(
                    ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                    f"meta entity {entity_id} is not a campaign: {err.message}",
                    entity_id=entity_id,
                ) from err
            raise err
        try:
            data = response.json()
        except ValueError as exc:
            raise ConnectorError(
                ConnectorErrorCode.PLATFORM_ERROR,
                "Meta returned a non-JSON campaign body",
                entity_id=entity_id,
            ) from exc
        raw = str(data.get("status") or "")
        if not raw or not data.get("id"):
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"meta campaign {entity_id} returned no status",
                entity_id=entity_id,
            )
        account = str(data.get("account_id") or "").strip()
        return EntityState(
            entity_id=str(entity_id),
            status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER),
            raw_status=raw,
            name=data.get("name"),
            account_id=account.removeprefix("act_"),
        )

    async def healthcheck(self) -> HealthcheckResult:
        """Lightweight token probe for §8 status reporting: ``GET /me``.

        This is **auth-only** (it validates the system-user token, not any one ad account) —
        which is exactly the right scope for a slot check (a slot holds no account id; the
        account comes from the local mapping). It
        is therefore an alias for :meth:`auth_healthcheck`. Account reachability is a
        separate probe (:meth:`check_account`) run against the mapped account id.
        """
        return await self.auth_healthcheck()

    async def auth_healthcheck(self) -> HealthcheckResult:
        """Account-free token probe (``GET /me``) for an owner-level auth slot.

        Validates only that the system-user access token is live. It deliberately does NOT
        check an ad account — that is :meth:`check_account`'s job. Returns
        a :class:`HealthcheckResult` so the UI can show the §9.1 reason (an expired token vs.
        a transport failure) instead of a blanket "rejected by platform".
        """
        try:
            client = self._get_client()
            response = await client.get(
                f"/{self._api_version}/me",
                params={"fields": "id"},
            )
        except Exception as exc:  # noqa: BLE001 — any transport failure = unhealthy
            logger.info("meta auth healthcheck failed: %s", exc)
            return HealthcheckResult(
                ok=False, detail=f"could not reach Meta: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if response.is_success:
            return HealthcheckResult(ok=True, detail="auth valid")
        err = map_meta_error(response)
        logger.info(
            "meta auth healthcheck failed http=%s code=%s error=%s",
            response.status_code,
            err.code.value,
            err.message,
        )
        return HealthcheckResult(ok=False, detail=err.message, code=err.code)

    async def check_account(self) -> HealthcheckResult:
        """Probe that the (token + wire ``ad_account_id``) pair can reach the ad account.

        This is the piece the auth-only ``/me`` probe deliberately does NOT cover: a valid
        token can still be paired with an ``ad_account_id`` it cannot access. A bogus or
        inaccessible account ⇒ Meta returns an error (commonly code 100 → CAMPAIGN_NOT_FOUND
        in our mapping), so this surfaces **not-ok** rather than a false green.
        ``ad_account_id`` is the BARE account id from the local mapping; the ``act_`` prefix
        the ad account object needs is added below.

        Note the enable/pause mutation path addresses the campaign node directly and never
        names the ad account, so without this probe a bogus mapped account would pass
        green — which is exactly the false-positive this guards against.
        """
        if not self._ad_account_id:
            # No account bound (e.g. an auth-slot-only instance) — nothing to reach.
            return HealthcheckResult(
                ok=False, detail="no ad account id bound",
                code=ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
            )
        # The stored account id is BARE (no leading ``act_``). The ad account object is
        # addressed as ``act_<id>``; add the prefix here (idempotently) so a bare id like
        # ``101000000000001`` resolves instead of being looked up as a generic node id
        # (which Graph rejects with code 100/33).
        act_id = (
            self._ad_account_id
            if self._ad_account_id.startswith("act_")
            else f"act_{self._ad_account_id}"
        )
        try:
            client = self._get_client()
            response = await client.get(
                f"/{self._api_version}/{act_id}",
                params={"fields": "id"},
            )
        except Exception as exc:  # noqa: BLE001 — any transport failure = unreachable
            logger.info(
                "meta account check failed ad_account=%s: %s", self._ad_account_id, exc
            )
            return HealthcheckResult(
                ok=False, detail=f"could not reach Meta ad account: {exc}",
                code=ConnectorErrorCode.PLATFORM_ERROR,
            )
        if response.is_success:
            return HealthcheckResult(ok=True, detail="ad account reachable")
        err = map_meta_error(response, self._ad_account_id)
        logger.info(
            "meta account unreachable ad_account=%s http=%s code=%s error=%s",
            self._ad_account_id,
            response.status_code,
            err.code.value,
            err.message,
        )
        return HealthcheckResult(
            ok=False, detail=f"ad account {self._ad_account_id} unreachable: {err.message}",
            code=err.code,
        )

    # --- token verification (read-only) ---------------------------------------

    async def token_report(self) -> MetaTokenReport:
        """``GET /me`` (who the token is) and ``GET /me/permissions`` (what it may do).

        Shown after a token is pasted: the name, and a warning when ``ads_management`` is
        missing (the token can read but not switch campaigns). Read-only.
        """
        try:
            client = self._get_client()
            me = await client.get(f"/{self._api_version}/me", params={"fields": "id,name"})
            self._raise_for_error(me, None)
            perms = await client.get(f"/{self._api_version}/me/permissions")
            self._raise_for_error(perms, None)
            me_body, perms_body = me.json(), perms.json()
        except ConnectorError:
            raise
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"Meta returned an unreadable body: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        granted: list[str] = []
        declined: list[str] = []
        rows = perms_body.get("data") if isinstance(perms_body, dict) else None
        for row in rows or []:
            if not isinstance(row, dict) or not row.get("permission"):
                continue
            name = str(row["permission"])
            (granted if row.get("status") == "granted" else declined).append(name)
        me_body = me_body if isinstance(me_body, dict) else {}
        return MetaTokenReport(user_id=str(me_body.get("id") or ""),
                               name=me_body.get("name"), granted=tuple(sorted(granted)),
                               declined=tuple(sorted(declined)))

    async def account_tasks(self, account_id: str) -> tuple[str, ...] | None:
        """``GET /act_{id}?fields=user_tasks``: this login's tasks on the ad account
        (e.g. ``ADVERTISE`` = Manage campaigns). None when Meta doesn't report them.
        Read-only; used by the go-live checks."""
        bare = str(account_id or "").strip().removeprefix("act_")
        if not bare:
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no ad account id")
        try:
            client = self._get_client()
            response = await client.get(f"/{self._api_version}/act_{bare}",
                                        params={"fields": _TASKS_FIELD})
            self._raise_for_error(response, None)
            body = response.json()
        except ConnectorError as exc:
            if _tasks_field_refused(exc):
                return None
            raise
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"Meta returned an unreadable body: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        return _tasks(body) if isinstance(body, dict) else None

    # --- mapping pickers (read-only) -----------------------------------------

    async def list_accounts(self) -> Listing:
        """``GET /me/adaccounts``: the ad accounts the token can reach (bare ids).

        Also reads the login's ``user_tasks`` on each account: an account it may not switch
        campaigns on (no ADVERTISE / MANAGE) gets a note, and stays selectable (DRY RUN and
        reads still work). If Meta refuses that field, the list is read without it.
        """
        path = f"/{self._api_version}/me/adaccounts"
        try:
            rows, truncated = await self._list_paged(
                path, {"fields": f"{_ADACCOUNT_FIELDS},{_TASKS_FIELD}",
                       "limit": _LIST_PAGE_SIZE}, cap=MAX_LISTED_ACCOUNTS,
            )
        except ConnectorError as exc:
            if not _tasks_field_refused(exc):
                raise
            rows, truncated = await self._list_paged(
                path, {"fields": _ADACCOUNT_FIELDS, "limit": _LIST_PAGE_SIZE},
                cap=MAX_LISTED_ACCOUNTS,
            )
        accounts = []
        for row in rows:
            account = str(row.get("account_id") or row.get("id") or "").strip()
            account = account.removeprefix("act_")
            if not account:
                continue
            code = row.get("account_status")
            closed = code in _CLOSED_ACCOUNT_STATUSES
            note = "account closed" if closed else None
            if not closed and can_switch_tasks(_tasks(row)) is False:
                note = NO_SWITCH_NOTE
            accounts.append(AccountInfo(
                account_id=account, name=row.get("name"),
                status=_ACCOUNT_STATUS.get(code, str(code) if code is not None else None),
                currency=row.get("currency"), selectable=not closed, note=note,
            ))
        return Listing(tuple(accounts), truncated=truncated)

    async def list_entities(self, account_id: str) -> Listing:
        """``GET /act_{id}/campaigns``, all pages (cursor ``paging.next``, token stripped).

        No server-side status filter: the configured ``status`` is mapped like
        :meth:`get_state`, so ACTIVE/PAUSED rows are pickable and anything else Meta
        returns (ARCHIVED, DELETED) is listed as not switchable.
        """
        bare = str(account_id or "").strip().removeprefix("act_")
        if not bare:
            raise ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no ad account id")
        rows, truncated = await self._list_paged(
            f"/{self._api_version}/act_{bare}/campaigns",
            {"fields": _CAMPAIGN_LIST_FIELDS, "limit": _LIST_PAGE_SIZE},
            cap=MAX_LISTED_ENTITIES,
        )
        items = []
        for row in rows:
            entity_id = str(row.get("id") or "").strip()
            if not entity_id:
                continue
            raw = str(row.get("status") or "")
            items.append(EntityInfo(
                entity_id=entity_id, name=row.get("name"),
                status=_ENTITY_STATUS.get(raw, EntityStatus.OTHER), raw_status=raw,
                kind=row.get("objective"),
            ))
        return Listing(tuple(items), truncated=truncated)

    async def _list_paged(self, path: str, params: dict[str, Any], *,
                          cap: int) -> tuple[list[dict[str, Any]], bool]:
        """GET a Graph edge and follow ``paging.next`` up to ``cap`` rows."""
        rows: list[dict[str, Any]] = []
        try:
            client = self._get_client()
            response = await client.get(path, params=params)
            pages = 1
            while True:
                self._raise_for_error(response, None)
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("not a JSON object")
                rows.extend(r for r in payload.get("data") or [] if isinstance(r, dict))
                next_url = _next_page(payload)
                if not next_url or len(rows) >= cap or pages >= _MAX_LIST_PAGES:
                    break
                # The bearer client may only reach Meta's API host.
                egress.check_followed(next_url, "meta", platform="meta")
                response = await client.get(next_url)
                pages += 1
        except ConnectorError:
            raise
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 f"Meta returned an unreadable list body: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 — transport failure
            raise self._transport_error(exc, None) from exc
        truncated = len(rows) > cap or bool(next_url)
        return rows[:cap], truncated

    # --- metrics (read-only) -----------------------------------------------

    @staticmethod
    def _act(account_id: str) -> str:
        bare = str(account_id).strip()
        return bare if bare.startswith("act_") else f"act_{bare}"

    async def fetch_metrics(
        self, account_id: str, entity_ids, date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        """Every mapped campaign of one ad account: ``GET /act_{id}/insights`` at
        ``level=campaign``, ``time_increment=1``, filtered to the campaign ids, paged.

        Read-only, so it runs for real under DRY_RUN. Rows carry ``entity_id`` (the
        campaign id), ``date`` (``date_start``, the account day), ``entity_name``,
        ``currency`` (``account_currency``) and Meta's raw fields. Maps failures to §9.1.
        """
        ids = list(dict.fromkeys(str(e).strip() for e in entity_ids if str(e).strip()))
        if not ids or date_from > date_to:
            return []
        try:
            rows: list[dict[str, Any]] = []
            for start in range(0, len(ids), _INSIGHTS_IDS_PER_REQUEST):
                rows.extend(await self._fetch_insights(
                    account_id, ids[start:start + _INSIGHTS_IDS_PER_REQUEST],
                    date_from, date_to))
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise ConnectorError(
                ConnectorErrorCode.PLATFORM_ERROR, f"Meta insights fetch failed: {exc}",
            ) from exc
        wanted = set(ids)
        out: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            entity = str(item.get("campaign_id") or "")
            if entity not in wanted:
                continue
            row = dict(item)
            row["entity_id"] = entity
            row["date"] = str(item.get("date_start") or "")
            row["entity_name"] = item.get("campaign_name")
            if item.get("account_currency"):
                row["currency"] = item["account_currency"]
            out.append(row)
        return out

    async def _fetch_insights(
        self, account_id: str, ids: list[str], date_from: date, date_to: date
    ) -> list[dict[str, Any]]:
        client = self._get_client()
        params = {
            "level": "campaign",
            "fields": ",".join(_INSIGHTS_FIELDS),
            "time_range": json.dumps(
                {"since": date_from.isoformat(), "until": date_to.isoformat()}
            ),
            "time_increment": 1,
            "filtering": json.dumps(
                [{"field": "campaign.id", "operator": "IN", "value": ids}]
            ),
            "limit": 500,
        }
        rows: list[dict[str, Any]] = []
        response = await client.get(
            f"/{self._api_version}/{self._act(account_id)}/insights", params=params)
        self._raise_for_error(response, None)
        payload = response.json()
        rows.extend(payload.get("data", []))
        # Cursor pagination: `paging.next` is absolute; any echoed `access_token` is stripped
        # so it can never reach the httpx INFO request log.
        pages = 0
        next_url = _next_page(payload)
        while next_url and pages < _MAX_INSIGHT_PAGES:
            # The bearer client may only reach Meta's API host.
            egress.check_followed(next_url, "meta", platform="meta")
            response = await client.get(next_url)
            self._raise_for_error(response, None)
            payload = response.json()
            rows.extend(payload.get("data", []))
            next_url = _next_page(payload)
            pages += 1
        if next_url:
            raise ConnectorError(
                ConnectorErrorCode.PLATFORM_ERROR,
                f"Meta insights paging passed the {_MAX_INSIGHT_PAGES}-page cap "
                f"(account {account_id}); nothing stored from this pull",
            )
        return rows

    async def account_facts(self, account_id: str) -> AccountFacts:
        """``GET /act_{id}?fields=currency,timezone_name`` (cached 24 h by the collector)."""
        try:
            client = self._get_client()
            response = await client.get(f"/{self._api_version}/{self._act(account_id)}",
                                        params={"fields": "currency,timezone_name"})
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, None) from exc
        self._raise_for_error(response, None)
        try:
            data = response.json()
        except ValueError as exc:
            raise ConnectorError(ConnectorErrorCode.PLATFORM_ERROR,
                                 "Meta returned an unreadable ad account body") from exc
        data = data if isinstance(data, dict) else {}
        return AccountFacts(currency=data.get("currency") or None,
                            timezone=data.get("timezone_name") or None)

    # --- core read-then-act -----------------------------------------------------------------

    async def _reconcile_to(self, entity_id: str, *, target: str) -> ConnectorResult:
        """Read current status, then mutate only if it differs (idempotent §6.1)."""
        try:
            status = await self._get_status(entity_id)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001 — map every transport failure to §9.1
            raise self._transport_error(exc, entity_id) from exc

        if status is None or status in _TERMINAL_STATUSES:
            raise ConnectorError(
                ConnectorErrorCode.CAMPAIGN_NOT_FOUND,
                f"meta campaign {entity_id} not found or not live (status={status})",
                entity_id=entity_id,
            )

        if status == target:
            logger.info(
                "meta entity=%s already %s (ad_account=%s) — skipped",
                entity_id,
                target,
                self._ad_account_id,
            )
            return ConnectorResult.SKIPPED

        if self._dry_run:
            logger.warning("DRY RUN: would mutate meta entity %s to %s", entity_id, target)
            return ConnectorResult.SUCCESS

        try:
            await self._set_status(entity_id, target)
        except ConnectorError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._transport_error(exc, entity_id) from exc

        logger.info(
            "meta entity=%s set %s -> %s (ad_account=%s)",
            entity_id,
            status,
            target,
            self._ad_account_id,
        )
        return ConnectorResult.SUCCESS

    # --- platform seams (overridden / mocked in tests) ----------------------------------

    async def _get_status(self, entity_id: str) -> str | None:
        """Return the campaign's configured ``status`` (e.g. ``ACTIVE``), or None."""
        client = self._get_client()
        response = await client.get(
            f"/{self._api_version}/{entity_id}",
            params={"fields": "status"},
        )
        self._raise_for_error(response, entity_id)
        data = response.json()
        return data.get("status")

    async def _set_status(self, entity_id: str, target: str) -> None:
        """POST the new ``status`` to the campaign node (form-encoded, as Meta expects)."""
        client = self._get_client()
        response = await client.post(
            f"/{self._api_version}/{entity_id}",
            data={"status": target},
        )
        if not response.is_success:
            # made right after reading the same campaign: "does not exist / missing
            # permissions" here means the login may not change it (NO_PERMISSION)
            raise map_meta_error(response, entity_id, write=True,
                                 account_id=self._ad_account_id)

    # --- helpers ------------------------------------------------------------------------

    def _raise_for_error(self, response: httpx.Response, entity_id: str | None) -> None:
        """Raise a mapped §9.1 ``ConnectorError`` on any non-2xx Graph response."""
        if response.is_success:
            return
        raise map_meta_error(response, entity_id)

    @staticmethod
    def _transport_error(exc: Exception, entity_id: str | None) -> ConnectorError:
        """Map a non-HTTP failure (timeout, connection error) to §9.1 PLATFORM_ERROR. A
        ConnectorError (an egress refusal) keeps its own code."""
        if isinstance(exc, ConnectorError):
            return exc
        return ConnectorError(
            ConnectorErrorCode.PLATFORM_ERROR,
            f"Meta request failed: {exc}",
            entity_id=entity_id,
        )

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily build the httpx client (10s connect / 30s read). Imported here so a
        DRY-RUN-only deployment and the test suite don't pay the import at module load.

        The access token is carried as an ``Authorization: Bearer`` header set on the
        client itself, so every request — including any absolute ``paging.next`` URL —
        inherits it and no call site can accidentally leak it as an ``access_token=``
        query parameter (httpx logs request URLs at INFO but never headers). The client is
        scoped to ``graph.facebook.com`` by the egress allowlist, so the token can
        never be sent to another host."""
        if self._client is not None:
            return instrument(self._client, "meta")
        import httpx

        self._client = egress.client(
            "meta", platform="meta",
            base_url=GRAPH_BASE,
            headers={"Authorization": f"Bearer {self._access_token}"},
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        return instrument(self._client, "meta")


def _next_page(payload: dict[str, Any]) -> str | None:
    """Extract the ``paging.next`` absolute URL from an Insights response, or None.

    Any ``access_token`` query parameter Meta may echo into the URL is stripped — auth
    is carried by the client's ``Authorization`` header, and a token in the URL would
    otherwise surface in httpx's INFO request log when we follow the page."""
    paging = payload.get("paging")
    if isinstance(paging, dict):
        nxt = paging.get("next")
        if isinstance(nxt, str) and nxt:
            return _strip_access_token(nxt)
    return None


def _strip_access_token(url: str) -> str:
    """Remove any ``access_token`` query parameter from ``url``, preserving the rest."""
    parts = urlsplit(url)
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "access_token"
    ]
    return urlunsplit(parts._replace(query=urlencode(query)))


__all__ = ["MetaConnector", "MetaTokenReport", "READ_PERMISSION", "WRITE_PERMISSION",
           "map_meta_error"]
