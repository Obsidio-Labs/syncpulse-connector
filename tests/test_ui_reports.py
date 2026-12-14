"""Report pages and CSV export in the UI: figures shown, page views and exports
logged with no values, CSRF on the export, bad parameters refused."""

from __future__ import annotations

import csv
import html as html_lib
import io
import json
import re
from datetime import UTC, datetime

from agent.metrics import store as mstore
from agent.metrics.normalize import MetricRow
from agent.reports import export as rexport
from tests import test_ui_server as _ui_server
from tests.fake_feed import CREF
from tests.test_ui_consent import _map_meta
from tests.test_ui_server import META_ACCT, Ui

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

PAGE = f"/reports/{CREF}"
EXPORT = f"/reports/{CREF}/export"

#: Distinctive values, so a scan of the activity log can prove none of them leaked.
T_DAY = {"impressions": 987_654, "clicks": 43_219, "cost": "4242.4242",
         "post_engagement": 3_141, "video_thruplay_watched_actions": 27_182}
U_DAY = {"impressions": 876_543, "clicks": 21_987, "cost": "1717.1717",
         "post_engagement": 1_414, "video_thruplay_watched_actions": 16_180}


def _seed(u: Ui) -> None:
    """Map Meta (33333 triggered, 44444 untriggered) and store one day for each entity."""
    _map_meta(u)
    db = u.controller.db
    cipher = mstore.MetricsCipher.from_store(u.controller.store())
    day = "2099-01-02"  # after the mapping day, so not a change day
    with db.transaction() as conn:
        for entity, values in (("33333", T_DAY), ("44444", U_DAY)):
            mstore.upsert_rows(conn, cipher, platform="meta", account_id=META_ACCT,
                               timezone="Europe/Bucharest", currency="EUR",
                               rows=[MetricRow(entity, day, f"Zebra {entity}", "EUR", values)],
                               pull_id=1, now=datetime.now(UTC), account_today="2099-01-03")
        mstore.put_facts(conn, "meta", META_ACCT, currency="EUR",
                         timezone="Europe/Bucharest", now=datetime.now(UTC))


def _activity(u: Ui, **where) -> list[dict]:
    u.controller.flush_activity()
    sql = "SELECT * FROM activity"
    if where:
        sql += " WHERE " + " AND ".join(f"{k} = ?" for k in where)
    return [dict(r) for r in u.controller.db.query(sql + " ORDER BY id", tuple(where.values()))]


def _no_values_in_the_log(u: Ui) -> None:
    rows = _activity(u)
    assert rows
    blob = " ".join(str(v) for r in rows for k, v in r.items() if k not in ("hash", "prev_hash"))
    for values in (T_DAY, U_DAY):
        for v in values.values():
            if len(str(v)) >= 5:
                assert str(v) not in blob, v
    assert "Zebra" not in blob and "4,242" not in blob


def test_reports_nav_and_list(ready: Ui):
    _seed(ready)
    r = ready.client.get("/reports")
    assert r.status_code == 200 and 'href="/reports"' in r.text
    row = re.search(rf'<tr data-campaign="{CREF}" data-platform="meta">.*?</tr>', r.text, re.S)
    assert row, r.text
    # CTR: 43219/987654 = 4.37590 %, 21987/876543 = 2.50839 % → uplift 74.45 %
    t = 43_219 / 987_654
    u = 21_987 / 876_543
    expected = f"+{(t - u) / u * 100:.2f} %"
    assert expected in html_lib.unescape(row.group(0))
    assert [r["event"] for r in _activity(ready, event="reports_viewed")] == ["reports_viewed"]
    _no_values_in_the_log(ready)


def test_report_page_shows_totals_uplift_and_logs_a_page_view(ready: Ui):
    _seed(ready)
    r = ready.client.get(PAGE)
    assert r.status_code == 200
    text = html_lib.unescape(r.text)
    totals = re.search(r'<table id="totals-meta">.*?</table>', r.text, re.S).group(0)
    trig = re.search(r'<tr data-role="triggered">.*?</tr>', totals, re.S).group(0)
    assert "987654" in trig and "4,242.42 EUR" in html_lib.unescape(trig)
    assert '<td data-figure="ctr">4.376</td>' in trig  # 43219/987654×100
    assert '<td data-figure="cpm">4.2955</td>' in trig  # 4242.4242/987654×1000 = 4.29546
    assert "Rate definitions: <strong>exact</strong>" in text
    assert 'id="report-export"' in r.text and 'name="csrf_token"' in r.text
    (view,) = _activity(ready, event="report_viewed")
    assert view["campaign_ref"] == CREF and view["kind"] == "operator"
    assert "all stored days" in view["summary"]
    _no_values_in_the_log(ready)


def test_report_filters_and_bad_parameters(ready: Ui):
    _seed(ready)
    r = ready.client.get(PAGE, params={"from": "2099-01-03", "to": "2099-01-09"})
    assert r.status_code == 200 and "No metrics stored" in r.text
    for bad in ({"from": "02/01/2099"}, {"from": "2099-01-05", "to": "2099-01-01"},
                {"platform": "gam"}, {"from": "20990102"}):
        assert ready.client.get(PAGE, params=bad).status_code == 400, bad
    r = ready.client.get(PAGE, params={"platform": "meta", "from": "2099-01-01"})
    assert r.status_code == 200 and 'id="report-meta"' in r.text
    (view,) = [v for v in _activity(ready, event="report_viewed") if v["platform"] == "meta"]
    assert json.loads(view["detail"])["from"] == "2099-01-01"


def test_unknown_campaign_redirects(ready: Ui):
    r = ready.client.get("/reports/00000000-0000-4000-8000-000000000000")
    assert r.status_code == 303 and r.headers["location"] == "/reports"


def test_export_round_trip_and_export_row_without_values(ready: Ui):
    _seed(ready)
    r = ready.client.post(EXPORT, data={"platform": "meta"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert int(r.headers["x-report-rows"]) == len(rows) and tuple(rows[0]) == rexport.COLUMNS
    total = {x["role"]: x for x in rows if x["section"] == "total"}
    assert total["triggered"]["cost"] == "4242.4242"
    assert total["untriggered"]["impressions"] == "876543"
    (exp,) = _activity(ready, event="report_exported")
    assert exp["campaign_ref"] == CREF and exp["platform"] == "meta"
    assert json.loads(exp["detail"])["rows"] == len(rows)
    _no_values_in_the_log(ready)


def test_export_needs_the_csrf_token(ready: Ui):
    _seed(ready)
    r = ready.client.post(EXPORT, data={"csrf_token": "wrong"})
    assert r.status_code == 403 and "Page expired" in r.text
    assert _activity(ready, event="report_exported") == []
    assert ready.client.post(EXPORT, data={"from": "nope"}).status_code == 400


def test_unmapped_campaign_report_page(ready: Ui):
    r = ready.client.get(PAGE)
    assert r.status_code == 200 and "has no mapping" in r.text
    assert "not mapped" in ready.client.get("/reports").text
