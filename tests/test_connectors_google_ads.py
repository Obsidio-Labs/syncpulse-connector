"""Tests for the Google Ads connector (agent/connectors/google_ads.py).

Idempotency is the critical correctness property (§6.1), so it is tested
thoroughly. The google-ads library is never imported: the connector's platform
seams (`_get_status` / `_set_status`) are overridden, and the §9.1 exception
mapping is driven by lightweight doubles shaped like the real library classes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.connectors.base import (
    ConnectorError,
    ConnectorErrorCode,
    ConnectorResult,
    HealthcheckResult,
)
from agent.connectors.google_ads import (
    GoogleAdsConnector,
    _map_google_ads_import_error,
    map_google_ads_exception,
)

CREDS = {
    "developer_token": "dev-token",
    "client_id": "client-id",
    "client_secret": "client-secret",
    "refresh_token": "refresh-token",
    "customer_id": "1234567890",
    "login_customer_id": "0987654321",
}


class FakeConnector(GoogleAdsConnector):
    """GoogleAdsConnector with the platform seams stubbed — no real API, no threads."""

    def __init__(self, *, status: str | None, dry_run: bool = False, raise_on_get=None) -> None:
        super().__init__(**CREDS, dry_run=dry_run)
        self._status = status
        self._raise_on_get = raise_on_get
        self.set_calls: list[tuple[str, str]] = []

    async def _get_status(self, entity_id: str) -> str | None:
        if self._raise_on_get is not None:
            raise self._raise_on_get
        return self._status

    async def _set_status(self, entity_id: str, target: str) -> None:
        self.set_calls.append((entity_id, target))
        self._status = target


# --- google-ads exception doubles (mirror the real proto/grpc shapes) -----------------


class _FakeErrorCode:
    def __init__(self, oneof: str) -> None:
        self._oneof = oneof

    def WhichOneof(self, _name: str) -> str:  # noqa: N802 — mirrors proto API
        return self._oneof


class FakeGoogleAdsError(Exception):
    """Shaped like google.ads.googleads.errors.GoogleAdsException."""

    def __init__(self, oneofs: list[str], grpc_code: str | None = None) -> None:
        super().__init__("google ads failure")
        errors = [SimpleNamespace(error_code=_FakeErrorCode(o)) for o in oneofs]
        self.failure = SimpleNamespace(errors=errors)
        if grpc_code is not None:
            self.error = SimpleNamespace(code=lambda: SimpleNamespace(name=grpc_code))


class _FakeProtoPlusErrorCode:
    """Mirrors a real proto-plus ErrorCode: the oneof is only reachable via `._pb`.

    The live integration test proved the original `WhichOneof`-on-the-wrapper doubles
    did NOT match real google-ads (use_proto_plus=True) objects, so this shape guards
    the proto-plus path in `_error_oneofs`.
    """

    def __init__(self, oneof: str) -> None:
        self._pb = SimpleNamespace(WhichOneof=lambda _name: oneof)


class FakeProtoPlusGoogleAdsError(Exception):
    """GoogleAdsException whose error_code is proto-plus-shaped (oneof on `._pb`)."""

    def __init__(self, oneof: str, grpc_code: str | None = None) -> None:
        super().__init__("google ads failure")
        self.failure = SimpleNamespace(
            errors=[SimpleNamespace(error_code=_FakeProtoPlusErrorCode(oneof))]
        )
        if grpc_code is not None:
            self.error = SimpleNamespace(code=lambda: SimpleNamespace(name=grpc_code))


class FakeRefreshError(Exception):
    """Shaped like google.auth.exceptions.RefreshError (matched by class name)."""


# --- idempotent enable ----------------------------------------------------------------


class TestEnableIdempotency:
    async def test_enable_already_enabled_is_skipped_no_mutation(self) -> None:
        connector = FakeConnector(status="ENABLED")
        result = await connector.enable("123")
        assert result is ConnectorResult.SKIPPED
        assert connector.set_calls == []

    async def test_enable_paused_entity_mutates_once_and_succeeds(self) -> None:
        connector = FakeConnector(status="PAUSED")
        result = await connector.enable("123")
        assert result is ConnectorResult.SUCCESS
        assert connector.set_calls == [("123", "ENABLED")]


class TestPauseIdempotency:
    async def test_pause_already_paused_is_skipped_no_mutation(self) -> None:
        connector = FakeConnector(status="PAUSED")
        result = await connector.pause("123")
        assert result is ConnectorResult.SKIPPED
        assert connector.set_calls == []

    async def test_pause_enabled_entity_mutates_once_and_succeeds(self) -> None:
        connector = FakeConnector(status="ENABLED")
        result = await connector.pause("123")
        assert result is ConnectorResult.SUCCESS
        assert connector.set_calls == [("123", "PAUSED")]


# --- error mapping --------------------------------------------------------------------


class TestErrorMapping:
    async def test_missing_entity_raises_campaign_not_found(self) -> None:
        connector = FakeConnector(status=None)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert connector.set_calls == []

    async def test_non_numeric_entity_id_raises_campaign_not_found_without_api_call(self) -> None:
        # A non-numeric mapped id can't be a real Google Ads campaign — short-circuit to
        # CAMPAIGN_NOT_FOUND before any status read (no int() crash → no PLATFORM_ERROR).
        connector = FakeConnector(status="ENABLED", raise_on_get=AssertionError("must not query"))
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("test_demo_google_triggered_29")
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND
        assert connector.set_calls == []

    async def test_removed_entity_raises_campaign_not_found(self) -> None:
        connector = FakeConnector(status="REMOVED")
        with pytest.raises(ConnectorError) as ei:
            await connector.pause("123")
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND

    async def test_expired_refresh_token_raises_credentials_expired(self) -> None:
        connector = FakeConnector(status="PAUSED", raise_on_get=FakeRefreshError("token dead"))
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_authentication_error_raises_credentials_expired(self) -> None:
        exc = FakeGoogleAdsError(["authentication_error"])
        connector = FakeConnector(status="PAUSED", raise_on_get=exc)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_proto_plus_authorization_error_maps_to_credentials_expired(self) -> None:
        # Regression for the live finding: real google-ads proto-plus error_code exposes
        # its oneof only via ._pb.WhichOneof. Must classify as CREDENTIALS_EXPIRED, not
        # degrade to PLATFORM_ERROR.
        exc = FakeProtoPlusGoogleAdsError("authorization_error", grpc_code="PERMISSION_DENIED")
        connector = FakeConnector(status="PAUSED", raise_on_get=exc)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_permission_denied_grpc_maps_to_credentials_expired(self) -> None:
        # Even if the oneof can't be read, a PERMISSION_DENIED gRPC status → CREDENTIALS_EXPIRED.
        exc = FakeGoogleAdsError([], grpc_code="PERMISSION_DENIED")
        connector = FakeConnector(status="PAUSED", raise_on_get=exc)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_rate_limited_response_raises_rate_limited(self) -> None:
        exc = FakeGoogleAdsError(["quota_error"])
        connector = FakeConnector(status="PAUSED", raise_on_get=exc)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED
        assert ei.value.retryable is True

    async def test_unknown_google_ads_error_maps_to_platform_error(self) -> None:
        exc = FakeGoogleAdsError(["query_error"])
        connector = FakeConnector(status="PAUSED", raise_on_get=exc)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR

    async def test_error_during_mutation_is_also_mapped(self) -> None:
        # Status read succeeds (PAUSED) but the mutate raises a throttle error.
        connector = FakeConnector(status="PAUSED")

        async def boom(entity_id: str, target: str) -> None:
            raise FakeGoogleAdsError([], grpc_code="RESOURCE_EXHAUSTED")

        connector._set_status = boom  # type: ignore[method-assign]
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.RATE_LIMITED

    def test_map_function_passes_through_connector_error(self) -> None:
        original = ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "x")
        assert map_google_ads_exception(original) is original

    def test_map_bare_grpc_not_found(self) -> None:
        rpc = SimpleNamespace(code=lambda: SimpleNamespace(name="NOT_FOUND"))
        mapped = map_google_ads_exception(rpc)  # type: ignore[arg-type]
        assert mapped.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND


# --- DRY RUN --------------------------------------------------------------------------


class TestDryRun:
    async def test_dry_run_bypasses_mutation_but_returns_success(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        connector = FakeConnector(status="PAUSED", dry_run=True)
        import logging

        with caplog.at_level(logging.WARNING, logger="agent.connectors.google_ads"):
            result = await connector.enable("123")
        assert result is ConnectorResult.SUCCESS
        assert connector.set_calls == [], "DRY RUN must not call the mutation seam"
        assert any("DRY RUN" in r.message and "123" in r.message for r in caplog.records)

    async def test_dry_run_still_skips_when_already_in_state(self) -> None:
        # DRY RUN goes through the real status check — an already-enabled entity is
        # still SKIPPED, not a fake success.
        connector = FakeConnector(status="ENABLED", dry_run=True)
        result = await connector.enable("123")
        assert result is ConnectorResult.SKIPPED

    async def test_dry_run_still_raises_not_found(self) -> None:
        connector = FakeConnector(status=None, dry_run=True)
        with pytest.raises(ConnectorError) as ei:
            await connector.enable("123")
        assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND


# --- construction ---------------------------------------------------------------------


class TestFromCredentials:
    def test_missing_required_key_raises(self) -> None:
        bad = {k: v for k, v in CREDS.items() if k != "refresh_token"}
        with pytest.raises(ValueError, match="refresh_token"):
            GoogleAdsConnector.from_credentials(bad)

    def test_login_customer_id_optional(self) -> None:
        creds = {k: v for k, v in CREDS.items() if k != "login_customer_id"}
        connector = GoogleAdsConnector.from_credentials(creds)
        assert connector.platform == "google_ads"


# --- account-id normalization + client config (issue-3 root cause) --------------------


class TestAccountIdNormalization:
    def test_dashed_ids_are_stripped_to_bare_digits(self) -> None:
        # A dashed login_customer_id is exactly what makes GoogleAdsClient.load_from_dict
        # raise instantly; normalizing at the boundary is the root-cause fix.
        connector = GoogleAdsConnector(
            **{**CREDS, "customer_id": "444-000-1111", "login_customer_id": "444-000-9999"}
        )
        assert connector._customer_id == "4440001111"
        assert connector._login_customer_id == "4440009999"

    def test_whitespace_is_stripped(self) -> None:
        connector = GoogleAdsConnector(**{**CREDS, "customer_id": " 1234567890 "})
        assert connector._customer_id == "1234567890"

    def test_client_config_includes_login_customer_id_when_present(self) -> None:
        connector = GoogleAdsConnector(**{**CREDS, "login_customer_id": "098-765-4321"})
        config = connector._client_config()
        assert config["login_customer_id"] == "0987654321"  # threaded through, dash-free

    def test_client_config_omits_login_customer_id_when_absent(self) -> None:
        creds = {k: v for k, v in CREDS.items() if k != "login_customer_id"}
        connector = GoogleAdsConnector.from_credentials(creds)
        assert "login_customer_id" not in connector._client_config()


# --- import-guard classification (don't mislabel a broken dep as "not installed") -----


class TestImportGuard:
    def test_package_absent_keeps_install_hint(self) -> None:
        # `import google.ads.googleads.client` when the package is missing: ModuleNotFoundError
        # whose .name is the absent google/google.ads module → the helpful install hint.
        for name in ("google", "google.ads", "google.ads.googleads", "google.ads.googleads.client"):
            exc = ModuleNotFoundError(f"No module named {name!r}", name=name)
            mapped = _map_google_ads_import_error(exc)
            assert mapped.code is ConnectorErrorCode.PLATFORM_ERROR
            assert "not installed" in mapped.message
            assert "pip install .[connectors]" in mapped.message

    def test_broken_dependency_surfaces_underlying_error(self) -> None:
        # Package present but a transitive dep failed to load (e.g. grpc): the real cause
        # must be visible, NOT masked as "not installed".
        exc = ModuleNotFoundError("No module named 'grpc'", name="grpc")
        mapped = _map_google_ads_import_error(exc)
        assert mapped.code is ConnectorErrorCode.PLATFORM_ERROR
        assert "not installed" not in mapped.message
        assert "google-ads import failed" in mapped.message
        assert "grpc" in mapped.message

    def test_bare_import_error_with_no_module_name_surfaces_underlying(self) -> None:
        # e.g. "cannot import name 'X'" — an ImportError with no .name → surface it.
        exc = ImportError("cannot import name 'GoogleAdsClient' from partially initialized module")
        mapped = _map_google_ads_import_error(exc)
        assert "not installed" not in mapped.message
        assert "google-ads import failed" in mapped.message


# --- healthcheck (issue-3 reporting fix) ----------------------------------------------


class _HealthyService:
    def search(self, *, customer_id: str, query: str) -> list:
        return []


class _HealthyClient:
    def get_service(self, name: str, version: str | None = None) -> _HealthyService:
        return _HealthyService()


class TestHealthcheck:
    async def test_valid_credentials_report_ok(self) -> None:
        connector = GoogleAdsConnector(**CREDS, client=_HealthyClient())
        result = await connector.healthcheck()
        assert isinstance(result, HealthcheckResult)
        assert result.ok is True
        assert bool(result) is True  # truthy for any legacy boolean caller
        assert result.code is None

    async def test_client_construction_failure_is_not_credentials_expired(self) -> None:
        # The instant-failure bug: GoogleAdsClient construction raises ValueError BEFORE any
        # RPC (e.g. a malformed id). That must map to PLATFORM_ERROR, never CREDENTIALS_EXPIRED
        # (which would wrongly tell the operator their credentials were rejected by Google).
        class _BadConstruction(GoogleAdsConnector):
            def _get_client(self):  # noqa: ANN001 - test seam
                raise ValueError(
                    "The specified login customer ID is invalid. It must be a ten digit "
                    "number represented as a string, i.e. '1234567890'"
                )

        connector = _BadConstruction(**CREDS)
        result = await connector.healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.PLATFORM_ERROR
        assert result.code is not ConnectorErrorCode.CREDENTIALS_EXPIRED

    async def test_auth_failure_reports_credentials_expired(self) -> None:
        # A genuine platform auth rejection (a real round-trip outcome) still maps correctly.
        class _AuthRejecting(GoogleAdsConnector):
            async def _ping(self) -> None:
                raise FakeRefreshError("token dead")

        connector = _AuthRejecting(**CREDS)
        result = await connector.healthcheck()
        assert result.ok is False
        assert result.code is ConnectorErrorCode.CREDENTIALS_EXPIRED


# Metrics (batched fetch_metrics): tests/test_metrics_connectors.py.
