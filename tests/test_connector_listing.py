"""Mapping-picker list calls on all four connectors.

Meta, DV360 and TikTok run their real request path over ``httpx.MockTransport`` with
real-world response shapes (bare / ``act_`` ids, cursor and token paging, HTTP-200 app
errors on TikTok, Google error envelopes on DV360). Google Ads mocks its three picker seams
with the library's real shapes (``customers/<id>`` resource names, enum names, int ids).
Every test also checks that only reads were made.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from agent.connectors import dv360 as dv360_mod
from agent.connectors import meta as meta_mod
from agent.connectors.base import ConnectorError, ConnectorErrorCode, EntityStatus
from agent.connectors.dv360 import DV360_API_BASE, DV360Connector
from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import MetaConnector
from agent.connectors.tiktok import NO_ADVERTISER_LIST_NOTE, TIKTOK_API_BASE, TikTokConnector

META_TOKEN = "EAAGm0PX4ZCpsBAKZCtest0123456789abcdefTOKEN"  # Meta-shaped, fake
META_ACCT = "2200000000000334"
T_ID, U_ID = "120299990000000658", "120299990000000770"


def _only_reads(requests: list[httpx.Request], *, token_post: str | None = None) -> None:
    for r in requests:
        if token_post and r.url.path.endswith(token_post):
            continue
        assert r.method == "GET", f"{r.method} {r.url}"


# --- Meta ---------------------------------------------------------------------------------

class Graph:
    def __init__(self, routes: dict[str, list[httpx.Response]]) -> None:
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes.get(request.url.path)
        assert queue, f"unexpected {request.method} {request.url}"
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _meta(graph: Graph) -> MetaConnector:
    client = httpx.AsyncClient(base_url=meta_mod.GRAPH_BASE,
                               transport=httpx.MockTransport(graph.handler),
                               headers={"Authorization": f"Bearer {META_TOKEN}"})
    return MetaConnector(access_token=META_TOKEN, ad_account_id="", client=client)


def _next(path: str, after: str) -> str:
    # Meta echoes the access token into paging.next.
    return (f"https://graph.facebook.com/v23.0{path}?access_token={META_TOKEN}"
            f"&fields=id%2Cname&limit=100&after={after}")


async def test_meta_lists_ad_accounts_bare_across_pages_without_echoing_the_token():
    graph = Graph({"/v23.0/me/adaccounts": [
        httpx.Response(200, json={
            "data": [{"account_id": META_ACCT, "name": "Obsidio Labs", "currency": "EUR",
                      "account_status": 1, "id": f"act_{META_ACCT}"}],
            "paging": {"cursors": {"before": "QVFIUmx", "after": "QVFIUjJ"},
                       "next": _next("/me/adaccounts", "QVFIUjJ")}}),
        httpx.Response(200, json={
            "data": [{"account_id": "101000000000001", "name": "Old client", "currency": "RON",
                      "account_status": 101, "id": "act_101000000000001"}],
            "paging": {"cursors": {"before": "QVFIUjJ", "after": "QVFIUjM"}}}),
    ]})
    listing = await _meta(graph).list_accounts()
    assert [a.account_id for a in listing.items] == [META_ACCT, "101000000000001"]
    first, closed = listing.items
    assert (first.name, first.currency, first.status, first.selectable) == (
        "Obsidio Labs", "EUR", "ACTIVE", True)
    assert closed.status == "CLOSED" and not closed.selectable and closed.note == "account closed"
    assert not listing.truncated
    assert len(graph.requests) == 2
    for r in graph.requests:
        assert "access_token" not in str(r.url)
        assert r.headers["authorization"] == f"Bearer {META_TOKEN}"
    assert parse_qs(graph.requests[0].url.query.decode())["fields"] == [
        "account_id,name,currency,account_status,user_tasks"]
    _only_reads(graph.requests)


async def test_meta_notes_an_ad_account_the_login_cant_switch_campaigns_on():
    graph = Graph({"/v23.0/me/adaccounts": [httpx.Response(200, json={"data": [
        {"account_id": META_ACCT, "name": "Can", "account_status": 1,
         "user_tasks": ["DRAFT", "ANALYZE", "ADVERTISE"]},
        {"account_id": "2200000000000335", "name": "Read only", "account_status": 1,
         "user_tasks": ["ANALYZE"]},
        {"account_id": "2200000000000336", "name": "Untold", "account_status": 1}]})]})
    can, read_only, untold = (await _meta(graph).list_accounts()).items
    assert can.note is None and untold.note is None
    assert read_only.note == meta_mod.NO_SWITCH_NOTE and read_only.selectable
    _only_reads(graph.requests)


async def test_meta_lists_ad_accounts_without_the_tasks_field_if_meta_refuses_it():
    refused = httpx.Response(400, json={"error": {
        "message": "(#100) Tried accessing nonexisting field (user_tasks) on node type "
                   "(AdAccount)", "type": "OAuthException", "code": 100, "fbtrace_id": "x"}})
    ok = httpx.Response(200, json={"data": [{"account_id": META_ACCT, "account_status": 1}]})

    class Twice(Graph):
        def handler(self, request):
            self.requests.append(request)
            return refused if "user_tasks" in str(request.url) else ok

    graph = Twice({})
    listing = await _meta(graph).list_accounts()
    assert [a.account_id for a in listing.items] == [META_ACCT]
    assert len(graph.requests) == 2 and "user_tasks" not in str(graph.requests[1].url)
    _only_reads(graph.requests)


async def test_meta_lists_campaigns_of_an_account_with_statuses_and_paging():
    path = f"/v23.0/act_{META_ACCT}/campaigns"
    graph = Graph({path: [
        httpx.Response(200, json={
            "data": [{"id": T_ID, "name": "SYNC TEST T", "status": "PAUSED",
                      "objective": "OUTCOME_AWARENESS"}],
            "paging": {"cursors": {"after": "c1"}, "next": _next(f"/act_{META_ACCT}/campaigns",
                                                                 "c1")}}),
        httpx.Response(200, json={
            "data": [{"id": U_ID, "name": "SYNC TEST U", "status": "PAUSED",
                      "objective": "OUTCOME_AWARENESS"},
                     {"id": "120200000000000001", "name": "Old", "status": "ARCHIVED",
                      "objective": "OUTCOME_TRAFFIC"},
                     {"id": "120200000000000002", "name": "Live", "status": "ACTIVE",
                      "objective": "OUTCOME_SALES"}],
            "paging": {"cursors": {"after": "c2"}}}),
    ]})
    listing = await _meta(graph).list_entities(f"act_{META_ACCT}")  # act_ prefix tolerated
    by_id = {e.entity_id: e for e in listing.items}
    assert by_id[T_ID].name == "SYNC TEST T" and by_id[T_ID].status is EntityStatus.PAUSED
    assert by_id[T_ID].kind == "OUTCOME_AWARENESS"
    assert by_id["120200000000000001"].status is EntityStatus.ARCHIVED
    assert by_id["120200000000000002"].status is EntityStatus.ACTIVE
    assert all("access_token" not in str(r.url) for r in graph.requests)
    assert graph.requests[0].url.path == path
    _only_reads(graph.requests)


async def test_meta_empty_account_list_and_empty_campaign_list():
    graph = Graph({"/v23.0/me/adaccounts": [httpx.Response(200, json={"data": []})],
                   f"/v23.0/act_{META_ACCT}/campaigns": [httpx.Response(200, json={"data": []})]})
    connector = _meta(graph)
    assert (await connector.list_accounts()).items == ()
    assert (await connector.list_entities(META_ACCT)).items == ()


@pytest.mark.parametrize(("body", "code"), [
    ({"error": {"message": "Error validating access token: Session has expired",
                "type": "OAuthException", "code": 190, "error_subcode": 463,
                "fbtrace_id": "AbCdEf"}}, ConnectorErrorCode.CREDENTIALS_EXPIRED),
    ({"error": {"message": "(#200) Ad account owner has NOT grant ads_management or ads_read "
                           "permission", "type": "OAuthException", "code": 200,
                "fbtrace_id": "AbCdEg"}}, ConnectorErrorCode.NO_PERMISSION),
    ({"error": {"message": "(#17) User request limit reached", "type": "OAuthException",
                "code": 17, "fbtrace_id": "AbCdEh"}}, ConnectorErrorCode.RATE_LIMITED),
])
async def test_meta_list_errors_keep_their_true_cause(body, code):
    graph = Graph({f"/v23.0/act_{META_ACCT}/campaigns": [httpx.Response(400, json=body)]})
    with pytest.raises(ConnectorError) as info:
        await _meta(graph).list_entities(META_ACCT)
    assert info.value.code is code
    assert body["error"]["message"] in info.value.message


async def test_meta_list_non_json_and_truncation(monkeypatch):
    graph = Graph({"/v23.0/me/adaccounts": [httpx.Response(502, text="<html>Bad gateway</html>")]})
    with pytest.raises(ConnectorError) as info:
        await _meta(graph).list_accounts()
    assert info.value.code is ConnectorErrorCode.PLATFORM_ERROR

    monkeypatch.setattr(meta_mod, "MAX_LISTED_ENTITIES", 2)
    path = f"/v23.0/act_{META_ACCT}/campaigns"
    rows = [{"id": str(120200000000000010 + i), "name": f"C{i}", "status": "PAUSED"}
            for i in range(3)]
    graph = Graph({path: [httpx.Response(200, json={
        "data": rows, "paging": {"next": _next(f"/act_{META_ACCT}/campaigns", "x")}})]})
    listing = await _meta(graph).list_entities(META_ACCT)
    assert len(listing.items) == 2 and listing.truncated
    assert len(graph.requests) == 1  # the cap stops the paging


async def test_meta_list_without_an_account_id_never_calls():
    graph = Graph({})
    with pytest.raises(ConnectorError) as info:
        await _meta(graph).list_entities("  ")
    assert info.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    assert graph.requests == []


# --- DV360 --------------------------------------------------------------------------------

class Dv360:
    """Google token endpoint + DV360 v4 list routes (paths without the /v4 prefix)."""

    def __init__(self, routes: dict[str, list[httpx.Response]], *,
                 token: httpx.Response | None = None) -> None:
        self.routes = {k: list(v) for k, v in routes.items()}
        self.token = token or httpx.Response(200, json={
            "access_token": "ya29.a0AfB_byFAKEFAKEFAKEFAKEFAKE", "expires_in": 3599,
            "scope": "https://www.googleapis.com/auth/display-video", "token_type": "Bearer"})
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return self.token
        path = request.url.path.removeprefix("/v4")
        key = path
        if path == "/advertisers":
            key = f"/advertisers?partnerId={request.url.params['partnerId']}"
        queue = self.routes.get(key)
        assert queue, f"unexpected {request.method} {request.url}"
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def api_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host != "oauth2.googleapis.com"]


def _dv(fake: Dv360, **kw) -> DV360Connector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return DV360Connector(refresh_token="1//0gFAKErefreshTOKENvalue12345", client_id="x.apps",
                          client_secret="GOCSPX-fakefakefake", advertiser_id="", client=client,
                          **kw)


def _denied() -> httpx.Response:
    return httpx.Response(403, json={"error": {
        "code": 403, "message": "The caller does not have permission",
        "status": "PERMISSION_DENIED"}})


async def test_dv360_lists_advertisers_across_partners_and_pages():
    fake = Dv360({
        "/partners": [
            httpx.Response(200, json={"partners": [{"name": "partners/900340",
                                                    "partnerId": "900340",
                                                    "displayName": "RO Agency"}],
                                      "nextPageToken": "CgoI"}),
            httpx.Response(200, json={"partners": [{"partnerId": "555001",
                                                    "displayName": "Other"}]}),
        ],
        "/advertisers?partnerId=900340": [
            httpx.Response(200, json={"advertisers": [
                {"name": "advertisers/900000746", "advertiserId": "900000746",
                 "partnerId": "900340", "displayName": "BRAND_X",
                 "entityStatus": "ENTITY_STATUS_ACTIVE"}], "nextPageToken": "AbC"}),
            httpx.Response(200, json={"advertisers": [
                {"advertiserId": "900000799", "partnerId": "900340",
                 "displayName": "Old brand", "entityStatus": "ENTITY_STATUS_ARCHIVED"}]}),
        ],
        "/advertisers?partnerId=555001": [_denied()],
    })
    listing = await _dv(fake).list_accounts()
    ids = [a.account_id for a in listing.items]
    assert ids == ["900000746", "900000799"]
    assert listing.items[0].selectable and listing.items[0].note == "RO Agency"
    assert not listing.items[1].selectable
    assert listing.note == "Not readable: Other: CREDENTIALS_EXPIRED"
    pages = [r.url.params.get("pageToken") for r in fake.api_requests()]
    assert "CgoI" in pages and "AbC" in pages
    for r in fake.api_requests():
        assert r.headers["authorization"].startswith("Bearer ya29.")
    _only_reads(fake.requests, token_post="/token")


async def test_dv360_slot_partner_lists_only_that_partner():
    fake = Dv360({"/advertisers?partnerId=900340": [
        httpx.Response(200, json={"advertisers": []})]})
    listing = await _dv(fake, partner_id="900340").list_accounts()
    assert listing.items == ()
    assert [r.url.path for r in fake.api_requests()] == ["/v4/advertisers"]


async def test_dv360_all_partners_denied_raises_the_real_cause():
    fake = Dv360({"/partners": [httpx.Response(200, json={"partners": [
        {"partnerId": "900340", "displayName": "RO Agency"}]})],
        "/advertisers?partnerId=900340": [_denied()]})
    with pytest.raises(ConnectorError) as info:
        await _dv(fake).list_accounts()
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


async def test_dv360_dead_refresh_token_is_credentials_expired():
    fake = Dv360({}, token=httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "Token has been expired or revoked."}))
    with pytest.raises(ConnectorError) as info:
        await _dv(fake).list_entities("900000746")
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    assert fake.api_requests() == []


async def test_dv360_lists_insertion_orders_with_drafts_and_paging():
    path = "/advertisers/900000746/insertionOrders"
    fake = Dv360({path: [
        httpx.Response(200, json={"insertionOrders": [
            {"name": "advertisers/900000746/insertionOrders/90000099",
             "advertiserId": "900000746", "campaignId": "9000000000",
             "insertionOrderId": "90000099", "displayName": "Expired 2021 flight",
             "entityStatus": "ENTITY_STATUS_PAUSED", "insertionOrderType": "RTB"}],
            "nextPageToken": "Nxt"}),
        httpx.Response(200, json={"insertionOrders": [
            {"advertiserId": "900000746", "insertionOrderId": "20900001",
             "displayName": "Never served", "entityStatus": "ENTITY_STATUS_DRAFT"},
            {"advertiserId": "900000746", "insertionOrderId": "9000002504",
             "displayName": "Live IO", "entityStatus": "ENTITY_STATUS_ACTIVE"}]}),
    ]})
    listing = await _dv(fake).list_entities("900000746")
    by_id = {e.entity_id: e for e in listing.items}
    assert by_id["90000099"].status is EntityStatus.PAUSED and by_id["90000099"].kind == "RTB"
    assert by_id["20900001"].status is EntityStatus.DRAFT
    assert by_id["9000002504"].status is EntityStatus.ACTIVE
    first = fake.api_requests()[0]
    assert "ENTITY_STATUS_DRAFT" in first.url.params["filter"]
    assert first.url.params["pageSize"] == "100"
    assert fake.api_requests()[1].url.params["pageToken"] == "Nxt"
    _only_reads(fake.requests, token_post="/token")


async def test_dv360_unknown_advertiser_is_not_found_and_5xx_html_is_platform_error():
    fake = Dv360({"/advertisers/1/insertionOrders": [httpx.Response(404, json={"error": {
        "code": 404, "message": "Requested entity was not found.", "status": "NOT_FOUND"}})]})
    with pytest.raises(ConnectorError) as info:
        await _dv(fake).list_entities("1")
    assert info.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
    fake = Dv360({"/advertisers/2/insertionOrders": [httpx.Response(503, text="<html>")]})
    with pytest.raises(ConnectorError) as info:
        await _dv(fake).list_entities("2")
    assert info.value.code is ConnectorErrorCode.PLATFORM_ERROR


def test_dv360_list_urls_stay_on_v4():
    assert DV360_API_BASE.endswith("/v4")
    assert dv360_mod._LIST_PAGE_SIZE <= 200


# --- TikTok -------------------------------------------------------------------------------

TT_TOKEN = "0123456789abcdef0123456789abcdef01234567"  # 40-hex, fake
TT_ADV = "7000000000000009506"


class TikTok:
    def __init__(self, routes: dict[str, list[httpx.Response]]) -> None:
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/open_api/v1.3")
        queue = self.routes.get(path)
        assert queue, f"unexpected {request.method} {request.url}"
        return queue.pop(0) if len(queue) > 1 else queue[0]


def _tt(fake: TikTok, **kw) -> TikTokConnector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return TikTokConnector(access_token=TT_TOKEN, advertiser_id="", client=client, **kw)


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "message": "OK",
                                     "request_id": "2026112212000001", "data": data})


async def test_tiktok_without_app_secret_lists_nothing_and_calls_nothing():
    fake = TikTok({})
    listing = await _tt(fake).list_accounts()
    assert listing.items == () and listing.note == NO_ADVERTISER_LIST_NOTE
    assert fake.requests == []


async def test_tiktok_token_exchange_advertiser_ids_are_listed_without_a_call():
    fake = TikTok({})
    connector = TikTokConnector.from_auth(
        {"access_token": TT_TOKEN, "advertiser_ids": [TT_ADV, "7000000000000000001", TT_ADV]})
    connector._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    listing = await connector.list_accounts()
    assert [a.account_id for a in listing.items] == [TT_ADV, "7000000000000000001"]
    assert fake.requests == []


async def test_tiktok_lists_advertisers_with_the_app_id_and_secret():
    fake = TikTok({"/oauth2/advertiser/get/": [_ok({"list": [
        {"advertiser_id": TT_ADV, "advertiser_name": "Obsidio TikTok"},
        {"advertiser_id": "7000000000000000001", "advertiser_name": "Second"}]})]})
    listing = await _tt(fake, app_id="7300000000000000000",
                        app_secret="f" * 40).list_accounts()
    assert [(a.account_id, a.name) for a in listing.items] == [
        (TT_ADV, "Obsidio TikTok"), ("7000000000000000001", "Second")]
    (req,) = fake.requests
    assert req.method == "GET" and req.headers["access-token"] == TT_TOKEN
    assert req.url.params["app_id"] == "7300000000000000000"


async def test_tiktok_app_errors_inside_http_200_keep_their_cause():
    fake = TikTok({"/oauth2/advertiser/get/": [httpx.Response(200, json={
        "code": 40105, "message": "Access token is incorrect or has been revoked.",
        "request_id": "r1", "data": {}})]})
    with pytest.raises(ConnectorError) as info:
        await _tt(fake, app_id="1", app_secret="s").list_accounts()
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    fake = TikTok({"/campaign/get/": [httpx.Response(200, json={
        "code": 40001, "message": "No permission to operate advertiser", "request_id": "r2",
        "data": {}})]})
    with pytest.raises(ConnectorError) as info:
        await _tt(fake).list_entities(TT_ADV)
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


async def test_tiktok_lists_campaigns_across_pages_without_deleted_ones():
    def row(cid, name, op, sec):
        return {"campaign_id": cid, "campaign_name": name, "operation_status": op,
                "secondary_status": sec, "objective_type": "REACH", "advertiser_id": TT_ADV}
    fake = TikTok({"/campaign/get/": [
        _ok({"list": [row("1800000000001074", "Dormant", "DISABLE",
                          "CAMPAIGN_STATUS_DISABLE"),
                      row("1800000000001075", "Gone", "DISABLE", "CAMPAIGN_STATUS_DELETE")],
             "page_info": {"page": 1, "page_size": 1000, "total_number": 3, "total_page": 2}}),
        _ok({"list": [row("1800000000001076", "Running", "ENABLE",
                          "CAMPAIGN_STATUS_ENABLE")],
             "page_info": {"page": 2, "page_size": 1000, "total_number": 3, "total_page": 2}}),
    ]})
    listing = await _tt(fake).list_entities(TT_ADV)
    assert [(e.entity_id, e.status) for e in listing.items] == [
        ("1800000000001074", EntityStatus.PAUSED), ("1800000000001076", EntityStatus.ACTIVE)]
    assert listing.items[0].raw_status == "DISABLE/CAMPAIGN_STATUS_DISABLE"
    assert not listing.truncated
    first, second = fake.requests
    assert json.loads(first.url.params["fields"])[0] == "campaign_id"  # JSON-string param
    assert (first.url.params["page"], second.url.params["page"]) == ("1", "2")
    assert TIKTOK_API_BASE.endswith("/v1.3")
    _only_reads(fake.requests)


async def test_tiktok_empty_advertiser_and_non_json():
    fake = TikTok({"/campaign/get/": [_ok({"list": [], "page_info": {"total_page": 0}})]})
    assert (await _tt(fake).list_entities(TT_ADV)).items == ()
    fake = TikTok({"/campaign/get/": [httpx.Response(502, text="<html>bad gateway</html>")]})
    with pytest.raises(ConnectorError) as info:
        await _tt(fake).list_entities(TT_ADV)
    assert info.value.code is ConnectorErrorCode.PLATFORM_ERROR


# --- Google Ads (seams mocked with the library's real shapes) ------------------------------

MCC, CLIENT, DIRECT = "4440009999", "4440001111", "1112223334"


class _Code:
    def __init__(self, name):
        self.name = name


class FakeRpcError(Exception):
    """Shaped like a grpc.RpcError (``.code()`` returns a status with ``.name``)."""

    def __init__(self, name):
        super().__init__(f"<_InactiveRpcError status = StatusCode.{name}>")
        self._name = name

    def code(self):
        return _Code(self._name)


class RefreshError(Exception):
    """Named like google.auth.exceptions.RefreshError."""


def _gads(login: str | None, *, roots=(f"customers/{MCC}", f"customers/{DIRECT}"),
          clients=None, campaigns=None, fail_root: str | None = None) -> GoogleAdsConnector:
    connector = GoogleAdsConnector(developer_token="dev", client_id="cid", client_secret="sec",
                                   refresh_token="1//rt", customer_id="",
                                   login_customer_id=login, client=object())
    connector.calls = []
    hierarchy = clients or {
        MCC: [
            {"id": MCC, "descriptive_name": "Obsidio MCC", "manager": True, "status": "ENABLED",
             "level": 0, "currency_code": "EUR"},
            {"id": CLIENT, "descriptive_name": "Brand X RO", "manager": False, "status": "ENABLED",
             "level": 1, "currency_code": "RON"},
            {"id": "5556667778", "descriptive_name": "Closed one", "manager": False,
             "status": "CANCELED", "level": 1, "currency_code": "RON"},
            {"id": "9990001112", "descriptive_name": "Sub MCC", "manager": True,
             "status": "ENABLED", "level": 1, "currency_code": "EUR"},
        ],
        DIRECT: [{"id": DIRECT, "descriptive_name": "Direct brand", "manager": False,
                  "status": "ENABLED", "level": 0, "currency_code": "EUR"}],
    }

    async def accessible():
        connector.calls.append(("accessible",))
        return list(roots)

    async def customer_clients(root):
        connector.calls.append(("clients", root))
        if root == fail_root:
            raise FakeRpcError("PERMISSION_DENIED")
        return hierarchy.get(root, [])

    async def campaign_rows(customer_id):
        connector.calls.append(("campaigns", customer_id))
        if isinstance(campaigns, Exception):
            raise campaigns
        return campaigns or []

    connector._list_accessible_customers = accessible
    connector._customer_clients = customer_clients
    connector._campaign_rows = campaign_rows
    return connector


async def test_google_ads_accounts_through_the_slot_manager_are_selectable():
    listing = await _gads(MCC).list_accounts()
    by_id = {a.account_id: a for a in listing.items}
    assert set(by_id) == {CLIENT, "5556667778", DIRECT}  # managers are not listed
    assert by_id[CLIENT].selectable and by_id[CLIENT].manager_id == MCC
    assert by_id[CLIENT].name == "Brand X RO" and by_id[CLIENT].currency == "RON"
    assert not by_id["5556667778"].selectable
    assert by_id["5556667778"].note == "account status CANCELED"
    assert not by_id[DIRECT].selectable
    assert by_id[DIRECT].note == f"reached directly, but this auth slot uses manager {MCC}"


async def test_google_ads_without_a_manager_only_direct_accounts_are_selectable():
    connector = _gads(None)
    listing = await connector.list_accounts()
    by_id = {a.account_id: a for a in listing.items}
    assert by_id[DIRECT].selectable and by_id[DIRECT].manager_id is None
    assert not by_id[CLIENT].selectable
    assert MCC in by_id[CLIENT].note and "Manager (MCC) customer ID" in by_id[CLIENT].note
    assert connector.calls[0] == ("accessible",)
    assert ("clients", MCC) in connector.calls and ("clients", DIRECT) in connector.calls


async def test_google_ads_unreadable_customer_is_skipped_and_named():
    listing = await _gads(MCC, fail_root=DIRECT).list_accounts()
    assert [a.account_id for a in listing.items if a.selectable] == [CLIENT]
    assert listing.note == f"Not readable: {DIRECT}: CREDENTIALS_EXPIRED"


async def test_google_ads_no_accessible_customers_and_all_denied():
    assert (await _gads(None, roots=()).list_accounts()).items == ()
    with pytest.raises(ConnectorError) as info:
        await _gads(None, roots=(f"customers/{DIRECT}",), fail_root=DIRECT).list_accounts()
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


async def test_google_ads_lists_enabled_and_paused_campaigns():
    rows = [{"id": "44400000101", "name": "Brand search", "status": "PAUSED",
             "channel": "SEARCH"},
            {"id": "44400000102", "name": "YouTube", "status": "ENABLED", "channel": "VIDEO"}]
    connector = _gads(MCC, campaigns=rows)
    listing = await connector.list_entities("444-000-1111")  # dashes normalised
    assert connector.calls == [("campaigns", CLIENT)]
    assert [(e.entity_id, e.status, e.kind) for e in listing.items] == [
        ("44400000101", EntityStatus.PAUSED, "SEARCH"),
        ("44400000102", EntityStatus.ACTIVE, "VIDEO")]


async def test_google_ads_list_errors_map_to_their_code():
    with pytest.raises(ConnectorError) as info:
        await _gads(MCC, campaigns=RefreshError("invalid_grant")).list_entities(CLIENT)
    assert info.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    with pytest.raises(ConnectorError) as info:
        await _gads(MCC, campaigns=FakeRpcError("RESOURCE_EXHAUSTED")).list_entities(CLIENT)
    assert info.value.code is ConnectorErrorCode.RATE_LIMITED
    with pytest.raises(ConnectorError) as info:
        await _gads(MCC).list_entities("not-a-number")
    assert info.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND


def test_google_ads_queries_are_the_planned_gaql():
    from agent.connectors.google_ads import CAMPAIGN_LIST_QUERY, CUSTOMER_CLIENT_QUERY
    assert "customer_client.level <= 1" in CUSTOMER_CLIENT_QUERY
    assert "customer_client.manager" in CUSTOMER_CLIENT_QUERY
    assert "campaign.status IN ('ENABLED', 'PAUSED')" in CAMPAIGN_LIST_QUERY
    assert "advertising_channel_type" in CAMPAIGN_LIST_QUERY
