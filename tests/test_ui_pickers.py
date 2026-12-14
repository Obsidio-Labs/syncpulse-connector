"""Mapping pickers in the UI: account dropdown, entity radios, paste fallback,
role / validation / switch-now row states, list errors, the in-memory cache and Refresh.

Most tests use the fake world behind the REAL registry (``tests.ui_support``). The last one
runs the REAL Meta connector over ``httpx.MockTransport`` (a Graph fake with the live test
account's shapes) through pick → plan → apply under DRY_RUN, and proves from the activity
log that only GET requests to graph.facebook.com were made.
"""

from __future__ import annotations

import re

import httpx
import pytest

from agent.config import load_settings
from agent.connectors.meta import GRAPH_BASE, MetaConnector
from agent.connectors.registry import ConnectorRegistry
from agent.runtime import AgentController
from agent.ui.server import create_app
from tests import test_ui_server as _ui_server
from tests.csrf_client import UiClient
from tests.engine_support import err
from tests.fake_feed import CREF, CREF_2
from tests.test_ui_server import ADMIN_PW, META_ACCT, SECRETS, Ui
from tests.ui_support import FAST, FeedThread, wait_until

# The UI fixtures (fake feed on loopback, fake platforms behind the real registry).
env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready

PICK = f"/campaigns/{CREF}/pick/meta"


def _meta_slot(ui: Ui, label: str = "BM") -> str:
    return ui.slot("meta", label, {"access_token": SECRETS["access_token"]})


def _radio(html: str, entity_id: str, role: str) -> str:
    m = re.search(rf'<input type="radio" name="role:{entity_id}" value="{role}"[^>]*>', html)
    assert m, f"no {role} radio for {entity_id}"
    return m.group(0)


def _row(html: str, entity_id: str) -> str:
    m = re.search(rf'<tr data-search="[^"]*" data-entity="{entity_id}".*?</tr>', html, re.S)
    assert m, f"no row for {entity_id}"
    return m.group(0)


def _lists(ui: Ui, op: str) -> int:
    return sum(1 for (_, e, o) in ui.world.calls if e == "list" and o == op)


def _token(html: str) -> str:
    return html.split('name="token" value="', 1)[1].split('"', 1)[0]


def _pick_plan(ui: Ui, slot: str, roles: dict[str, str], **extra: str):
    data = {"platform": "meta", "auth_slot_id": slot, "account_id": META_ACCT,
            "from_picker": "1", **{f"role:{k}": v for k, v in roles.items()}, **extra}
    return ui.client.post(f"/campaigns/{CREF}/plan", data=data)


def test_campaign_card_links_to_the_picker(ready: Ui):
    _meta_slot(ready)
    page = ready.client.get(f"/campaigns/{CREF}").text
    assert f'href="{PICK}"' in page and "Choose Meta campaigns" in page


def test_picker_lists_the_only_account_and_its_campaigns(ready: Ui):
    slot = _meta_slot(ready)
    html = ready.client.get(PICK).text
    assert f'<option value="{slot}" selected' in html
    assert re.search(rf'<option value="{META_ACCT}" selected', html)  # the only account
    assert f"act_{META_ACCT}" in html
    for entity_id in ("33333", "44444", "55555"):
        assert f'data-entity="{entity_id}"' in html
    # The draft is greyed with its reason; only "Not mapped" is offered.
    draft = _row(html, "55555")
    assert 'class="greyed' in draft and "draft: can&#39;t be mapped" in draft
    assert "disabled" in _radio(draft, "55555", "triggered")
    assert "disabled" in _radio(draft, "55555", "untriggered")
    assert "checked" in _radio(draft, "55555", "none")
    # Switch-now hints: an ACTIVE row picked as triggered pauses now; a PAUSED one picked as
    # untriggered enables now (shown by CSS when that radio is checked).
    assert "save-effect-pause" in _row(html, "44444") and "st-active" in _row(html, "44444")
    assert "save-effect-enable" in _row(html, "33333") and "st-paused" in _row(html, "33333")
    assert "Paste IDs" in html and 'data-filter-table="pick-table"' in html
    assert "3 campaigns, 2 can be mapped" in html
    # A slot change clears the account fields (app.js); the only account is chosen again.
    html = ready.client.get(f"{PICK}?slot={slot}&account=&account_other=").text
    assert re.search(rf'<option value="{META_ACCT}" selected', html)
    assert 'data-entity="33333"' in html


