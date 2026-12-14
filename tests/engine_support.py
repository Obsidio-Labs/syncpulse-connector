"""Shared fakes for the engine tests: fake clock, fake platforms, wiring.

No network: the fake connectors keep platform state in memory. They honour the real
connector contract (read-then-act, ``SKIPPED`` when already there, ``ConnectorError`` on
failure) and the DRY_RUN contract (read, decide, no mutation, ``SUCCESS``), and they record
every call and every *mutation* separately, so a test can assert "zero mutating calls".
"""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent.activity.recorder import ActivityRecorder
from agent.connectors.base import (
    Connector,
    ConnectorError,
    ConnectorErrorCode,
    ConnectorResult,
    EntityState,
    EntityStatus,
    HealthcheckResult,
)
from agent.db import Database
from agent.engine.clock import ts
from agent.engine.closer import Closer
from agent.engine.executor import Executor
from agent.engine.intake import WindowIntake
from agent.engine.mapping_store import MappingStore
from agent.feed.frames import parse_frame

T0 = datetime(2026, 11, 17, 12, 0, 0, tzinfo=UTC)

CREF_A = "5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30"
CREF_B = "8a1f3c5e-7b9d-4e2f-a6c8-0d2e4f6a8b1c"
CREF_C = "1c3e5a7b-9d0f-4b2c-8e4a-6f8a0c2e4b6d"
SPOT_1 = "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59"
SPOT_2 = "7e2a9c41-3d5b-4f0e-8a1c-6b9d2e4f7a13"

GOOGLE_ACCT = "4440001111"
META_ACCT = "101000000000001"
DV360_ACCT = "900000746"
TIKTOK_ACCT = "7000000000000009506"
ACCOUNTS = {"google_ads": GOOGLE_ACCT, "meta": META_ACCT, "dv360": DV360_ACCT,
            "tiktok": TIKTOK_ACCT}


def wid(n: int) -> str:
    return f"c3a1e6f2-8b4d-4e7a-9c2f-{n:012d}"


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        self._now += timedelta(**kwargs)
        return self._now

    def set(self, value: datetime) -> None:
        self._now = value


Key = tuple[str, str, str]  # (platform, account, entity_id)


class World:
    """In-memory platforms. ``status`` values: active | paused | draft | archived."""

    def __init__(self) -> None:
        self.status: dict[Key, str] = {}
        self.names: dict[Key, str] = {}
        self.owner: dict[Key, str] = {}
        self.calls: list[tuple[str, str, str]] = []  # (platform, entity_id, op)
        self.mutations: list[tuple[str, str, str]] = []  # (platform, entity_id, new status)
        self._queued: dict[tuple[str, str, str], deque] = defaultdict(deque)
        self._always: dict[tuple[str, str, str], Any] = {}
        self.hooks: dict[tuple[str, str, str], Any] = {}

    def add(self, platform: str, entity_id: str, status: str, *, account: str | None = None,
            name: str | None = None, owner: str | None = None) -> None:
        account = account or ACCOUNTS[platform]
        key = (platform, account, entity_id)
        self.status[key] = status
        self.names[key] = name or f"{platform} {entity_id}"
        self.owner[key] = owner or account

    def get(self, platform: str, entity_id: str, account: str | None = None) -> str | None:
        return self.status.get((platform, account or ACCOUNTS[platform], entity_id))

    def fail(self, platform: str, entity_id: str, op: str, *errors: Any) -> None:
        """Queue errors for the next calls of ``op`` (enable | pause | get_state)."""
        self._queued[(platform, entity_id, op)].extend(errors)

    def fail_always(self, platform: str, entity_id: str, op: str, error: Any) -> None:
        self._always[(platform, entity_id, op)] = error

    def heal(self, platform: str, entity_id: str, op: str) -> None:
        self._always.pop((platform, entity_id, op), None)
        self._queued.pop((platform, entity_id, op), None)

    def ops(self, op: str | None = None) -> list[tuple[str, str]]:
        return [(o, e) for (_, e, o) in self.calls if op is None or o == op]

    async def _before(self, platform: str, entity_id: str, op: str) -> None:
        self.calls.append((platform, entity_id, op))
        hook = self.hooks.get((platform, entity_id, op))
        if hook is not None:
            out = hook()
            if inspect.isawaitable(out):
                await out
        queue = self._queued.get((platform, entity_id, op))
        if queue:
            raise queue.popleft()
        always = self._always.get((platform, entity_id, op))
        if always is not None:
            raise always


