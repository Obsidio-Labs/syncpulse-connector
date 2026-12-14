"""The window executor: makes the platforms match the engine's desired state.

One pass (:meth:`Executor.run_due`) repeats short rounds until nothing is due:

1. **Plan** in one transaction: close expired windows (:func:`close_expired_windows`), write
   every managed entity's desired state, and read what is due (:mod:`agent.engine.state`).
2. **Act** with no transaction open: read-then-act through the entity's connector
   (``enable``/``pause`` are idempotent, §8.3 "reconcile against the actual platform state").
   Platforms run concurrently and independently; inside a platform, triggered entities go
   before untriggered ones.
3. **Record** each result in its own transaction as soon as the call returns, so a crash
   loses at most the call in flight (which the restart re-asserts).

Round 1 enables a new window's triggered entities. Their recorded successes pass the
platform's gate, so round 2 pauses that platform's untriggered entities (§8.3: "pause … only
if all of that platform's triggered enables succeeded"). A platform whose gate has not
passed leaves its untriggered entities running; a platform with no triggered entity passes at
once and pauses on open.

**Errors** never leave this module (fail-soft, PLAN invariant): a ``ConnectorError`` is
recorded with its code, an unexpected exception as ``PLATFORM_ERROR``, a missing connector as
``MISCONFIGURED`` / ``AWAITING_REGISTRATION``. Retries follow :mod:`agent.engine.state`.

**DRY_RUN** (§8.9) lives in the connectors: they run the full read and decision path, log
``DRY RUN: would …`` and make no mutating call. The executor runs the identical path, records
the outcome as ``dry_run``, and warns once per pass that nothing is really switched.

**Activity log.** Each action runs in a call scope, so every platform call it
makes (the read of read-then-act, the write) is captured; those call rows and the action's
decision row (outcome, §9.1 code, retry time, the window it belongs to) are written in the
transaction that records the result. A triggered action also logs the pause gate of its
platform in each open window: ``d8_gate_held`` when it failed (the untriggered entities stay
running), ``d8_gate_passed`` once when the last triggered enable succeeded.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from agent.activity.calls import call_scope
from agent.connectors.base import Connector, ConnectorError, ConnectorResult
from agent.engine import state
from agent.engine.clock import Clock, ts
from agent.engine.closer import close_expired_windows

if TYPE_CHECKING:
    import sqlite3

    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database

logger = logging.getLogger(__name__)


class ConnectorSource(Protocol):
    """What the engine needs from :class:`agent.connectors.registry.ConnectorRegistry`."""

    def get_with_reason(
        self, auth_slot_id: str | None, platform: str, account_id: str | None
    ) -> tuple[Connector | None, Any]: ...


@dataclass(frozen=True)
class ActionRecord:
    """One platform action and its outcome (for logs, the UI, and tests)."""

    key: state.EntityKey
    role: str
    desired: str
    restore: bool
    outcome: str  # success | skipped | dry_run | failed
    code: str | None
    message: str
    at: datetime
    retry_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.outcome != "failed"


class Executor:
    #: Rounds per pass. Two are enough for an open (triggered, then untriggered); the rest is
    #: slack for windows that land mid-pass. Anything still due is picked up by the closer's
    #: next wake (its deadline is then "now").
    MAX_ROUNDS = 4

    def __init__(
        self,
        db: Database,
        connectors: ConnectorSource,
        clock: Clock,
        *,
        dry_run: bool,
        on_action: Callable[[ActionRecord], None] | None = None,
        activity: ActivityRecorder | None = None,
    ) -> None:
        self._db = db
        self._connectors = connectors
        self._clock = clock
        self.dry_run = dry_run
        self._on_action = on_action
        self._activity = activity
        self._trigger: str | None = None
        self._lock = asyncio.Lock()

    @property
    def activity(self) -> ActivityRecorder | None:
        return self._activity

    @property
    def db(self) -> Database:
        return self._db

    @property
    def clock(self) -> Clock:
        return self._clock

    async def run_due(self, *, force_all: bool = False,
                      trigger: str | None = None) -> list[ActionRecord]:
        """Run one pass. ``force_all`` makes every managed entity due first (§8.4 restart).
        ``trigger`` names the pass in the activity log (``restart``)."""
        async with self._lock:
            self._trigger = trigger
            try:
                return await self._pass(force_all)
            finally:
                self._trigger = None

    async def _pass(self, force_all: bool) -> list[ActionRecord]:
        records: list[ActionRecord] = []
        for round_no in range(self.MAX_ROUNDS):
            now = self._clock.now()
            with self._db.transaction() as conn:
                close_expired_windows(conn, now, activity=self._activity)
                state.sync_desired(conn, now, force_all=force_all and round_no == 0)
                due = state.due_entities(conn, now)
            if not due:
                break
            if self.dry_run and round_no == 0:
                logger.warning(
                    "DRY RUN active: %d platform action(s) due; connectors read state and "
                    "log what they would do, nothing is switched", len(due),
                )
            records.extend(await self._act_all(due))
        return records

    async def _act_all(self, due: list[state.DueEntity]) -> list[ActionRecord]:
        by_platform: dict[str, list[state.DueEntity]] = defaultdict(list)
        for item in due:  # already ordered: triggered first, then by identity
            by_platform[item.key.platform].append(item)

        async def run_platform(items: list[state.DueEntity]) -> list[ActionRecord]:
            return [await self._act(item) for item in items]

        results = await asyncio.gather(*(run_platform(v) for _, v in sorted(by_platform.items())))
        return [r for platform_results in results for r in platform_results]

    async def _act(self, due: state.DueEntity) -> ActionRecord:
        started = self._clock.now()
        key = due.key
        verb = "enable" if due.desired == state.ENABLED else "pause"
        code: str | None = None
        message = ""
        outcome: str
        with call_scope(self._activity, actor="engine", purpose=verb, platform=key.platform,
                        account=key.account_id, entity=key.entity_id) as scope:
            try:
                connector, reason = self._connectors.get_with_reason(
                    due.auth_slot_id, key.platform, key.account_id
                )
            except Exception as exc:  # noqa: BLE001 — fail-soft
                connector, reason = None, f"connector lookup failed: {exc}"
            if connector is None:
                code = _reason_code(reason)
                message = f"no connector for auth slot {due.auth_slot_id} ({reason})"
                outcome = "failed"
            else:
                try:
                    call = connector.enable if verb == "enable" else connector.pause
                    result = await call(key.entity_id)
                    outcome = (
                        "dry_run"
                        if self.dry_run and result is ConnectorResult.SUCCESS
                        else ("skipped" if result is ConnectorResult.SKIPPED else "success")
                    )
                except ConnectorError as exc:
                    outcome, code, message = "failed", exc.code.value, exc.message
                except Exception as exc:  # noqa: BLE001 — never raised into the activation path
                    logger.exception("unexpected error on %s %s", verb, key)
                    outcome, code = "failed", "PLATFORM_ERROR"
                    message = f"unexpected {type(exc).__name__}: {exc}"
            # The call rows are claimed here and written with the decision row below.
            call_rows = scope.take(code=code if connector is not None else None)

        now = self._clock.now()
        retry_at = None
        with self._db.transaction() as conn:
            if outcome == "failed":
                retry_at = state.record_failure(
                    conn, due, code=code or "PLATFORM_ERROR", message=message, now=now,
                    started_at=started,
                )
            else:
                state.record_success(conn, due, result=outcome, now=now)
            if self._activity is not None:
                self._log_action(conn, due, verb, outcome, code, message, retry_at, now,
                                 call_rows)

        record = ActionRecord(
            key=key, role=due.role, desired=due.desired, restore=due.restore,
            outcome=outcome, code=code, message=message, at=now, retry_at=retry_at,
        )
        kind = "restore" if due.restore else "window"
        if outcome == "failed":
            logger.warning(
                "%s %s (%s, %s) failed: %s %s; %s", verb, key, due.role, kind, code, message,
                f"retry at {retry_at.isoformat()}" if retry_at else "not retried",
            )
        else:
            logger.info("%s %s (%s, %s): %s", verb, key, due.role, kind, outcome)
        if self._on_action is not None:
            try:
                self._on_action(record)
            except Exception:  # noqa: BLE001
                logger.exception("on_action hook failed")
        return record


    # --- activity log -------------------------------------------------------

    def _log_action(self, conn: sqlite3.Connection, due: state.DueEntity, verb: str,
                    outcome: str, code: str | None, message: str, retry_at: datetime | None,
                    now: datetime, call_rows: list[dict[str, Any]]) -> None:
        activity = self._activity
        assert activity is not None
        key = due.key
        window_id, campaign_ref, phase = attribute_action(conn, key, restore=due.restore,
                                                          now=now)
        actor = "closer" if phase == "restore" else "engine"
        for row in call_rows:  # the calls belong to the same window and campaign
            row.update(actor=actor, campaign_ref=campaign_ref, window_id=window_id)
        where = {"in_window": "window open", "restore": "window end",
                 "baseline": "baseline"}[phase]
        if self._trigger == "restart":
            where += ", restart re-assert"
        if outcome == "failed":
            tail = (f": failed {code}: {message}; "
                    + (f"retry at {ts(retry_at)}" if retry_at else "not retried"))
        else:
            tail = {"success": ": done", "skipped": ": already there, skipped",
                    "dry_run": ": DRY RUN, simulated (no mutating call)"}[outcome]
        detail: dict[str, Any] = {"phase": phase, "role": due.role, "desired": due.desired,
                                  "restore": due.restore, "attempt": due.attempts + 1,
                                  "calls": len(call_rows)}
        if self._trigger:
            detail["trigger"] = self._trigger
        if message:
            detail["message"] = message[:500]
        if outcome == "failed":
            detail["retry_at"] = ts(retry_at) if retry_at else None
        rows = [*call_rows, activity.make(
            "decision", verb, actor=actor, at=now,
            summary=f"{verb} {key} ({due.role}, {where}){tail}",
            campaign_ref=campaign_ref, window_id=window_id, platform=key.platform,
            account=key.account_id, entity=key.entity_id, code=code, result=outcome,
            detail=detail,
        )]
        if due.role == state.TRIGGERED and phase == "in_window":
            rows.extend(self._gate_rows(conn, key, outcome, code, retry_at, now))
        activity.add(conn, *rows)

    def _gate_rows(self, conn: sqlite3.Connection, key: state.EntityKey, outcome: str,
                   code: str | None, retry_at: datetime | None, now: datetime
                   ) -> list[dict[str, Any]]:
        """The pause gate of the action's platform, in every open window holding it."""
        activity = self._activity
        assert activity is not None
        out: list[dict[str, Any]] = []
        for w in conn.execute(
            "SELECT DISTINCT w.window_id, w.campaign_ref FROM window_entities we "
            "JOIN windows w ON w.window_id = we.window_id "
            "WHERE w.state = 'open' AND w.ends_at > ? AND we.platform = ? "
            "AND we.account_id = ? AND we.entity_id = ? AND we.role = 'triggered'",
            (ts(now), key.platform, key.account_id, key.entity_id),
        ).fetchall():
            waiting = conn.execute(
                "SELECT COUNT(*) FROM window_entities WHERE window_id = ? AND platform = ? "
                "AND role = 'untriggered'", (w["window_id"], key.platform)).fetchone()[0]
            if not waiting:
                continue  # nothing waits on this gate
            plural = "y" if waiting == 1 else "ies"
            common = dict(at=now, campaign_ref=w["campaign_ref"], window_id=w["window_id"],
                          platform=key.platform)
            if outcome == "failed":
                retry = (f"until it succeeds (retry at {ts(retry_at)})" if retry_at
                         else "(the enable is not retried)")
                out.append(activity.make(
                    "decision", "d8_gate_held", actor="engine", result="held", code=code,
                    summary=f"pause gate held on {key.platform}: triggered {key} failed "
                            f"({code}), so {waiting} untriggered entit{plural} keep running "
                            f"{retry}",
                    detail={"triggered": str(key), "untriggered": waiting,
                            "retry_at": ts(retry_at) if retry_at else None}, **common))
                continue
            if not state.gate_passed(conn, w["window_id"], key.platform):
                continue
            already = conn.execute(
                "SELECT 1 FROM activity WHERE campaign_ref IS ? AND event = 'd8_gate_passed' "
                "AND window_id = ? AND platform = ? LIMIT 1",
                (w["campaign_ref"], w["window_id"], key.platform)).fetchone()
            if already:
                continue
            out.append(activity.make(
                "decision", "d8_gate_passed", actor="engine", result="passed",
                summary=f"pause gate passed on {key.platform}: every triggered enable "
                        f"succeeded, so {waiting} untriggered entit{plural} are paused next",
                detail={"untriggered": waiting}, **common))
        return out


