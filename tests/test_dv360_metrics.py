"""DV360 Bid Manager v2 metrics (agent/connectors/dv360_metrics.py).

OAuth, Bid Manager (create / run / poll / delete) and the Cloud Storage download run through
one ``httpx.MockTransport`` that routes by host; polling uses an injected ``sleep`` and
``monotonic``, so every path (timeout included) is instant. The fixture CSV is shaped like a
real Bid Manager report: display-name headers in a SHUFFLED order (the parser must use the
header, never the position), thousands separators, a currency column, several line item
types per IO and day, and a summary footer.

Gate: **no query is left behind on any path** (every created ``queryId`` gets a DELETE).
"""

from __future__ import annotations

import asyncio
from datetime import date

import httpx
import pytest

from agent.activity.calls import is_mutating
from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.connectors.dv360 import DV360Connector
from agent.connectors.dv360_metrics import (
    GROUP_BYS,
    METRICS,
    build_query_body,
    parse_report_csv,
)
from agent.metrics.normalize import normalize_row

REFRESH_TOKEN = "1//04-fake-refresh-token"
CLIENT_ID = "fake-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "fake-client-secret"
ADVERTISER = "900000746"
IO_A = "90000099"
IO_B = "20831100"
OTHER_IO = "9999999999"
ACCESS_TOKEN = "ya29.fake-access-token"

OAUTH_HOST = "oauth2.googleapis.com"
BM_HOST = "doubleclickbidmanager.googleapis.com"
DV_HOST = "displayvideo.googleapis.com"
STORAGE_HOST = "storage.googleapis.com"
DOWNLOAD_URL = f"https://{STORAGE_HOST}/obsidio/report-r1.csv"

D1, D2 = date(2026, 11, 20), date(2026, 11, 27)

# Shuffled column order; "Insertion Order" (a name column) next to "Insertion Order ID".
HEADER = ("Date,Total Media Cost (Advertiser Currency),Line Item Type,Impressions,"
          "Insertion Order,Insertion Order ID,Advertiser ID,Advertiser Currency,Clicks,"
          "Engagements,Complete Views (Video),TrueView: Views,"
          "Active View: Viewable Impressions")
GOOD_CSV = (
    HEADER + "\n"
    # IO A, one day, two line item types (YouTube + display video): summed per IO-day.
    f'2026/11/26,"1,234.567891",YouTube & partners,"10,000",Spring IO,{IO_A},{ADVERTISER},'
    'RON,120,5,0,"2,500","8,000"\n'
    f'2026/11/26,65.432109,Display,"2,000",Spring IO,{IO_A},{ADVERTISER},RON,30,1,400,0,'
    '"1,500"\n'
    f"2026/11/27,10.5,Display,500,Spring IO,{IO_A},{ADVERTISER},RON,5,0,50,0,300\n"
    f"2026/11/27,3.25,Display,100,Autumn IO,{IO_B},{ADVERTISER},RON,1,0,10,0,80\n"
    # An IO nobody mapped: dropped.
    f"2026/11/27,99,Display,999,Other,{OTHER_IO},{ADVERTISER},RON,9,9,9,9,9\n"
    "\n"
    "Report Time:,2026/11/27 10:00 GMT\n"
    'Grand Total:,"1,412.75",,"13,599",,,,,165,15,469,"2,509","10,889"\n'
)