def err(code: str, message: str = "boom") -> ConnectorError:
    return ConnectorError(ConnectorErrorCode(code), message)


_STATUS = {"active": EntityStatus.ACTIVE, "paused": EntityStatus.PAUSED,
           "draft": EntityStatus.DRAFT, "archived": EntityStatus.ARCHIVED}


class FakeConnector(Connector):
    def __init__(self, world: World, platform: str, account: str, *, dry_run: bool) -> None:
        self.world = world
        self.platform = platform
        self.account = account
        self.dry_run = dry_run

    async def enable(self, entity_id: str) -> ConnectorResult:
        return await self._to(entity_id, "enable", "active")

    async def pause(self, entity_id: str) -> ConnectorResult:
        return await self._to(entity_id, "pause", "paused")

    async def _to(self, entity_id: str, op: str, target: str) -> ConnectorResult:
        await self.world._before(self.platform, entity_id, op)
        key = (self.platform, self.account, entity_id)
        current = self.world.status.get(key)
        if current is None or current == "archived":
            raise err("CAMPAIGN_NOT_FOUND", f"{entity_id} not found")
        if current == target:
            return ConnectorResult.SKIPPED
        if self.dry_run:
            return ConnectorResult.SUCCESS
        self.world.status[key] = target
        self.world.mutations.append((self.platform, entity_id, target))
        return ConnectorResult.SUCCESS

    async def get_state(self, entity_id: str) -> EntityState:
        await self.world._before(self.platform, entity_id, "get_state")
        key = (self.platform, self.account, entity_id)
        if key not in self.world.status:
            raise err("CAMPAIGN_NOT_FOUND", f"{entity_id} not found")
        raw = self.world.status[key]
        return EntityState(entity_id, _STATUS.get(raw, EntityStatus.OTHER), raw.upper(),
                           self.world.names.get(key), self.world.owner.get(key, self.account))

    async def healthcheck(self) -> HealthcheckResult:
        return HealthcheckResult(ok=True, detail="fake")

    async def fetch_metrics(self, account_id, entity_ids, date_from, date_to,  # pragma: no cover
                            **kw):
        return []


class FakeConnectors:
    """Stands in for ConnectorRegistry.get_with_reason."""

    def __init__(self, world: World, *, dry_run: bool) -> None:
        self.world = world
        self.dry_run = dry_run
        self.missing_slots: set[str] = set()
        self.lookups = 0

    def get_with_reason(self, auth_slot_id, platform, account_id):
        self.lookups += 1
        if auth_slot_id in self.missing_slots:
            return None, "awaiting_registration"
        return FakeConnector(self.world, platform, account_id, dry_run=self.dry_run), None


def frame(kind: str, event_id: int, *, window: int = 1, campaign: str = CREF_A,
          detected_at: datetime, ends_at: datetime | None = None, spot: str = SPOT_1,
          channel: str = "Pro TV", now: datetime | None = None):
    data: dict[str, Any] = {"type": kind, "event_id": event_id, "campaign_ref": campaign,
                            "spot_ref": spot, "channel": channel,
                            "detected_at": ts(detected_at)}
    if kind != "event":
        data["window_id"] = wid(window)
        data["ends_at"] = ts(ends_at)
    return parse_frame(data, now=now or detected_at)


