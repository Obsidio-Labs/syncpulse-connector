"""Feed health for the local UI. Display only: nothing here changes platform state.

Spec: docs/protocol.md §6 (capture health), §7.1 (gap warning), §7.2 (heartbeat timing,
clock skew), §8.5 (silence alert, fatal close codes), §4.4 (4409 surfaced if repeated). Also:
a restore that keeps failing is alerted; the feed unreachable for more than 5 min, for any
cause, including an HTML 403 from a proxy; a live-only lag for display, next to the literal
§7.2 ``feed_lag_s``.

:class:`FeedHealth` is updated by the feed client (WebSocket and REST paths alike) and read by
the UI through :meth:`FeedHealth.snapshot`, which also folds in the engine's restore
alerts and the "no longer registered" mapped campaigns.

What is persisted (``connector.db`` ``meta``) and why:
- the last feed heartbeat time, so the UI can show it across a restart;
- the latest replay gap, kept until the operator acknowledges it: a reporting-completeness
  warning must not vanish with a restart.
Everything else is the state of this process.

**Activity log.** ``on_event(event, summary, detail)`` is called on every feed
*state change*: the link mode (connecting / connected / REST-only / fatal / stopped), a
catalogue update, a replay gap, a 4409, an error frame, a change in capture status or in the
clock-skew alert. A routine heartbeat with nothing new is not an event.

**Capture status is debounced.** Channels flap (``ok`` ↔ ``stale`` every few
heartbeats), which gave ~446 rows in 2.7 days on the cloud connector. The first heartbeat of
the process is logged at once; after that, a change of the detector or of one channel is
logged only once it has held for :data:`CAPTURE_STABLE_FOR` (10 min), one row for every
component that settled, with the time it changed and the number of short-lived changes that
were not logged. The dashboard panel and ``capture_problems`` still show the latest heartbeat
as is (display, not debounced).
"""

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from agent.db.database import META_LAST_HEARTBEAT_AT, META_REPLAY_GAP
from agent.engine.clock import Clock, parse_ts, ts

if TYPE_CHECKING:
    from agent.db import Database
    from agent.feed.catalogue import CatalogueChange
    from agent.feed.frames import Heartbeat

#: ``(event, summary, detail)``: a feed state change, for the activity log.
FeedEventHook = Callable[[str, str, dict[str, Any]], None]

logger = logging.getLogger(__name__)

#: §7.2 / §8.5: no feed heartbeat (WS frame or REST body) for this long raises a UI alert.
HEARTBEAT_ALERT_AFTER = timedelta(minutes=5)
#: No successful contact with the feed (a WebSocket ``hello`` or any REST 2xx) for this
#: long, whatever the cause (DNS, TCP, TLS, an HTML 403 from a proxy, 5xx), raises a UI alert.
UNREACHABLE_ALERT_AFTER = timedelta(minutes=5)
#: §7.2: warn when the feed's `server_time` and the agent clock differ by more than this.
SKEW_WARN = timedelta(seconds=30)
#: §4.4: "another agent is using this key" once 4409 has been seen this often …
SUPERSEDED_ALERT_COUNT = 2
#: … within this long.
SUPERSEDED_WINDOW = timedelta(minutes=10)

#: A capture-status change reaches the activity log only once it has held this long.
CAPTURE_STABLE_FOR = timedelta(minutes=10)
#: The detector's key in the debounce state (channels are keyed by name).
_DETECTOR = ("detector", "")

#: Close codes (WS) and their REST equivalents that stop the client until the operator acts.
FATAL_CLOSE_CODES = frozenset({4401, 4403, 4426})
#: Local fatal code, not a close code: the egress allowlist refused the feed
#: URL itself (a non-loopback ``http://`` feed URL). Fixed only by changing the setting.
EGRESS_FATAL_CODE = 0

_FATAL_TEXT = {
    EGRESS_FATAL_CODE: ("The feed URL is refused by the egress allowlist: OBSIDIO_FEED_URL "
                        "must be https (http only for a loopback test feed). Fix the setting "
                        "and restart the connector; open windows still end on time."),
    4401: "The feed did not recognise the API key. Re-enter the obs_feed_ key.",
    4403: "The feed key was revoked or feed access is disabled. Enter a new key.",
    4426: "Update required: the feed no longer accepts this connector's protocol version.",
}


