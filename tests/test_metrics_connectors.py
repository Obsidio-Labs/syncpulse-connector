"""Batched metrics pulls for Google Ads and Meta, real-format fixtures.

- **Google Ads**: the real blocking path (``search_stream`` over a fake client), rows shaped
  like GoogleAdsRow: ``campaign.id`` as int, rates as **fractions**, ``cost_micros`` as an
  int, ``customer.currency_code`` / ``customer.time_zone`` on every row.
- **Meta**: ``GET /act_{id}/insights`` through ``httpx.MockTransport``, values as Meta sends
  them (numeric **strings**, ``spend`` in major units, ``video_*_watched_actions`` as action
  lists, ``actions`` with a monetary type that must be dropped), cursor paging with an
  echoed ``access_token`` that must be stripped.

(DV360: tests/test_dv360_metrics.py; TikTok: tests/test_tiktok_metrics.py.)
"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.connectors.google_ads import _METRIC_FIELD_MAP, GoogleAdsConnector
from agent.connectors.meta import _INSIGHTS_FIELDS, GRAPH_BASE, MetaConnector
from agent.metrics.normalize import normalize_row, required_raw_fields

D1, D2 = date(2026, 11, 20), date(2026, 11, 27)

# --- Google Ads ------------------------------------------------------------------------------

G_CREDS = {"client_id": "cid", "client_secret": "secret", "refresh_token": "1//r",
           "customer_id": "4440001111", "login_customer_id": "4440009999"}
G_T, G_U = "44400000101", "44400000201"


def _g_row(campaign_id: str, day: str, **metrics) -> SimpleNamespace:
    values = {
        "impressions": 12_345, "clicks": 152, "ctr": 0.012312677197245849,
        "engagements": 40, "interaction_rate": 0.0153, "video_trueview_views": 900,
        "video_quartile_p25_rate": 0.81, "video_quartile_p50_rate": 0.62,
        "video_quartile_p75_rate": 0.44, "video_quartile_p100_rate": 0.3,
        "view_through_conversions": 3, "conversions": 1.5, "all_conversions": 2.25,
        "cost_micros": 184_200_000, "engagement_rate": 0.02, "video_trueview_view_rate": 0.25,
    }
    values.update(metrics)
    return SimpleNamespace(
        campaign=SimpleNamespace(id=int(campaign_id), name=f"SYNC TEST {campaign_id[-1]}"),
        segments=SimpleNamespace(date=day),
        customer=SimpleNamespace(currency_code="RON", time_zone="Europe/Bucharest"),
        metrics=SimpleNamespace(**values),
    )


class _GService:
    def __init__(self, batches) -> None:
        self.batches = batches
        self.calls: list[tuple[str, str]] = []

    def search_stream(self, *, customer_id: str, query: str):
        self.calls.append((customer_id, query))
        if isinstance(self.batches, Exception):
            raise self.batches
        if "FROM customer" in query:
            return [SimpleNamespace(results=[SimpleNamespace(customer=SimpleNamespace(
                currency_code="RON", time_zone="Europe/Bucharest"))])]
        return [SimpleNamespace(results=b) for b in self.batches]


class _GClient:
    def __init__(self, service) -> None:
        self.service = service

    def get_service(self, name, version=None):
        return self.service


def _google(batches) -> tuple[GoogleAdsConnector, _GService]:
    service = _GService(batches)
    return GoogleAdsConnector(**G_CREDS, client=_GClient(service)), service


async def test_google_one_search_stream_for_every_campaign_with_cost_currency_tz():
    connector, service = _google([[_g_row(G_T, "2026-11-26")], [_g_row(G_U, "2026-11-26")]])
    rows = await connector.fetch_metrics("444-000-1111", [G_T, G_U], D1, D2)
    assert len(service.calls) == 1  # ONE operation for the account
    customer, query = service.calls[0]
    assert customer == "4440001111"
    assert f"campaign.id IN ({G_T}, {G_U})" in query
    assert "segments.date BETWEEN '2026-11-20' AND '2026-11-27'" in query
    for field in ("metrics.cost_micros", "customer.currency_code", "customer.time_zone",
                  "metrics.engagement_rate", "metrics.video_trueview_view_rate"):
        assert field in query
    assert {r["entity_id"] for r in rows} == {G_T, G_U}
    assert rows[0]["currency"] == "RON" and rows[0]["timezone"] == "Europe/Bucharest"


async def test_google_fractions_become_percent_and_micros_become_major_units():
    connector, _ = _google([[_g_row(G_T, "2026-11-26")]])
    row = normalize_row("google_ads",
                        (await connector.fetch_metrics("4440001111", [G_T], D1, D2))[0])
    assert row.values["cost"] == "184.2"
    assert row.values["ctr"] == pytest.approx(1.2312677197245849)
    assert row.values["interaction_rate"] == pytest.approx(1.53)
    assert row.values["video_quartile_p100_rate"] == pytest.approx(30.0)
    assert row.values["engagement_rate"] == pytest.approx(2.0)
    assert row.values["video_trueview_view_rate"] == pytest.approx(25.0)
    assert row.values["conversions"] == 1.5 and row.values["impressions"] == 12_345
    assert "cost_micros" not in row.values
    assert row.currency == "RON" and row.entity_name == "SYNC TEST 1"


def test_google_requested_fields_cover_everything_the_normaliser_collects():
    assert required_raw_fields("google_ads") <= set(_METRIC_FIELD_MAP)


async def test_google_tiny_micros_keep_six_decimals():
    connector, _ = _google([[_g_row(G_T, "2026-11-26", cost_micros=1)]])
    row = normalize_row("google_ads",
                        (await connector.fetch_metrics("4440001111", [G_T], D1, D2))[0])
    assert row.values["cost"] == "0.000001"


async def test_google_non_numeric_ids_are_left_out_and_empty_list_makes_no_call():
    connector, service = _google([[]])
    assert await connector.fetch_metrics("4440001111", ["not-an-id"], D1, D2) == []
    assert service.calls == []
    with pytest.raises(ConnectorError) as ei:
        await connector.fetch_metrics("abc", [G_T], D1, D2)
    assert ei.value.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND


async def test_google_empty_account_returns_no_rows():
    connector, service = _google([[]])
    assert await connector.fetch_metrics("4440001111", [G_T], D1, D2) == []
    assert len(service.calls) == 1


async def test_google_account_facts_is_one_customer_query():
    connector, service = _google([[]])
    facts = await connector.account_facts("4440001111")
    assert (facts.currency, facts.timezone) == ("RON", "Europe/Bucharest")
    assert "FROM customer" in service.calls[0][1]


async def test_google_errors_map_to_9_1():
    from tests.test_connectors_google_ads import FakeGoogleAdsError
    connector, _ = _google(FakeGoogleAdsError(["quota_error"]))
    with pytest.raises(ConnectorError) as ei:
        await connector.fetch_metrics("4440001111", [G_T], D1, D2)
    assert ei.value.code is ConnectorErrorCode.RATE_LIMITED


# --- Meta ------------------------------------------------------------------------------------

M_TOKEN = "EAAfaketoken"
M_ACCOUNT = "2200000000000334"
M_T, M_U = "120299990000000658", "120299990000000770"


def _m_row(campaign_id: str, day: str, **over) -> dict:
    row = {
        "campaign_id": campaign_id, "campaign_name": "SYNC TEST T",
        "account_currency": "EUR", "spend": "184.20", "impressions": "18402",
        "clicks": "542", "inline_link_clicks": "401", "ctr": "2.945332",
        "reach": "12000", "frequency": "1.533500",
        "video_thruplay_watched_actions": [{"action_type": "video_view", "value": "4120"}],
        "video_p25_watched_actions": [{"action_type": "video_view", "value": "9000"}],
        "video_p50_watched_actions": [{"action_type": "video_view", "value": "7000"}],
        "video_p75_watched_actions": [{"action_type": "video_view", "value": "5000"}],
        "video_p100_watched_actions": [{"action_type": "video_view", "value": "3000"}],
        "actions": [{"action_type": "link_click", "value": "542"},
                    {"action_type": "post_engagement", "value": "611"},
                    {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "99"},
                    {"action_type": "video_view", "value": "8800"}],
        "inline_post_engagement": "590",
        "date_start": day, "date_stop": day,
    }
    row.update(over)
    return row


class _Graph:
    def __init__(self, pages=None, error=None, account=None) -> None:
        self.pages = list(pages or [{"data": []}])
        self.error = error
        self.account = account
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/insights"):
            if self.error is not None:
                return self.error
            return httpx.Response(200, json=self.pages.pop(0))
        return httpx.Response(200, json=self.account or {
            "id": f"act_{M_ACCOUNT}", "currency": "EUR", "timezone_name": "Europe/Bucharest"})


def _meta(graph: _Graph) -> MetaConnector:
    client = httpx.AsyncClient(base_url=GRAPH_BASE,
                               headers={"Authorization": f"Bearer {M_TOKEN}"},
                               transport=httpx.MockTransport(graph.handler))
    return MetaConnector(access_token=M_TOKEN, ad_account_id=M_ACCOUNT, client=client)


async def test_meta_one_account_level_insights_request_filtered_to_the_campaigns():
    graph = _Graph(pages=[{"data": [_m_row(M_T, "2026-11-26"), _m_row(M_U, "2026-11-26")]}])
    rows = await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T, M_U], D1, D2)
    assert len(graph.requests) == 1
    req = graph.requests[0]
    assert req.url.path == f"/v23.0/act_{M_ACCOUNT}/insights"
    params = req.url.params
    assert params["level"] == "campaign" and params["time_increment"] == "1"
    assert json.loads(params["time_range"]) == {"since": "2026-11-20", "until": "2026-11-27"}
    assert json.loads(params["filtering"]) == [
        {"field": "campaign.id", "operator": "IN", "value": [M_T, M_U]}]
    fields = params["fields"].split(",")
    assert "spend" in fields and "account_currency" in fields
    assert "post_engagement" not in fields  # not an insights field: read from `actions`
    assert {(r["entity_id"], r["date"], r["currency"]) for r in rows} == {
        (M_T, "2026-11-26", "EUR"), (M_U, "2026-11-26", "EUR")}


async def test_meta_values_are_typed_actions_sanitised_video_lists_flattened():
    graph = _Graph(pages=[{"data": [_m_row(M_T, "2026-11-26")]}])
    raw = (await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T], D1, D2))[0]
    row = normalize_row("meta", raw)
    v = row.values
    assert v["cost"] == "184.2" and row.currency == "EUR"
    assert v["impressions"] == 18402 and v["reach"] == 12000
    assert v["ctr"] == pytest.approx(2.945332) and v["frequency"] == pytest.approx(1.5335)
    # The integer value of the video_view action.
    assert v["video_thruplay_watched_actions"] == 4120
    assert v["video_p100_watched_actions"] == 3000
    assert v["post_engagement"] == 611
    assert v["inline_post_engagement"] == 590
    assert {a["action_type"] for a in v["actions"]} == {"link_click", "post_engagement",
                                                        "video_view"}  # purchase dropped
    assert "spend" not in v and "account_currency" not in v


def test_meta_requested_fields_cover_everything_the_normaliser_collects():
    assert required_raw_fields("meta") <= set(_INSIGHTS_FIELDS)


async def test_meta_paging_follows_next_and_strips_the_echoed_token():
    page1 = {"data": [_m_row(M_T, "2026-11-25")],
             "paging": {"next": f"{GRAPH_BASE}/v23.0/act_{M_ACCOUNT}/insights?after=X"
                                f"&access_token={M_TOKEN}"}}
    page2 = {"data": [_m_row(M_T, "2026-11-26")]}
    graph = _Graph(pages=[page1, page2])
    rows = await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T], D1, D2)
    assert [r["date"] for r in rows] == ["2026-11-25", "2026-11-26"]
    assert "access_token" not in str(graph.requests[1].url)


async def test_meta_no_delivery_row_and_empty_account():
    graph = _Graph(pages=[{"data": [{"campaign_id": M_T, "campaign_name": "T",
                                     "account_currency": "EUR", "spend": "0",
                                     "impressions": "0", "date_start": "2026-11-26",
                                     "date_stop": "2026-11-26"}]}])
    row = normalize_row("meta", (await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T], D1, D2))[0])
    assert row.values["cost"] == "0" and row.values["post_engagement"] == 0
    assert "video_thruplay_watched_actions" not in row.values  # absent, never invented
    assert await _meta(_Graph()).fetch_metrics(M_ACCOUNT, [M_T], D1, D2) == []


async def test_meta_rows_of_unasked_campaigns_are_dropped():
    graph = _Graph(pages=[{"data": [_m_row("999", "2026-11-26")]}])
    assert await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T], D1, D2) == []


async def test_meta_error_maps_and_account_facts():
    graph = _Graph(error=httpx.Response(400, json={"error": {"code": 190, "message": "dead"}}))
    with pytest.raises(ConnectorError) as ei:
        await _meta(graph).fetch_metrics(M_ACCOUNT, [M_T], D1, D2)
    assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    graph = _Graph()
    facts = await _meta(graph).account_facts(M_ACCOUNT)
    assert (facts.currency, facts.timezone) == ("EUR", "Europe/Bucharest")
    assert graph.requests[0].url.path == f"/v23.0/act_{M_ACCOUNT}"
    assert graph.requests[0].url.params["fields"] == "currency,timezone_name"


async def test_meta_dry_run_pulls_with_gets_only():
    graph = _Graph(pages=[{"data": [_m_row(M_T, "2026-11-26")]}])
    connector = _meta(graph)
    connector._dry_run = True
    assert len(await connector.fetch_metrics(M_ACCOUNT, [M_T], D1, D2)) == 1
    assert {r.method for r in graph.requests} == {"GET"}
