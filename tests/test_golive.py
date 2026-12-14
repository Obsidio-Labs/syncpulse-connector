"""The go-live checks page (``/checklist/go-live``): read-only, no switch."""

from __future__ import annotations

import re
from dataclasses import dataclass

import pytest

from agent.engine.clock import ts
from tests import test_ui_server as _ui_server
from tests.fake_feed import CREF
from tests.test_ui_server import META_ACCT, SECRETS, Ui, _plan, _token
from tests.ui_support import AuthProbe

env = _ui_server.env
ui = _ui_server.ui
ready = _ui_server.ready


def _items(html: str) -> dict[str, str]:
    return {key: status for status, key in
            re.findall(r'<li class="ck ck-(\w+)" data-item="([^"]+)"', html)}


def _map_meta(u: Ui) -> str:
    slot = u.slot("meta", "BM", {"access_token": SECRETS["access_token"]})
    r = _plan(u, "meta", slot, META_ACCT, "33333", "44444")
    r = u.client.post(f"/campaigns/{CREF}/apply", data={"token": _token(r.text)})
    assert "Mapping applied" in r.text
    return slot


@dataclass
class _Report:
    can_switch: bool
    granted: tuple[str, ...] = ()


def test_the_page_lists_the_checks_and_has_no_switch(ready: Ui):
    r = ready.client.get("/checklist/go-live")
    assert r.status_code == 200
    html = r.text
    items = _items(html)
    assert items["mode"] == "info" and "Current mode: DRY RUN" in html
    assert "together with Obsidio" in html
    assert "mode.sh --project=&lt;project id&gt; --mode=live" in html
    assert items["feed"] == "done"
    assert items["mapping"] == "todo" and items["windows"] == "todo"
    assert items["restores"] == "done" and items["reachable"] == "done"
    assert "host_os" not in items  # not a Google Cloud VM
    # no switch: the page's only form is the read-only platform checks (besides the nav's
    # sign-out)
    forms = re.findall(r'<form[^>]*action="([^"]+)"', html)
    assert [f for f in forms if f != "/logout"] == ["/checklist/go-live/platforms"]
    assert 'name="dry_run"' not in html and 'name="mode"' not in html
    assert ready.controller.settings.dry_run is True


def test_the_page_is_linked_from_setup_dashboard_and_settings(ready: Ui):
    assert 'href="/checklist/go-live"' in ready.client.get("/checklist").text
    assert 'href="/checklist/go-live"' in ready.client.get("/").text
    assert 'id="settings-golive"' in ready.client.get("/settings").text


def test_a_mapped_campaign_and_its_platform_checks(ready: Ui, monkeypatch):
    slot = _map_meta(ready)
    items = _items(ready.client.get("/checklist/go-live").text)
    assert items["mapping"] == "done" and items[f"map-{CREF}"] == "done"
    assert items["windows"] == "todo"  # no window seen yet with this mapping
    stored_before = ready.controller.read_auth_slot(slot)
    mutations_before = list(ready.world.mutations)

    # the auth probe of the test registry can't read Meta permissions: a warning
    r = ready.client.post("/checklist/go-live/platforms")
    assert r.status_code == 200
    key = f"probe-meta-{slot}-{META_ACCT}"
    assert _items(r.text)[key] == "warn"

    async def read_only(self):
        return _Report(can_switch=False, granted=("ads_read",))

    monkeypatch.setattr(AuthProbe, "token_report", read_only, raising=False)
    r = ready.client.post("/checklist/go-live/platforms")
    assert _items(r.text)[key] == "todo" and "lacks ads_management" in r.text

    async def can_switch(self):
        return _Report(can_switch=True, granted=("ads_read", "ads_management"))

    monkeypatch.setattr(AuthProbe, "token_report", can_switch, raising=False)
    # ads_management alone is not enough: the system user's tasks on the ad account
    asked: list[str] = []

    def tasks(value):
        async def account_tasks(self, account_id):
            asked.append(account_id)
            return value
        return account_tasks

    monkeypatch.setattr(AuthProbe, "account_tasks", tasks(None), raising=False)
    r = ready.client.post("/checklist/go-live/platforms")
    assert _items(r.text)[key] == "warn" and "did not report the system user" in r.text
    monkeypatch.setattr(AuthProbe, "account_tasks", tasks(("ANALYZE", "DRAFT")), raising=False)
    r = ready.client.post("/checklist/go-live/platforms")
    assert _items(r.text)[key] == "todo" and "lacks Manage campaigns" in r.text
    monkeypatch.setattr(AuthProbe, "account_tasks", tasks(("ANALYZE", "ADVERTISE")),
                        raising=False)
    r = ready.client.post("/checklist/go-live/platforms")
    assert _items(r.text)[key] == "done" and "Manage campaigns on the ad account" in r.text
    assert asked == [META_ACCT] * 3

    # read-only: nothing stored, nothing switched; each run is an operator row
    assert ready.controller.read_auth_slot(slot) == stored_before
    assert ready.world.mutations == mutations_before
    ready.controller.flush_activity()
    rows = ready.controller.db.query(
        "SELECT summary FROM activity WHERE event = 'golive_checks_run' ORDER BY id")
    assert [r["summary"] for r in rows] == [
        "go-live platform checks: 0 of 1 passed", "go-live platform checks: 0 of 1 passed",
        "go-live platform checks: 0 of 1 passed", "go-live platform checks: 0 of 1 passed",
        "go-live platform checks: 1 of 1 passed"]


