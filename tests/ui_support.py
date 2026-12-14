"""Support for the UI and runtime tests (loopback only, fake platforms).

- :class:`FeedThread` runs the scriptable :class:`tests.fake_feed.FakeFeed` on 127.0.0.1 in
  its own thread and event loop, so synchronous ``TestClient`` tests can talk to a real
  feed socket (the wizard's ``GET /v3/catalogue`` check, the feed client).
- :func:`fake_registry_factory` builds the REAL :class:`ConnectorRegistry` (slot lookup,
  platform check, cache, invalidation) with fake connectors from ``tests.engine_support``,
  so no platform API is ever called.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from agent.connectors.base import (
    AccountInfo,
    Connector,
    ConnectorResult,
    EntityInfo,
    HealthcheckResult,
    Listing,
)
from agent.connectors.registry import ConnectorRegistry
from agent.feed.client import FeedTimings
from tests.engine_support import _STATUS, FakeConnector, World
from tests.fake_feed import FakeFeed, window

ACCOUNT_FIELD = {"google_ads": "customer_id", "meta": "ad_account_id",
                 "dv360": "advertiser_id", "tiktok": "advertiser_id"}
PLATFORMS = tuple(ACCOUNT_FIELD)

#: Fast client timings: reconnects and REST polling in tens of milliseconds.
FAST = FeedTimings(
    agent_heartbeat_s=0.2, silence_s=2.0, rest_poll_s=0.1, rest_after_failures=2,
    backoff_base_s=0.01, backoff_cap_s=0.05, jitter_s=0.0, rate_limited_min_s=0.5,
    open_timeout_s=2.0, hello_timeout_s=1.0, stable_after_s=30.0, close_timeout_s=0.5,
    watchdog_tick_s=0.05,
)


class AuthProbe(Connector):
    """Auth-only connector for Test connection: valid unless a value starts with "bad".

    With a ``world`` it also lists (pickers): the accounts and entities of its
    platform in the world. Failures are injected as ``world.fail(platform, "list",
    "list_accounts" | "list_entities", error)``; every list is recorded in ``world.calls``.
    """

    def __init__(self, auth: dict[str, Any], *, world: World | None = None,
                 platform: str = "") -> None:
        self.auth = auth
        self.world = world
        self.platform = platform

    async def list_accounts(self) -> Listing:
        assert self.world is not None
        await self.world._before(self.platform, "list", "list_accounts")
        accounts = sorted({a for (p, a, _) in self.world.status if p == self.platform})
        return Listing(tuple(AccountInfo(account_id=a, name=f"Account {a}") for a in accounts))

    async def list_entities(self, account_id: str) -> Listing:
        assert self.world is not None
        await self.world._before(self.platform, "list", "list_entities")
        items = tuple(
            EntityInfo(e, self.world.names.get((p, a, e)), _STATUS[st], st.upper())
            for (p, a, e), st in self.world.status.items()
            if p == self.platform and a == account_id
        )
        return Listing(items)

    async def auth_healthcheck(self) -> HealthcheckResult:
        bad = [k for k, v in self.auth.items() if str(v).startswith("bad")]
        return HealthcheckResult(ok=not bad, detail="fake auth rejected" if bad else "ok")

    async def healthcheck(self) -> HealthcheckResult:  # pragma: no cover
        return await self.auth_healthcheck()

    async def enable(self, entity_id: str) -> ConnectorResult:  # pragma: no cover
        raise AssertionError("auth probe never switches")

    pause = enable  # type: ignore[assignment]

    async def get_state(self, entity_id: str):  # pragma: no cover
        raise AssertionError("auth probe never reads entities")

    async def fetch_metrics(self, account_id, entity_ids, date_from, date_to,  # pragma: no cover
                            **kw):
        return []


def fake_registry_factory(world: World) -> Callable[[Any, bool], ConnectorRegistry]:
    def factory(store, dry_run: bool) -> ConnectorRegistry:
        return ConnectorRegistry(
            store=store, dry_run=dry_run,
            factories={
                p: (lambda creds, p=p: FakeConnector(world, p, creds[ACCOUNT_FIELD[p]],
                                                     dry_run=dry_run))
                for p in PLATFORMS
            },
            auth_factories={p: (lambda auth, p=p: AuthProbe(auth, world=world, platform=p))
                            for p in PLATFORMS},
        )
    return factory


class FeedThread:
    """A FakeFeed on loopback, served from a background thread with its own loop."""

    def __init__(self, **kwargs: Any) -> None:
        self.loop = asyncio.new_event_loop()
        self.feed = FakeFeed(**kwargs)
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def __enter__(self) -> FeedThread:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.feed.start(), self.loop).result(10)
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            asyncio.run_coroutine_threadsafe(self.feed.stop(), self.loop).result(10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(10)

    @property
    def url(self) -> str:
        return self.feed.base_url

    def push(self, *frames: dict[str, Any]) -> None:
        self.loop.call_soon_threadsafe(self.feed.push, *frames)

    def run(self, fn: Callable[[], Any]) -> Any:
        async def call() -> Any:
            return fn()
        return asyncio.run_coroutine_threadsafe(call(), self.loop).result(10)


def wait_until(cond: Callable[[], bool], timeout: float = 10.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or cond}")
        time.sleep(0.02)


def now() -> datetime:
    return datetime.now(UTC)


def open_frame(event_id: int, n: int, *, seconds: float, campaign_ref: str,
               detected: datetime | None = None) -> dict[str, Any]:
    detected = detected or now()
    return window("window_open", event_id, n, detected, now() + timedelta(seconds=seconds),
                  campaign_ref=campaign_ref)


def extend_frame(event_id: int, n: int, *, seconds: float, campaign_ref: str) -> dict[str, Any]:
    detected = now()
    return window("window_extend", event_id, n, detected, detected + timedelta(seconds=seconds),
                  campaign_ref=campaign_ref)


__all__ = ["FAST", "FeedThread", "AuthProbe", "fake_registry_factory", "wait_until",
           "open_frame", "extend_frame", "now", "PLATFORMS", "ACCOUNT_FIELD"]
