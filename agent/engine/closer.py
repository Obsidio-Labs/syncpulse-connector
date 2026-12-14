"""The window closer: restores baseline at ``ends_at``, on time, with or without the feed.

§8.2: the restore at ``ends_at`` is driven by a local timer that is independent of the feed
connection, runs at startup before connecting, survives restarts, and is rebuilt from the
persisted window record alone. There is no "stop" message; silence never changes state.

- **Wake-up:** the closer sleeps until the next ``ends_at`` (or the next due retry), not on a fixed
  poll. Intake and mapping saves wake it early, because they can move that deadline. A wake-up
  with nothing due changes nothing. A 60 s backstop re-check guards against a wall-clock jump
  (asyncio timers run on the monotonic clock while ``ends_at`` is wall-clock UTC).
- **At window end (§8.3):** triggered entities are paused and untriggered ones re-enabled,
  *regardless* of earlier results: every entity of the closed window whose desired state is
  now its baseline is made due, even if the engine believes it is already there.
- **Any-open-window:** an entity still referenced by another open window (the same
  campaign's later window, or another campaign mapping it with the same role) keeps its
  windowed state, and is restored only when the last of those windows ends.
- **Retries:** restores retry every error code, indefinitely, at least every 5 min (the
  executor's policy; :func:`agent.engine.state.retry_allowed`).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from agent.engine import state
from agent.engine.clock import Clock, parse_ts, ts

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database
    from agent.engine.executor import ActionRecord, Executor

logger = logging.getLogger(__name__)

#: Upper bound on one sleep, so a wall-clock jump can delay a restore by at most this.
BACKSTOP = timedelta(seconds=60)


def close_expired_windows(conn: sqlite3.Connection, now: datetime, *,
                          activity: ActivityRecorder | None = None) -> list[str]:
    """Close every open window with ``ends_at <= now`` and make its entities due for their
    restore. Returns the closed window ids. Runs inside the caller's transaction, which also
    gets one ``window_closed`` activity row per window."""
    now_s = ts(now)
    expired_rows = conn.execute(
        "SELECT window_id, campaign_ref, ends_at FROM windows WHERE state = 'open' "
        "AND ends_at <= ? ORDER BY ends_at, window_id",
        (now_s,),
    ).fetchall()
    expired = [r["window_id"] for r in expired_rows]
    if not expired:
        return []
    marks = ",".join("?" for _ in expired)
    conn.execute(
        f"UPDATE windows SET state = 'closed', closed_at = ? WHERE window_id IN ({marks})",
        (now_s, *expired),
    )
    keys = {
        state.EntityKey(r["platform"], r["account_id"], r["entity_id"])
        for r in conn.execute(
            f"SELECT platform, account_id, entity_id FROM window_entities "
            f"WHERE window_id IN ({marks})",
            tuple(expired),
        )
    }
    # Make the managed rows exist and carry their new desired state first, then force the
    # restore edge on the ones that are back at baseline (not held by another open window).
    managed = state.sync_desired(conn, now)
    restore = [k for k in keys if k in managed and not managed[k].is_windowed]
    state.mark_due(conn, restore, now)
    for window_id in expired:
        logger.info("window %s ended at %s: restoring baseline", window_id, now_s)
    held = sorted(str(k) for k in keys if k in managed and managed[k].is_windowed)
    if held:
        logger.info("kept windowed (another open window holds them): %s", ", ".join(held))
    if activity is not None:
        for r in expired_rows:
            members = {
                state.EntityKey(e["platform"], e["account_id"], e["entity_id"])
                for e in conn.execute(
                    "SELECT platform, account_id, entity_id FROM window_entities "
                    "WHERE window_id = ?", (r["window_id"],))
            }
            restoring = sorted(str(k) for k in members if k in restore)
            kept = sorted(str(k) for k in members if k in managed and managed[k].is_windowed)
            activity.add(conn, activity.make(
                "decision", "window_closed", actor="closer", at=now,
                summary=f"window ended (ends_at {r['ends_at']}): restoring baseline for "
                        f"{len(restoring)} entit{'y' if len(restoring) == 1 else 'ies'}"
                        + (f", {len(kept)} kept windowed by another open window"
                           if kept else ""),
                campaign_ref=r["campaign_ref"], window_id=r["window_id"], result="closed",
                detail={"ends_at": r["ends_at"], "closed_at": now_s, "restoring": restoring,
                        "kept_windowed": kept},
            ))
    return expired


Waiter = Callable[[float | None, asyncio.Event], Awaitable[None]]


async def _default_wait(timeout: float | None, wake: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(wake.wait(), timeout)
    except TimeoutError:
        pass


class Closer:
    """Runs the executor at every window end and every due retry."""

    def __init__(
        self,
        db: Database,
        executor: Executor,
        clock: Clock,
        *,
        wait: Waiter | None = None,
        backstop: timedelta = BACKSTOP,
    ) -> None:
        self._db = db
        self._executor = executor
        self._clock = clock
        self._wait = wait or _default_wait
        self._backstop = backstop
        self._wake = asyncio.Event()

    def wake(self, *_: object) -> None:
        """Re-plan now (a frame or a mapping save may have moved the next deadline)."""
        self._wake.set()

    def next_wake_at(self) -> datetime | None:
        """The earliest of the next open window's ``ends_at`` and the next due retry."""
        rows = self._db.query(
            "SELECT MIN(t) AS t FROM ("
            "  SELECT MIN(ends_at) AS t FROM windows WHERE state = 'open'"
            "  UNION ALL"
            "  SELECT MIN(next_retry_at) FROM entity_state WHERE next_retry_at IS NOT NULL)"
        )
        value = rows[0]["t"] if rows else None
        return parse_ts(value) if value else None

    def seconds_until_next(self) -> float | None:
        nxt = self.next_wake_at()
        if nxt is None:
            return self._backstop.total_seconds()
        delay = (nxt - self._clock.now()).total_seconds()
        return max(0.0, min(delay, self._backstop.total_seconds()))

    async def run_once(self) -> list[ActionRecord]:
        return await self._executor.run_due()

    async def run(self, stop: asyncio.Event) -> None:
        """Loop until ``stop`` is set. Never raises: an unexpected error is logged and the
        loop carries on, because the restore guarantee must outlive any one bad pass."""
        async def relay_stop() -> None:
            await stop.wait()
            self._wake.set()

        relay = asyncio.create_task(relay_stop())
        try:
            while not stop.is_set():
                # Clear before the pass: a wake that lands during the pass re-runs it at once.
                self._wake.clear()
                try:
                    await self.run_once()
                except Exception:  # noqa: BLE001
                    logger.exception("closer pass failed; retrying")
                if stop.is_set():
                    break
                try:
                    timeout = self.seconds_until_next()
                except Exception:  # noqa: BLE001
                    logger.exception("closer could not read the next deadline")
                    timeout = self._backstop.total_seconds()
                await self._wait(timeout, self._wake)
        finally:
            relay.cancel()


__all__ = ["Closer", "close_expired_windows", "BACKSTOP"]
