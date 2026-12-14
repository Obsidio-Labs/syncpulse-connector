"""Tests for the TikTok connector (agent/connectors/tiktok.py) — control plane.

The Marketing API v1.3 is driven through an ``httpx.MockTransport`` so the connector's
real request-building path (the ``Access-Token`` header, JSON-array query params, the
``code == 0`` envelope, the status-update POST body) is exercised without a network call.
Idempotency (§6.1, keyed on ``operation_status`` — the Meta status-not-effective_status
precedent), the §9.1 body-code error mapping (HTTP is 200 even on app errors), DRY_RUN
semantics, the token-only vs. account-bound probes and registry/engine routing are all
covered here; metrics live in
tests/test_tiktok_metrics.py.
"""

from __future__ import annotations

import json

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode, ConnectorResult
from agent.connectors.registry import ConnectorRegistry, auth_slot_key
from agent.connectors.tiktok import (
    API_VERSION,
    TIKTOK_API_BASE,
    TikTokConnector,
)
from agent.storage.encrypted_store import EncryptedStore

ACCESS_TOKEN = "fake-tiktok-access-token"
ADVERTISER = "7011231231231231231"
CAMPAIGN_ID = "1801234567890123456"


# --- fake TikTok v1.3 -------------------------------------------------------------------


def _envelope(data: dict, code: int = 0, message: str = "OK") -> httpx.Response:
    """A v1.3 envelope response — HTTP 200 always; app success/failure lives in `code`."""
    return httpx.Response(
        200, json={"code": code, "message": message, "request_id": "req-1", "data": data}
    )


def _app_error(code: int, message: str = "boom") -> httpx.Response:
    """An app-level error: HTTP 200 with a non-zero body code (the TikTok quirk)."""
    return httpx.Response(
        200, json={"code": code, "message": message, "request_id": "req-err", "data": {}}
    )