class Engine:
    """The engine wired on a real connector.db with fakes around it."""

    def __init__(self, path: Path, *, dry_run: bool = False, world: World | None = None,
                 clock: FakeClock | None = None, max_window_minutes: int = 60,
                 auto_run: bool = True, activity: bool = True) -> None:
        self.path = path
        self.db = Database(path)
        self.clock = clock or FakeClock()
        self.world = world or World()
        self.dry_run = dry_run
        # Every engine test also runs the activity log (it must never change
        # an engine outcome); activity=False runs the engine without it.
        self.activity = ActivityRecorder(dry_run=dry_run, clock=self.clock) if activity else None
        if self.activity is not None:
            self.activity.attach(self.db)
        self.connectors = FakeConnectors(self.world, dry_run=dry_run)
        self.executor = Executor(self.db, self.connectors, self.clock, dry_run=dry_run,
                                 activity=self.activity)
        self.waits: list[float | None] = []
        self.closer = Closer(self.db, self.executor, self.clock, wait=self._fake_wait)
        hand_off = (lambda _r: self.executor.run_due()) if auto_run else self.closer.wake
        self.intake = WindowIntake(self.db, self.clock,
                                   max_window=timedelta(minutes=max_window_minutes),
                                   hand_off=hand_off, activity=self.activity)
        self.mappings = MappingStore(self.db, self.connectors, self.clock, dry_run=dry_run,
                                     executor=self.executor, activity=self.activity)

    async def _fake_wait(self, timeout, wake) -> None:
        self.waits.append(timeout)
        if timeout:
            self.clock.advance(seconds=timeout)
        await asyncio.sleep(0)  # yield, so a loop under test can never spin the event loop

    async def map(self, campaign: str, platform: str, *, triggered=(), untriggered=(),
                  slot: str = "slot1", account: str | None = None, seed: bool = True):
        account = account or ACCOUNTS[platform]
        if seed:
            for e in triggered:
                if (platform, account, e) not in self.world.status:
                    self.world.add(platform, e, "paused", account=account)
            for e in untriggered:
                if (platform, account, e) not in self.world.status:
                    self.world.add(platform, e, "active", account=account)
        plan = await self.mappings.plan_save(campaign, platform, auth_slot_id=slot,
                                             account_id=account, triggered=triggered,
                                             untriggered=untriggered)
        assert plan.ok, plan.errors
        result = await self.mappings.apply(plan, confirmed=True)
        assert result.applied, result.reason
        return result

    async def open(self, event_id: int, *, window: int = 1, campaign: str = CREF_A,
                   minutes: float = 10, detected_at: datetime | None = None, **kw):
        detected = detected_at or self.clock.now()
        f = frame("window_open", event_id, window=window, campaign=campaign,
                  detected_at=detected, ends_at=detected + timedelta(minutes=minutes),
                  now=self.clock.now(), **kw)
        return await self.intake.handle(f)

    async def extend(self, event_id: int, *, window: int = 1, campaign: str = CREF_A,
                     minutes: float = 10, detected_at: datetime | None = None, **kw):
        detected = detected_at or self.clock.now()
        f = frame("window_extend", event_id, window=window, campaign=campaign,
                  detected_at=detected, ends_at=detected + timedelta(minutes=minutes),
                  now=self.clock.now(), **kw)
        return await self.intake.handle(f)

    async def tick(self):
        return await self.closer.run_once()

    def activity_rows(self, **where: Any) -> list[dict]:
        """Activity rows (oldest first), filtered by column equality."""
        if self.activity is not None:
            self.activity.flush()
        sql = "SELECT * FROM activity"
        if where:
            sql += " WHERE " + " AND ".join(f"{k} = ?" for k in where)
        return [dict(r) for r in self.db.query(sql + " ORDER BY id", tuple(where.values()))]

    def entity(self, platform: str, entity_id: str, account: str | None = None):
        rows = self.db.query(
            "SELECT * FROM entity_state WHERE platform = ? AND account_id = ? AND entity_id = ?",
            (platform, account or ACCOUNTS[platform], entity_id))
        return rows[0] if rows else None

    def window(self, n: int = 1):
        rows = self.db.query("SELECT * FROM windows WHERE window_id = ?", (wid(n),))
        return rows[0] if rows else None

    def close(self) -> None:
        self.db.close()

    def reopen(self, **kw) -> Engine:
        """Simulate a process restart: a fresh engine on the same file, same world/clock."""
        self.db.close()
        kw.setdefault("activity", self.activity is not None)
        return Engine(self.path, world=self.world, clock=self.clock, dry_run=self.dry_run, **kw)
