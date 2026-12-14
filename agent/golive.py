"""The go-live checks: ``/checklist/go-live``.

What should be true before going live together with Obsidio. **There is no switch here**:
the mode is a deployment setting. On Google Cloud it is changed with
``deploy/gcp/mode.sh`` from Cloud Shell, during the go-live call with Obsidio.

Two parts:

- :func:`local_checks`: read from local state only (no platform or feed call): the mode, the
  feed link, the mapping per campaign and platform, entities that can't be reached, failing
  restores, DRY RUN windows seen per mapping, and the VM's operating-system age.
- :func:`platform_checks`: run only when the operator presses the button (a POST). For each
  mapped (platform, auth slot, account) it makes READ-ONLY calls, as Test connection does:
  the auth check, the account check, and whether the login may switch (Meta
  ``ads_management``; the Google scopes granted at sign-in; TikTok can't tell). Nothing is
  stored or cached; every call is in the activity log as usual.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from agent.activity.calls import call_scope
from agent.checklist import PLATFORM_LABELS, Item
from agent.connectors.base import ConnectorError
from agent.connectors.meta import can_switch_tasks
from agent.engine.state import failing_restores
from agent.host_os import MAX_AGE_DAYS
from agent.oauth.google import ADWORDS_SCOPE, DV360_SCOPE

if TYPE_CHECKING:
    from agent.runtime import AgentController

#: Feed alerts that block going live (the feed must be healthy first).
BLOCKING_FEED_ALERTS = ("FEED_UNREACHABLE", "NO_FEED_HEARTBEAT", "CLOCK_SKEW", "KEY_IN_USE")
UNREACHABLE_CODES = ("MISCONFIGURED", "AWAITING_REGISTRATION")
SWITCH_SCOPE = {"google_ads": ADWORDS_SCOPE, "dv360": DV360_SCOPE}

GO_LIVE_COMMAND = "./deploy/gcp/mode.sh --project=<project id> --mode=live"
BACK_COMMAND = "./deploy/gcp/mode.sh --project=<project id> --mode=dry-run"


@dataclass(frozen=True)
class Target:
    """One mapped (platform, auth slot, account) and the campaigns that use it."""

    platform: str
    slot_id: str
    account_id: str
    campaigns: tuple[str, ...]


def mode_item(controller: AgentController) -> Item:
    since = controller.mode_since()
    when = f" since {since}" if since else ""
    if controller.settings.dry_run:
        return Item(
            "mode", f"Current mode: DRY RUN{when}", "info",
            "The connector simulates: it decides what it would do and switches nothing. "
            "Going live is done together with Obsidio, during the go-live call: in Cloud "
            f"Shell, from the connector's folder, {GO_LIVE_COMMAND}. It asks you to type "
            "the project id and the word LIVE, waits until no window is open, restarts the "
            "connector and checks it. This page has no switch, and the feed can never change "
            "the mode.", "/settings", "Settings")
    return Item(
        "mode", f"Current mode: LIVE{when}", "warn",
        "The connector switches the mapped campaigns for real at every window. To go back to "
        f"DRY RUN: {BACK_COMMAND} in Cloud Shell. It always waits until every open window has "
        "ended, so each restore happens for real. To stop new windows at once (an emergency), "
        "remove the campaign's mapping on its page, or ask Obsidio to revoke your feed key: "
        "open windows still end and restore for real. Never stop the connector for that.",
        "/settings", "Settings")


def mapped_targets(controller: AgentController) -> list[Target]:
    rt_db = controller.db
    if rt_db is None:
        return []
    rows = rt_db.query(
        "SELECT campaign_ref, platform, auth_slot_id, account_id FROM mapping_bindings "
        "ORDER BY platform, auth_slot_id, account_id, campaign_ref")
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for r in rows:
        key = (r["platform"], r["auth_slot_id"], str(r["account_id"]).strip())
        grouped.setdefault(key, []).append(r["campaign_ref"])
    return [Target(p, s, a, tuple(c)) for (p, s, a), c in grouped.items()]


def _feed_item(controller: AgentController, alerts: list[dict[str, Any]]) -> Item:
    feed = controller.feed_state()
    blocking = [a for a in alerts if a.get("code") in BLOCKING_FEED_ALERTS
                or str(a.get("code", "")).startswith("FEED_FATAL")]
    if blocking:
        return Item("feed", "The feed is connected and healthy", "todo",
                    "; ".join(f"{a['code']}: {a['message']}" for a in blocking), "/",
                    "Dashboard")
    if feed["kind"] == "ok":
        return Item("feed", "The feed is connected and healthy", "done",
                    f"{feed['label']}. {feed['detail']}".strip(), "/", "Dashboard")
    status = "warn" if feed["kind"] == "warn" else "todo"
    return Item("feed", "The feed is connected and healthy", status,
                f"{feed['label']}. {feed.get('detail') or ''}".strip(), "/", "Dashboard")


def _mapping_item(controller: AgentController) -> Item:
    campaigns = [c for c in controller.campaigns() if c.get("registered")]
    if not campaigns:
        return Item("mapping", "Every campaign mapped, on every platform it uses", "todo",
                    "No SyncPulse campaign is registered for you yet.", "/campaigns",
                    "Campaigns")
    sub: list[Item] = []
    for c in campaigns:
        ref = c["campaign_ref"]
        link = f"/campaigns/{quote(ref, safe='')}"
        name = c.get("campaign_name") or ref
        full = controller.campaign(ref) or {}
        bindings = full.get("bindings") or {}
        if not bindings:
            sub.append(Item(f"map-{ref}", name, "todo",
                            "Not mapped: nothing switches during its windows.", link, "Map it"))
            continue
        problems = []
        parts = []
        for platform, b in sorted(bindings.items()):
            label = PLATFORM_LABELS.get(platform, platform)
            slot = b.get("slot")
            if slot is None:
                problems.append(f"{label}: its auth slot no longer exists")
            elif not slot.get("ready"):
                problems.append(f"{label}: auth slot {slot.get('label') or slot['slot_id']} "
                                "is not ready")
            if not b.get("triggered") and not b.get("untriggered"):
                problems.append(f"{label}: no campaign chosen")
            parts.append(f"{label} ({len(b.get('triggered') or [])} triggered, "
                         f"{len(b.get('untriggered') or [])} untriggered)")
        if problems:
            sub.append(Item(f"map-{ref}", name, "todo", "; ".join(problems) + ".", link,
                            "Open"))
        else:
            sub.append(Item(f"map-{ref}", name, "done", "Mapped on " + ", ".join(parts) + ".",
                            link, "Open"))
    done = sum(1 for i in sub if i.status == "done")
    return Item("mapping", "Every campaign mapped, on every platform it uses",
                "done" if done == len(sub) else "todo", f"{done} of {len(sub)} complete.",
                "/campaigns", "Campaigns", sub)


def _windows_item(controller: AgentController) -> Item:
    db = controller.db
    rows = db.query(
        "SELECT b.campaign_ref, b.platform, COUNT(DISTINCT we.window_id) AS n "
        "FROM mapping_bindings b LEFT JOIN windows w ON w.campaign_ref = b.campaign_ref "
        "LEFT JOIN window_entities we ON we.window_id = w.window_id "
        "AND we.platform = b.platform GROUP BY b.campaign_ref, b.platform "
        "ORDER BY b.campaign_ref, b.platform") if db is not None else []
    if not rows:
        return Item("windows", "At least one DRY RUN window seen per mapping", "todo",
                    "Nothing is mapped yet.", "/campaigns", "Campaigns")
    sub = []
    for r in rows:
        name = controller._campaign_name(r["campaign_ref"]) or r["campaign_ref"]
        label = PLATFORM_LABELS.get(r["platform"], r["platform"])
        n = r["n"]
        sub.append(Item(f"win-{r['campaign_ref']}-{r['platform']}", f"{name}: {label}",
                        "done" if n else "todo",
                        f"{n} window(s) with this mapping. Check on the dashboard and in the "
                        "activity log that the right campaigns would have switched."
                        if n else "No window with this mapping yet: wait for one and check "
                        "it.", "/activity", "Activity log"))
    done = sum(1 for i in sub if i.status == "done")
    return Item("windows", "At least one DRY RUN window seen per mapping",
                "done" if done == len(sub) else "todo",
                f"{done} of {len(sub)} have had a window. Reviewing them together with "
                "Obsidio is part of the go-live call.", "/monitor", "Live Monitor", sub)


def _unreachable_item(controller: AgentController) -> Item:
    db = controller.db
    rows = db.query(
        "SELECT platform, account_id, entity_id, last_error_code FROM entity_state "
        "WHERE role IS NOT NULL AND last_error_code IN (?, ?) "
        "ORDER BY platform, account_id, entity_id", UNREACHABLE_CODES) if db is not None else []
    if not rows:
        return Item("reachable", "Every mapped campaign can be reached", "done",
                    "No mapped entity is waiting for a missing or wrong auth slot.", "/",
                    "Dashboard")
    shown = ", ".join(f"{PLATFORM_LABELS.get(r['platform'], r['platform'])} "
                      f"{r['entity_id']} ({r['last_error_code']})" for r in rows[:10])
    more = f" and {len(rows) - 10} more" if len(rows) > 10 else ""
    return Item("reachable", "Every mapped campaign can be reached", "todo",
                f"{shown}{more}.", "/auth", "Platform auth")


def _restores_item(controller: AgentController) -> Item:
    db = controller.db
    failing = failing_restores(db) if db is not None else []
    if not failing:
        return Item("restores", "No failing restore (RESTORE_FAILING)", "done",
                    "Every campaign that should be back in its normal state is.", "/",
                    "Dashboard")
    shown = ", ".join(f"{PLATFORM_LABELS.get(r['platform'], r['platform'])} "
                      f"{r['entity_id']}: {r['last_error_code']}" for r in failing[:10])
    return Item("restores", "No failing restore (RESTORE_FAILING)", "todo",
                f"{len(failing)} restore(s) keep failing ({shown}). Fix them first.", "/",
                "Dashboard")


def _os_item(controller: AgentController) -> Item | None:
    info = controller.host_os()
    if not info.known:
        return None
    image = info.image or "unknown image"
    if info.days_since_check is None:
        return Item("host_os", "The connector's operating system is up to date", "warn",
                    f"Boot image {image}; the date of the last update is not known. Run "
                    "update.sh --os-only from Cloud Shell.", "", "")
    if info.stale:
        return Item("host_os", "The connector's operating system is up to date", "todo",
                    f"Boot image {image}, last updated or checked {info.days_since_check} days "
                    f"ago (more than {MAX_AGE_DAYS}). Run update.sh --os-only from Cloud "
                    "Shell.", "", "")
    return Item("host_os", "The connector's operating system is up to date", "done",
                f"Boot image {image}, last updated or checked {info.days_since_check} day(s) "
                "ago.", "", "")


def local_checks(controller: AgentController) -> list[Item]:
    """The checks from local state only (no platform or feed call)."""
    items = [mode_item(controller)]
    if not controller.runtime_running():
        items.append(Item("runtime", "The connector is running", "todo",
                          "Finish the setup first (the Setup page).", "/checklist", "Setup"))
        return items
    snap = controller.dashboard_snapshot()
    items.append(_feed_item(controller, snap.get("alerts") or []))
    items.append(_mapping_item(controller))
    items.append(_unreachable_item(controller))
    items.append(_restores_item(controller))
    items.append(_windows_item(controller))
    os_item = _os_item(controller)
    if os_item is not None:
        items.append(os_item)
    items.append(Item("platform", "Every mapped login can switch, not only read", "info",
                      "Press “Run the platform checks” below. It signs in to each mapped "
                      "account with read-only calls (nothing is changed or stored).", "", ""))
    return items


async def _probe(controller: AgentController, target: Target) -> Item:
    platform = target.platform
    label = PLATFORM_LABELS.get(platform, platform)
    names = ", ".join(controller._campaign_name(c) or c for c in target.campaigns)
    title = f"{label}, account {target.account_id}"
    link = f"/auth/{quote(target.slot_id, safe='')}/check"

    def item(status: str, detail: str) -> Item:
        return Item(f"probe-{platform}-{target.slot_id}-{target.account_id}", title, status,
                    f"{detail} (used by: {names})", link, "Check access")

    connector, reason = controller.transient_auth_connector(target.slot_id)
    if connector is None:
        return item("todo", f"Login not usable: {reason}.")
    slot = controller.resolve_auth_slot(target.slot_id) or {}
    with call_scope(controller.activity, actor="operator", purpose="go-live checks",
                    platform=platform):
        try:
            health = await connector.auth_healthcheck()
        except Exception as exc:  # noqa: BLE001 - shown, never raised into the page
            return item("todo", f"Sign-in check failed: {type(exc).__name__}.")
        if not health.ok:
            code = f"{health.code.value}: " if health.code is not None else ""
            return item("todo", f"Sign-in check failed: {code}{health.detail}.")
        registry = controller.registry()
        try:
            auth = {k: v for k, v in controller.read_auth_slot(target.slot_id).items()
                    if k not in ("platform", "label")}
            account_conn = registry.build_transient_for_account(platform, auth,
                                                                target.account_id)
            account = await account_conn.check_account()
        except (ValueError, ConnectorError) as exc:
            return item("todo", f"The account can't be reached: {exc}.")
        except Exception as exc:  # noqa: BLE001
            return item("todo", f"The account check failed: {type(exc).__name__}.")
        if not account.ok:
            return item("todo", f"The account can't be reached: {account.detail}.")
        if platform == "meta":
            if not hasattr(connector, "token_report"):
                return item("warn", "Signed in and account reachable; the token's permissions "
                                    "could not be read here: check access on the slot.")
            try:
                report = await connector.token_report()
            except ConnectorError as exc:
                return item("todo", f"Could not read the token's permissions: {exc.message}.")
            if not report.can_switch:
                return item("todo", "The token can read but not switch: it lacks "
                                    "ads_management. Give the system user that permission "
                                    "and paste a new token.")
            if not hasattr(connector, "account_tasks"):
                return item("warn", "Signed in, account reachable, ads_management granted; "
                                    "the system user's tasks on the ad account could not be "
                                    "read here.")
            try:
                tasks = await connector.account_tasks(target.account_id)
            except ConnectorError as exc:
                return item("todo", f"Could not read the system user's tasks on the ad "
                                    f"account: {exc.message}.")
            switch = can_switch_tasks(tasks)
            if switch is None:
                return item("warn", "Signed in, account reachable, ads_management granted. "
                                    "Meta did not report the system user's tasks on this ad "
                                    "account: check in Business settings that it has Manage "
                                    "campaigns on it.")
            if not switch:
                return item("todo", "The system user lacks Manage campaigns on this ad "
                                    "account, so Meta will refuse every switch. In Business "
                                    "settings > Users > System users > Assign assets, give it "
                                    "Manage campaigns on the ad account.")
            return item("done", "Signed in, account reachable, ads_management granted, "
                                "Manage campaigns on the ad account.")
    if platform in SWITCH_SCOPE:
        scopes = slot.get("oauth_scopes") or []
        if not scopes:
            return item("warn", "Signed in and account reachable. The granted scopes are not "
                                "recorded (the login was not made with “Sign in with "
                                "Google” here): sign in again on the slot to confirm it may "
                                "switch.")
        if SWITCH_SCOPE[platform] not in scopes:
            return item("todo", "Signed in, but the switching scope was not granted. Sign in "
                                "again and allow every permission asked.")
        return item("done", "Signed in, account reachable, switching scope granted.")
    if platform == "tiktok":
        return item("warn", "Signed in and account reachable. TikTok does not report write "
                            "permission: check in your TikTok developer app that campaign "
                            "management is allowed.")
    return item("done", "Signed in and account reachable.")


async def platform_checks(controller: AgentController) -> list[Item]:
    """Read-only platform probes for every mapped login and account (on the button)."""
    out = [await _probe(controller, t) for t in mapped_targets(controller)]
    ok = sum(1 for i in out if i.status == "done")
    controller.audit(
        "golive_checks_run", f"go-live platform checks: {ok} of {len(out)} passed",
        category="operator", result="ok" if ok == len(out) else "failed",
        detail={"targets": len(out), "passed": ok,
                "warned": sum(1 for i in out if i.status == "warn")})
    return out


__all__ = ["BACK_COMMAND", "GO_LIVE_COMMAND", "Target", "local_checks", "mapped_targets",
           "mode_item", "platform_checks"]