class FakeTikTok:
    """Programmable Marketing API v1.3 double for ``httpx.MockTransport``.

    Serves /user/info/ (token probe), /campaign/get/ (idempotency read + account probe),
    and /campaign/status/update/ (the mutation). Report endpoints are faked separately in
    tests/test_tiktok_metrics.py.
    """

    def __init__(
        self,
        *,
        operation_status: str = "DISABLE",
        secondary_status: str = "CAMPAIGN_STATUS_DELIVERY_OK",
        campaign_missing: bool = False,
        get_error: httpx.Response | None = None,
        update_error: httpx.Response | None = None,
        user_info_error: httpx.Response | None = None,
    ) -> None:
        self.operation_status = operation_status
        self.secondary_status = secondary_status
        self.campaign_missing = campaign_missing
        self.get_error = get_error
        self.update_error = update_error
        self.user_info_error = user_info_error
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/user/info/"):
            return self.user_info_error or _envelope(
                {"core_user_id": "u1", "display_name": "Ops"}
            )
        if path.endswith("/campaign/get/"):
            if self.get_error is not None:
                return self.get_error
            if self.campaign_missing:
                return _envelope({"list": [], "page_info": {"total_page": 1}})
            return _envelope(
                {
                    "list": [
                        {
                            "campaign_id": CAMPAIGN_ID,
                            "campaign_name": "Test Campaign",
                            "operation_status": self.operation_status,
                            "secondary_status": self.secondary_status,
                        }
                    ],
                    "page_info": {"total_page": 1},
                }
            )
        if path.endswith("/campaign/status/update/"):
            return self.update_error or _envelope(
                {"campaign_ids": [CAMPAIGN_ID], "status": "done"}
            )
        return httpx.Response(404, json={"code": 40100000, "message": "no such path"})

    # --- request introspection ---

    @property
    def updates(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/campaign/status/update/")]

    @property
    def campaign_gets(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/campaign/get/")]


def _connector(
    fake: FakeTikTok, *, dry_run: bool = False, advertiser: str = ADVERTISER
) -> TikTokConnector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return TikTokConnector(
        access_token=ACCESS_TOKEN,
        advertiser_id=advertiser,
        dry_run=dry_run,
        client=client,
    )


def _update_body(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())


# --- base URL / version pin -------------------------------------------------------------


def test_base_url_is_v13() -> None:
    assert API_VERSION == "v1.3"
    assert TIKTOK_API_BASE == "https://business-api.tiktok.com/open_api/v1.3"


# --- client conventions (the TikTok quirks) ---------------------------------------------


class TestClientConventions:
    async def test_access_token_header_not_bearer(self) -> None:
        fake = FakeTikTok()
        await _connector(fake).enable(CAMPAIGN_ID)
        assert fake.requests, "requests were made"
        for request in fake.requests:
            assert request.headers.get("Access-Token") == ACCESS_TOKEN
            assert "authorization" not in request.headers

    async def test_list_query_params_are_json_arrays(self) -> None:
        fake = FakeTikTok(operation_status="ENABLE")
        await _connector(fake).enable(CAMPAIGN_ID)
        get = fake.campaign_gets[0]
        # `filtering` and `fields` are JSON-encoded strings (the v1.3 GET-list convention).
        assert json.loads(get.url.params["filtering"]) == {"campaign_ids": [CAMPAIGN_ID]}
        fields = json.loads(get.url.params["fields"])
        assert "operation_status" in fields and "secondary_status" in fields

    async def test_app_error_inside_http_200_is_an_error(self) -> None:
        # THE envelope quirk: HTTP 200 + code != 0 must be treated as a failure.
        fake = FakeTikTok(get_error=_app_error(40105, "Access token is incorrect"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
        # ...and the transport really did answer 200 (the HTTP status told us nothing).
        assert fake.get_error.status_code == 200


# --- idempotent enable / pause ----------------------------------------------------------


class TestEnableIdempotency:
    async def test_enable_already_enabled_is_skipped_no_mutation(self) -> None:
        fake = FakeTikTok(operation_status="ENABLE")
        result = await _connector(fake).enable(CAMPAIGN_ID)
        assert result is ConnectorResult.SKIPPED
        assert fake.updates == []

    async def test_enable_disabled_mutates_once_to_enable(self) -> None:
        fake = FakeTikTok(operation_status="DISABLE")
        result = await _connector(fake).enable(CAMPAIGN_ID)
        assert result is ConnectorResult.SUCCESS
        assert len(fake.updates) == 1
        assert _update_body(fake.updates[0]) == {
            "advertiser_id": ADVERTISER,
            "campaign_ids": [CAMPAIGN_ID],
            "operation_status": "ENABLE",
        }


class TestPauseIdempotency:
    async def test_pause_already_disabled_is_skipped_no_mutation(self) -> None:
        fake = FakeTikTok(operation_status="DISABLE")
        result = await _connector(fake).pause(CAMPAIGN_ID)
        assert result is ConnectorResult.SKIPPED
        assert fake.updates == []

    async def test_pause_enabled_mutates_once_to_disable(self) -> None:
        fake = FakeTikTok(operation_status="ENABLE")
        result = await _connector(fake).pause(CAMPAIGN_ID)
        assert result is ConnectorResult.SUCCESS
        assert len(fake.updates) == 1
        assert _update_body(fake.updates[0])["operation_status"] == "DISABLE"


class TestStatusConvention:
    async def test_idempotency_keys_on_operation_status_not_secondary(self) -> None:
        # The Meta "status, NOT effective_status" precedent: a campaign whose configured
        # toggle is already ENABLE but whose *delivery* status reads not-delivering must
        # still be SKIPPED — the secondary_status is computed and not what mutations write.
        fake = FakeTikTok(
            operation_status="ENABLE", secondary_status="CAMPAIGN_STATUS_NOT_DELIVERY"
        )
        result = await _connector(fake).enable(CAMPAIGN_ID)
        assert result is ConnectorResult.SKIPPED
        assert fake.updates == []


# --- §9.1 error mapping -----------------------------------------------------------------


class TestErrorMapping:
    @pytest.mark.parametrize(
        "code",
        [
            40105,  # access token incorrect or revoked
            40104,  # access token null/missing
            40001,  # no permission / token lacks the scope (backend-observed)
        ],
    )
    async def test_auth_codes_map_to_credentials_expired(self, code: int) -> None:
        fake = FakeTikTok(get_error=_app_error(code))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_qps_limit_in_a_200_maps_to_rate_limited_and_retryable(self) -> None:
        # 40100 arrives inside an HTTP 200 (Airbyte-documented QPS-limit behaviour).
        fake = FakeTikTok(get_error=_app_error(40100, "QPS limit"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED
        assert ei.value.retryable is True

    async def test_http_429_maps_to_rate_limited(self) -> None:
        fake = FakeTikTok(get_error=httpx.Response(429, text="Too Many Requests"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED

    async def test_param_error_maps_to_platform_error(self) -> None:
        fake = FakeTikTok(get_error=_app_error(40002, "param error"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_5xx_with_no_json_body_maps_to_platform_error(self) -> None:
        fake = FakeTikTok(get_error=httpx.Response(500, text="<html>boom</html>"))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_missing_campaign_maps_to_campaign_not_found(self) -> None:
        # There is no body code for "not found": a filtered /campaign/get/ returns code=0
        # with an empty list, so CAMPAIGN_NOT_FOUND is derived structurally.
        fake = FakeTikTok(campaign_missing=True)
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert fake.updates == []

    async def test_deleted_campaign_maps_to_campaign_not_found(self) -> None:
        fake = FakeTikTok(
            operation_status="DISABLE", secondary_status="CAMPAIGN_STATUS_DELETE"
        )
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert fake.updates == []

    async def test_error_during_mutation_is_also_mapped(self) -> None:
        # The read succeeds (DISABLE), the update is throttled — the mutate path maps too.
        fake = FakeTikTok(operation_status="DISABLE", update_error=_app_error(40100))
        with pytest.raises(ConnectorError) as ei:
            await _connector(fake).enable(CAMPAIGN_ID)
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED


# --- DRY RUN ----------------------------------------------------------------------------


class TestDryRun:
    async def test_dry_run_reads_status_but_bypasses_mutation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        fake = FakeTikTok(operation_status="DISABLE")
        connector = _connector(fake, dry_run=True)
        with caplog.at_level(logging.WARNING, logger="agent.connectors.tiktok"):
            result = await connector.enable(CAMPAIGN_ID)
        assert result is ConnectorResult.SUCCESS
        assert fake.campaign_gets, "DRY RUN must still read status"
        assert fake.updates == [], "DRY RUN must not POST the mutation"
        assert any("DRY RUN" in r.message and CAMPAIGN_ID in r.message for r in caplog.records)

    async def test_dry_run_still_skips_when_already_in_state(self) -> None:
        fake = FakeTikTok(operation_status="ENABLE")
        result = await _connector(fake, dry_run=True).enable(CAMPAIGN_ID)
        assert result is ConnectorResult.SKIPPED


# --- healthchecks -----------------------------------------------------------------------


class TestAuthHealthcheck:
    async def test_auth_healthcheck_is_token_only_via_user_info(self) -> None:
        # Works with NO advertiser bound (the auth-slot instance) and never names one.
        fake = FakeTikTok()
        result = await _connector(fake, advertiser="").auth_healthcheck()
        assert result.ok is True
        assert [r.url.path for r in fake.requests] == [f"/open_api/{API_VERSION}/user/info/"]
        assert "advertiser_id" not in str(fake.requests[0].url)

    async def test_auth_healthcheck_failure_maps_code(self) -> None:
        fake = FakeTikTok(user_info_error=_app_error(40105, "token revoked"))
        result = await _connector(fake).auth_healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


class TestCheckAccount:
    async def test_check_account_probes_campaign_get_page_size_1(self) -> None:
        # Mirrors the backend healthcheck_account: /campaign/get/ page_size=1 —
        # deliberately NOT /advertiser/info/ (tokens routinely lack that scope, 40001).
        fake = FakeTikTok()
        result = await _connector(fake).check_account()
        assert result.ok is True
        get = fake.campaign_gets[0]
        assert get.url.params["advertiser_id"] == ADVERTISER
        assert get.url.params["page_size"] == "1"
        assert not any("/advertiser/info/" in r.url.path for r in fake.requests)

    async def test_check_account_no_advertiser_bound_is_not_ok(self) -> None:
        fake = FakeTikTok()
        result = await _connector(fake, advertiser="").check_account()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert fake.requests == []

    async def test_check_account_scope_failure_maps_code(self) -> None:
        fake = FakeTikTok(get_error=_app_error(40001, "no permission"))
        result = await _connector(fake).check_account()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_healthcheck_delegates_to_check_account(self) -> None:
        fake = FakeTikTok()
        result = await _connector(fake).healthcheck()
        assert result.ok is True
        assert fake.campaign_gets, "the ordinary healthcheck is account-bound"


# --- construction -----------------------------------------------------------------------


class TestConstruction:
    def test_from_credentials_missing_keys_raises(self) -> None:
        with pytest.raises(ValueError, match="advertiser_id"):
            TikTokConnector.from_credentials({"access_token": "t"})

    def test_from_credentials_builds(self) -> None:
        c = TikTokConnector.from_credentials(
            {"access_token": ACCESS_TOKEN, "advertiser_id": ADVERTISER}, dry_run=True
        )
        assert c.platform == "tiktok"
        assert c._dry_run is True
        assert c._advertiser_id == ADVERTISER

    def test_from_auth_has_no_account(self) -> None:
        c = TikTokConnector.from_auth({"access_token": ACCESS_TOKEN})
        assert c._advertiser_id == ""

    def test_from_auth_missing_token_raises(self) -> None:
        with pytest.raises(ValueError, match="access_token"):
            TikTokConnector.from_auth({})


# --- registry routing (local auth slots) ------------------------------

TIKTOK_AUTH = {
    "platform": "tiktok",
    "label": "Agency TikTok BC",
    "access_token": ACCESS_TOKEN,
}


class TestRegistryRouting:
    def test_registry_builds_tiktok_connector_and_pairs_advertiser(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s71"), TIKTOK_AUTH)
        registry = ConnectorRegistry(store=store, dry_run=True)

        conn = registry.get("s71", "tiktok", ADVERTISER)
        assert isinstance(conn, TikTokConnector)
        assert conn._dry_run is True
        assert conn._advertiser_id == ADVERTISER  # the wire account paired in
        # Cached on the second lookup for the same (auth_slot_id, account_id).
        assert registry.get("s71", "tiktok", ADVERTISER) is conn

    def test_registry_build_transient_auth_tiktok(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        registry = ConnectorRegistry(store=store)
        conn = registry.build_transient_auth("tiktok", {"access_token": ACCESS_TOKEN})
        assert isinstance(conn, TikTokConnector)
        assert conn._advertiser_id == ""  # no account at the auth-slot level
        assert registry._cache == {}

    def test_two_advertisers_under_one_tiktok_auth_dont_cross_serve(self, tmp_path) -> None:
        store = EncryptedStore(store_dir=tmp_path / "store")
        store.write(auth_slot_key("s71"), TIKTOK_AUTH)
        registry = ConnectorRegistry(store=store)
        a = registry.get("s71", "tiktok", "111")
        b = registry.get("s71", "tiktok", "222")
        assert a is not None and b is not None and a is not b
        assert a._advertiser_id == "111"
        assert b._advertiser_id == "222"
