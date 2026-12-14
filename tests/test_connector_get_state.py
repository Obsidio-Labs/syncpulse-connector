"""`Connector.get_state` on all four platforms (read-only; mocked transports, no network).

Fixtures use real-world shapes: bare numeric ids, Meta's bare `account_id`, DV360's
`advertiserId`, TikTok's 200-with-code envelope.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode, EntityStatus
from agent.connectors.dv360 import DV360Connector
from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.connectors.tiktok import TikTokConnector

# --- Google Ads ---------------------------------------------------------------------------

GA_CREDS = {
    "developer_token": "dev", "client_id": "cid", "client_secret": "csec",
    "refresh_token": "rt", "customer_id": "4440001111", "login_customer_id": "4440009999",
}


class _GARow(GoogleAdsConnector):
    def __init__(self, row, *, dry_run=False, raise_exc=None, **over) -> None:
        super().__init__(**{**GA_CREDS, **over}, dry_run=dry_run)
        self._row, self._raise = row, raise_exc
        self.reads: list[str] = []
        self.set_calls: list[tuple] = []

    async def _get_state_row(self, entity_id):
        self.reads.append(entity_id)
        if self._raise is not None:
            raise self._raise
        return self._row

    async def _set_status(self, entity_id, target):  # pragma: no cover - must not be called
        self.set_calls.append((entity_id, target))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("ENABLED", EntityStatus.ACTIVE), ("PAUSED", EntityStatus.PAUSED),
     ("REMOVED", EntityStatus.ARCHIVED), ("UNKNOWN", EntityStatus.OTHER)],
)
async def test_google_ads_get_state_maps_status(raw, expected) -> None:
    conn = _GARow({"status": raw, "name": "Brand X — Search", "customer_id": "4440001111"})
    state = await conn.get_state("44400000101")
    assert state.status is expected and state.raw_status == raw
    assert state.name == "Brand X — Search"
    assert state.account_id == "4440001111"
    assert state.entity_id == "44400000101"


async def test_google_ads_get_state_not_found_and_bad_ids() -> None:
    with pytest.raises(ConnectorError) as exc:
        await _GARow(None).get_state("44400000101")
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    conn = _GARow({"status": "ENABLED"})
    for bad in ("abc", "123-456", ""):
        with pytest.raises(ConnectorError) as exc:
            await conn.get_state(bad)
        assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    assert conn.reads == [], "a non-numeric id never reaches the API"
    with pytest.raises(ConnectorError):
        await _GARow({"status": "ENABLED"}, customer_id="").get_state("44400000101")


async def test_google_ads_get_state_maps_platform_exceptions() -> None:
    class RefreshError(Exception):
        pass

    with pytest.raises(ConnectorError) as exc:
        await _GARow(None, raise_exc=RefreshError("invalid_grant")).get_state("44400000101")
    assert exc.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


async def test_google_ads_get_state_reads_under_dry_run_and_never_mutates() -> None:
    conn = _GARow({"status": "PAUSED", "name": "x", "customer_id": "4440001111"}, dry_run=True)
    assert (await conn.get_state("44400000101")).status is EntityStatus.PAUSED
    assert conn.reads == ["44400000101"] and conn.set_calls == []


def test_google_ads_state_query_is_campaign_level_under_the_bound_customer() -> None:
    searches: list[tuple[str, str]] = []
    row = SimpleNamespace(
        campaign=SimpleNamespace(status=SimpleNamespace(name="ENABLED"), name="Brand X"),
        customer=SimpleNamespace(id=4440001111),
    )

    class _Service:
        def search(self, *, customer_id, query):
            searches.append((customer_id, query))
            return [row]

    client = SimpleNamespace(get_service=lambda name, version: _Service())
    conn = GoogleAdsConnector(**GA_CREDS, client=client)
    out = conn._get_state_row_blocking("44400000101")
    assert out == {"status": "ENABLED", "name": "Brand X", "customer_id": "4440001111"}
    customer, query = searches[0]
    assert customer == "4440001111"
    assert "FROM campaign" in query and "campaign.id = 44400000101" in query
    assert "customer.id" in query and "campaign.status" in query and "campaign.name" in query


# --- Meta ---------------------------------------------------------------------------------

META_CAMPAIGN = "120299990000000600"
META_ACCOUNT = "101000000000001"


def _meta(handler, *, dry_run=False) -> MetaConnector:
    client = httpx.AsyncClient(base_url=GRAPH_BASE, headers={"Authorization": "Bearer tok"},
                               transport=httpx.MockTransport(handler))
    return MetaConnector(access_token="tok", ad_account_id=META_ACCOUNT, dry_run=dry_run,
                         client=client)


def _meta_ok(status="ACTIVE", account=META_ACCOUNT, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json={"id": META_CAMPAIGN, "name": "Spring Awareness",
                                         "status": status, "account_id": account,
                                         "objective": "OUTCOME_AWARENESS"})
    return handler


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("ACTIVE", EntityStatus.ACTIVE), ("PAUSED", EntityStatus.PAUSED),
     ("ARCHIVED", EntityStatus.ARCHIVED), ("DELETED", EntityStatus.ARCHIVED),
     ("IN_PROCESS", EntityStatus.OTHER)],
)
async def test_meta_get_state_maps_status(raw, expected) -> None:
    state = await _meta(_meta_ok(raw)).get_state(META_CAMPAIGN)
    assert state.status is expected
    assert state.account_id == META_ACCOUNT and state.name == "Spring Awareness"


async def test_meta_get_state_request_shape_and_dry_run_read() -> None:
    seen: list[httpx.Request] = []
    state = await _meta(_meta_ok(seen=seen), dry_run=True).get_state(META_CAMPAIGN)
    assert state.status is EntityStatus.ACTIVE
    (req,) = seen
    assert req.method == "GET"
    assert req.url.path == f"/v23.0/{META_CAMPAIGN}"
    fields = req.url.params["fields"].split(",")
    assert {"status", "name", "account_id", "objective"} <= set(fields)
    assert "access_token" not in str(req.url)
    assert req.headers["Authorization"] == "Bearer tok"


async def test_meta_get_state_strips_act_prefix_from_the_owner() -> None:
    state = await _meta(_meta_ok(account=f"act_{META_ACCOUNT}")).get_state(META_CAMPAIGN)
    assert state.account_id == META_ACCOUNT


async def test_meta_ad_set_id_is_not_a_campaign() -> None:
    def handler(request):
        return httpx.Response(400, json={"error": {
            "code": 100, "type": "OAuthException",
            "message": "(#100) Tried accessing nonexisting field (objective) on node type "
                       "(AdSet)"}})
    with pytest.raises(ConnectorError) as exc:
        await _meta(handler).get_state("120299990000000601")
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    assert "not a campaign" in exc.value.message


@pytest.mark.parametrize(
    ("body", "code"),
    [({"error": {"code": 190, "message": "Error validating access token"}},
      ConnectorErrorCode.CREDENTIALS_EXPIRED),
     ({"error": {"code": 100, "error_subcode": 33, "message": "Unsupported get request."}},
      ConnectorErrorCode.CAMPAIGN_NOT_FOUND),
     ({"error": {"code": 17, "message": "User request limit reached"}},
      ConnectorErrorCode.RATE_LIMITED)],
)
async def test_meta_get_state_maps_errors(body, code) -> None:
    conn = _meta(lambda request: httpx.Response(400, json=body))
    with pytest.raises(ConnectorError) as exc:
        await conn.get_state(META_CAMPAIGN)
    assert exc.value.code is code


async def test_meta_get_state_transport_and_body_failures() -> None:
    def boom(request):
        raise httpx.ConnectTimeout("timed out")
    with pytest.raises(ConnectorError) as exc:
        await _meta(boom).get_state(META_CAMPAIGN)
    assert exc.value.code is ConnectorErrorCode.PLATFORM_ERROR
    with pytest.raises(ConnectorError) as exc:
        await _meta(lambda r: httpx.Response(200, text="<html>")).get_state(META_CAMPAIGN)
    assert exc.value.code is ConnectorErrorCode.PLATFORM_ERROR
    with pytest.raises(ConnectorError) as exc:
        await _meta(lambda r: httpx.Response(200, json={"id": META_CAMPAIGN})).get_state("x")
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND


# --- DV360 --------------------------------------------------------------------------------

DV_ADVERTISER = "900000746"
DV_IO = "90000099"


def _dv360(io_handler, *, advertiser=DV_ADVERTISER, dry_run=False, seen=None) -> DV360Connector:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.x", "expires_in": 3599})
        return io_handler(request)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DV360Connector(refresh_token="rt", client_id="cid", client_secret="cs",
                          advertiser_id=advertiser, dry_run=dry_run, client=client)


def _io(status, advertiser=DV_ADVERTISER):
    def handler(request):
        return httpx.Response(200, json={"name": f"advertisers/{advertiser}/insertionOrders/"
                                                 f"{DV_IO}",
                                         "advertiserId": advertiser, "insertionOrderId": DV_IO,
                                         "displayName": "BRAND_X_2021_IO",
                                         "entityStatus": status})
    return handler


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("ENTITY_STATUS_ACTIVE", EntityStatus.ACTIVE),
     ("ENTITY_STATUS_PAUSED", EntityStatus.PAUSED),
     ("ENTITY_STATUS_DRAFT", EntityStatus.DRAFT),
     ("ENTITY_STATUS_ARCHIVED", EntityStatus.ARCHIVED),
     ("ENTITY_STATUS_DELETED", EntityStatus.ARCHIVED),
     ("ENTITY_STATUS_SCHEDULED_FOR_DELETION", EntityStatus.ARCHIVED),
     ("ENTITY_STATUS_UNSPECIFIED", EntityStatus.OTHER)],
)
async def test_dv360_get_state_maps_status(raw, expected) -> None:
    state = await _dv360(_io(raw)).get_state(DV_IO)
    assert state.status is expected and state.raw_status == raw
    assert state.account_id == DV_ADVERTISER and state.name == "BRAND_X_2021_IO"


async def test_dv360_get_state_is_one_io_get_under_the_advertiser_even_live() -> None:
    seen: list[httpx.Request] = []
    await _dv360(_io("ENTITY_STATUS_PAUSED"), seen=seen, dry_run=False).get_state(DV_IO)
    dv = [r for r in seen if r.url.host == "displayvideo.googleapis.com"]
    assert [r.method for r in dv] == ["GET"], "get_state never PATCHes"
    assert dv[0].url.path == f"/v4/advertisers/{DV_ADVERTISER}/insertionOrders/{DV_IO}"


async def test_dv360_get_state_errors() -> None:
    not_found = lambda r: httpx.Response(  # noqa: E731
        404, json={"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}})
    with pytest.raises(ConnectorError) as exc:
        await _dv360(not_found).get_state(DV_IO)
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    denied = lambda r: httpx.Response(  # noqa: E731
        403, json={"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}})
    with pytest.raises(ConnectorError) as exc:
        await _dv360(denied).get_state(DV_IO)
    assert exc.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    with pytest.raises(ConnectorError) as exc:
        await _dv360(lambda r: httpx.Response(200, json={"insertionOrderId": DV_IO})).get_state(
            DV_IO)
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    seen: list[httpx.Request] = []
    with pytest.raises(ConnectorError) as exc:
        await _dv360(_io("ENTITY_STATUS_ACTIVE"), advertiser="", seen=seen).get_state(DV_IO)
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND and seen == []


# --- TikTok -------------------------------------------------------------------------------

TT_ADVERTISER = "7000000000000009506"
TT_CAMPAIGN = "1800000000001074"


def _tiktok(handler, *, advertiser=TT_ADVERTISER) -> TikTokConnector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TikTokConnector(access_token="tt-token", advertiser_id=advertiser, client=client)


def _tt_list(rows, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json={"code": 0, "message": "OK", "request_id": "r1",
                                         "data": {"list": rows, "page_info": {"total_number":
                                                                              len(rows)}}})
    return handler


def _tt_row(operation="DISABLE", secondary="CAMPAIGN_STATUS_DISABLE"):
    return {"campaign_id": TT_CAMPAIGN, "campaign_name": "Dormant test campaign",
            "operation_status": operation, "secondary_status": secondary,
            "advertiser_id": TT_ADVERTISER}


@pytest.mark.parametrize(
    ("operation", "secondary", "expected"),
    [("ENABLE", "CAMPAIGN_STATUS_ENABLE", EntityStatus.ACTIVE),
     ("DISABLE", "CAMPAIGN_STATUS_DISABLE", EntityStatus.PAUSED),
     ("ENABLE", "CAMPAIGN_STATUS_DELETE", EntityStatus.ARCHIVED),
     ("DISABLE", "CAMPAIGN_STATUS_DELETE", EntityStatus.ARCHIVED),
     ("FROZEN", "", EntityStatus.OTHER)],
)
async def test_tiktok_get_state_maps_status(operation, secondary, expected) -> None:
    state = await _tiktok(_tt_list([_tt_row(operation, secondary)])).get_state(TT_CAMPAIGN)
    assert state.status is expected
    assert state.account_id == TT_ADVERTISER and state.name == "Dormant test campaign"


async def test_tiktok_get_state_request_shape() -> None:
    seen: list[httpx.Request] = []
    await _tiktok(_tt_list([_tt_row()], seen=seen)).get_state(TT_CAMPAIGN)
    (req,) = seen
    assert req.method == "GET" and req.url.path.endswith("/campaign/get/")
    assert req.headers["Access-Token"] == "tt-token"
    assert req.url.params["advertiser_id"] == TT_ADVERTISER
    assert json.loads(req.url.params["filtering"]) == {"campaign_ids": [TT_CAMPAIGN]}
    assert "advertiser_id" in json.loads(req.url.params["fields"])


async def test_tiktok_reconcile_read_keeps_its_original_fields() -> None:
    seen: list[httpx.Request] = []
    conn = _tiktok(_tt_list([_tt_row()], seen=seen))
    conn._dry_run = True
    await conn.pause(TT_CAMPAIGN)  # already DISABLE → skipped, read only
    assert "advertiser_id" not in json.loads(seen[0].url.params["fields"])


async def test_tiktok_get_state_errors() -> None:
    with pytest.raises(ConnectorError) as exc:
        await _tiktok(_tt_list([])).get_state(TT_CAMPAIGN)
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    revoked = lambda r: httpx.Response(  # noqa: E731
        200, json={"code": 40105, "message": "Access token is incorrect or has been revoked."})
    with pytest.raises(ConnectorError) as exc:
        await _tiktok(revoked).get_state(TT_CAMPAIGN)
    assert exc.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    with pytest.raises(ConnectorError) as exc:
        await _tiktok(_tt_list([_tt_row()]), advertiser="").get_state(TT_CAMPAIGN)
    assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