def test_a_rejected_login_fails_its_platform_check(ready: Ui):
    slot = _map_meta(ready)
    ready.controller.save_auth_slot(slot, {"access_token": "bad-token"})
    r = ready.client.post("/checklist/go-live/platforms")
    assert _items(r.text)[f"probe-meta-{slot}-{META_ACCT}"] == "todo"
    assert "Sign-in check failed" in r.text


def test_the_platform_checks_need_the_csrf_token(ready: Ui):
    r = ready.client.post("/checklist/go-live/platforms", data={"csrf_token": "wrong"})
    assert r.status_code == 403


def test_a_failing_restore_blocks_going_live(ready: Ui):
    _map_meta(ready)
    db = ready.controller.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE entity_state SET last_result = 'failed', attempts = 5, "
            "last_error_code = 'PLATFORM_ERROR', desired = 'enabled', updated_at = ? "
            "WHERE entity_id = '44444'", (ts(ready.controller.clock.now()),))
    html = ready.client.get("/checklist/go-live").text
    assert _items(html)["restores"] == "todo" and "44444: PLATFORM_ERROR" in html


@pytest.fixture
def stale_os(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_HOST_OS_IMAGE", "cos-stable-117-18613-164-38")
    monkeypatch.setenv("OBSIDIO_HOST_OS_IMAGE_DATE", "2026-01-01")
    monkeypatch.setenv("OBSIDIO_HOST_OS_CHECKED_DATE", "2026-01-02")


def test_an_old_operating_system_shows_on_the_dashboard_and_the_checks(stale_os, ready: Ui):
    dash = ready.client.get("/api/ui/dashboard").text
    assert 'data-code="HOST_OS_OLD"' in dash and "update.sh --os-only" in dash
    items = _items(ready.client.get("/checklist/go-live").text)
    assert items["host_os"] == "todo"
    settings = ready.client.get("/settings").text
    assert 'id="host-os"' in settings and "cos-stable-117-18613-164-38" in settings


@pytest.fixture
def live(env, monkeypatch):
    monkeypatch.setenv("OBSIDIO_DRY_RUN", "false")


def test_live_mode_says_how_to_go_back_and_the_emergency_stop(live, ready: Ui):
    html = ready.client.get("/checklist/go-live").text
    assert _items(html)["mode"] == "warn" and "Current mode: LIVE" in html
    assert "--mode=dry-run" in html and "waits until every open window has ended" in html
    assert "revoke your feed key" in html and "Never stop the connector" in html
    settings = ready.client.get("/settings").text
    assert 'id="mode-since"' in settings  # recorded at this start