class FakeBidManager:
    """OAuth + DV360 v4 (advertiser) + Bid Manager v2 + storage, routed by host."""

    def __init__(self, *, csv_text: str = GOOD_CSV, poll_states=("RUNNING", "DONE"),
                 create_error=None, run_error=None, poll_error=None, download_error=None,
                 delete_status: int = 200, run_body=None, download_path=DOWNLOAD_URL,
                 advertiser_body=None) -> None:
        self.csv_text = csv_text
        self.poll_states = list(poll_states)
        self._poll = 0
        self.create_error, self.run_error = create_error, run_error
        self.poll_error, self.download_error = poll_error, download_error
        self.delete_status = delete_status
        self.run_body = run_body
        self.download_path = download_path
        self.advertiser_body = advertiser_body
        self.requests: list[httpx.Request] = []
        self.created: list[str] = []
        self._next_id = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == OAUTH_HOST:
            return httpx.Response(200, json={"access_token": ACCESS_TOKEN})
        if host == STORAGE_HOST:
            return self.download_error or httpx.Response(200, text=self.csv_text)
        if host == DV_HOST and request.method == "GET":
            return httpx.Response(200, json=self.advertiser_body or {
                "advertiserId": ADVERTISER,
                "generalConfig": {"currencyCode": "RON", "timeZone": "Europe/Bucharest"}})
        if host == BM_HOST:
            if request.method == "DELETE":
                return httpx.Response(self.delete_status, json={})
            if path.endswith("/queries") and request.method == "POST":
                if self.create_error is not None:
                    return self.create_error
                self._next_id += 1
                qid = f"q{self._next_id}"
                self.created.append(qid)
                return httpx.Response(200, json={"queryId": qid})
            if path.endswith(":run"):
                return self.run_error or httpx.Response(
                    200, json=self.run_body or {"key": {"reportId": "r1"}})
            if "/reports/" in path:
                if self.poll_error is not None:
                    return self.poll_error
                state = self.poll_states[min(self._poll, len(self.poll_states) - 1)]
                self._poll += 1
                meta: dict = {"metadata": {"status": {"state": state}}}
                if state == "DONE" and self.download_path:
                    meta["metadata"]["googleCloudStoragePath"] = self.download_path
                return httpx.Response(200, json=meta)
        return httpx.Response(404, json={"error": {"code": 404, "status": "NOT_FOUND"}})

    @property
    def deleted(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[-1] for r in self.requests if r.method == "DELETE"]

    def assert_no_query_left(self) -> None:
        assert sorted(self.deleted) == sorted(self.created), (self.created, self.deleted)

    @property
    def create_body(self) -> dict:
        import json
        req = next(r for r in self.requests if r.method == "POST"
                   and r.url.path.endswith("/queries"))
        return json.loads(req.content)


class Tracker:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def created(self, qid): self.events.append(("created", qid))
    def deleted(self, qid): self.events.append(("deleted", qid))
    def delete_failed(self, qid, error): self.events.append(("delete_failed", qid))


async def _noop_sleep(_s: float) -> None:
    return None


def _connector(fake: FakeBidManager, *, monotonic=None, dry_run=False,
               sleep=_noop_sleep) -> DV360Connector:
    return DV360Connector(
        refresh_token=REFRESH_TOKEN, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
        advertiser_id=ADVERTISER, dry_run=dry_run,
        client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        metrics_poll_interval=0.0, metrics_poll_timeout=900.0, metrics_sleep=sleep,
        metrics_monotonic=monotonic,
    )


async def _fetch(fake, ids=(IO_A, IO_B), tracker=None, **kw):
    return await _connector(fake, **kw).fetch_metrics(ADVERTISER, list(ids), D1, D2,
                                                      query_tracker=tracker)


# --- parse by header --------------------------------------------------------------------------

def test_parse_uses_headers_not_positions_and_sums_line_item_types():
    rows = {(r["entity_id"], r["date"]): r for r in parse_report_csv(GOOD_CSV, [IO_A, IO_B])}
    assert set(rows) == {(IO_A, "2026-11-26"), (IO_A, "2026-11-27"), (IO_B, "2026-11-27")}
    a = rows[(IO_A, "2026-11-26")]
    assert a["impressions"] == 12_000 and a["clicks"] == 150
    assert a["active_view_viewable_impressions"] == 9_500
    assert a["video_views"] == 2_500 and a["complete_views_video"] == 400
    # Exact view numerator: TrueView on the YouTube line item + completions on the
    # display one.
    assert a["view_rate_views"] == 2_500 + 400
    assert a["engagements"] == 6
    assert a["media_cost"] == "1300.000000"
    assert a["currency"] == "RON"
    assert a["ctr"] == pytest.approx(150 / 12_000 * 100)


def test_parse_cost_is_exact_decimal_sum():
    rows = {(r["entity_id"], r["date"]): r for r in parse_report_csv(GOOD_CSV, [IO_A])}
    from decimal import Decimal
    assert Decimal(rows[(IO_A, "2026-11-26")]["media_cost"]) == Decimal("1234.567891") + \
        Decimal("65.432109")