def attribute_action(conn: sqlite3.Connection, key: state.EntityKey, *, restore: bool,
                     now: datetime) -> tuple[str | None, str | None, str]:
    """``(window_id, campaign_ref, phase)`` of an action: the Live Monitor's attribution
    (:func:`agent.dashboard.window_for_action`), read on the transaction's connection."""
    from agent.dashboard import RESTORE_ATTRIBUTION

    ident = (key.platform, key.account_id, key.entity_id)
    if not restore:
        row = conn.execute(
            "SELECT w.window_id, w.campaign_ref FROM window_entities we "
            "JOIN windows w ON w.window_id = we.window_id WHERE w.state = 'open' "
            "AND we.platform = ? AND we.account_id = ? AND we.entity_id = ? "
            "ORDER BY w.ends_at DESC LIMIT 1", ident).fetchone()
        if row:
            return row["window_id"], row["campaign_ref"], "in_window"
        return None, _mapped_campaign(conn, key), "in_window"
    row = conn.execute(
        "SELECT w.window_id, w.campaign_ref FROM window_entities we "
        "JOIN windows w ON w.window_id = we.window_id WHERE w.state = 'closed' "
        "AND w.closed_at >= ? AND we.platform = ? AND we.account_id = ? AND we.entity_id = ? "
        "ORDER BY w.closed_at DESC LIMIT 1", (ts(now - RESTORE_ATTRIBUTION), *ident)).fetchone()
    if row:
        return row["window_id"], row["campaign_ref"], "restore"
    return None, _mapped_campaign(conn, key), "baseline"


def _mapped_campaign(conn: sqlite3.Connection, key: state.EntityKey) -> str | None:
    row = conn.execute(
        "SELECT b.campaign_ref FROM mapping_entities e JOIN mapping_bindings b "
        "ON b.id = e.binding_id WHERE e.platform = ? AND e.account_id = ? AND e.entity_id = ? "
        "ORDER BY b.id LIMIT 1", (key.platform, key.account_id, key.entity_id)).fetchone()
    return row["campaign_ref"] if row else None


def _reason_code(reason: Any) -> str:
    value = getattr(reason, "value", None) or str(reason or "")
    if value.lower() == "awaiting_registration":
        return "AWAITING_REGISTRATION"
    return "MISCONFIGURED"


__all__ = ["Executor", "ActionRecord", "ConnectorSource", "attribute_action"]
