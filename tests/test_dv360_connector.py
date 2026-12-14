"""Tests for the DV360 connector (agent/connectors/dv360.py).

The DV360 v4 REST API **and** the OAuth token endpoint are driven through a single
``httpx.MockTransport`` whose handler routes by host, so the connector's real request-building
path (OAuth refresh-token exchange, URLs, the updateMask PATCH body, error parsing) is
exercised without any network call. Idempotency (§6.1) is the critical correctness property
and is tested both directions, alongside the §9.1 error mapping, DRY_RUN semantics, the
account-free vs. account-bound healthchecks, the v4 base-URL pin, and registry routing.

The mocked enable path is tested freely here — mocks don't serve. (The LIVE validation never
issues a real enable against the never-serve test IOs; that asymmetry governs only real
API calls.)
"""

from __future__ import annotations

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode, ConnectorResult
from agent.connectors.dv360 import (
    API_VERSION,
    DV360_API_BASE,
    DV360Connector,
)
from agent.connectors.registry import ConnectorRegistry, auth_slot_key
from agent.storage.encrypted_store import EncryptedStore

REFRESH_TOKEN = "1//04-fake-refresh-token"
CLIENT_ID = "fake-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "fake-client-secret"
ADVERTISER = "900000746"
IO_ID = "9000002504"
ACCESS_TOKEN = "ya29.fake-access-token"

OAUTH_HOST = "oauth2.googleapis.com"
DV360_HOST = "displayvideo.googleapis.com"


# --- fake DV360 + OAuth -----------------------------------------------------------------


def _dv360_error(http_status: int, status_str: str, message: str = "boom") -> httpx.Response:
    return httpx.Response(
        http_status, json={"error": {"code": http_status, "message": message, "status": status_str}}
    )


class FakeDV360:
    """Programmable DV360 v4 + OAuth double for ``httpx.MockTransport``.

    Routes by host: the OAuth token endpoint serves an access token (or an error); the
    Display & Video host serves the IO node (GET status / PATCH mutation), the advertiser
    (check_account), and the partner list (auth_healthcheck).
    """

    def __init__(
        self,
        *,
        status: str = "ENTITY_STATUS_PAUSED",
        oauth_error: httpx.Response | None = None,
        get_error: httpx.Response | None = None,
        patch_error: httpx.Response | None = None,
        advertiser_error: httpx.Response | None = None,
        partners_error: httpx.Response | None = None,
    ) -> None:
        self.status = status
        self.oauth_error = oauth_error
        self.get_error = get_error
        self.patch_error = patch_error
        self.advertiser_error = advertiser_error
        self.partners_error = partners_error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        path = request.url.path
        if host == OAUTH_HOST:
            return self.oauth_error or httpx.Response(
                200, json={"access_token": ACCESS_TOKEN, "expires_in": 3599}
            )
        # DV360 host.
        if path.endswith("/partners"):
            return self.partners_error or httpx.Response(200, json={"partners": [{"partnerId": "1"}]})
        if path.endswith("/insertionOrders/" + IO_ID):
            if request.method == "PATCH":
                return self.patch_error or httpx.Response(
                    200, json={"insertionOrderId": IO_ID, "entityStatus": self._patched_status(request)}
                )
            if self.get_error is not None:
                return self.get_error
            return httpx.Response(
                200,
                json={"insertionOrderId": IO_ID, "displayName": "Test IO", "entityStatus": self.status},
            )
        if "/advertisers/" in path and path.endswith(ADVERTISER):
            return self.advertiser_error or httpx.Response(
                200, json={"advertiserId": ADVERTISER, "displayName": "Test Advertiser"}
            )
        return httpx.Response(404, json={"error": {"code": 404, "status": "NOT_FOUND"}})

    @staticmethod
    def _patched_status(request: httpx.Request) -> str:
        import json

        try:
            return json.loads(request.content.decode()).get("entityStatus", "")
        except Exception:
            return ""

    # --- request introspection ---

    @property
    def patches(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "PATCH"]

    @property
    def dv360_gets(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET" and r.url.host == DV360_HOST]


def _connector(graph: FakeDV360, *, dry_run: bool = False, advertiser: str = ADVERTISER) -> DV360Connector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(graph.handler))
    return DV360Connector(
        refresh_token=REFRESH_TOKEN,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        advertiser_id=advertiser,
        dry_run=dry_run,
        client=client,
    )