def test_insertion_order_id_column_wins_over_the_name_column():
    rows = parse_report_csv(GOOD_CSV, [IO_A])
    assert {r["entity_id"] for r in rows} == {IO_A}  # never "Spring IO"


def test_missing_column_fails_loudly_never_reads_a_wrong_column():
    broken = GOOD_CSV.replace("Total Media Cost (Advertiser Currency)", "Revenue (Adv Currency)")
    with pytest.raises(ConnectorError) as ei:
        parse_report_csv(broken, [IO_A])
    assert ei.value.code is ConnectorErrorCode.PLATFORM_ERROR
    assert "Total Media Cost" in ei.value.message


def test_empty_report_and_footer_are_handled():
    assert parse_report_csv("", [IO_A]) == []
    assert parse_report_csv(HEADER + "\n\nGrand Total:,1\n", [IO_A]) == []


def test_two_currencies_for_one_io_are_refused():
    bad = GOOD_CSV.replace(f"Spring IO,{IO_A},{ADVERTISER},RON,30", f"Spring IO,{IO_A},"
                                                                    f"{ADVERTISER},EUR,30")
    with pytest.raises(ConnectorError):
        parse_report_csv(bad, [IO_A])


def test_parsed_rows_normalise_to_canonical_cost_and_counts():
    row = next(r for r in parse_report_csv(GOOD_CSV, [IO_A]) if r["date"] == "2026-11-27")
    norm = normalize_row("dv360", row)
    assert norm.values["cost"] == "10.5"
    assert norm.values["impressions"] == 500 and norm.currency == "RON"
    assert norm.values["view_rate_views"] == 50


# --- query body ------------------------------------------------------------------------

def test_query_body_one_advertiser_every_io_media_cost_never_revenue():
    body = build_query_body(ADVERTISER, [IO_A, IO_B], D1, D2)
    params = body["params"]
    assert params["groupBys"] == list(GROUP_BYS)
    assert "FILTER_ADVERTISER_CURRENCY" in params["groupBys"]
    assert "FILTER_LINE_ITEM_TYPE" in params["groupBys"]
    assert "METRIC_TOTAL_MEDIA_COST_ADVERTISER" in params["metrics"]
    assert not any("REVENUE" in m for m in METRICS)
    assert params["filters"] == [
        {"type": "FILTER_ADVERTISER", "value": ADVERTISER},
        {"type": "FILTER_INSERTION_ORDER", "value": IO_A},
        {"type": "FILTER_INSERTION_ORDER", "value": IO_B},
    ]
    assert body["schedule"] == {"frequency": "ONE_TIME"}
    assert body["metadata"]["dataRange"]["customStartDate"] == {"year": 2026, "month": 11,
                                                                "day": 20}


# --- the flow + cleanup (gate: no query left behind) -----------------------------------------

async def test_full_flow_returns_rows_and_deletes_the_query():
    fake, tracker = FakeBidManager(), Tracker()
    rows = await _fetch(fake, tracker=tracker)
    assert len(rows) == 3
    assert fake.created == ["q1"]
    fake.assert_no_query_left()
    assert tracker.events == [("created", "q1"), ("deleted", "q1")]
    # The DELETE comes after the download.
    methods = [(r.method, r.url.host) for r in fake.requests]
    assert methods.index(("DELETE", BM_HOST)) > methods.index(("GET", STORAGE_HOST))
    assert len(fake.create_body["params"]["filters"]) == 3