def test_picked_rows_are_planned_validated_and_applied(ready: Ui):
    slot = _meta_slot(ready)
    ready.client.get(PICK)
    before = len(ready.world.calls)
    r = _pick_plan(ready, slot, {"33333": "triggered", "44444": "untriggered",
                                 "55555": "none"})
    assert "What happens when you confirm" in r.text, r.text
    assert "PAUSE: meta 101000000000001/33333 (Meta trig), add as triggered" in r.text
    assert "ENABLE: meta 101000000000001/44444 (Meta untrig), add as untriggered" in r.text
    assert f'href="{PICK}?slot={slot}&amp;account={META_ACCT}" id="back-link"' in r.text
    # Check and preview still read every picked entity, nothing else.
    assert {op for _, _, op in ready.world.calls[before:]} == {"get_state"}
    r = ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    assert "Mapping applied" in r.text
    assert ready.world.mutations == []  # DRY_RUN
    html = ready.client.get(PICK).text
    assert "checked" in _radio(html, "33333", "triggered")
    assert "checked" in _radio(html, "44444", "untriggered")
    # Already saved in its role: no "switches it now" hint for that role any more.
    assert "save-effect-enable" not in _row(html, "44444") and "save-effect-pause" not in _row(html, "33333")
    names = {r["entity_id"]: r["entity_name"] for r in ready.controller.db.query(
        "SELECT entity_id, entity_name FROM mapping_entities")}
    assert names == {"33333": "Meta trig", "44444": "Meta untrig"}


def test_picking_a_draft_by_hand_is_still_refused_by_validation(ready: Ui):
    slot = _meta_slot(ready)
    r = _pick_plan(ready, slot, {"55555": "triggered"})
    assert "can't be saved" in r.text and "55555: not_switchable" in r.text
    assert 'name="token"' not in r.text


def test_paste_ids_join_the_selection_and_a_conflict_is_refused(ready: Ui):
    slot = _meta_slot(ready)
    r = _pick_plan(ready, slot, {"33333": "triggered"}, untriggered="44444")
    assert "What happens when you confirm" in r.text
    assert "add as untriggered" in r.text and "add as triggered" in r.text
    r = _pick_plan(ready, slot, {"33333": "triggered"}, untriggered="33333")
    assert "in both lists: 33333" in r.text and 'name="token"' not in r.text
    # A pasted id that repeats a picked one is the same selection, not a duplicate.
    r = _pick_plan(ready, slot, {"33333": "triggered"}, triggered="33333, 33333")
    assert "What happens when you confirm" in r.text
    assert r.text.count("add as triggered") == 1


def test_other_role_in_another_campaign_is_greyed_with_its_name(ready: Ui):
    slot = _meta_slot(ready)
    rt = ready.controller._rt

    async def map_other():
        plan = await rt.mapping.plan_save(CREF_2, "meta", auth_slot_id=slot,
                                          account_id=META_ACCT, triggered=[],
                                          untriggered=["44444"])
        assert plan.ok, plan.errors
        await rt.mapping.apply(plan, confirmed=True)
    ready.client.portal.call(map_other)
    html = ready.client.get(PICK).text
    row = _row(html, "44444")
    assert f"untriggered in {CREF_2}" in row  # not in the catalogue: shown by ref
    assert "disabled" in _radio(row, "44444", "triggered")
    assert "disabled" not in _radio(row, "44444", "untriggered")
    # The same role across campaigns stays allowed.
    r = _pick_plan(ready, slot, {"44444": "untriggered"})
    assert "What happens when you confirm" in r.text
    r = _pick_plan(ready, slot, {"44444": "triggered"})
    assert "can&#39;t have both roles" in r.text


def test_list_errors_show_their_cause_and_are_not_cached(ready: Ui):
    _meta_slot(ready)
    ready.world.fail("meta", "list", "list_accounts",
                     err("CREDENTIALS_EXPIRED", "Error validating access token"))
    html = ready.client.get(PICK).text
    assert "Could not list the accounts: CREDENTIALS_EXPIRED: Error validating access token" \
        in html
    assert 'name="account_other"' in html and "<details class=\"small\" open>" in html
    # The failure left nothing behind: the next visit reads again and works.
    ready.world.fail("meta", "list", "list_entities", err("RATE_LIMITED", "(#17) limit"))
    html = ready.client.get(PICK).text
    assert "Could not list the accounts" not in html and _lists(ready, "list_accounts") == 2
    assert "Could not list the campaigns: RATE_LIMITED: (#17) limit" in html
    assert 'id="paste-ids" open' in html
    html = ready.client.get(PICK).text
    assert "Could not list the campaigns" not in html and 'data-entity="33333"' in html
    assert _lists(ready, "list_entities") == 2


