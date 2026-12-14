"""The setup checklist: what is done, what is next, each with a link.

Read-only, from local state only (no platform or feed call): the admin password, the feed
key and the feed state, the auth slots per platform in use, the mapping of every catalogue
campaign, and the DRY_RUN status (explained, never switched here).

Item ``status``: ``done``, ``todo`` (the next thing to do), ``warn`` (works, but read the
note) or ``info``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from agent.runtime import AgentController

PLATFORM_LABELS = {"google_ads": "Google Ads", "meta": "Meta", "dv360": "DV360",
                   "tiktok": "TikTok"}

#: The Google Ads API-access lead time (shown wherever a Google Ads slot is set up). The name is
#: historical; the text describes the per-project access model.
DEVELOPER_TOKEN_WARNING = (
    "Google Ads API access belongs to the Google Cloud project that owns your OAuth client; "
    "no developer token is needed any more (Google retired them on 9 September 2026). "
    "Enabling the Google Ads API gives the project Test access, which works with Google "
    "Ads test accounts only. For your real accounts, apply for Explorer access on the "
    "project's Google Ads API Overview page (Upgrade access level). Google usually approves "
    "it within minutes, but apply before you plan to go live."
)


@dataclass
class Item:
    key: str
    title: str
    status: str
    detail: str = ""
    link: str = ""
    link_text: str = ""
    sub: list[Item] = field(default_factory=list)


def _slot_link(slot_id: str) -> str:
    return f"/auth/{slot_id}"


def build_checklist(controller: AgentController) -> list[Item]:
    settings = controller.settings
    items: list[Item] = [Item("admin", "Admin password set", "done",
                              "You are signed in with it.", "/settings", "Settings")]

    # --- feed key -----------------------------------------------------------------------
    key_source = controller.api_key_source()
    feed = controller.feed_state()
    if not controller.effective_api_key():
        items.append(Item("feed", "Feed key saved", "todo",
                          "Paste the obs_feed_ key Obsidio gave you.", "/wizard",
                          "Open the setup wizard"))
    elif feed["kind"] == "error":
        items.append(Item("feed", "Feed key saved", "todo",
                          f"Saved ({key_source}), but the feed is not working: "
                          f"{feed['detail'] or feed['label']}", "/", "Dashboard"))
    else:
        status = "done" if feed["kind"] == "ok" else "warn"
        items.append(Item("feed", "Feed key saved", status,
                          f"Saved ({key_source}). Feed: {feed['label']}.", "/", "Dashboard"))

    # --- auth slots, per platform in use --------------------------------------------------
    slots = controller.auth_slots()
    campaigns = controller.campaigns()
    bound_platforms = {p for c in campaigns for p in c.get("platforms", [])}
    used = [p for p in PLATFORM_LABELS
            if p in bound_platforms or any(s["platform"] == p for s in slots)]
    if not used:
        items.append(Item("auth", "At least one auth slot per platform you use", "todo",
                          "No auth slot yet. Create one for each ad platform login.",
                          "/auth", "Platform auth"))
    else:
        sub: list[Item] = []
        for platform in used:
            mine = [s for s in slots if s["platform"] == platform]
            ready = [s for s in mine if s["ready"]]
            label = PLATFORM_LABELS[platform]
            if ready:
                names = ", ".join(s["label"] or s["slot_id"] for s in ready)
                sub.append(Item(f"auth-{platform}", label, "done", f"Ready: {names}.",
                                _slot_link(ready[0]["slot_id"]), "Open"))
            elif mine:
                first = mine[0]
                verb = ("sign in" if platform in ("google_ads", "dv360") else
                        "authorise it" if platform == "tiktok" else "fill it")
                sub.append(Item(f"auth-{platform}", label, "todo",
                                f"Slot {first['label'] or first['slot_id']} is not ready: "
                                f"{verb}.", _slot_link(first["slot_id"]), "Open the slot"))
            else:
                sub.append(Item(f"auth-{platform}", label, "todo",
                                "A campaign is mapped to this platform but no auth slot "
                                "exists for it.", "/auth", "Create one"))
            if platform == "google_ads":
                sub[-1].detail += " " + DEVELOPER_TOKEN_WARNING
        status = "done" if all(i.status == "done" for i in sub) else "todo"
        items.append(Item("auth", "At least one auth slot per platform you use", status,
                          "", "/auth", "Platform auth", sub))

    # --- campaigns mapped ---------------------------------------------------------------
    registered = [c for c in campaigns if c.get("registered")]
    if not controller.runtime_running():
        items.append(Item("mapping", "Every campaign mapped", "todo",
                          "The connector is not running yet: finish the feed key step.",
                          "/", "Dashboard"))
    elif not registered:
        items.append(Item("mapping", "Every campaign mapped", "warn",
                          "No SyncPulse campaign is registered for you yet. The list arrives "
                          "from the feed; ask Obsidio if you expected one.", "/campaigns",
                          "Campaigns"))
    else:
        sub = []
        for c in registered:
            link = f"/campaigns/{quote(c['campaign_ref'], safe='')}"
            name = c.get("campaign_name") or c["campaign_ref"]
            platforms = c.get("platforms") or []
            if platforms:
                shown = ", ".join(PLATFORM_LABELS.get(p, p) for p in platforms)
                sub.append(Item(f"map-{c['campaign_ref']}", name, "done",
                                f"Mapped on {shown}.", link, "Open"))
            else:
                sub.append(Item(f"map-{c['campaign_ref']}", name, "todo",
                                "Not mapped: no platform switches during its windows.", link,
                                "Map it"))
        done = sum(1 for i in sub if i.status == "done")
        items.append(Item("mapping", "Every campaign mapped",
                          "done" if done == len(sub) else "todo",
                          f"{done} of {len(sub)} mapped.", "/campaigns", "Campaigns", sub))

    # --- DRY_RUN (explained only) ----------------------------------------------------
    if settings.dry_run:
        items.append(Item("dry_run", "Simulation mode (DRY_RUN) is on", "info",
                          "The connector reads your campaigns and decides what it would do at "
                          "every window, but changes nothing on any platform. Every simulated "
                          "action is marked DRY RUN in the activity log. Going live is done "
                          "together with Obsidio, not with a switch in this page; the go-live "
                          "checks list what should be true first.", "/checklist/go-live",
                          "Go-live checks"))
    else:
        items.append(Item("dry_run", "Live mode: DRY_RUN is off", "warn",
                          "The connector switches the mapped campaigns for real at every "
                          "window. Going back to DRY RUN waits until every open window has "
                          "ended; the go-live checks page says how.", "/checklist/go-live",
                          "Go-live checks"))
    return items


def progress(items: list[Item]) -> tuple[int, int]:
    steps = [i for i in items if i.status != "info"]
    return sum(1 for i in steps if i.status == "done"), len(steps)


__all__ = ["DEVELOPER_TOKEN_WARNING", "Item", "build_checklist", "progress"]