@pytest.mark.parametrize("kwargs, code", [
    ({"run_error": httpx.Response(429, json={"error": {"code": 429,
                                                       "status": "RESOURCE_EXHAUSTED"}})},
     ConnectorErrorCode.RATE_LIMITED),
    ({"poll_states": ("FAILED",)}, ConnectorErrorCode.PLATFORM_ERROR),
    ({"poll_error": httpx.Response(500, json={"error": {"code": 500, "status": "INTERNAL"}})},
     ConnectorErrorCode.PLATFORM_ERROR),
    ({"download_error": httpx.Response(403, text="denied")},
     ConnectorErrorCode.CREDENTIALS_EXPIRED),
    ({"csv_text": "Date,Impressions\n2026/11/27,5\n"}, ConnectorErrorCode.PLATFORM_ERROR),
    ({"run_body": {"key": {}}}, ConnectorErrorCode.PLATFORM_ERROR),
    ({"download_path": None}, ConnectorErrorCode.PLATFORM_ERROR),
])
async def test_every_failure_after_create_still_deletes_the_query(kwargs, code):
    fake, tracker = FakeBidManager(**kwargs), Tracker()
    with pytest.raises(ConnectorError) as ei:
        await _fetch(fake, tracker=tracker)
    assert ei.value.code is code
    assert fake.created == ["q1"]
    fake.assert_no_query_left()
    assert tracker.events[-1] == ("deleted", "q1")


async def test_poll_timeout_deletes_the_query_and_never_hangs():
    fake = FakeBidManager(poll_states=("RUNNING",))
    clock = {"t": 0.0}

    def monotonic() -> float:
        clock["t"] += 120.0
        return clock["t"]

    with pytest.raises(ConnectorError) as ei:
        await _fetch(fake, monotonic=monotonic)
    assert "timed out after 900s" in ei.value.message
    fake.assert_no_query_left()


async def test_cancellation_mid_poll_still_deletes_the_query():
    fake, tracker = FakeBidManager(poll_states=("RUNNING",)), Tracker()
    started = asyncio.Event()

    async def slow_sleep(_s: float) -> None:
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(_fetch(fake, tracker=tracker, sleep=slow_sleep))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    fake.assert_no_query_left()
    assert ("deleted", "q1") in tracker.events


async def test_a_failed_delete_is_recorded_and_does_not_mask_the_rows():
    fake, tracker = FakeBidManager(delete_status=500), Tracker()
    rows = await _fetch(fake, tracker=tracker)
    assert len(rows) == 3
    assert tracker.events == [("created", "q1"), ("delete_failed", "q1")]


async def test_a_404_on_delete_counts_as_deleted():
    fake, tracker = FakeBidManager(delete_status=404), Tracker()
    await _fetch(fake, tracker=tracker)
    assert tracker.events[-1] == ("deleted", "q1")


async def test_create_failure_creates_nothing_and_deletes_nothing():
    fake = FakeBidManager(create_error=httpx.Response(
        403, json={"error": {"code": 403, "status": "PERMISSION_DENIED"}}))
    with pytest.raises(ConnectorError) as ei:
        await _fetch(fake)
    assert ei.value.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    assert fake.created == [] and fake.deleted == []


async def test_delete_report_query_only_deletes_the_given_id():
    fake = FakeBidManager()
    await _connector(fake).delete_report_query("q42")
    assert fake.deleted == ["q42"]
    assert all(r.method != "POST" or r.url.host == OAUTH_HOST for r in fake.requests)


async def test_dry_run_pulls_and_bid_manager_calls_are_not_mutating():
    fake = FakeBidManager()
    rows = await _fetch(fake, dry_run=True)
    assert len(rows) == 3
    fake.assert_no_query_left()
    for r in fake.requests:
        if r.url.host == BM_HOST:
            assert not is_mutating(r.method, r.url.host, r.url.path)
    # A DV360 v4 PATCH (an IO change) stays mutating.
    assert is_mutating("PATCH", DV_HOST, "/v4/advertisers/{id}/insertionOrders/{id}")


async def test_account_facts_from_the_advertiser():
    facts = await _connector(FakeBidManager()).account_facts(ADVERTISER)
    assert (facts.currency, facts.timezone) == ("RON", "Europe/Bucharest")
    facts = await _connector(FakeBidManager(advertiser_body={"advertiserId": ADVERTISER})
                             ).account_facts(ADVERTISER)
    assert (facts.currency, facts.timezone) == (None, None)


async def test_no_ids_or_inverted_range_makes_no_request():
    fake = FakeBidManager()
    c = _connector(fake)
    assert await c.fetch_metrics(ADVERTISER, [], D1, D2) == []
    assert await c.fetch_metrics(ADVERTISER, [IO_A], D2, D1) == []
    assert [r for r in fake.requests if r.url.host == BM_HOST] == []