def test_typed_account_and_empty_lists(ready: Ui):
    ready.slot("tiktok", "TT", {"access_token": "tt-token-value"})
    html = ready.client.get(f"/campaigns/{CREF}/pick/tiktok").text
    assert "This auth slot sees no accounts." in html
    assert 'name="account_other"' in html
    assert 'id="no-account"' in html and 'id="pick-entities"' not in html
    assert "Assign assets" not in html  # the system-user hint is for Meta only
    html = ready.client.get(f"/campaigns/{CREF}/pick/tiktok?account_other=7000000000000009506"
                            ).text
    assert "Choose campaigns in 7000000000000009506" in html
    assert "This account has no active or paused campaigns." in html
    assert 'id="paste-ids" open' in html


def test_lists_are_cached_until_refresh_and_slot_edits(ready: Ui):
    slot = _meta_slot(ready)
    ready.client.get(PICK)
    ready.client.get(PICK)
    assert (_lists(ready, "list_accounts"), _lists(ready, "list_entities")) == (1, 1)
    assert "kept for a few minutes" in ready.client.get(PICK).text

    r = ready.client.post(f"{PICK}/refresh", data={"slot": slot, "account": META_ACCT})
    assert r.status_code == 303
    assert r.headers["location"] == f"{PICK}?slot={slot}&account={META_ACCT}"
    ready.client.get(r.headers["location"])
    assert (_lists(ready, "list_accounts"), _lists(ready, "list_entities")) == (2, 2)
    ready.controller.flush_activity()
    rows = ready.controller.db.query(
        "SELECT summary, actor FROM activity WHERE event = 'picker_refreshed'")
    assert len(rows) == 1 and rows[0]["actor"] == "operator"

    # Saving the slot drops its lists too.
    ready.client.post(f"/auth/{slot}", data={"access_token": ""})
    ready.client.get(PICK)
    assert _lists(ready, "list_accounts") == 3


def test_refresh_needs_the_csrf_token(ready: Ui):
    slot = _meta_slot(ready)
    r = ready.client.post(f"{PICK}/refresh", data={"slot": slot, "csrf_token": "wrong"})
    assert r.status_code == 403


def test_account_change_warns_that_it_replaces_the_mapping(ready: Ui):
    slot = _meta_slot(ready)
    r = _pick_plan(ready, slot, {"33333": "triggered"})
    ready.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    html = ready.client.get(f"{PICK}?account_other=999000111").text
    assert "replaces it" in html and "act_101000000000001" in html


def test_unknown_platform_or_slot_falls_back_safely(ready: Ui):
    assert ready.client.get(f"/campaigns/{CREF}/pick/gam").status_code == 303
    html = ready.client.get(f"{PICK}").text
    assert "No Meta auth slot yet" in html
    slot = _meta_slot(ready)
    html = ready.client.get(f"{PICK}?slot=doesnotexist").text
    assert f'<option value="{slot}" selected' in html


def test_picker_pages_never_show_a_secret(ready: Ui):
    slot = _meta_slot(ready)
    for path in (PICK, f"{PICK}?slot={slot}&account={META_ACCT}"):
        html = ready.client.get(path).text
        for secret in SECRETS.values():
            assert secret not in html


# --- the real Meta connector, end to end (mock transport, no socket) ----------------------

TEST_ACCT = "2200000000000334"
T_ID, U_ID = "120299990000000658", "120299990000000770"