class FeedMode(StrEnum):
    STARTING = "starting"
    CONNECTING = "connecting"  # no feed path is delivering yet
    CONNECTED = "connected"  # WebSocket established
    REST_ONLY = "rest_only"  # WebSocket failing, REST fallback polling
    FATAL = "fatal"  # stopped until the operator acts (§8.5)
    STOPPED = "stopped"


@dataclass(frozen=True)
class FatalInfo:
    """Why the client stopped. ``code`` is the WS close code (4401/4403/4426) or the REST
    equivalent mapped onto it; ``error_code`` is the feed's error code when it sent one."""

    code: int
    transport: str  # ws | rest
    error_code: str | None
    message: str
    at: datetime

    @property
    def text(self) -> str:
        return _FATAL_TEXT.get(self.code, f"Fatal feed error {self.code}.")


class FatalFeedError(RuntimeError):
    """Raised by the feed client on 4401/4403/4426 (or the REST equivalent): it stops
    reconnecting until the operator re-enters the key or updates (§8.5)."""

    def __init__(self, info: FatalInfo) -> None:
        super().__init__(f"fatal feed error {info.code} ({info.transport}): {info.text}")
        self.info = info


@dataclass(frozen=True)
class Alert:
    level: str  # error | warning | info
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"level": self.level, "code": self.code, "message": self.message}