def _patch_body(request: httpx.Request) -> dict:
    import json

    return json.loads(request.content.decode())


# --- v4 base URL pin ------------------------------------------------------------------


def test_base_url_is_v4_not_v3() -> None:
    # v3 is sunset and 404s — the base URL must be v4+.
    assert API_VERSION == "v4"
    assert DV360_API_BASE == "https://displayvideo.googleapis.com/v4"
    assert "/v3" not in DV360_API_BASE


# --- idempotent enable ----------------------------------------------------------------


class TestEnableIdempotency:
    async def test_enable_already_active_is_skipped_no_mutation(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_ACTIVE")
        result = await _connector(graph).enable(IO_ID)
        assert result is ConnectorResult.SKIPPED
        assert graph.patches == []

    async def test_enable_paused_mutates_once_to_active(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_PAUSED")
        result = await _connector(graph).enable(IO_ID)
        assert result is ConnectorResult.SUCCESS
        assert len(graph.patches) == 1
        patch = graph.patches[0]
        assert _patch_body(patch) == {"entityStatus": "ENTITY_STATUS_ACTIVE"}
        # The mutation is a PATCH with updateMask=entityStatus (mirrors the backend).
        assert patch.url.params["updateMask"] == "entityStatus"
        # ...scoped on /advertisers/{advertiser}/insertionOrders/{io} at v4.
        assert f"/v4/advertisers/{ADVERTISER}/insertionOrders/{IO_ID}" in str(patch.url)


class TestPauseIdempotency:
    async def test_pause_already_paused_is_skipped_no_mutation(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_PAUSED")
        result = await _connector(graph).pause(IO_ID)
        assert result is ConnectorResult.SKIPPED
        assert graph.patches == []

    async def test_pause_active_mutates_once_to_paused(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_ACTIVE")
        result = await _connector(graph).pause(IO_ID)
        assert result is ConnectorResult.SUCCESS
        assert len(graph.patches) == 1
        assert _patch_body(graph.patches[0]) == {"entityStatus": "ENTITY_STATUS_PAUSED"}


# --- never enable a DRAFT IO (defence in depth behind mapping validation) ---------------


class TestDraftRefusal:
    @pytest.mark.parametrize("dry_run", [False, True])
    async def test_enable_on_draft_is_refused_without_patch(self, dry_run: bool) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_DRAFT")
        with pytest.raises(ConnectorError) as exc:
            await _connector(graph, dry_run=dry_run).enable(IO_ID)
        assert exc.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert "DRAFT" in exc.value.message and "refuses to enable" in exc.value.message
        assert graph.patches == []
        assert not exc.value.retryable  # in-window: not retried

    async def test_pause_on_draft_is_skipped_without_patch(self) -> None:
        # DRAFT -> PAUSED would make a later enable a legal PAUSED -> ACTIVE: never PATCH it.
        graph = FakeDV360(status="ENTITY_STATUS_DRAFT")
        assert await _connector(graph).pause(IO_ID) is ConnectorResult.SKIPPED
        assert graph.patches == []

    async def test_paused_io_still_enables(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_PAUSED")
        assert await _connector(graph).enable(IO_ID) is ConnectorResult.SUCCESS
        assert len(graph.patches) == 1


# --- status-read convention (the Meta act_ gotcha check) ------------------------------


class TestStatusConvention:
    async def test_idempotency_reads_entityStatus_field(self) -> None:
        # The connector must check the `entityStatus` field with ENTITY_STATUS_* enum values,
        # exactly what the v4 IO resource returns (confirmed against the backend + a real read).
        graph = FakeDV360(status="ENTITY_STATUS_ACTIVE")
        # A response shaped like the real API → enable sees already-active → SKIPPED.
        assert await _connector(graph).enable(IO_ID) is ConnectorResult.SKIPPED

    async def test_get_status_returns_enum(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_PAUSED")
        status = await _connector(graph)._get_status(IO_ID)
        assert status == "ENTITY_STATUS_PAUSED"


# --- §9.1 error mapping ---------------------------------------------------------------


class TestErrorMapping:
    async def test_oauth_invalid_grant_maps_to_credentials_expired(self) -> None:
        graph = FakeDV360(
            oauth_error=httpx.Response(400, json={"error": "invalid_grant", "error_description": "bad"})
        )
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_permission_denied_maps_to_credentials_expired(self) -> None:
        graph = FakeDV360(get_error=_dv360_error(403, "PERMISSION_DENIED"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_unauthenticated_maps_to_credentials_expired(self) -> None:
        graph = FakeDV360(get_error=_dv360_error(401, "UNAUTHENTICATED"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_io_not_found_maps_to_campaign_not_found(self) -> None:
        graph = FakeDV360(get_error=_dv360_error(404, "NOT_FOUND", "Insertion order not found"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_advertiser_not_found_via_check_account(self) -> None:
        graph = FakeDV360(advertiser_error=_dv360_error(404, "NOT_FOUND", "Advertiser not found"))
        result = await _connector(graph).check_account()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_rate_limit_maps_to_rate_limited_and_is_retryable(self) -> None:
        graph = FakeDV360(get_error=_dv360_error(429, "RESOURCE_EXHAUSTED", "quota"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED
        assert ei.value.retryable is True

    async def test_generic_5xx_maps_to_platform_error(self) -> None:
        graph = FakeDV360(get_error=httpx.Response(500, text="<html>boom</html>"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_error_during_mutation_is_also_mapped(self) -> None:
        # GET succeeds (PAUSED), but the PATCH is throttled — the mutate path maps too.
        graph = FakeDV360(status="ENTITY_STATUS_PAUSED", patch_error=_dv360_error(429, "RESOURCE_EXHAUSTED"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED

    async def test_terminal_status_maps_to_campaign_not_found(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_DELETED")
        with pytest.raises(ConnectorError) as ei:
            await _connector(graph).enable(IO_ID)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert graph.patches == []


# --- DRY RUN --------------------------------------------------------------------------


class TestDryRun:
    async def test_dry_run_reads_status_but_bypasses_mutation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        graph = FakeDV360(status="ENTITY_STATUS_PAUSED")
        connector = _connector(graph, dry_run=True)
        with caplog.at_level(logging.WARNING, logger="agent.connectors.dv360"):
            result = await connector.enable(IO_ID)
        assert result is ConnectorResult.SUCCESS
        # The status GET still happened, but NO mutating PATCH (the never-serve guarantee).
        assert graph.dv360_gets, "DRY RUN must still read status"
        assert graph.patches == [], "DRY RUN must not PATCH the mutation"
        assert any("DRY RUN" in r.message and IO_ID in r.message for r in caplog.records)

    async def test_dry_run_still_skips_when_already_in_state(self) -> None:
        graph = FakeDV360(status="ENTITY_STATUS_ACTIVE")
        result = await _connector(graph, dry_run=True).enable(IO_ID)
        assert result is ConnectorResult.SKIPPED


# --- healthchecks ---------------------------------------------------------------------


class TestAuthHealthcheck:
    async def test_auth_healthcheck_ok_lists_partners(self) -> None:
        graph = FakeDV360()
        result = await _connector(graph, advertiser="").auth_healthcheck()
        assert result.ok is True
        # Account-free: it hits /partners, never an advertiser path.
        assert any(r.url.path.endswith("/partners") for r in graph.requests)
        assert not any("/advertisers/" in r.url.path for r in graph.requests)

    async def test_auth_healthcheck_failure_maps_code(self) -> None:
        graph = FakeDV360(
            oauth_error=httpx.Response(400, json={"error": "invalid_grant"})
        )
        result = await _connector(graph).auth_healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_auth_healthcheck_partners_permission_denied(self) -> None:
        graph = FakeDV360(partners_error=_dv360_error(403, "PERMISSION_DENIED"))
        result = await _connector(graph).auth_healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


class TestCheckAccount:
    async def test_check_account_ok_reads_advertiser(self) -> None:
        graph = FakeDV360()
        result = await _connector(graph).check_account()
        assert result.ok is True
        assert any(r.url.path.endswith(ADVERTISER) for r in graph.requests)

    async def test_check_account_no_advertiser_bound_is_not_ok(self) -> None:
        graph = FakeDV360()
        result = await _connector(graph, advertiser="").check_account()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_healthcheck_delegates_to_check_account(self) -> None:
        graph = FakeDV360()
        result = await _connector(graph).healthcheck()
        assert result.ok is True
        assert any(r.url.path.endswith(ADVERTISER) for r in graph.requests)


# --- construction ---------------------------------------------------------------------


class TestConstruction:
    def test_from_credentials_missing_keys_raises(self) -> None:
        with pytest.raises(ValueError, match="advertiser_id"):
            DV360Connector.from_credentials(
                {"refresh_token": "r", "client_id": "c", "client_secret": "s"}
            )

    def test_from_credentials_builds(self) -> None:
        c = DV360Connector.from_credentials(
            {
                "refresh_token": REFRESH_TOKEN,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "advertiser_id": ADVERTISER,
            },
            dry_run=True,
        )
        assert c.platform == "dv360"
        assert c._dry_run is True
        assert c._advertiser_id == ADVERTISER

    def test_from_auth_has_no_account(self) -> None:
        c = DV360Connector.from_auth(
            {"refresh_token": REFRESH_TOKEN, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
        )
        assert c._advertiser_id == ""

    def test_from_auth_missing_keys_raises(self) -> None:
        with pytest.raises(ValueError, match="client_secret"):
            DV360Connector.from_auth({"refresh_token": "r", "client_id": "c"})


# --- metrics: Bid Manager v2 async-report flow lives in tests/test_dv360_metrics.py ---
# (Phase 4c-2 implemented DV360Connector.fetch_metrics via agent/connectors/dv360_metrics.)


# --- registry routing (local auth slots) ----------------------------

DV360_AUTH = {
    "platform": "dv360",
    "label": "Example DV360 Partner",
    "refresh_token": REFRESH_TOKEN,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
    "partner_id": "3635232",
}


class TestRegistryRouting:
    def test_registry_builds_dv360_connector_and_pairs_advertiser(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s61"), DV360_AUTH)
        registry = ConnectorRegistry(store=store, dry_run=True)

        conn = registry.get("s61", "dv360", ADVERTISER)
        assert isinstance(conn, DV360Connector)
        assert conn._dry_run is True
        assert conn._advertiser_id == ADVERTISER  # the mapped account paired in as advertiser_id
        assert conn._partner_id == "3635232"
        # Cached on the second lookup for the same (auth_slot_id, account_id).
        assert registry.get("s61", "dv360", ADVERTISER) is conn

    def test_registry_build_transient_auth_dv360(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        registry = ConnectorRegistry(store=store)
        auth = {k: v for k, v in DV360_AUTH.items() if k not in ("platform", "label")}
        conn = registry.build_transient_auth("dv360", auth)
        assert isinstance(conn, DV360Connector)
        assert conn._advertiser_id == ""  # no account at the auth-slot level
        assert registry._cache == {}

    def test_two_advertisers_under_one_dv360_auth_dont_cross_serve(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s61"), DV360_AUTH)
        registry = ConnectorRegistry(store=store)
        a = registry.get("s61", "dv360", "111")
        b = registry.get("s61", "dv360", "222")
        assert a is not None and b is not None and a is not b
        assert a._advertiser_id == "111"
        assert b._advertiser_id == "222"
