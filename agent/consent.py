"""Local metric-sharing consent.

Per SyncPulse campaign, the operator ticks which daily metrics Obsidio may receive
(``POST /v3/metrics``, sent by :mod:`agent.sharing`).

- **What is offered** (:func:`offered_metrics`): the union of what can be *shared* for the
  platforms the campaign maps, each tagged with its platforms: the §4.3 per-platform lists,
  minus what the connector does not collect (TikTok ``reach`` / ``frequency``), minus
  the rates (counts + cost are sent only; every normal rate is rebuilt from counts).
  ``cost`` is offered on every platform (currency goes with it).
- **Two sets**: ``metrics`` is the current tick set; ``confirmed_metrics`` is what
  the operator last confirmed on the "Confirm and start sharing" page. What is sent is
  :attr:`Consent.effective` = confirmed ∩ ticked. A save that **removes** a metric applies at
  once (it leaves the confirmed set in the same transaction and, if the feed may hold its
  values, queues a withdrawal); a save that **adds** one needs a confirm
  (``reconfirm_required`` = 1 while any ticked metric is unconfirmed). A tick set saved before
  confirmations existed starts unconfirmed.
- **Storage**: ``metric_consent`` (sets + ``granted_at`` + ``confirmed_at``, the wire
  ``granted_at``) and the append-only ``metric_consent_log`` (migrations 4, 7). A change, its
  log row, its activity row and its withdrawal are written in one transaction.
- **Local only (§10)**: only the UI calls :func:`save_consent` / :func:`confirm_sharing`.
  Nothing in ``agent/feed``, ``agent/engine``, ``agent/connectors`` or ``agent/metrics``
  imports this module, and no frame or catalogue field reaches it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agent.activity.recorder import ActivityRecorder, current_operator
from agent.db.database import Database
from agent.db.schema import PLATFORMS
from agent.feed.frames import format_utc
from agent.sharing import outbox

#: Protocol §4.3 "Metrics whitelist": the metric names each platform's rows may carry.
#: Copied from the protocol table (order kept); do not edit without a protocol change.
PROTOCOL_METRICS: dict[str, tuple[str, ...]] = {
    "google_ads": (
        "impressions", "clicks", "ctr", "engagements", "interaction_rate",
        "video_trueview_views", "video_quartile_p25_rate", "video_quartile_p50_rate",
        "video_quartile_p75_rate", "video_quartile_p100_rate", "view_through_conversions",
        "conversions", "all_conversions", "cost",
    ),
    "meta": (
        "impressions", "clicks", "inline_link_clicks", "ctr", "reach", "frequency",
        "video_thruplay_watched_actions", "video_p25_watched_actions",
        "video_p50_watched_actions", "video_p75_watched_actions", "video_p100_watched_actions",
        "post_engagement", "actions", "cost",
    ),
    "tiktok": (
        "impressions", "clicks", "ctr", "reach", "frequency", "video_play_actions",
        "video_watched_2s", "video_watched_6s", "video_views_p25", "video_views_p50",
        "video_views_p75", "video_views_p100", "engagements", "cost",
    ),
    "dv360": (
        "impressions", "clicks", "ctr", "active_view_viewable_impressions", "video_views",
        "complete_views_video", "engagements", "cost",
    ),
}

COST = "cost"

#: Metrics each connector does NOT collect although §4.3 allows them (hidden). TikTok's
#: report leaves out ``reach`` and ``frequency`` until a live TikTok session proves those
#: names (agent/connectors/tiktok.py ``_REPORT_METRICS``). ``engagements`` is collected
#: (the exact engagement-rate numerator; proven by SyncPulse's own live TikTok reports).
#: A test keeps this equal to ``agent.metrics.normalize``.
NOT_COLLECTED: dict[str, frozenset[str]] = {
    "google_ads": frozenset(),
    "meta": frozenset(),
    "dv360": frozenset(),
    "tiktok": frozenset({"reach", "frequency"}),
}

#: Only counts + cost (+ currency) are shared. Every normal rate is rebuilt from
#: counts, so the §4.3 rate fields are not offered (and never sent). ``frequency``
#: is impressions ÷ reach (rebuilt the same way). Google's exact rates (local-only fields)
#: are not in §4.3 at all; adding them would be a protocol change.
NOT_SHARED: frozenset[str] = frozenset({
    "ctr", "interaction_rate", "video_quartile_p25_rate", "video_quartile_p50_rate",
    "video_quartile_p75_rate", "video_quartile_p100_rate", "frequency",
})

#: Plain-language labels for the checkboxes (the wire name is shown next to each).
LABELS: dict[str, str] = {
    "impressions": "Impressions",
    "clicks": "Clicks",
    "ctr": "Click-through rate (CTR)",
    "engagements": "Engagements",
    "interaction_rate": "Interaction rate",
    "video_trueview_views": "Video views (TrueView)",
    "video_quartile_p25_rate": "Video watched to 25 % (rate)",
    "video_quartile_p50_rate": "Video watched to 50 % (rate)",
    "video_quartile_p75_rate": "Video watched to 75 % (rate)",
    "video_quartile_p100_rate": "Video watched to 100 % (rate)",
    "view_through_conversions": "View-through conversions",
    "conversions": "Conversions",
    "all_conversions": "All conversions",
    "inline_link_clicks": "Link clicks",
    "reach": "Reach",
    "frequency": "Frequency",
    "video_thruplay_watched_actions": "ThruPlays",
    "video_p25_watched_actions": "Video watched to 25 %",
    "video_p50_watched_actions": "Video watched to 50 %",
    "video_p75_watched_actions": "Video watched to 75 %",
    "video_p100_watched_actions": "Video watched to 100 %",
    "post_engagement": "Post engagement",
    "actions": "Actions (non-monetary types only)",
    "video_play_actions": "Video plays",
    "video_watched_2s": "Video watched 2 s",
    "video_watched_6s": "Video watched 6 s",
    "video_views_p25": "Video watched to 25 %",
    "video_views_p50": "Video watched to 50 %",
    "video_views_p75": "Video watched to 75 %",
    "video_views_p100": "Video watched to 100 %",
    "active_view_viewable_impressions": "Viewable impressions (Active View)",
    "video_views": "Video views",
    "complete_views_video": "Complete video views",
    "cost": "Cost",
}

#: The note shown next to ``cost``.
COST_NOTE = "currency is sent with it"

#: The exact UI sentences (§8.8). Tests check the page for them verbatim.
SHARES_IDS_SENTENCE = "Sharing metrics also shares the IDs and names of the mapped campaigns."
#: Next to the boxes.
CONFIRM_SENTENCE = ("Saving a new metric does not send it yet: you confirm it on the next page "
                    "first. Removing a metric takes effect at once.")
#: The confirm page: sharing is independent of DRY RUN.
DRY_RUN_SENTENCE = "Sending starts now, even while DRY RUN is on."


def collected(platform: str) -> tuple[str, ...]:
    """The §4.3 metrics this connector collects for ``platform`` (cost included)."""
    hidden = NOT_COLLECTED.get(platform, frozenset())
    return tuple(m for m in PROTOCOL_METRICS.get(platform, ()) if m not in hidden)


def shareable(platform: str) -> tuple[str, ...]:
    """What may be sent for ``platform`` in this build: collected, minus the rates."""
    return tuple(m for m in collected(platform) if m not in NOT_SHARED)


@dataclass(frozen=True)
class MetricOption:
    name: str
    label: str
    platforms: tuple[str, ...]
    note: str | None = None


def offered_metrics(platforms: Iterable[str]) -> list[MetricOption]:
    """The checkbox list for a campaign mapping ``platforms``: the union of what those
    platforms collect, each tagged with its platforms; ``cost`` last. Empty without a
    mapped platform."""
    mapped = [p for p in PLATFORMS if p in set(platforms)]
    by_name: dict[str, list[str]] = {}
    for p in mapped:
        for m in shareable(p):
            by_name.setdefault(m, []).append(p)
    names = [m for m in by_name if m != COST] + ([COST] if COST in by_name else [])
    return [MetricOption(m, LABELS.get(m, m), tuple(by_name[m]),
                         COST_NOTE if m == COST else None) for m in names]


def all_metric_names() -> frozenset[str]:
    """The §4.3 union (any manifest may name only these)."""
    return frozenset(m for ms in PROTOCOL_METRICS.values() for m in ms)


@dataclass(frozen=True)
class Consent:
    campaign_ref: str
    metrics: tuple[str, ...]
    granted_at: str
    reconfirm_required: bool
    updated_at: str
    confirmed_metrics: tuple[str, ...] | None = None
    confirmed_at: str | None = None

    @property
    def effective(self) -> tuple[str, ...]:
        """What is sent: confirmed ∩ ticked, in tick order (``()`` = nothing)."""
        confirmed = set(self.confirmed_metrics or ())
        return tuple(m for m in self.metrics if m in confirmed)

    @property
    def unconfirmed(self) -> tuple[str, ...]:
        """Ticked but not confirmed yet (not sent until the operator confirms)."""
        confirmed = set(self.confirmed_metrics or ())
        return tuple(m for m in self.metrics if m not in confirmed)


@dataclass(frozen=True)
class ConsentChange:
    campaign_ref: str
    change: str  # grant | withdraw | change
    before: tuple[str, ...]
    after: tuple[str, ...]
    granted_at: str
    withdrawal_queued: tuple[str, ...] = ()

    @property
    def added(self) -> tuple[str, ...]:
        return tuple(m for m in self.after if m not in self.before)

    @property
    def removed(self) -> tuple[str, ...]:
        return tuple(m for m in self.before if m not in self.after)


class ConsentError(ValueError):
    """A submitted tick set that cannot be stored (shown to the operator as is)."""


def get_consent(db: Database, campaign_ref: str) -> Consent | None:
    rows = db.query("SELECT * FROM metric_consent WHERE campaign_ref = ?", (campaign_ref,))
    if not rows:
        return None
    return _consent(rows[0])


def all_consents(db: Database) -> list[Consent]:
    return [_consent(r) for r in db.query("SELECT * FROM metric_consent ORDER BY campaign_ref")]


def _consent(r) -> Consent:
    confirmed = r["confirmed_metrics"]
    return Consent(r["campaign_ref"], tuple(json.loads(r["metrics"])), r["granted_at"],
                   bool(r["reconfirm_required"]), r["updated_at"],
                   tuple(json.loads(confirmed)) if confirmed is not None else None,
                   r["confirmed_at"])


def consent_log(db: Database, campaign_ref: str | None = None,
                limit: int = 50) -> list[dict[str, Any]]:
    sql = "SELECT * FROM metric_consent_log"
    params: tuple = ()
    if campaign_ref is not None:
        sql += " WHERE campaign_ref = ?"
        params = (campaign_ref,)
    rows = db.query(sql + " ORDER BY id DESC LIMIT ?", (*params, limit))
    out = []
    for r in rows:
        d = dict(r)
        d["before"] = json.loads(d["before"])
        d["after"] = json.loads(d["after"])
        out.append(d)
    return out


def _ordered(metrics: Iterable[str]) -> tuple[str, ...]:
    """Unique names in the §4.3 union order (stable storage, readable diffs)."""
    wanted = set(metrics)
    order: list[str] = []
    for p in PLATFORMS:
        for m in PROTOCOL_METRICS[p]:
            if m in wanted and m not in order:
                order.append(m)
    return tuple(order)


def save_consent(
    db: Database, campaign_ref: str, metrics: Iterable[str], *, offered: Iterable[str],
    now: datetime, activity: ActivityRecorder | None = None, campaign_name: str | None = None,
) -> ConsentChange | None:
    """Store the operator's tick set for one campaign. Returns None when nothing changed.

    ``offered`` is what the page showed (:func:`offered_metrics`); a name outside it, or
    outside the §4.3 union, is refused with :class:`ConsentError` and nothing is written.

    A removal leaves the confirmed (shared) set at once; an addition waits for
    :func:`confirm_sharing`. If a removed metric may be held by the feed (ledger), a
    withdrawal with the reduced manifest is queued. The consent row, its log row, its
    activity row and the withdrawal share one transaction.
    """
    submitted = list(metrics)
    union = all_metric_names()
    unknown = sorted({m for m in submitted if m not in union})
    if unknown:
        raise ConsentError(f"unknown metric(s): {', '.join(unknown)}")
    offered_set = set(offered)
    not_offered = sorted({m for m in submitted if m not in offered_set})
    if not_offered:
        raise ConsentError("not collected for the platforms this campaign maps: "
                           + ", ".join(not_offered))
    after = _ordered(submitted)
    op = current_operator()
    operator = (op.label if op and op.label else None) or "admin"
    client = op.client if op else None
    stamp = format_utc(now)
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM metric_consent WHERE campaign_ref = ?",
                           (campaign_ref,)).fetchone()
        before = tuple(json.loads(row["metrics"])) if row else ()
        if set(before) == set(after):
            return None
        old_confirmed = (tuple(json.loads(row["confirmed_metrics"]))
                         if row is not None and row["confirmed_metrics"] is not None else None)
        added = [m for m in after if m not in before]
        removed = [m for m in before if m not in after]
        change = "change" if added and removed else ("grant" if added else "withdraw")
        confirmed = (None if old_confirmed is None
                     else tuple(m for m in old_confirmed if m in after))
        confirmed_at = row["confirmed_at"] if row is not None else None
        if confirmed is not None and set(confirmed) != set(old_confirmed or ()):
            confirmed_at = stamp  # the shared set shrank now: the wire granted_at moves
        reconfirm = 1 if any(m not in set(confirmed or ()) for m in after) else 0
        conn.execute(
            "INSERT INTO metric_consent (campaign_ref, metrics, granted_at, reconfirm_required, "
            "updated_at, confirmed_metrics, confirmed_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(campaign_ref) DO UPDATE SET metrics = excluded.metrics, "
            "granted_at = excluded.granted_at, reconfirm_required = excluded.reconfirm_required,"
            " updated_at = excluded.updated_at, confirmed_metrics = excluded.confirmed_metrics,"
            " confirmed_at = excluded.confirmed_at",
            (campaign_ref, json.dumps(list(after)), stamp, reconfirm, stamp,
             None if confirmed is None else json.dumps(list(confirmed)), confirmed_at),
        )
        conn.execute(
            "INSERT INTO metric_consent_log (ts, campaign_ref, change, operator, client, before, "
            "after, granted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (stamp, campaign_ref, change, operator, client, json.dumps(list(before)),
             json.dumps(list(after)), stamp),
        )
        held = outbox.held_metrics(conn, campaign_ref)
        withdraw = [m for m in removed if m in held]
        if withdraw:
            outbox.queue_withdrawal(conn, campaign_ref, confirmed or (), now)
        if activity is not None:
            parts = [f"+{m}" for m in added] + [f"-{m}" for m in removed]
            tail = []
            if reconfirm:
                tail.append("not sent until confirmed")
            if withdraw:
                tail.append("withdrawal of " + ", ".join(withdraw) + " queued")
            activity.add(conn, activity.make(
                "operator", "metric_consent_changed", actor="operator", at=now,
                campaign_ref=campaign_ref, result=change,
                summary=(f"metric sharing for {campaign_name or campaign_ref}: "
                         f"{', '.join(parts)}" + (f" ({'; '.join(tail)})" if tail else "")),
                detail={"category": "consent", "change": change, "before": list(before),
                        "after": list(after), "added": added, "removed": removed,
                        "granted_at": stamp, "reconfirm_required": bool(reconfirm),
                        "shared": list(confirmed or ()), "withdrawal_queued": withdraw},
            ))
    return ConsentChange(campaign_ref, change, before, after, stamp,
                         withdrawal_queued=tuple(withdraw))


def confirm_sharing(
    db: Database, campaign_ref: str, *, expected: Iterable[str], now: datetime,
    activity: ActivityRecorder | None = None, campaign_name: str | None = None,
) -> Consent:
    """The operator confirmed the page that listed ``expected``.

    The tick set becomes the shared set, stamped now (the new wire ``granted_at``), and
    ``reconfirm_required`` is cleared. A ``STALE_CONSENT`` block is lifted (the new stamp is
    what the feed asked for). Raises :class:`ConsentError` when nothing is ticked or the
    stored ticks no longer equal what the page showed (changed in another tab meanwhile).
    """
    shown = set(expected)
    op = current_operator()
    operator = (op.label if op and op.label else None) or "admin"
    client = op.client if op else None
    stamp = format_utc(now)
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM metric_consent WHERE campaign_ref = ?",
                           (campaign_ref,)).fetchone()
        current = tuple(json.loads(row["metrics"])) if row is not None else ()
        if not current:
            raise ConsentError("nothing is ticked for this campaign")
        if set(current) != shown:
            raise ConsentError("the ticked metrics changed since this page was shown; "
                               "review them again")
        before = (tuple(json.loads(row["confirmed_metrics"]))
                  if row["confirmed_metrics"] is not None else ())
        conn.execute(
            "UPDATE metric_consent SET confirmed_metrics = ?, confirmed_at = ?, "
            "reconfirm_required = 0, updated_at = ? WHERE campaign_ref = ?",
            (json.dumps(list(current)), stamp, stamp, campaign_ref))
        conn.execute(
            "INSERT INTO metric_consent_log (ts, campaign_ref, change, operator, client, before, "
            "after, granted_at) VALUES (?, ?, 'confirm', ?, ?, ?, ?, ?)",
            (stamp, campaign_ref, operator, client, json.dumps(list(before)),
             json.dumps(list(current)), stamp))
        outbox.clear_block(conn, campaign_ref, only=[outbox.BLOCK_STALE])
        if activity is not None:
            activity.add(conn, activity.make(
                "operator", "metric_sharing_confirmed", actor="operator", at=now,
                campaign_ref=campaign_ref, result="confirm",
                summary=(f"metric sharing confirmed for {campaign_name or campaign_ref}: "
                         f"{', '.join(current)}; sending starts now"),
                detail={"category": "consent", "change": "confirm", "before": list(before),
                        "after": list(current), "granted_at": stamp},
            ))
        return _consent(conn.execute("SELECT * FROM metric_consent WHERE campaign_ref = ?",
                                     (campaign_ref,)).fetchone())


__all__ = [
    "CONFIRM_SENTENCE", "COST", "COST_NOTE", "DRY_RUN_SENTENCE", "LABELS", "NOT_COLLECTED",
    "NOT_SHARED", "PROTOCOL_METRICS", "SHARES_IDS_SENTENCE", "Consent", "ConsentChange",
    "ConsentError", "MetricOption", "all_consents", "all_metric_names", "collected",
    "confirm_sharing", "consent_log", "get_consent", "offered_metrics", "save_consent",
    "shareable",
]
