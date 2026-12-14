"""Frame intake: one DB transaction per replayable frame, then hand-off (§7.1, §8.1).

For each ``event`` / ``window_open`` / ``window_extend`` the intake, in **one** transaction:

1. **Dedupes** by ``event_id`` (§7.1): a frame at or below the durable high-water mark (the
   feed cursor), or already stored, is a duplicate and changes nothing. ``feed_frames`` keeps
   every processed id, which covers the "ids processed in the last 24 h" half of the rule.
2. **Applies window semantics** (§8.1), on the clamped ``ends_at``:
   - clamp to ``detected_at + local max`` (WARNING when it clamps);
   - refuse ``ends_at <= now`` after the clamp (logged, recorded for reporting only);
   - unmapped campaign → record only: the window row is kept with **no entities**,
     so it never acts, its extends find it held, and a mapping saved meanwhile takes
     effect from the next window;
   - ``window_open`` for a ``window_id`` already held → no-op;
   - ``window_extend`` of a known open window → ``ends_at = max(stored, new)`` (never
     shorter; a not-later end is ignored and logged);
   - ``window_extend`` of an unknown window, or of one that already ended locally, with
     ``ends_at > now`` → treated as an open.
3. **Captures the entity set** at open from the local mapping (§8.1 step 3) into
   ``window_entities``. Later mapping edits take effect from the next window.
4. **Stores the frame** (allowlisted record, never raw bytes) with its decision, and
   **advances the cursor** — in the same transaction, so a crash can cause redelivery, never
   loss (§7.1).

**Activity log.** Every received frame, a duplicate included, gets one
``frame`` row in the persistent activity log, written in this same transaction (the payload
itself stays in ``feed_frames``; the row references its ``event_id``).

Only **after the commit** is the hand-off called (the closer's ``wake``), which runs the
executor. No platform call ever happens inside this module.

``event`` frames are recorded and never touch a window (§8.7). Frames from before a
campaign's registration need no special case: they go through the same rules (an
expired one is refused, a still-running one on a mapped campaign is honoured).
"""

from __future__ import annotations

import inspect
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from agent.activity.recorder import current_transport
from agent.db import Database
from agent.db.database import META_FEED_CURSOR
from agent.engine.clock import Clock, ts
from agent.engine.max_window import read_stored_conn
from agent.feed.frames import (
    Event,
    WindowExtend,
    WindowOpen,
    clamp_window,
    expired_on_receipt,
)

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder

logger = logging.getLogger(__name__)

ReplayableFrame = Event | WindowOpen | WindowExtend


class Decision(StrEnum):
    DUPLICATE = "duplicate"  # not stored again, cursor unchanged
    RECORDED = "recorded"  # detection event (§8.7)
    REFUSED_EXPIRED = "refused_expired"  # ends_at <= now after the clamp
    UNMAPPED = "unmapped"  # no local mapping: record only
    OPENED = "opened"
    REOPENED = "reopened"  # an extend for a window that had ended locally
    EXTENDED = "extended"
    NOT_LATER = "extend_not_later"  # an extend never shortens a window
    ALREADY_HELD = "open_already_held"  # window_open for a window_id we hold
    MISMATCH = "campaign_mismatch"  # a frame tried to move a window to another campaign

    @property
    def changes_windows(self) -> bool:
        return self in (Decision.OPENED, Decision.REOPENED, Decision.EXTENDED)


@dataclass(frozen=True)
class IntakeResult:
    event_id: int
    frame_type: str
    decision: Decision
    window_id: str | None = None
    ends_at: datetime | None = None
    clamped: bool = False
    entities: int = 0
    #: Entities captured at open, per platform and role (activity log detail).
    by_platform: dict[str, dict[str, int]] | None = field(default=None, compare=False)


HandOff = Callable[[IntakeResult], Awaitable[None] | None]