class FeedHealth:
    """Mutable health state of the feed link. Not thread-safe: the event loop owns it."""

    def __init__(self, clock: Clock, db: Database | None = None, *,
                 on_event: FeedEventHook | None = None) -> None:
        self._clock = clock
        self._db = db
        self._on_event = on_event
        self.started_at = clock.now()
        self._mode = FeedMode.STARTING
        #: Debounce: the last logged status per component, and changes waiting to hold.
        self._capture_logged: dict[tuple[str, str], str] | None = None
        self._capture_pending: dict[tuple[str, str], tuple[str | None, datetime]] = {}
        self._capture_unlogged = 0  # short-lived changes since the last capture row
        self._skew_alerting = False
        self.transport: str | None = None
        self.connected_at: datetime | None = None
        self.last_disconnect: dict[str, Any] | None = None
        self.failed_connects = 0
        self.rest_active = False
        self.last_heartbeat_at: datetime | None = None
        self.last_heartbeat_transport: str | None = None
        self.capture: dict[str, Any] | None = None
        self.skew_s: float | None = None
        self.skew_at: datetime | None = None
        self.feed_lag_s: float | None = None
        self.live_lag_s: float | None = None  # display only, never sent
        self.last_contact_at: datetime | None = None
        self.last_failure: dict[str, Any] | None = None  # the latest failed attempt
        self.last_frame_at: datetime | None = None
        self.last_error_frame: dict[str, str] | None = None
        self.fatal: FatalInfo | None = None
        self._superseded: deque[datetime] = deque()
        self._gap_mem: dict[str, Any] | None = None  # used only without a db
        self.previous_heartbeat_at: datetime | None = self._load_last_heartbeat()

    # --- state-change events (activity log) ----------------------------------------------

    def _emit(self, event: str, summary: str, detail: dict[str, Any] | None = None) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event, summary, detail or {})
        except Exception:  # noqa: BLE001 - display/audit data never breaks the feed path
            logger.exception("feed event hook failed")

    @property
    def mode(self) -> FeedMode:
        return self._mode

    @mode.setter
    def mode(self, value: FeedMode) -> None:
        old = self._mode
        self._mode = value
        if value is old:
            return
        detail: dict[str, Any] = {"from": old.value, "to": value.value}
        if self.last_disconnect and old is FeedMode.CONNECTED:
            detail["disconnect"] = self.last_disconnect
        if value is FeedMode.CONNECTED:
            detail["transport"] = self.transport
        if value is FeedMode.FATAL and self.fatal is not None:
            detail["close_code"] = self.fatal.code
        self._emit("feed_state", f"feed link: {old.value} → {value.value}", detail)

    # --- updates from the client --------------------------------------------------------

    def on_connecting(self) -> None:
        if self.mode not in (FeedMode.FATAL, FeedMode.STOPPED):
            self.mode = FeedMode.REST_ONLY if self.rest_active else FeedMode.CONNECTING

    def on_connected(self, transport: str) -> None:
        self.transport = transport
        self.mode = FeedMode.CONNECTED
        self.connected_at = self._clock.now()
        self.failed_connects = 0
        self.on_contact(transport)

    def on_contact(self, transport: str) -> None:
        """The feed answered (a WebSocket ``hello``, or a REST 2xx with a feed body)."""
        self.last_contact_at = self._clock.now()

    def on_unreachable(self, transport: str, reason: str) -> None:
        """One failed attempt to reach the feed (kept for the alert text)."""
        self.last_failure = {"transport": transport, "reason": reason[:300],
                             "at": ts(self._clock.now())}

    def on_disconnected(self, *, code: int | None, reason: str, established: bool) -> None:
        self.last_disconnect = {
            "code": code, "reason": reason, "established": established,
            "at": ts(self._clock.now()),
        }
        if not established:
            self.failed_connects += 1
            self.on_unreachable("ws", reason or (f"closed {code}" if code else "connect failed"))
        else:
            self.on_contact("ws")  # the session was up until now
        if self.mode is FeedMode.CONNECTED:
            self.mode = FeedMode.REST_ONLY if self.rest_active else FeedMode.CONNECTING
            self.transport = None

    def on_rest(self, active: bool) -> None:
        self.rest_active = active
        if self.mode in (FeedMode.CONNECTING, FeedMode.REST_ONLY, FeedMode.STARTING):
            self.mode = FeedMode.REST_ONLY if active else FeedMode.CONNECTING

    def on_fatal(self, info: FatalInfo) -> None:
        self.fatal = info
        self.mode = FeedMode.FATAL
        self._emit("feed_fatal", f"feed stopped until the operator acts: {info.text}",
                   {"close_code": info.code, "error_code": info.error_code})
        logger.error("feed stopped until the operator acts: %s", info.text)

    def clear_fatal(self) -> None:
        """The operator re-entered the key or updated (UI)."""
        self.fatal = None
        self.mode = FeedMode.STARTING

    def on_stopped(self) -> None:
        if self.mode is not FeedMode.FATAL:
            self.mode = FeedMode.STOPPED

    def on_frame(self) -> None:
        self.last_frame_at = self._clock.now()

    def on_server_time(self, server_time: datetime) -> None:
        now = self._clock.now()
        skew = (server_time - now).total_seconds()
        self.skew_s = round(skew, 3)
        self.skew_at = now
        alerting = abs(skew) > SKEW_WARN.total_seconds()
        if alerting:
            logger.warning(
                "clock skew %.1fs between the feed and this host (> %.0fs): windows end "
                "early or late by that much", skew, SKEW_WARN.total_seconds(),
            )
        if alerting != self._skew_alerting:
            self._skew_alerting = alerting
            self._emit("clock_skew",
                       f"clock skew {skew:+.1f}s: " + ("above" if alerting else "back under")
                       + f" the {SKEW_WARN.total_seconds():.0f}s alert threshold",
                       {"skew_s": round(skew, 3), "alert": alerting})

    def on_heartbeat(self, heartbeat: Heartbeat, transport: str) -> None:
        """A feed heartbeat (WS frame, or the REST page's `heartbeat` body). Display only."""
        now = self._clock.now()
        self.last_heartbeat_at = now
        self.last_heartbeat_transport = transport
        self.capture = {
            "server_time": ts(heartbeat.server_time),
            "last_event_id": heartbeat.last_event_id,
            "detector": {
                "status": heartbeat.detector.status,
                "last_cycle_age_s": heartbeat.detector.last_cycle_age_s,
            },
            "channels": [
                {"channel": c.channel, "capture": c.capture,
                 "recording_age_s": c.recording_age_s, "segment_age_s": c.segment_age_s}
                for c in heartbeat.channels
            ],
        }
        self.on_server_time(heartbeat.server_time)
        current = {_DETECTOR: heartbeat.detector.status,
                   **{("channel", c.channel): c.capture for c in heartbeat.channels}}
        self._debounce_capture(current, now, transport)
        if self._db is not None:
            try:
                with self._db.transaction() as conn:
                    self._db.set_meta(conn, META_LAST_HEARTBEAT_AT, ts(now))
            except Exception:  # noqa: BLE001 - display data must never break the feed path
                logger.exception("could not persist the last heartbeat time")

    def _debounce_capture(self, current: dict[tuple[str, str], str], now: datetime,
                          transport: str) -> None:
        """Log the capture status: at once on the first heartbeat, then a component's change
        only once it has held for ``CAPTURE_STABLE_FOR`` (checked on each heartbeat)."""
        logged = self._capture_logged
        if logged is None:
            self._capture_logged = dict(current)
            self._emit_capture("capture status: ", {}, transport)
            return
        settled: dict[tuple[str, str], tuple[str | None, datetime]] = {}
        for key in sorted(set(logged) | set(current)):
            value = current.get(key)  # None: a channel no longer listed
            pending = self._capture_pending.get(key)
            if value == logged.get(key):
                if pending is not None:  # changed and came back before it held
                    del self._capture_pending[key]
                    self._capture_unlogged += 1
                continue
            if pending is None or pending[0] != value:
                if pending is not None:
                    self._capture_unlogged += 1
                pending = self._capture_pending[key] = (value, now)
            if now - pending[1] >= CAPTURE_STABLE_FOR:
                settled[key] = pending
        if not settled:
            return
        changed: dict[str, dict[str, Any]] = {}
        for key, (value, since) in settled.items():
            del self._capture_pending[key]
            name = "detector" if key == _DETECTOR else key[1]
            changed[name] = {"from": logged.get(key), "to": value, "since": ts(since)}
            if value is None:
                logged.pop(key, None)
            else:
                logged[key] = value
        self._emit_capture("capture status changed: ", changed, transport)

    def _emit_capture(self, prefix: str, changed: dict[str, dict[str, Any]],
                      transport: str) -> None:
        logged = self._capture_logged or {}
        detector = logged.get(_DETECTOR)
        channels = {k[1]: v for k, v in sorted(logged.items()) if k != _DETECTOR}
        summary = (prefix + f"detector {detector}"
                   + "".join(f", {ch} {cap}" for ch, cap in channels.items()))
        detail: dict[str, Any] = {"detector": detector, "channels": channels,
                                  "transport": transport}
        if changed:
            gone = [n for n, c in changed.items() if c["to"] is None]
            if gone:
                summary += "; no longer listed: " + ", ".join(gone)
            summary += (f" (held {int(CAPTURE_STABLE_FOR.total_seconds() // 60)} min"
                        + (f"; {self._capture_unlogged} short-lived change(s) not logged"
                           if self._capture_unlogged else "") + ")")
            detail["changed"] = changed
            detail["unlogged_changes"] = self._capture_unlogged
            detail["stable_for_s"] = int(CAPTURE_STABLE_FOR.total_seconds())
        self._capture_unlogged = 0
        self._emit("capture_status", summary, detail)

    def on_feed_lag(self, lag_s: float | None) -> None:
        self.feed_lag_s = lag_s

    def on_live_lag(self, lag_s: float | None) -> None:
        """Lag of live events only (replayed backlog excluded). Display only."""
        self.live_lag_s = lag_s

    def on_superseded(self) -> None:
        now = self._clock.now()
        self._superseded.append(now)
        self._trim_superseded(now)
        self._emit("key_in_use", "the feed closed this connection 4409 (superseded: another "
                   "connection uses this key)", {"count_10min": len(self._superseded)})
        if len(self._superseded) >= SUPERSEDED_ALERT_COUNT:
            logger.warning(
                "feed closed 4409 %d times in %d min: another agent is using this key",
                len(self._superseded), int(SUPERSEDED_WINDOW.total_seconds() // 60),
            )

    def on_error_frame(self, code: str, message: str) -> None:
        self.last_error_frame = {"code": code, "message": message[:300],
                                 "at": ts(self._clock.now())}
        self._emit("error_frame", f"feed error frame {code}: {message[:200]}",
                   {"code": code})

    def on_catalogue(self, change: CatalogueChange | None, transport: str) -> None:
        """A catalogue snapshot was stored (display only); logged when it changed."""
        if change is None or change.unchanged:
            return
        parts = [f"version {change.version}"]
        for label, refs in (("added", change.added), ("no longer registered", change.removed),
                            ("registered again", change.reregistered),
                            ("updated", change.updated)):
            if refs:
                parts.append(f"{len(refs)} {label}")
        self._emit("catalogue", "catalogue updated: " + ", ".join(parts),
                   {"version": change.version, "added": change.added,
                    "removed": change.removed, "reregistered": change.reregistered,
                    "updated": change.updated, "transport": transport})

    # --- replay gap (§7.1), persisted until acknowledged --------------------------------

    def on_gap(self, *, transport: str, requested_since: int | None,
               oldest_event_id: int | None, exact: bool) -> None:
        gap = {
            "transport": transport, "requested_since": requested_since,
            "oldest_event_id": oldest_event_id, "exact": exact,
            "at": ts(self._clock.now()),
        }
        logger.warning(
            "replay gap (%s, %s): frames after event_id %s may have aged out of the feed's "
            "retention; resuming at %s. Reporting for that period may be incomplete; "
            "platform state is unaffected", transport, "exact" if exact else "conservative",
            requested_since, oldest_event_id,
        )
        if self._db is not None:
            with self._db.transaction() as conn:
                self._db.set_meta(conn, META_REPLAY_GAP, json.dumps(gap, sort_keys=True))
        else:
            self._gap_mem = gap
        self._emit("replay_gap", f"replay gap: frames after event {requested_since} may be "
                   f"missing (the feed resumed at {oldest_event_id})", gap)

    def gap(self) -> dict[str, Any] | None:
        if self._db is None:
            return self._gap_mem
        raw = self._db.get_meta(META_REPLAY_GAP)
        return json.loads(raw) if raw else None

    def acknowledge_gap(self) -> None:
        if self._db is not None:
            with self._db.transaction() as conn:
                self._db.set_meta(conn, META_REPLAY_GAP, None)
        self._gap_mem = None

    # --- read side ----------------------------------------------------------------------

    def heartbeat_age_s(self, now: datetime | None = None) -> float | None:
        if self.last_heartbeat_at is None:
            return None
        return ((now or self._clock.now()) - self.last_heartbeat_at).total_seconds()

    def heartbeat_alert(self, now: datetime | None = None) -> bool:
        """§8.5: no heartbeat for 5 min (counted from this process's start if none yet)."""
        now = now or self._clock.now()
        reference = self.last_heartbeat_at or self.started_at
        return now - reference >= HEARTBEAT_ALERT_AFTER

    def unreachable_for_s(self, now: datetime | None = None) -> float | None:
        """Seconds since the feed last answered, while no WebSocket is up (else None)."""
        if self.mode in (FeedMode.CONNECTED, FeedMode.FATAL, FeedMode.STOPPED):
            return None
        now = now or self._clock.now()
        reference = self.last_contact_at or self.started_at
        return (now - reference).total_seconds()

    def unreachable_alert(self, now: datetime | None = None) -> bool:
        age = self.unreachable_for_s(now)
        return age is not None and age >= UNREACHABLE_ALERT_AFTER.total_seconds()

    def superseded_repeatedly(self, now: datetime | None = None) -> bool:
        now = now or self._clock.now()
        self._trim_superseded(now)
        return len(self._superseded) >= SUPERSEDED_ALERT_COUNT

    def alerts(self, now: datetime | None = None) -> list[Alert]:
        now = now or self._clock.now()
        out: list[Alert] = []
        if self.fatal is not None:
            out.append(Alert("error", f"FEED_FATAL_{self.fatal.code}", self.fatal.text))
        if self.unreachable_alert(now):
            since = ts(self.last_contact_at) if self.last_contact_at else "agent start"
            cause = (self.last_failure or {}).get("reason") or "no answer"
            out.append(Alert(
                "error", "FEED_UNREACHABLE",
                f"The feed has not answered since {since} (last attempt: {cause}). Open "
                "windows still end on time; new windows cannot arrive. Check this host's "
                "internet access, proxy and firewall for the feed host.",
            ))
        if self.heartbeat_alert(now):
            since = ts(self.last_heartbeat_at) if self.last_heartbeat_at else "agent start"
            out.append(Alert(
                "error", "NO_FEED_HEARTBEAT",
                f"No feed heartbeat since {since}. Open windows still end on time; new "
                "windows cannot arrive until the feed is back.",
            ))
        if self.skew_s is not None and abs(self.skew_s) > SKEW_WARN.total_seconds():
            out.append(Alert(
                "warning", "CLOCK_SKEW",
                f"This host's clock differs from the feed's by {self.skew_s:+.0f}s; windows "
                "end early or late by that much. Check NTP.",
            ))
        if self.superseded_repeatedly(now):
            out.append(Alert(
                "warning", "KEY_IN_USE",
                "Another agent is using this feed key (the feed closed this connection as "
                "superseded more than once).",
            ))
        if self.mode is FeedMode.REST_ONLY:
            out.append(Alert(
                "warning", "REST_ONLY",
                "Degraded: REST-only, up to 30 s delay. The WebSocket is unavailable; the feed "
                "is polled over REST every 30 s until it is back.",
            ))
        gap = self.gap()
        if gap is not None:
            out.append(Alert(
                "warning", "REPLAY_GAP",
                f"Feed frames after event {gap.get('requested_since')} may be missing "
                f"(the feed resumed at {gap.get('oldest_event_id')}). Reporting for that "
                "period may be incomplete.",
            ))
        return out

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        """Everything the UI shows about the feed link, plus the engine alerts."""
        now = now or self._clock.now()
        alerts = self.alerts(now)
        restores: list[dict] = []
        refusals: list[dict] = []
        unregistered: list[str] = []
        if self._db is not None:
            from agent.engine.state import failing_restores, permission_refusals
            from agent.feed.catalogue import unregistered_mapped_campaigns

            try:
                restores = failing_restores(self._db)
                refusals = permission_refusals(self._db)
                unregistered = unregistered_mapped_campaigns(self._db)
            except Exception:  # noqa: BLE001 - a display read must never raise into the UI
                logger.exception("could not read engine alerts")
        for r in restores:
            alerts.append(Alert(
                "error", "RESTORE_FAILING",
                f"{r['platform']} {r['entity_id']} ({r['role']}) cannot be restored to "
                f"{r['desired']}: {r['last_error_code']} after {r['attempts']} attempts; "
                "still retrying.",
            ))
        for r in refusals:
            alerts.append(Alert(
                "error", "NO_PERMISSION",
                f"{r['platform']} {r['entity_id']} (account {r['account_id']}) can't be set to "
                f"{r['desired']}: the platform refused the change for missing permission; "
                f"still retrying. {r['last_error_message'] or ''}".rstrip(),
            ))
        for ref in unregistered:
            alerts.append(Alert(
                "info", "NO_LONGER_REGISTERED",
                f"Mapped campaign {ref} is no longer registered in the feed catalogue; its "
                "open windows still end on time, no new windows will arrive.",
            ))
        capture_problems: list[str] = []
        if self.capture is not None:
            if self.capture["detector"]["status"] != "ok":
                capture_problems.append(f"detector {self.capture['detector']['status']}")
            capture_problems += [
                f"{c['channel']}: {c['capture']}" for c in self.capture["channels"]
                if c["capture"] != "ok"
            ]
        return {
            "mode": self.mode.value,
            "transport": self.transport,
            "connected_at": ts(self.connected_at) if self.connected_at else None,
            "failed_connects": self.failed_connects,
            "rest_active": self.rest_active,
            "last_disconnect": self.last_disconnect,
            "last_heartbeat_at": ts(self.last_heartbeat_at) if self.last_heartbeat_at else None,
            "previous_heartbeat_at": (
                ts(self.previous_heartbeat_at) if self.previous_heartbeat_at else None
            ),
            "heartbeat_age_s": self.heartbeat_age_s(now),
            "heartbeat_alert": self.heartbeat_alert(now),
            "clock_skew_s": self.skew_s,
            "feed_lag_s": self.feed_lag_s,
            "live_lag_s": self.live_lag_s,
            "last_contact_at": ts(self.last_contact_at) if self.last_contact_at else None,
            "last_failure": self.last_failure,
            "unreachable_for_s": self.unreachable_for_s(now),
            "unreachable_alert": self.unreachable_alert(now),
            "capture": self.capture,
            "capture_problems": capture_problems,
            "last_error_frame": self.last_error_frame,
            "fatal": (
                {"code": self.fatal.code, "transport": self.fatal.transport,
                 "error_code": self.fatal.error_code, "message": self.fatal.text,
                 "at": ts(self.fatal.at)}
                if self.fatal else None
            ),
            "replay_gap": self.gap(),
            "failing_restores": restores,
            "no_longer_registered": unregistered,
            "alerts": [a.as_dict() for a in alerts],
        }

    # --- internals ----------------------------------------------------------------------

    def _trim_superseded(self, now: datetime) -> None:
        while self._superseded and now - self._superseded[0] > SUPERSEDED_WINDOW:
            self._superseded.popleft()

    def _load_last_heartbeat(self) -> datetime | None:
        if self._db is None:
            return None
        try:
            raw = self._db.get_meta(META_LAST_HEARTBEAT_AT)
            return parse_ts(raw) if raw else None
        except Exception:  # noqa: BLE001
            return None


__all__ = [
    "FeedHealth",
    "FeedMode",
    "FatalInfo",
    "FatalFeedError",
    "Alert",
    "CAPTURE_STABLE_FOR",
    "FATAL_CLOSE_CODES",
    "HEARTBEAT_ALERT_AFTER",
    "UNREACHABLE_ALERT_AFTER",
    "SKEW_WARN",
    "SUPERSEDED_ALERT_COUNT",
    "SUPERSEDED_WINDOW",
]
