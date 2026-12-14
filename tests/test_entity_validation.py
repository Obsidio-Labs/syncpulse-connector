"""Mapping-entity validation (agent/connectors/validation.py).

Accept only ACTIVE or PAUSED entities that the platform says belong to the mapped account,
on every platform; refuse DRAFT (DV360), archived/removed/deleted and unknown statuses;
never raise. Real connectors over mocked transports, no network.
"""

from __future__ import annotations

import httpx
import pytest

from agent.connectors.base import (
    ConnectorError,
    ConnectorErrorCode,
    EntityState,
    EntityStatus,
)
from agent.connectors.dv360 import DV360Connector
from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.connectors.tiktok import TikTokConnector
from agent.connectors.validation import (
    ValidationOutcome,
    normalize_account_id,
    validate_entities,
    validate_entity,
)


class _Fake:
    platform = "google_ads"

    def __init__(self, states: dict, errors: dict | None = None) -> None:
        self._states, self._errors = states, errors or {}
        self.calls: list[str] = []

    async def get_state(self, entity_id: str) -> EntityState:
        self.calls.append(entity_id)
        if entity_id in self._errors:
            raise self._errors[entity_id]
        return self._states[entity_id]


def _state(entity_id="1", status=EntityStatus.ACTIVE, account="4440001111", raw="ENABLED"):
    return EntityState(entity_id=entity_id, status=status, raw_status=raw, name="N",
                       account_id=account)


# --- outcomes -------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [EntityStatus.ACTIVE, EntityStatus.PAUSED])
async def test_active_or_paused_in_the_mapped_account_is_ok(status) -> None:
    result = await validate_entity(_Fake({"1": _state(status=status)}), "1",
                                   expected_account_id="4440001111")
    assert result.ok and result.outcome is ValidationOutcome.OK
    assert result.state is not None and result.state.name == "N"


@pytest.mark.parametrize("status", [EntityStatus.DRAFT, EntityStatus.ARCHIVED,
                                    EntityStatus.OTHER])
async def test_draft_archived_and_unknown_statuses_are_refused(status) -> None:
    result = await validate_entity(_Fake({"1": _state(status=status, raw="X")}), "1",
                                   expected_account_id="4440001111")
    assert result.outcome is ValidationOutcome.NOT_SWITCHABLE and not result.ok
    assert "only ACTIVE or PAUSED" in result.detail


async def test_entity_of_another_account_is_refused() -> None:
    result = await validate_entity(_Fake({"1": _state(account="1111111111")}), "1",
                                   expected_account_id="4440001111")
    assert result.outcome is ValidationOutcome.WRONG_ACCOUNT
    assert "1111111111" in result.detail


async def test_unknown_owner_or_empty_expected_account_is_refused() -> None:
    fake = _Fake({"1": _state(account="")})
    assert (await validate_entity(fake, "1", expected_account_id="4440001111")).outcome is (
        ValidationOutcome.WRONG_ACCOUNT)
    fake = _Fake({"1": _state()})
    assert (await validate_entity(fake, "1", expected_account_id="  ")).outcome is (
        ValidationOutcome.WRONG_ACCOUNT)


async def test_not_found_and_platform_errors_are_reported_not_raised() -> None:
    fake = _Fake({}, errors={
        "missing": ConnectorError(ConnectorErrorCode.CAMPAIGN_NOT_FOUND, "no such campaign"),
        "expired": ConnectorError(ConnectorErrorCode.CREDENTIALS_EXPIRED, "token expired"),
        "boom": RuntimeError("unexpected"),
    })
    missing = await validate_entity(fake, "missing", expected_account_id="4440001111")
    assert missing.outcome is ValidationOutcome.NOT_FOUND
    expired = await validate_entity(fake, "expired", expected_account_id="4440001111")
    assert expired.outcome is ValidationOutcome.ERROR
    assert expired.error_code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    boom = await validate_entity(fake, "boom", expected_account_id="4440001111")
    assert boom.outcome is ValidationOutcome.ERROR
    assert boom.error_code is ConnectorErrorCode.PLATFORM_ERROR


async def test_empty_id_is_refused_without_a_platform_call() -> None:
    fake = _Fake({})
    result = await validate_entity(fake, "   ", expected_account_id="4440001111")
    assert result.outcome is ValidationOutcome.NOT_FOUND and fake.calls == []


async def test_ids_are_stripped_and_validated_one_by_one() -> None:
    fake = _Fake({"1": _state("1"), "2": _state("2", status=EntityStatus.DRAFT)},
                 errors={"3": ConnectorError(ConnectorErrorCode.RATE_LIMITED, "slow down")})
    results = await validate_entities(fake, [" 1", "2 ", "3", "1"],
                                      expected_account_id="4440001111")
    assert [r.entity_id for r in results] == ["1", "2", "3"]  # duplicate "1" reported once
    assert [r.outcome for r in results] == [ValidationOutcome.OK,
                                            ValidationOutcome.NOT_SWITCHABLE,
                                            ValidationOutcome.ERROR]
    assert fake.calls == ["1", "2", "3"]


