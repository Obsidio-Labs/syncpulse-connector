"""The §8.4 startup path: runs before the feed connection is opened (the runtime
calls it at every start).

1. Restore baseline for every window whose ``ends_at`` has passed (closed here, restored by the
   executor pass below, retried if a platform call fails).
2. Re-assert **baseline** on every mapped entity: triggered paused, untriggered enabled.
3. Except entities of a still-open window, which are re-asserted to their **windowed** state
   through the pause gate: triggered enabled; untriggered paused only where the gate of their
   platform had passed in that window (the persisted per-window result), else left running
   until the triggered enables succeed.

Everything is rebuilt from ``connector.db`` alone (§8.2): no feed, no in-memory state.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from agent.engine.closer import close_expired_windows
from agent.engine.executor import ActionRecord, Executor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RestartReport:
    closed_windows: list[str]
    open_windows: list[str]
    actions: list[ActionRecord] = field(default_factory=list)

    @property
    def failed(self) -> list[ActionRecord]:
        return [a for a in self.actions if not a.ok]


async def restart_reassert(executor: Executor) -> RestartReport:
    db = executor.db
    activity = executor.activity
    now = executor.clock.now()
    with db.transaction() as conn:
        closed = close_expired_windows(conn, now, activity=activity)
        open_now = [
            r["window_id"]
            for r in conn.execute(
                "SELECT window_id FROM windows WHERE state = 'open' ORDER BY ends_at")
        ]
        if activity is not None:
            activity.add(conn, activity.make(
                "decision", "restart_reassert", actor="engine", at=now,
                summary=f"restart re-assert (§8.4) step 1: {len(closed)} expired window(s) "
                        f"closed and restored; steps 2-3: every mapped entity re-asserted "
                        f"(baseline, or windowed through the pause gate for the {len(open_now)} "
                        "window(s) still open), before the feed connects",
                result="started", detail={"closed": closed, "open": open_now},
            ))
    logger.info(
        "restart: %d expired window(s) closed, %d still open; re-asserting every mapped entity",
        len(closed), len(open_now),
    )
    actions = await executor.run_due(force_all=True, trigger="restart")
    report = RestartReport(closed, open_now, actions)
    if activity is not None:
        failed = len(report.failed)
        with db.transaction() as conn:
            activity.add(conn, activity.make(
                "decision", "restart_reassert", actor="engine",
                summary=f"restart re-assert done: {len(actions)} action(s), {failed} failed"
                        + (" (retried)" if failed else ""),
                result="failed" if failed else "done",
                detail={"actions": len(actions), "failed": failed},
            ))
    if report.failed:
        logger.warning(
            "restart re-assert: %d action(s) failed; retried", len(report.failed)
        )
    return report


__all__ = ["restart_reassert", "RestartReport"]
