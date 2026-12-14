"""Tests for the Meta connector (agent/connectors/meta.py).

The Graph API is driven through ``httpx.MockTransport`` so the connector's real
request-building path (URLs, params, form bodies, error parsing, pagination) is
exercised without any network call. Idempotency is the critical correctness
property (§6.1) and is tested thoroughly, alongside the §9.1 error mapping,
DRY_RUN semantics, the §7.4 metrics whitelist shape, and registry routing.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import parse_qsl

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode, ConnectorResult
from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.connectors.registry import ConnectorRegistry, auth_slot_key
from agent.storage.encrypted_store import EncryptedStore

ACCESS_TOKEN = "sys-user-token"
AD_ACCOUNT = "act_1234567890"
ENTITY = "120000000000001"


# --- fake Graph API -------------------------------------------------------------------


def _err_response(
    code: int, *, http_status: int = 400, subcode: int | None = None, message: str = "boom"
) -> httpx.Response:
    body: dict = {"error": {"code": code, "message": message, "fbtrace_id": "trace123"}}
    if subcode is not None:
        body["error"]["error_subcode"] = subcode
    return httpx.Response(http_status, json=body)


class FakeGraph:
    """Programmable Graph API double for ``httpx.MockTransport``.

    Records every request and serves canned responses for the campaign node (GET
    status / POST mutation), ``/me`` (healthcheck), and ``/insights`` (metrics).
    """

    def __init__(
        self,
        *,
        status: str = "PAUSED",
        get_error: httpx.Response | None = None,
        post_error: httpx.Response | None = None,
        me_response: httpx.Response | None = None,
        insights_pages: list[dict] | None = None,
        insights_error: httpx.Response | None = None,
    ) -> None:
        self.status = status
        self.get_error = get_error
        self.post_error = post_error
        self.me_response = me_response
        self._insights_queue = list(insights_pages or [{"data": []}])
        self.insights_error = insights_error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/me"):
            return self.me_response or httpx.Response(200, json={"id": "me-123"})
        if path.endswith("/insights"):
            if self.insights_error is not None:
                return self.insights_error
            page = self._insights_queue.pop(0)
            return httpx.Response(200, json=page)
        # Campaign node.
        if request.method == "POST":
            if self.post_error is not None:
                return self.post_error
            return httpx.Response(200, json={"success": True})
        if self.get_error is not None:
            return self.get_error
        return httpx.Response(200, json={"id": ENTITY, "status": self.status})

    # --- request introspection helpers ---

    @property
    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST" and r.url.path.endswith(ENTITY)]

    @property
    def gets(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET"]


def _connector(graph: FakeGraph, *, dry_run: bool = False) -> MetaConnector:
    # Mirror production: the access token rides as an Authorization header on the client
    # itself (never as an access_token= query param), so the request-building path the
    # tests exercise is the same one the lazily-built client uses.
    client = httpx.AsyncClient(
        base_url=GRAPH_BASE,
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}"},
        transport=httpx.MockTransport(graph.handler),
    )
    return MetaConnector(
        access_token=ACCESS_TOKEN, ad_account_id=AD_ACCOUNT, dry_run=dry_run, client=client
    )


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode()))


# --- idempotent enable ----------------------------------------------------------------


class TestEnableIdempotency:
    async def test_enable_already_active_is_skipped_no_mutation(self) -> None:
        graph = FakeGraph(status="ACTIVE")
        result = await _connector(graph).enable(ENTITY)
        assert result is ConnectorResult.SKIPPED
        assert graph.posts == []

    async def test_enable_paused_mutates_once_to_active(self) -> None:
        graph = FakeGraph(status="PAUSED")
        result = await _connector(graph).enable(ENTITY)
        assert result is ConnectorResult.SUCCESS
        assert len(graph.posts) == 1
        assert _form(graph.posts[0])["status"] == "ACTIVE"


class TestPauseIdempotency:
    async def test_pause_already_paused_is_skipped_no_mutation(self) -> None:
        graph = FakeGraph(status="PAUSED")
        result = await _connector(graph).pause(ENTITY)
        assert result is ConnectorResult.SKIPPED
        assert graph.posts == []

    async def test_pause_active_mutates_once_to_paused(self) -> None:
        graph = FakeGraph(status="ACTIVE")
        result = await _connector(graph).pause(ENTITY)
        assert result is ConnectorResult.SUCCESS
        assert len(graph.posts) == 1
        assert _form(graph.posts[0])["status"] == "PAUSED"


# --- §9.1 error mapping ---------------------------------------------------------------


class TestErrorMapping:
    async def test_oauth_190_maps_to_credentials_expired(self) -> None:
        graph = FakeGraph(get_error=_err_response(190, message="Error validating access token"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_missing_campaign_100_subcode_33_maps_to_not_found(self) -> None:
        graph = FakeGraph(
            get_error=_err_response(100, subcode=33, message="Unsupported get request")
        )
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_missing_campaign_100_by_message_maps_to_not_found(self) -> None:
        # Some Meta responses carry code 100 without subcode 33 but the tell-tale message.
        graph = FakeGraph(
            get_error=_err_response(100, message="Unsupported get request. Object does not exist")
        )
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_rate_limit_17_maps_to_rate_limited_and_is_retryable(self) -> None:
        graph = FakeGraph(get_error=_err_response(17, message="User request limit reached"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED
        assert ei.value.retryable is True

    async def test_app_rate_limit_4_maps_to_rate_limited(self) -> None:
        graph = FakeGraph(get_error=_err_response(4, message="Application request limit reached"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED

    async def test_5xx_without_error_body_maps_to_platform_error(self) -> None:
        graph = FakeGraph(get_error=httpx.Response(502, text="<html>Bad Gateway</html>"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_unknown_error_code_maps_to_platform_error(self) -> None:
        graph = FakeGraph(get_error=_err_response(2635, message="some new error"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_error_during_mutation_is_also_mapped(self) -> None:
        # GET succeeds (PAUSED), but the POST is throttled — the mutate path maps too.
        graph = FakeGraph(status="PAUSED", post_error=_err_response(80004, message="ads throttle"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED

    async def test_a_refused_write_on_a_readable_campaign_is_no_permission(self) -> None:
        # What Meta answered when the system user lacked Manage campaigns: the GET worked,
        # the POST said "does not exist, cannot be loaded due to missing permissions".
        graph = FakeGraph(status="PAUSED", post_error=_err_response(
            100, subcode=33, message="Unsupported post request. Object with ID '1200' does "
            "not exist, cannot be loaded due to missing permissions, or does not support "
            "this operation."))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.NO_PERMISSION
        assert ei.value.retryable is True  # a permission fixed mid-window takes effect
        assert "Manage campaigns" in ei.value.message and "ads_management" in ei.value.message
        assert AD_ACCOUNT in ei.value.message and "fbtrace_id=trace123" in ei.value.message

    async def test_the_same_answer_to_a_read_stays_not_found_or_no_access(self) -> None:
        graph = FakeGraph(get_error=_err_response(100, subcode=33, message="Unsupported get"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).pause(ENTITY)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert "not found, or this login has no access" in ei.value.message
        assert graph.posts == []

    @pytest.mark.parametrize("code", [10, 200, 294])
    async def test_permission_error_codes_are_no_permission(self, code: int) -> None:
        graph = FakeGraph(status="ACTIVE", post_error=_err_response(code, message="(#200) no"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).pause(ENTITY)
        assert ei.value.code is ConnectorErrorCode.NO_PERMISSION
        assert "Manage campaigns" in ei.value.message

    async def test_terminal_status_maps_to_campaign_not_found(self) -> None:
        # A readable-but-terminal campaign (DELETED/ARCHIVED) can't be enabled/paused.
        graph = FakeGraph(status="DELETED")
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(ENTITY)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert graph.posts == []


# --- DRY RUN --------------------------------------------------------------------------


class TestDryRun:
    async def test_dry_run_reads_status_but_bypasses_mutation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        graph = FakeGraph(status="PAUSED")
        connector = _connector(graph, dry_run=True)
        with caplog.at_level(logging.WARNING, logger="agent.connectors.meta"):
            result = await connector.enable(ENTITY)
        assert result is ConnectorResult.SUCCESS
        # The status GET still happened, but no mutating POST.
        assert graph.gets, "DRY RUN must still read status"
        assert graph.posts == [], "DRY RUN must not POST the mutation"
        assert any("DRY RUN" in r.message and ENTITY in r.message for r in caplog.records)

    async def test_dry_run_still_skips_when_already_in_state(self) -> None:
        graph = FakeGraph(status="ACTIVE")
        result = await _connector(graph, dry_run=True).enable(ENTITY)
        assert result is ConnectorResult.SKIPPED


# --- healthcheck ----------------------------------------------------------------------


class TestHealthcheck:
    async def test_healthcheck_true_on_200(self) -> None:
        graph = FakeGraph(me_response=httpx.Response(200, json={"id": "me-1"}))
        result = await _connector(graph).healthcheck()
        assert result.ok is True
        assert bool(result) is True  # HealthcheckResult stays truthy for legacy callers

    async def test_healthcheck_false_on_oauth_error(self) -> None:
        graph = FakeGraph(me_response=_err_response(190, message="token expired"))
        result = await _connector(graph).healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_healthcheck_false_on_401(self) -> None:
        graph = FakeGraph(me_response=httpx.Response(401, json={"error": {"code": 190}}))
        result = await _connector(graph).healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


# --- token never leaks into logs ------------------------------------------------------


class TestTokenNeverInLogs:
    """The access token must never reach a log line. httpx logs every request URL at
    INFO (verified: ``HTTP Request: GET https://…?access_token=… "200 OK"``), so the
    token must travel as an Authorization header (which httpx does not log), not as an
    ``access_token=`` query parameter. A regression to query-param auth would put the
    literal token in these captured records and fail the assertion."""

    async def test_no_log_at_info_contains_the_access_token(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        # Exercise every httpx path: GET status + POST mutation (enable), GET /me
        # (healthcheck), and GET /insights with pagination (fetch_metrics).
        page1 = {
            "data": [META_ROW],
            "paging": {
                # Even a token Meta might echo into paging.next must not survive into a log.
                "next": f"{GRAPH_BASE}/v23.0/{AD_ACCOUNT}/insights?after=CUR"
                        f"&access_token={ACCESS_TOKEN}"
            },
        }
        page2 = {"data": [META_ROW]}
        graph = FakeGraph(status="PAUSED", insights_pages=[page1, page2])
        connector = _connector(graph)

        with caplog.at_level(logging.INFO):  # root → captures the "httpx" logger too
            await connector.enable(ENTITY)
            await connector.healthcheck()
            await connector.fetch_metrics(AD_ACCOUNT, [ENTITY], date(2026, 5, 1), date(2026, 5, 18))

        # Sanity: httpx really did emit its INFO request log lines (else the test is vacuous).
        assert any("HTTP Request:" in r.getMessage() for r in caplog.records)
        # The token must appear in NONE of them — neither URL nor message.
        for record in caplog.records:
            assert ACCESS_TOKEN not in record.getMessage(), (
                f"access token leaked into a log record: {record.getMessage()!r}"
            )


# --- metrics row (token-leak test) ----------------------------------------------------------

# A Meta insights row (raw, as Meta returns it at level=campaign).
META_ROW = {
    "campaign_id": ENTITY,
    "campaign_name": "Toto Meta Push",
    "impressions": "18402",
    "clicks": "542",
    "inline_link_clicks": "401",
    "ctr": "2.94",
    "reach": "12000",
    "frequency": "1.53",
    "video_thruplay_watched_actions": [{"action_type": "video_view", "value": "4120"}],
    "video_p25_watched_actions": [{"action_type": "video_view", "value": "9000"}],
    "video_p50_watched_actions": [{"action_type": "video_view", "value": "7000"}],
    "video_p75_watched_actions": [{"action_type": "video_view", "value": "5000"}],
    "video_p100_watched_actions": [{"action_type": "video_view", "value": "3000"}],
    "actions": [{"action_type": "link_click", "value": "542"}],
    "date_start": "2026-05-18",
    "date_stop": "2026-05-18",
}


# The batched account-level pull is tested in tests/test_metrics_connectors.py.


# --- construction ---------------------------------------------------------------------


class TestFromCredentials:
    def test_missing_access_token_raises(self) -> None:
        with pytest.raises(ValueError, match="access_token"):
            MetaConnector.from_credentials({"ad_account_id": AD_ACCOUNT})

    def test_missing_ad_account_id_raises(self) -> None:
        with pytest.raises(ValueError, match="ad_account_id"):
            MetaConnector.from_credentials({"access_token": ACCESS_TOKEN})

    def test_from_credentials_builds_connector(self) -> None:
        connector = MetaConnector.from_credentials(
            {"access_token": ACCESS_TOKEN, "ad_account_id": AD_ACCOUNT}, dry_run=True
        )
        assert connector.platform == "meta"
        assert connector._dry_run is True


# --- registry routing (local auth slots) ----------------------------

#: Google Ads auth integration: the manager/MCC auth, NO per-account customer_id (that
#: arrives on the wire as account_id). login_customer_id is the MCC, part of the auth set.
GOOGLE_AUTH = {
    "platform": "google_ads",
    "label": "Publicis MCC-A",
    "developer_token": "dev-token",
    "client_id": "client-id",
    "client_secret": "client-secret",
    "refresh_token": "refresh-token",
    "login_customer_id": "0987654321",
}
#: Meta auth integration: just the system-user token; ad_account_id arrives on the wire.
META_AUTH = {"platform": "meta", "label": "Publicis BM", "access_token": ACCESS_TOKEN}


class TestRegistryRouting:
    def test_registry_pairs_wire_account_with_local_auth_by_integration_id(self, tmp_path) -> None:
        # auth from the slot; the account comes from the local mapping.
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s56"), META_AUTH)
        registry = ConnectorRegistry(store=store, dry_run=True)

        meta = registry.get("s56", "meta", "act_1234567890")
        assert isinstance(meta, MetaConnector)
        assert meta._dry_run is True
        assert meta._ad_account_id == "act_1234567890"  # the wire account id was paired in
        # Cached on the second lookup for the same (auth_slot_id, account_id).
        assert registry.get("s56", "meta", "act_1234567890") is meta

    def test_google_ads_pairs_customer_id_from_wire_under_the_mcc_auth(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s55"), GOOGLE_AUTH)
        registry = ConnectorRegistry(store=store)
        # Two accounts under ONE MCC auth integration (the §6.3 example: 55 backs both).
        c1 = registry.get("s55", "google_ads", "1234567890")
        c2 = registry.get("s55", "google_ads", "5550001234")
        assert isinstance(c1, GoogleAdsConnector) and isinstance(c2, GoogleAdsConnector)
        # Different accounts must NOT share a cached connector (the cross-serve invariant).
        assert c1 is not c2
        assert c1._customer_id == "1234567890"
        assert c2._customer_id == "5550001234"
        assert c1._login_customer_id == "0987654321"  # MCC came from the auth set

    def test_unregistered_integration_resolves_to_none(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s56"), META_AUTH)
        registry = ConnectorRegistry(store=store)
        # No local auth registered for integration 99 → not configured, not an error.
        assert registry.get("s99", "meta", "act_x") is None


# --- the login's tasks on an ad account (go-live checks) -------------------------------


class TestAccountTasks:
    @staticmethod
    def _graph(response: httpx.Response) -> tuple[MetaConnector, list[httpx.Request]]:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return response

        client = httpx.AsyncClient(base_url=GRAPH_BASE, transport=httpx.MockTransport(handler))
        return MetaConnector(access_token=ACCESS_TOKEN, ad_account_id="", client=client), seen

    async def test_reads_user_tasks_of_the_ad_account(self) -> None:
        conn, seen = self._graph(httpx.Response(200, json={
            "user_tasks": ["DRAFT", "ANALYZE", "ADVERTISE"], "id": "act_1234567890"}))
        assert await conn.account_tasks("1234567890") == ("DRAFT", "ANALYZE", "ADVERTISE")
        assert [(r.method, r.url.path, r.url.params["fields"]) for r in seen] == [
            ("GET", "/v23.0/act_1234567890", "user_tasks")]

    async def test_no_field_or_a_refused_field_is_unknown(self) -> None:
        conn, _ = self._graph(httpx.Response(200, json={"id": "act_1234567890"}))
        assert await conn.account_tasks("act_1234567890") is None
        conn, _ = self._graph(_err_response(100, message="(#100) Tried accessing nonexisting "
                                                         "field (user_tasks)"))
        assert await conn.account_tasks("1234567890") is None

    def test_advertise_or_manage_can_switch(self) -> None:
        from agent.connectors.meta import can_switch_tasks

        assert can_switch_tasks(("ANALYZE", "ADVERTISE")) is True
        assert can_switch_tasks(("MANAGE",)) is True
        assert can_switch_tasks(("ANALYZE", "DRAFT")) is False
        assert can_switch_tasks(()) is False
        assert can_switch_tasks(None) is None