def test_account_normalisation_per_platform() -> None:
    assert normalize_account_id("google_ads", " 444-000-1111 ") == "4440001111"
    assert normalize_account_id("meta", "act_101000000000001") == "101000000000001"
    assert normalize_account_id("dv360", " 900000746") == "900000746"
    assert normalize_account_id("tiktok", "7000000000000009506 ") == "7000000000000009506"


# --- every platform, through the real connector ---------------------------------------------


class _GA(GoogleAdsConnector):
    def __init__(self, row) -> None:
        super().__init__(developer_token="d", client_id="c", client_secret="s",
                         refresh_token="r", customer_id="4440001111")
        self._row = row

    async def _get_state_row(self, entity_id):
        return self._row


async def test_google_ads_validation_including_dashed_expected_account() -> None:
    ok = await validate_entity(
        _GA({"status": "PAUSED", "name": "x", "customer_id": "4440001111"}), "44400000101",
        expected_account_id="444-000-1111")
    assert ok.ok
    removed = await validate_entity(
        _GA({"status": "REMOVED", "name": "x", "customer_id": "4440001111"}), "44400000101",
        expected_account_id="4440001111")
    assert removed.outcome is ValidationOutcome.NOT_SWITCHABLE


def _meta(body) -> MetaConnector:
    client = httpx.AsyncClient(base_url=GRAPH_BASE,
                               transport=httpx.MockTransport(lambda r: httpx.Response(200,
                                                                                      json=body)))
    return MetaConnector(access_token="t", ad_account_id="101000000000001", client=client)


async def test_meta_validation_checks_the_owning_ad_account() -> None:
    body = {"id": "120299990000000600", "name": "Spring", "status": "ACTIVE",
            "account_id": "101000000000001", "objective": "OUTCOME_AWARENESS"}
    assert (await validate_entity(_meta(body), "120299990000000600",
                                  expected_account_id="act_101000000000001")).ok
    # The mutation path never names the account, so this check is what catches a campaign
    # of another ad account reachable with the same token.
    other = {**body, "account_id": "111111111111111"}
    assert (await validate_entity(_meta(other), "120299990000000600",
                                  expected_account_id="101000000000001")).outcome is (
        ValidationOutcome.WRONG_ACCOUNT)
    archived = {**body, "status": "ARCHIVED"}
    assert (await validate_entity(_meta(archived), "120299990000000600",
                                  expected_account_id="101000000000001")).outcome is (
        ValidationOutcome.NOT_SWITCHABLE)


def _dv360(status, advertiser="900000746") -> DV360Connector:
    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.x"})
        return httpx.Response(200, json={"advertiserId": advertiser, "insertionOrderId": "1",
                                         "displayName": "IO", "entityStatus": status})
    return DV360Connector(refresh_token="r", client_id="c", client_secret="s",
                          advertiser_id="900000746",
                          client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_dv360_draft_io_is_rejected() -> None:
    draft = await validate_entity(_dv360("ENTITY_STATUS_DRAFT"), "90000099",
                                  expected_account_id="900000746")
    assert draft.outcome is ValidationOutcome.NOT_SWITCHABLE
    assert "ENTITY_STATUS_DRAFT" in draft.detail
    assert (await validate_entity(_dv360("ENTITY_STATUS_PAUSED"), "90000099",
                                  expected_account_id="900000746")).ok
    assert (await validate_entity(_dv360("ENTITY_STATUS_ACTIVE", advertiser="999"), "90000099",
                                  expected_account_id="900000746")).outcome is (
        ValidationOutcome.WRONG_ACCOUNT)


def _tiktok(rows) -> TikTokConnector:
    def handler(request):
        return httpx.Response(200, json={"code": 0, "message": "OK", "data": {"list": rows}})
    return TikTokConnector(access_token="t", advertiser_id="7000000000000009506",
                           client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_tiktok_validation() -> None:
    row = {"campaign_id": "1800000000001074", "campaign_name": "Dormant",
           "operation_status": "DISABLE", "secondary_status": "CAMPAIGN_STATUS_DISABLE",
           "advertiser_id": "7000000000000009506"}
    assert (await validate_entity(_tiktok([row]), "1800000000001074",
                                  expected_account_id="7000000000000009506")).ok
    deleted = {**row, "secondary_status": "CAMPAIGN_STATUS_DELETE"}
    assert (await validate_entity(_tiktok([deleted]), "1800000000001074",
                                  expected_account_id="7000000000000009506")).outcome is (
        ValidationOutcome.NOT_SWITCHABLE)
    assert (await validate_entity(_tiktok([]), "1800000000001074",
                                  expected_account_id="7000000000000009506")).outcome is (
        ValidationOutcome.NOT_FOUND)
