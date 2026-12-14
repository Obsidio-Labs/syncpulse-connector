"""TikTok metrics (agent/connectors/tiktok.py ``fetch_metrics`` / ``account_facts``).

The v1.3 integrated report through ``httpx.MockTransport``, with real-format values: TikTok
returns every metric as a **string** (``"1000"``, ``"5.00"``, ``"12.34"`` spend) inside an
HTTP 200 envelope (success = body ``code == 0``). Properties: one batched report per
advertiser (≤ 100 campaign ids per filter), ≤ 30-day windows with no gap or overlap, paging
by ``page_info.total_page``, ``spend`` + ``engagements`` requested, the
``stat_time_day`` strip, and the strings typed by the normaliser.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx
import pytest

from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.connectors.tiktok import _MAX_SPAN_DAYS, _REPORT_METRICS, TikTokConnector
from agent.metrics.normalize import normalize_row, required_raw_fields

ACCESS_TOKEN = "fake-tiktok-access-token"
ADVERTISER = "7000000000000009506"
CAMPAIGN_ID = "1800000000001074"
OTHER = "1800000000000000"


def _report_row(day: str, campaign_id: str = CAMPAIGN_ID, **metrics) -> dict:
    base = {
        "spend": "12.34", "impressions": "1000", "clicks": "50", "ctr": "5.00",
        "engagements": "37", "video_play_actions": "400", "video_watched_2s": "300",
        "video_watched_6s": "150", "video_views_p25": "200", "video_views_p50": "120",
        "video_views_p75": "80", "video_views_p100": "40", "campaign_name": "Brand X Autumn",
    }
    base.update(metrics)
    return {"dimensions": {"campaign_id": campaign_id, "stat_time_day": f"{day} 00:00:00"},
            "metrics": base}


class FakeReportAPI:
    def __init__(self, *, rows_per_page: list[list[dict]] | None = None,
                 error: httpx.Response | None = None, info: dict | None = None) -> None:
        self.rows_per_page = rows_per_page if rows_per_page is not None else [[]]
        self.error = error
        self.info = info
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/advertiser/info/"):
            return httpx.Response(200, json={"code": 0, "message": "OK", "data": {
                "list": [self.info] if self.info is not None else []}})
        if not path.endswith("/report/integrated/get/"):
            return httpx.Response(404, json={"code": 40100000, "message": "no such path"})
        if self.error is not None:
            return self.error
        page = int(request.url.params.get("page", "1"))
        rows = self.rows_per_page[page - 1] if page <= len(self.rows_per_page) else []
        return httpx.Response(200, json={"code": 0, "message": "OK", "request_id": "r",
                                         "data": {"list": rows, "page_info": {
                                             "page": page,
                                             "total_page": len(self.rows_per_page)}}})

    @property
    def reports(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/report/integrated/get/")]

    def windows(self) -> list[tuple[date, date]]:
        seen: list[tuple[date, date]] = []
        for r in self.reports:
            w = (date.fromisoformat(r.url.params["start_date"]),
                 date.fromisoformat(r.url.params["end_date"]))
            if w not in seen:
                seen.append(w)
        return seen


def _connector(fake: FakeReportAPI, *, dry_run: bool = False) -> TikTokConnector:
    return TikTokConnector(access_token=ACCESS_TOKEN, advertiser_id=ADVERTISER,
                           dry_run=dry_run,
                           client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))


async def _fetch(fake, ids=(CAMPAIGN_ID,), start=date(2026, 11, 20), end=date(2026, 11, 27),
                 **kw):
    return await _connector(fake, **kw).fetch_metrics(ADVERTISER, list(ids), start, end)


async def test_one_batched_report_with_cost_and_engagements():
    fake = FakeReportAPI(rows_per_page=[[_report_row("2026-11-26"),
                                         _report_row("2026-11-26", OTHER)]])
    rows = await _fetch(fake, ids=(CAMPAIGN_ID, OTHER))
    assert len(fake.reports) == 1
    params = fake.reports[0].url.params
    assert params["advertiser_id"] == ADVERTISER
    assert params["data_level"] == "AUCTION_CAMPAIGN"
    metrics = json.loads(params["metrics"])
    assert "spend" in metrics and "engagements" in metrics
    assert not {"reach", "frequency"} & set(metrics)
    flt = json.loads(params["filtering"])[0]
    assert flt["field_name"] == "campaign_ids" and flt["filter_type"] == "IN"
    assert json.loads(flt["filter_value"]) == [CAMPAIGN_ID, OTHER]
    assert fake.reports[0].headers["Access-Token"] == ACCESS_TOKEN
    assert {(r["entity_id"], r["date"]) for r in rows} == {
        (CAMPAIGN_ID, "2026-11-26"), (OTHER, "2026-11-26")}


def test_requested_metrics_cover_everything_the_normaliser_collects():
    assert required_raw_fields("tiktok") <= set(_REPORT_METRICS)


async def test_strings_are_typed_and_spend_becomes_a_decimal_cost():
    fake = FakeReportAPI(rows_per_page=[[_report_row("2026-11-26", ctr="4.95",
                                                     spend="1,234.5")]])
    row = normalize_row("tiktok", (await _fetch(fake))[0])
    assert row.date == "2026-11-26" and row.entity_name == "Brand X Autumn"
    assert row.values["impressions"] == 1000 and isinstance(row.values["impressions"], int)
    assert row.values["ctr"] == 4.95
    assert row.values["cost"] == "1234.5"
    assert row.values["engagements"] == 37 and row.values["video_watched_6s"] == 150
    assert "spend" not in row.values and "campaign_name" not in row.values


async def test_more_than_100_campaigns_split_into_filters():
    ids = [str(1800000000100000 + i) for i in range(150)]
    fake = FakeReportAPI()
    await _fetch(fake, ids=ids)
    sizes = [len(json.loads(json.loads(r.url.params["filtering"])[0]["filter_value"]))
             for r in fake.reports]
    assert sizes == [100, 50]


async def test_long_range_is_chunked_exactly_no_gap_no_overlap():
    start, end = date(2026, 1, 1), date(2026, 4, 15)
    fake = FakeReportAPI()
    await _fetch(fake, start=start, end=end)
    windows = fake.windows()
    assert windows[0][0] == start and windows[-1][1] == end
    for (_, a_end), (b_start, _) in zip(windows, windows[1:], strict=False):
        assert b_start == a_end + timedelta(days=1)
    assert all((e - s).days + 1 <= _MAX_SPAN_DAYS for s, e in windows)


async def test_paging_through_total_page():
    fake = FakeReportAPI(rows_per_page=[[_report_row("2026-11-25")],
                                        [_report_row("2026-11-26")]])
    rows = await _fetch(fake)
    assert [r["date"] for r in rows] == ["2026-11-25", "2026-11-26"]
    assert [r.url.params["page"] for r in fake.reports] == ["1", "2"]


async def test_rows_for_unasked_campaigns_are_dropped():
    fake = FakeReportAPI(rows_per_page=[[_report_row("2026-11-26", OTHER)]])
    assert await _fetch(fake) == []


async def test_empty_account_and_empty_inputs():
    fake = FakeReportAPI()
    assert await _fetch(fake) == []
    assert await _fetch(fake, ids=()) == []
    assert await _fetch(fake, start=date(2026, 11, 27), end=date(2026, 11, 20)) == []


async def test_dry_run_still_pulls_with_gets_only():
    fake = FakeReportAPI(rows_per_page=[[_report_row("2026-11-26")]])
    assert len(await _fetch(fake, dry_run=True)) == 1
    assert {r.method for r in fake.requests} == {"GET"}


@pytest.mark.parametrize("code, expected", [
    (40001, ConnectorErrorCode.CREDENTIALS_EXPIRED),
    (40100, ConnectorErrorCode.RATE_LIMITED),
    (40002, ConnectorErrorCode.PLATFORM_ERROR),
])
async def test_envelope_errors_map_to_9_1(code, expected):
    fake = FakeReportAPI(error=httpx.Response(200, json={"code": code, "message": "x"}))
    with pytest.raises(ConnectorError) as ei:
        await _fetch(fake)
    assert ei.value.code is expected


async def test_account_facts_from_advertiser_info():
    fake = FakeReportAPI(info={"advertiser_id": ADVERTISER, "currency": "RON",
                               "timezone": "Europe/Bucharest"})
    facts = await _connector(fake).account_facts(ADVERTISER)
    assert (facts.currency, facts.timezone) == ("RON", "Europe/Bucharest")
    params = fake.requests[0].url.params
    assert json.loads(params["advertiser_ids"]) == [ADVERTISER]
    assert set(json.loads(params["fields"])) == {"currency", "timezone"}


async def test_account_facts_missing_comes_back_empty():
    facts = await _connector(FakeReportAPI()).account_facts(ADVERTISER)
    assert (facts.currency, facts.timezone) == (None, None)