class LiveShapedGraph:
    """Graph v23.0 as a real test account answers it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.campaigns = {
            T_ID: {"id": T_ID, "name": "SYNC TEST T", "status": "PAUSED",
                   "objective": "OUTCOME_AWARENESS", "account_id": TEST_ACCT},
            U_ID: {"id": U_ID, "name": "SYNC TEST U", "status": "PAUSED",
                   "objective": "OUTCOME_AWARENESS", "account_id": TEST_ACCT},
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method != "GET":
            return httpx.Response(500, json={"error": {"message": "no writes in this test"}})
        path = request.url.path
        if path == "/v23.0/me/adaccounts":
            return httpx.Response(200, json={"data": [
                {"account_id": TEST_ACCT, "name": "Obsidio Labs", "currency": "EUR",
                 "account_status": 1, "id": f"act_{TEST_ACCT}"}],
                "paging": {"cursors": {"before": "a", "after": "b"}}})
        if path == f"/v23.0/act_{TEST_ACCT}/campaigns":
            return httpx.Response(200, json={
                "data": [{k: c[k] for k in ("id", "name", "status", "objective")}
                         for c in self.campaigns.values()],
                "paging": {"cursors": {"before": "a", "after": "b"}}})
        entity = path.rsplit("/", 1)[-1]
        if entity in self.campaigns:
            fields = request.url.params.get("fields", "").split(",")
            body = {k: v for k, v in self.campaigns[entity].items() if k in fields or k == "id"}
            return httpx.Response(200, json=body)
        return httpx.Response(400, json={"error": {
            "message": "Unsupported get request.", "type": "GraphMethodException",
            "code": 100, "error_subcode": 33, "fbtrace_id": "x"}})


@pytest.fixture
def live_shaped(env, monkeypatch):
    graph = LiveShapedGraph()

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=GRAPH_BASE,
                                 transport=httpx.MockTransport(graph.handler))

    def factory(store, dry_run: bool) -> ConnectorRegistry:
        return ConnectorRegistry(
            store=store, dry_run=dry_run,
            factories={"meta": lambda creds: MetaConnector(
                access_token=creds["access_token"], ad_account_id=creds["ad_account_id"],
                dry_run=dry_run, client=client())},
            auth_factories={"meta": lambda auth: MetaConnector(
                access_token=auth["access_token"], ad_account_id="", dry_run=dry_run,
                client=client())},
        )

    with FeedThread() as feed:
        monkeypatch.setenv("OBSIDIO_FEED_URL", feed.url)
        controller = AgentController(load_settings(strict=False), registry_factory=factory,
                                     feed_timings=FAST)
        with UiClient(create_app(controller), follow_redirects=False) as c:
            c.post("/setup", data={"password": ADMIN_PW, "confirm": ADMIN_PW})
            assert c.post("/wizard/step1", data={"api_key": feed_key()}).status_code == 200
            wait_until(lambda: any(x["campaign_ref"] == CREF for x in controller.campaigns()),
                       what="catalogue")
            try:
                yield c, controller, graph
            finally:
                c.portal.call(controller.stop_runtime)


def feed_key() -> str:
    from tests.fake_feed import KEY
    return KEY


def test_real_meta_connector_pick_plan_apply_makes_only_get_calls(live_shaped):
    client, controller, graph = live_shaped
    assert controller.settings.dry_run
    r = client.post("/auth/new", data={"platform": "meta", "label": "Test BM"})
    slot = r.headers["location"].rsplit("/", 1)[1]
    client.post(f"/auth/{slot}", data={"access_token": SECRETS["access_token"]})

    html = client.get(PICK).text
    assert re.search(rf'<option value="{TEST_ACCT}" selected', html)
    assert f"Obsidio Labs · act_{TEST_ACCT} · EUR · ACTIVE" in html
    assert "SYNC TEST T" in html and "SYNC TEST U" in html
    assert html.count(">PAUSED</span>") == 2

    r = client.post(f"/campaigns/{CREF}/plan", data={
        "platform": "meta", "auth_slot_id": slot, "account_id": TEST_ACCT, "from_picker": "1",
        f"role:{T_ID}": "triggered", f"role:{U_ID}": "untriggered"})
    assert f"PAUSE: meta {TEST_ACCT}/{T_ID} (SYNC TEST T), add as triggered" in r.text
    assert f"ENABLE: meta {TEST_ACCT}/{U_ID} (SYNC TEST U), add as untriggered" in r.text
    r = client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    assert "Mapping applied" in r.text

    def baseline_done() -> bool:
        rows = controller.db.query(
            "SELECT last_result FROM entity_state WHERE platform = 'meta'")
        return len(rows) == 2 and all(row["last_result"] for row in rows)
    wait_until(baseline_done, what="baseline applied")

    assert graph.requests, "no Graph request at all"
    assert {(r.method, r.url.host) for r in graph.requests} == {("GET", "graph.facebook.com")}
    controller.flush_activity()
    calls = controller.db.query("SELECT http_method, http_host, http_path, mutating, detail "
                                "FROM activity WHERE kind = 'call'")
    assert len(calls) == len(graph.requests)
    assert {(c["http_method"], c["http_host"], c["mutating"]) for c in calls} == {
        ("GET", "graph.facebook.com", 0)}
    paths = {c["http_path"] for c in calls}
    assert "/v23.0/me/adaccounts" in paths and "/v23.0/act_{id}/campaigns" in paths
    assert sum('"mapping picker"' in c["detail"] for c in calls) == 2
    assert all("?" not in c["http_path"] for c in calls)


def test_meta_with_no_assigned_account_explains_the_system_user_assignment(ready: Ui):
    # Seen live: a valid token whose system user had no ad account assigned got an
    # empty /me/adaccounts; the page now says why and what to do.
    ready.world.status = {k: v for k, v in ready.world.status.items() if k[0] != "meta"}
    _meta_slot(ready)
    html = ready.client.get(PICK).text
    assert "This auth slot sees no accounts." in html and "Assign assets" in html
    assert "Manage campaigns" in html and "view access" not in html
    assert 'id="no-account"' in html