class WindowIntake:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        *,
        max_window: timedelta,
        hand_off: HandOff | None = None,
        activity: ActivityRecorder | None = None,
    ) -> None:
        if max_window <= timedelta(0):
            raise ValueError("max_window must be positive")
        self._db = db
        self._clock = clock
        #: The env / default ceiling (OBSIDIO_MAX_WINDOW_MINUTES). The Settings value
        #: may shorten it; it is read per frame, in the frame's transaction.
        self._max_window = max_window
        self._hand_off = hand_off
        self._activity = activity

    def cursor(self) -> int:
        value = self._db.get_meta(META_FEED_CURSOR)
        return int(value) if value else 0

    async def handle(self, frame: ReplayableFrame) -> IntakeResult:
        """Process one frame (one transaction), then hand off if it changed a window."""
        result = self.process(frame)
        if result.decision.changes_windows and self._hand_off is not None:
            outcome = self._hand_off(result)
            if inspect.isawaitable(outcome):
                await outcome
        return result

    def process(self, frame: ReplayableFrame) -> IntakeResult:
        """The transactional part of :meth:`handle`. Never calls a platform."""
        if not isinstance(frame, (Event, WindowOpen, WindowExtend)):
            raise TypeError(f"not a replayable frame: {type(frame).__name__}")
        now = self._clock.now()
        with self._db.transaction() as conn:
            limit = self._limit(conn)
            hwm_raw = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (META_FEED_CURSOR,)
            ).fetchone()
            hwm = int(hwm_raw["value"]) if hwm_raw and hwm_raw["value"] else 0
            seen = conn.execute(
                "SELECT 1 FROM feed_frames WHERE event_id = ?", (frame.event_id,)
            ).fetchone()
            if frame.event_id <= hwm or seen:
                logger.debug("duplicate frame event_id=%d (cursor %d)", frame.event_id, hwm)
                result = IntakeResult(frame.event_id, frame.type, Decision.DUPLICATE,
                                      window_id=getattr(frame, "window_id", None))
                self._record(conn, frame, result, now, limit, hwm=hwm)
                return result

            if isinstance(frame, Event):
                result = IntakeResult(frame.event_id, frame.type, Decision.RECORDED)
            else:
                result = self._window(conn, frame, now, limit)

            conn.execute(
                "INSERT INTO feed_frames (event_id, type, payload, received_at, decision) "
                "VALUES (?, ?, ?, ?, ?)",
                (frame.event_id, frame.type, json.dumps(frame.to_record(), sort_keys=True),
                 ts(now), result.decision.value),
            )
            self._db.set_meta(conn, META_FEED_CURSOR, frame.event_id)
            self._record(conn, frame, result, now, limit)
        self._log(frame, result)
        return result

    def max_window(self) -> timedelta:
        """The limit the next frame will be clamped to (env ceiling, or a shorter Settings
        value)."""
        with self._db.transaction() as conn:
            return self._limit(conn)

    def _limit(self, conn: sqlite3.Connection) -> timedelta:
        stored = read_stored_conn(conn)
        if stored is not None and timedelta(minutes=stored) < self._max_window:
            return timedelta(minutes=stored)
        return self._max_window

    def _record(self, conn: sqlite3.Connection, frame: ReplayableFrame, result: IntakeResult,
                now: datetime, limit: timedelta, *, hwm: int | None = None) -> None:
        """The frame's activity row, in the intake transaction."""
        if self._activity is None:
            return
        d = result.decision
        detail: dict[str, Any] = {
            "type": frame.type, "spot_ref": frame.spot_ref, "channel": frame.channel,
            "detected_at": ts(frame.detected_at), "transport": current_transport(),
        }
        window_id = getattr(frame, "window_id", None)
        if isinstance(frame, (WindowOpen, WindowExtend)):
            detail["ends_at_frame"] = ts(frame.ends_at)
            if result.ends_at is not None:
                detail["ends_at"] = ts(result.ends_at)
            if result.clamped:
                detail["clamped"] = True
                detail["max_window_minutes"] = int(limit.total_seconds() // 60)
        if d in (Decision.OPENED, Decision.REOPENED, Decision.UNMAPPED):
            detail["entities"] = result.entities
            detail["platforms"] = result.by_platform or {}
        if hwm is not None:
            detail["cursor"] = hwm
        what = {
            Decision.DUPLICATE: "duplicate, ignored (already processed)",
            Decision.RECORDED: "detection recorded (record-only, §8.7)",
            Decision.REFUSED_EXPIRED: "refused: the window had already ended on receipt",
            Decision.UNMAPPED: "campaign not mapped: window recorded with no entities",
            Decision.OPENED: f"window opened, {result.entities} entities",
            Decision.REOPENED: f"window re-opened, {result.entities} entities",
            Decision.EXTENDED: "window extended",
            Decision.NOT_LATER: "extend ignored: not later than the stored end",
            Decision.ALREADY_HELD: "open ignored: window already held",
            Decision.MISMATCH: "ignored: names another campaign than its window",
        }[d]
        until = f" until {detail['ends_at']}" if "ends_at" in detail and d.changes_windows else ""
        self._activity.add(conn, self._activity.make(
            "frame", frame.type, actor="feed", at=now,
            summary=f"{frame.type} event {frame.event_id}: {what}{until}"
                    + (" [clamped]" if result.clamped and d.changes_windows else ""),
            campaign_ref=frame.campaign_ref, window_id=window_id, event_id=frame.event_id,
            result=d.value, detail=detail,
        ))

    # --- window semantics (§8.1) --------------------------------------------------------

    def _window(
        self, conn: sqlite3.Connection, frame: WindowOpen | WindowExtend, now: datetime,
        limit: timedelta,
    ) -> IntakeResult:
        clamp = clamp_window(frame, limit)
        base: dict[str, Any] = dict(
            event_id=frame.event_id, frame_type=frame.type, window_id=frame.window_id,
            ends_at=clamp.ends_at, clamped=clamp.clamped,
        )
        if expired_on_receipt(clamp.ends_at, now):
            return IntakeResult(decision=Decision.REFUSED_EXPIRED, **base)

        row = conn.execute(
            "SELECT * FROM windows WHERE window_id = ?", (frame.window_id,)
        ).fetchone()
        if row is not None and row["campaign_ref"] != frame.campaign_ref:
            logger.warning(
                "%s window_id=%s names campaign %s but the window belongs to %s; ignored",
                frame.type, frame.window_id, frame.campaign_ref, row["campaign_ref"],
            )
            return IntakeResult(decision=Decision.MISMATCH, **base)

        if isinstance(frame, WindowOpen):
            if row is not None:
                return IntakeResult(decision=Decision.ALREADY_HELD, **base)
            return self._open(conn, frame, clamp.ends_at, clamp.raw_ends_at, now, base)

        # window_extend
        if row is not None and row["state"] == "open":
            if ts(clamp.ends_at) <= row["ends_at"]:
                return IntakeResult(decision=Decision.NOT_LATER, **base)
            conn.execute(
                "UPDATE windows SET ends_at = ?, ends_at_raw = ?, last_detected_at = ?, "
                "last_event_id = ? WHERE window_id = ?",
                (ts(clamp.ends_at), ts(clamp.raw_ends_at), ts(frame.detected_at),
                 frame.event_id, frame.window_id),
            )
            return IntakeResult(decision=Decision.EXTENDED, **base)
        # Unknown, or ended locally: treated as an open with the frame's fields.
        return self._open(
            conn, frame, clamp.ends_at, clamp.raw_ends_at, now, base, reopen=row is not None
        )

    def _open(
        self,
        conn: sqlite3.Connection,
        frame: WindowOpen | WindowExtend,
        ends_at: datetime,
        raw_ends_at: datetime,
        now: datetime,
        base: dict[str, Any],
        *,
        reopen: bool = False,
    ) -> IntakeResult:
        entities = conn.execute(
            "SELECT e.platform, b.auth_slot_id, e.account_id, e.entity_id, e.role "
            "FROM mapping_entities e JOIN mapping_bindings b ON b.id = e.binding_id "
            "WHERE b.campaign_ref = ? ORDER BY e.platform, e.role, e.entity_id",
            (frame.campaign_ref,),
        ).fetchall()
        # A window of an unmapped campaign is still recorded (window row, no entities), so
        # its extends find it held and a mapping saved meanwhile takes effect from the next
        # window, as every other mapping edit does. It can never act: it has no entities.
        values = (
            frame.campaign_ref, frame.spot_ref, frame.channel, ts(frame.detected_at),
            ts(frame.detected_at), ts(ends_at), ts(raw_ends_at), frame.event_id,
            frame.event_id, ts(now),
        )
        if reopen:
            # The earlier run of this window was restored already; this is a new open of the
            # same window_id (created_at = this open), with a fresh entity set.
            conn.execute("DELETE FROM window_entities WHERE window_id = ?", (frame.window_id,))
            conn.execute(
                "UPDATE windows SET campaign_ref = ?, spot_ref = ?, channel = ?, detected_at = ?, "
                "last_detected_at = ?, ends_at = ?, ends_at_raw = ?, opened_event_id = ?, "
                "last_event_id = ?, created_at = ?, state = 'open', closed_at = NULL "
                "WHERE window_id = ?",
                (*values, frame.window_id),
            )
        else:
            conn.execute(
                "INSERT INTO windows (campaign_ref, spot_ref, channel, detected_at, "
                "last_detected_at, ends_at, ends_at_raw, opened_event_id, last_event_id, "
                "created_at, window_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
                (*values, frame.window_id),
            )
        conn.executemany(
            "INSERT INTO window_entities (window_id, platform, auth_slot_id, account_id, "
            "entity_id, role) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (frame.window_id, e["platform"], e["auth_slot_id"], e["account_id"],
                 e["entity_id"], e["role"])
                for e in entities
            ],
        )
        by_platform: dict[str, dict[str, int]] = {}
        for e in entities:
            counts = by_platform.setdefault(e["platform"], {"triggered": 0, "untriggered": 0})
            counts[e["role"]] += 1
        if not entities:
            return IntakeResult(decision=Decision.UNMAPPED, by_platform=by_platform, **base)
        decision = Decision.REOPENED if reopen else Decision.OPENED
        return IntakeResult(decision=decision, entities=len(entities), by_platform=by_platform,
                            **base)

    @staticmethod
    def _log(frame: ReplayableFrame, result: IntakeResult) -> None:
        d = result.decision
        if d in (Decision.RECORDED,):
            logger.debug("recorded event %d", frame.event_id)
        elif d in (Decision.OPENED, Decision.REOPENED, Decision.EXTENDED):
            logger.info(
                "%s window %s (campaign %s) until %s%s%s", d.value, result.window_id,
                frame.campaign_ref, ts(result.ends_at) if result.ends_at else "?",
                " [clamped]" if result.clamped else "",
                # An extend keeps the set captured at open; only an open captures one.
                "" if d is Decision.EXTENDED else f", {result.entities} entities",
            )
        elif d is Decision.REFUSED_EXPIRED:
            # DEBUG per frame. The feed sink logs one summary per replay drain (INFO on
            # a first sync, WARNING otherwise) and a WARNING for a live frame refused.
            logger.debug(
                "%s event_id=%d window %s: %s", frame.type, frame.event_id, result.window_id,
                d.value,
            )
        elif d is Decision.UNMAPPED:
            logger.info(
                "%s for unmapped campaign %s recorded with no entities (window %s)",
                frame.type, frame.campaign_ref, result.window_id,
            )
        else:
            logger.warning(
                "%s event_id=%d window %s: %s", frame.type, frame.event_id, result.window_id,
                d.value,
            )


__all__ = ["WindowIntake", "IntakeResult", "Decision", "ReplayableFrame"]
