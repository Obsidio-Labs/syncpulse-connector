"""Daily metrics collection.

**What is pulled.** Every account that has mapped entities, once per tick, in ONE batched
pull per account (``Connector.fetch_metrics``): the account's ``today`` (partial) and the 7
days before it (restate), in the **account's** time zone. Rows are normalised
(``agent.metrics.normalize``) and upserted encrypted (``agent.metrics.store``). Cost is
collected; sharing is a separate, consent-gated step. Under DRY_RUN pulls run for
real: they are reads (DV360's report query is a reporting object, deleted again).

**When.** Ticks at **UTC** 00/06/12/18 plus a random 0–10 min jitter; the first tick 2 min
after start (no burst on restart). An account that failed waits for the next tick (no
retry storm); the failure is in ``metric_pulls`` and the activity log.

**Backfill.** Once per new mapping (campaign, platform, account, entity): from the
campaign's flight start (at most 2 years back, Bid Manager's limit) up to the day before
the tick range, in 30-day chunks, newest first. A failed chunk leaves the mapping pending
(retried next tick; upserts are idempotent).

**Stop.** An entity is collected while any campaign it is mapped in has no flight
end, or ``account today <= flight end + 7 days``; an unmapped entity is not collected.
Nothing collected is ever deleted.

**Lapsed flight.** A campaign that is no longer registered and whose row send the
feed refused with ``403`` (``metric_share_state.lapsed_at``, set by the sharing sender) counts
only until ``account today <= lapsed day + 7 days``, the same rule as a known flight end.
Read here with plain SQL: nothing under ``agent/metrics`` imports the sharing package.

**Google Ads.** Before every Google call the day's operations are counted
(``agent.metrics.budget``); past 2,000 the pull is skipped (``QUOTA_GUARD``). Switching
never reads the guard.

**DV360.** Its pull (Bid Manager: create → run → poll ≤ 15 min → download → delete) runs as
a background task, so it never holds a tick; the next tick skips an account whose pull is
still running. Query ids are recorded (``report_queries``) so a delete that did not go
through (crash, network) is retried at the next tick.

Every pull writes one ``metric_pulls`` row and one activity row (``kind = 'runtime'``,
``event = 'metrics_pull'``: account, days, rows, calls, duration, result; never values).
The platform calls themselves are logged per call, as everywhere (``call_scope``).

**After a pull.** ``on_pulled`` (a plain callback the runtime wires to the sharing
sender; this module imports nothing from consent or sharing) receives the outcomes of every
finished account: after a tick's in-line pulls, after each background pull, and after a
"Refresh now" (:meth:`MetricsCollector.refresh_account`).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.activity.calls import call_scope
from agent.connectors.base import ConnectorError, ConnectorErrorCode
from agent.engine.clock import parse_ts, ts
from agent.metrics import budget
from agent.metrics import store as mstore
from agent.metrics.normalize import (
    CURRENCY_RE,
    MetricRow,
    MetricsLeakError,
    MetricsValueError,
    normalize_row,
)

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.connectors.registry import ConnectorRegistry
    from agent.db import Database
    from agent.engine.clock import Clock

logger = logging.getLogger(__name__)

METRICS_SUPPORTED_PLATFORMS = frozenset({"google_ads", "meta", "dv360", "tiktok"})

#: UTC tick hours and the jitter added to each.
TICK_HOURS_UTC = (0, 6, 12, 18)
TICK_JITTER = timedelta(minutes=10)
FIRST_TICK_DELAY = timedelta(minutes=2)
#: Longest single sleep of the scheduler (a wall-clock jump is noticed within this).
MAX_SLEEP_S = 60.0

#: Today (partial) + the 7 days before it.
RESTATE_DAYS = 7
#: Backfill chunk length and floor (Bid Manager refuses ranges older than 2 years).
BACKFILL_CHUNK_DAYS = 30
BACKFILL_MAX_YEARS = 2
#: Collection continues this long after the flight end.
STOP_AFTER_FLIGHT = timedelta(days=7)
#: … and this long after a lapsed flight's first ``403`` (no longer registered).
STOP_AFTER_LAPSE = timedelta(days=7)

CODE_MISCONFIGURED = "MISCONFIGURED"
CODE_REFUSED = "METRICS_REFUSED"
CODE_CANCELLED = "CANCELLED"


def next_tick_at(now: datetime, rng: random.Random | None = None) -> datetime:
    """The next UTC 00/06/12/18 boundary strictly after ``now``, plus 0–10 min jitter."""
    now_utc = now.astimezone(UTC)
    base = now_utc.replace(minute=0, second=0, microsecond=0)
    candidates = [
        (base + timedelta(days=offset)).replace(hour=hour)
        for offset in (0, 1) for hour in TICK_HOURS_UTC
    ]
    boundary = min(t for t in candidates if t > now_utc)
    jitter = (rng or random).uniform(0, TICK_JITTER.total_seconds())
    return boundary + timedelta(seconds=jitter)


def backfill_floor(today: date) -> date:
    """The oldest day a backfill asks for: 2 years back, plus one day of margin."""
    try:
        floor = today.replace(year=today.year - BACKFILL_MAX_YEARS)
    except ValueError:  # 29 February
        floor = today.replace(year=today.year - BACKFILL_MAX_YEARS, day=28)
    return floor + timedelta(days=1)


def _iso(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class EntityCampaign:
    campaign_ref: str
    flight_start: date | None
    flight_end: date | None
    #: The first feed 403 while no longer registered (still unregistered), UTC.
    lapsed_at: datetime | None = None


@dataclass
class AccountTarget:
    platform: str
    account_id: str
    auth_slot_id: str
    entities: dict[str, list[EntityCampaign]] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform, self.account_id)


@dataclass(frozen=True)
class PullOutcome:
    pull_id: int
    platform: str
    account_id: str
    kind: str
    result: str
    code: str | None
    rows: int
    operations: int
    date_from: str | None
    date_to: str | None


def collecting(campaigns: list[EntityCampaign], today: date,
               tz: ZoneInfo | None = None) -> bool:
    """Still collected while any campaign has no end or ended ≤ 7 days ago, and
    has not lapsed more than 7 days ago (``tz``: the account time zone)."""
    def active(c: EntityCampaign) -> bool:
        if c.flight_end is not None and today > c.flight_end + STOP_AFTER_FLIGHT:
            return False
        if c.lapsed_at is not None:
            lapsed_day = (c.lapsed_at.astimezone(tz) if tz else c.lapsed_at).date()
            if today > lapsed_day + STOP_AFTER_LAPSE:
                return False
        return True
    return any(active(c) for c in campaigns)


def chunks(date_from: date, date_to: date, days: int = BACKFILL_CHUNK_DAYS
           ) -> list[tuple[date, date]]:
    """``[date_from, date_to]`` in ``days``-long spans, newest first."""
    out: list[tuple[date, date]] = []
    end = date_to
    while end >= date_from:
        start = max(date_from, end - timedelta(days=days - 1))
        out.append((start, end))
        end = start - timedelta(days=1)
    return out


class _QueryTracker:
    """Records every DV360 report query a pull creates (``report_queries``)."""

    def __init__(self, db: Database, clock: Clock, platform: str, account_id: str) -> None:
        self._db, self._clock = db, clock
        self._platform, self._account = platform, account_id

    def created(self, query_id: str) -> None:
        mstore.report_query_created(self._db, self._platform, self._account, query_id,
                                    self._clock.now())

    def deleted(self, query_id: str) -> None:
        mstore.report_query_deleted(self._db, self._platform, query_id, self._clock.now())

    def delete_failed(self, query_id: str, error: str) -> None:
        mstore.report_query_delete_failed(self._db, self._platform, query_id, error)


class _PullError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class MetricsCollector:
    """Schedules and runs the metrics pulls. One per runtime."""

    def __init__(
        self,
        db: Database,
        registry: ConnectorRegistry,
        clock: Clock,
        cipher: mstore.MetricsCipher,
        *,
        activity: ActivityRecorder | None = None,
        rng: random.Random | None = None,
        first_tick_delay: timedelta = FIRST_TICK_DELAY,
        background_platforms: frozenset[str] = frozenset({"dv360"}),
        google_cutoff: int = budget.METRICS_CUTOFF,
        sleep: Callable[[float, asyncio.Event], Any] | None = None,
        on_pulled: Callable[[list[PullOutcome], str], None] | None = None,
    ) -> None:
        self._db = db
        self._registry = registry
        self._clock = clock
        self._cipher = cipher
        self._activity = activity
        self._rng = rng or random.Random()
        self._first_tick_delay = first_tick_delay
        self._background_platforms = background_platforms
        self._google_cutoff = google_cutoff
        self._sleep = sleep
        self.on_pulled = on_pulled
        self._background: dict[tuple[str, str], asyncio.Task] = {}
        self.next_tick: datetime | None = None
        self.last_tick: datetime | None = None

    # --- what to collect ------------------------------------------------------------------

    def targets(self) -> list[AccountTarget]:
        """Accounts with mapped entities, grouped by (platform, account). An account bound
        with several auth slots uses the oldest binding's slot."""
        rows = self._db.query(
            "SELECT b.id AS binding_id, b.campaign_ref, b.platform, b.auth_slot_id, "
            "b.account_id, e.entity_id, c.flight_start, c.flight_end, "
            "CASE WHEN c.registered = 0 THEN s.lapsed_at END AS lapsed_at "
            "FROM mapping_bindings b JOIN mapping_entities e ON e.binding_id = b.id "
            "LEFT JOIN catalogue c ON c.campaign_ref = b.campaign_ref "
            "LEFT JOIN metric_share_state s ON s.campaign_ref = b.campaign_ref "
            "ORDER BY b.id, e.id")
        out: dict[tuple[str, str], AccountTarget] = {}
        for r in rows:
            if r["platform"] not in METRICS_SUPPORTED_PLATFORMS:
                continue
            key = (r["platform"], r["account_id"])
            target = out.get(key)
            if target is None:
                target = out[key] = AccountTarget(r["platform"], r["account_id"],
                                                  r["auth_slot_id"])
            target.entities.setdefault(r["entity_id"], []).append(EntityCampaign(
                r["campaign_ref"], _iso(r["flight_start"]), _iso(r["flight_end"]),
                parse_ts(r["lapsed_at"]) if r["lapsed_at"] else None))
        return list(out.values())

    # --- the tick ---------------------------------------------------------------------------

    async def run_tick(self) -> list[PullOutcome]:
        """One tick over every target. Background platforms (DV360) are started, not
        awaited (see :meth:`wait_background`). Never raises for one account's failure."""
        self.last_tick = self._clock.now()
        outcomes: list[PullOutcome] = []
        for target in self.targets():
            running = self._background.get(target.key)
            if running is not None and not running.done():
                logger.info("metrics: %s %s still collecting from the previous tick; skipped",
                            *target.key)
                continue
            if target.platform in self._background_platforms:
                task = asyncio.create_task(self._collect_and_notify(target, "tick"),
                                           name=f"metrics-{target.platform}-{target.account_id}")
                self._background[target.key] = task
                continue
            outcomes.extend(await self._collect_account_safe(target))
        self._notify(outcomes, "tick")
        return outcomes

    def target(self, platform: str, account_id: str) -> AccountTarget | None:
        return next((t for t in self.targets() if t.key == (platform, account_id)), None)

    def running(self, platform: str, account_id: str) -> bool:
        task = self._background.get((platform, account_id))
        return task is not None and not task.done()

    def refresh_account(self, platform: str, account_id: str) -> asyncio.Task | None:
        """Refresh now: one account's pull in the background (the same path as a
        tick: Google Ads guard, backfill, DV360 query cleanup), then ``on_pulled``. None
        when the account has no mapped entity or is still collecting."""
        target = self.target(platform, account_id)
        if target is None or self.running(platform, account_id):
            return None
        task = asyncio.create_task(self._collect_and_notify(target, "refresh"),
                                   name=f"metrics-refresh-{platform}-{account_id}")
        self._background[target.key] = task
        return task

    async def _collect_and_notify(self, target: AccountTarget, reason: str
                                  ) -> list[PullOutcome]:
        outcomes = await self._collect_account_safe(target)
        self._notify(outcomes, reason)
        return outcomes

    def _notify(self, outcomes: list[PullOutcome], reason: str) -> None:
        if self.on_pulled is None or not outcomes:
            return
        try:
            self.on_pulled(outcomes, reason)
        except Exception:  # noqa: BLE001 - a hand-off never breaks collection
            logger.exception("metrics: after-pull hand-off failed")

    async def wait_background(self) -> list[PullOutcome]:
        tasks = [t for t in self._background.values() if not t.done()]
        out: list[PullOutcome] = []
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, list):
                out.extend(result)
        return out

    async def shutdown(self) -> None:
        """Cancel background pulls (each still deletes its DV360 query on the way out)."""
        tasks = [t for t in self._background.values() if not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _collect_account_safe(self, target: AccountTarget) -> list[PullOutcome]:
        try:
            return await self.collect_account(target)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one account never stops the others
            logger.exception("metrics: collecting %s %s failed unexpectedly", *target.key)
            return []

    async def collect_account(self, target: AccountTarget) -> list[PullOutcome]:
        """Tick pull, then pending backfills, for one account."""
        platform, account = target.key
        now = self._clock.now()
        connector, reason = self._registry.get_with_reason(target.auth_slot_id, platform,
                                                           account)
        if connector is None:
            code = str(getattr(reason, "value", reason) or CODE_MISCONFIGURED)
            return [self._skipped(target, "tick", None, None, code,
                                  f"no usable connector for auth slot {target.auth_slot_id}",
                                  len(target.entities))]
        await self._cleanup_queries(target, connector)
        try:
            facts = await self._facts(target, connector)
        except _PullError as exc:
            result = "skipped" if exc.code == budget.QUOTA_GUARD else "failed"
            return [self._skipped(target, "tick", None, None, exc.code, exc.message,
                                  len(target.entities), result=result)]
        tz = ZoneInfo(facts.timezone)
        today = now.astimezone(tz).date()
        active = {e: cs for e, cs in target.entities.items() if collecting(cs, today, tz)}
        if not active:
            logger.info("metrics: %s %s: every mapped entity is past its flight end (or its "
                        "lapsed date) + 7 days; nothing collected", platform, account)
            return []
        outcomes: list[PullOutcome] = []
        tick_from = today - timedelta(days=RESTATE_DAYS)
        tick = await self._pull(target, connector, facts, "tick", sorted(active),
                                tick_from, today, today)
        outcomes.append(tick)
        outcomes.extend(await self._backfill(target, connector, facts, active, today,
                                             before=tick_from))
        return outcomes

    # --- facts --------------------------------------------------------------------------------

    async def _facts(self, target: AccountTarget, connector) -> mstore.AccountFactsRow:
        platform, account = target.key
        now = self._clock.now()
        cached = mstore.get_facts(self._db, platform, account)
        if cached is not None and now - cached.fetched_at < mstore.FACTS_TTL:
            return cached
        if platform == "google_ads" and not self._google_allowed(1):
            if cached is not None:
                return cached
            raise _PullError(budget.QUOTA_GUARD, "Google Ads daily operations guard reached")
        try:
            with call_scope(self._activity, actor="engine", purpose="metrics_facts",
                            platform=platform, account=account):
                facts = await connector.account_facts(account)
        except ConnectorError as exc:
            if cached is not None:
                logger.warning("metrics: %s %s facts refresh failed (%s); keeping the "
                               "stored ones", platform, account, exc.code.value)
                return cached
            raise _PullError(exc.code.value, exc.message) from exc
        currency = (facts.currency or "").strip().upper()
        timezone = (facts.timezone or "").strip()
        problem = None
        if not CURRENCY_RE.match(currency):
            problem = "the platform did not return the account currency"
        else:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError):
                problem = f"the platform did not return a usable time zone ({timezone!r})"
        if problem:
            if cached is not None:
                return cached
            raise _PullError(CODE_MISCONFIGURED, problem + "; nothing stored for this account")
        with self._db.transaction() as conn:
            mstore.put_facts(conn, platform, account, currency=currency, timezone=timezone,
                             now=now)
        return mstore.AccountFactsRow(currency, timezone, now)

    # --- budget ---------------------------------------------------------------------------------

    def _google_allowed(self, operations: int) -> bool:
        if self._activity is not None:
            self._activity.flush()  # count every call made so far
        allowed, used = budget.metrics_pull_allowed(
            self._db, self._clock.now(), operations=operations, cutoff=self._google_cutoff)
        if not allowed:
            logger.warning("metrics: Google Ads operations today %d + %d would pass the "
                           "metrics cut-off %d; skipped until the next quota day",
                           used, operations, self._google_cutoff)
        return allowed

    # --- DV360 query cleanup -------------------------------------------------------------------

    async def _cleanup_queries(self, target: AccountTarget, connector) -> None:
        delete = getattr(connector, "delete_report_query", None)
        if delete is None:
            return
        pending = [q for q in mstore.undeleted_report_queries(self._db)
                   if (q["platform"], q["account_id"]) == target.key]
        for q in pending:
            try:
                with call_scope(self._activity, actor="engine", purpose="metrics_cleanup",
                                platform=target.platform, account=target.account_id):
                    await delete(q["query_id"])
            except ConnectorError as exc:
                mstore.report_query_delete_failed(self._db, target.platform, q["query_id"],
                                                  f"{exc.code.value}: {exc.message}")
                continue
            mstore.report_query_deleted(self._db, target.platform, q["query_id"],
                                        self._clock.now())
            logger.info("metrics: deleted leftover DV360 query %s", q["query_id"])

    # --- backfill -------------------------------------------------------------------

    def _pending_backfills(self, target: AccountTarget, active: dict[str, list[EntityCampaign]]
                           ) -> list[tuple[str, EntityCampaign]]:
        done = {(r["campaign_ref"], r["entity_id"]) for r in self._db.query(
            "SELECT campaign_ref, entity_id FROM metric_backfills WHERE platform = ? AND "
            "account_id = ?", target.key)}
        return [(e, c) for e, cs in sorted(active.items()) for c in cs
                if (c.campaign_ref, e) not in done]

    def _complete_backfills(self, target: AccountTarget,
                            items: list[tuple[str, EntityCampaign, date | None, date | None,
                                              str | None]]) -> None:
        now = ts(self._clock.now())
        with self._db.transaction() as conn:
            for entity, c, dfrom, dto, note in items:
                conn.execute(
                    "INSERT INTO metric_backfills (campaign_ref, platform, account_id, "
                    "entity_id, date_from, date_to, completed_at, note) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT DO NOTHING",
                    (c.campaign_ref, target.platform, target.account_id, entity,
                     dfrom.isoformat() if dfrom else None, dto.isoformat() if dto else None,
                     now, note))

    async def _backfill(self, target: AccountTarget, connector, facts, active, today: date, *,
                        before: date) -> list[PullOutcome]:
        pending = self._pending_backfills(target, active)
        if not pending:
            return []
        floor = backfill_floor(today)
        last_day = before - timedelta(days=1)
        trivial, ranged = [], []
        for entity, c in pending:
            if c.flight_start is None:
                trivial.append((entity, c, None, None, "no flight start in the catalogue"))
                continue
            dfrom = max(c.flight_start, floor)
            dto = last_day
            if c.flight_end is not None:
                dto = min(dto, c.flight_end + STOP_AFTER_FLIGHT)
            if dfrom > dto:
                trivial.append((entity, c, None, None, "covered by the regular pulls"))
            else:
                ranged.append((entity, c, dfrom, dto))
        if trivial:
            self._complete_backfills(target, trivial)
        if not ranged:
            return []
        outcomes: list[PullOutcome] = []
        ok = True
        span_from = min(r[2] for r in ranged)
        span_to = max(r[3] for r in ranged)
        for cfrom, cto in chunks(span_from, span_to):
            ids = sorted({e for e, _c, f, t in ranged if f <= cto and t >= cfrom})
            if not ids:
                continue
            outcome = await self._pull(target, connector, facts, "backfill", ids, cfrom, cto,
                                       today)
            outcomes.append(outcome)
            if outcome.result != "ok":
                ok = False
                break  # retried at the next tick
        if ok:
            self._complete_backfills(target, [(e, c, f, t, None) for e, c, f, t in ranged])
        return outcomes

    # --- one pull ---------------------------------------------------------------------------

    def _skipped(self, target: AccountTarget, kind: str, dfrom: date | None,
                 dto: date | None, code: str, message: str, entities: int, *,
                 result: str = "skipped") -> PullOutcome:
        now = self._clock.now()
        with self._db.transaction() as conn:
            pull_id = mstore.record_skipped_pull(
                conn, platform=target.platform, auth_slot_id=target.auth_slot_id,
                account_id=target.account_id, kind=kind,
                date_from=dfrom.isoformat() if dfrom else None,
                date_to=dto.isoformat() if dto else None, code=code, message=message,
                entity_count=entities, now=now)
            if result != "skipped":
                conn.execute("UPDATE metric_pulls SET result = ? WHERE id = ?",
                             (result, pull_id))
            self._log(conn, pull_id, target, kind, dfrom, dto, result=result, code=code,
                      rows=0, operations=0, duration_ms=0, entities=entities, message=message)
        logger.info("metrics %s %s %s: %s (%s) %s", kind, *target.key, result, code, message)
        return PullOutcome(pull_id, target.platform, target.account_id, kind, result, code, 0,
                           0, dfrom.isoformat() if dfrom else None,
                           dto.isoformat() if dto else None)

    async def _pull(self, target: AccountTarget, connector, facts: mstore.AccountFactsRow,
                    kind: str, entity_ids: list[str], dfrom: date, dto: date,
                    today: date) -> PullOutcome:
        platform, account = target.key
        if platform == "google_ads":
            needed = max(1, -(-len(entity_ids) // 1000))
            if not self._google_allowed(needed):
                return self._skipped(target, kind, dfrom, dto, budget.QUOTA_GUARD,
                                     "Google Ads daily operations guard reached "
                                     f"({self._google_cutoff} for metrics)", len(entity_ids))
        now = self._clock.now()
        pull_id = mstore.start_pull(
            self._db, platform=platform, auth_slot_id=target.auth_slot_id, account_id=account,
            kind=kind, date_from=dfrom.isoformat(), date_to=dto.isoformat(),
            entity_count=len(entity_ids), now=now)
        started = time.perf_counter()
        failure: _PullError | None = None
        raw: list[dict[str, Any]] = []
        operations = 0
        kwargs: dict[str, Any] = {}
        if platform == "dv360":
            kwargs["query_tracker"] = _QueryTracker(self._db, self._clock, platform, account)
        with call_scope(self._activity, actor="engine", purpose=f"metrics_{kind}",
                        platform=platform, account=account) as scope:
            try:
                raw = await connector.fetch_metrics(account, entity_ids, dfrom, dto, **kwargs)
            except ConnectorError as exc:
                failure = _PullError(exc.code.value, exc.message)
            except asyncio.CancelledError:
                operations = len(scope.rows) + len(scope.inflight)
                self._finish(target, pull_id, kind, dfrom, dto, started, rows=[],
                             failure=_PullError(CODE_CANCELLED, "stopped with the runtime"),
                             operations=operations, facts=facts, today=today,
                             entities=len(entity_ids))
                raise
            except Exception as exc:  # noqa: BLE001 - every error keeps its true cause
                failure = _PullError(ConnectorErrorCode.PLATFORM_ERROR.value,
                                   f"{type(exc).__name__}: {exc}")
            operations = len(scope.rows) + len(scope.inflight)
        rows: list[MetricRow] = []
        if failure is None:
            try:
                rows = self._normalise(platform, raw, set(entity_ids), dfrom, dto)
            except MetricsLeakError as exc:
                logger.error("metrics %s %s: %s", platform, account, exc)
                failure = _PullError(CODE_REFUSED, str(exc))
                rows = []
        return self._finish(target, pull_id, kind, dfrom, dto, started, rows=rows,
                            failure=failure, operations=operations, facts=facts, today=today,
                            entities=len(entity_ids), raw=raw)

    @staticmethod
    def _normalise(platform: str, raw: list[dict[str, Any]], wanted: set[str], dfrom: date,
                   dto: date) -> list[MetricRow]:
        out: dict[tuple[str, str], MetricRow] = {}
        lo, hi = dfrom.isoformat(), dto.isoformat()
        for item in raw:
            try:
                row = normalize_row(platform, item)
            except MetricsValueError as exc:
                logger.warning("metrics %s: row skipped: %s", platform, exc)
                continue
            if row.entity_id not in wanted or not (lo <= row.date <= hi):
                continue
            out[(row.entity_id, row.date)] = row
        return list(out.values())

    def _finish(self, target: AccountTarget, pull_id: int, kind: str, dfrom: date, dto: date,
                started: float, *, rows: list[MetricRow], failure: _PullError | None,
                operations: int, facts: mstore.AccountFactsRow, today: date, entities: int,
                raw: list[dict[str, Any]] | None = None) -> PullOutcome:
        now = self._clock.now()
        duration_ms = int(round((time.perf_counter() - started) * 1000))
        result = "ok" if failure is None else "failed"
        count = 0
        timezone = facts.timezone
        row_tz = next((str(r.get("timezone")) for r in (raw or []) if r.get("timezone")), None)
        with self._db.transaction() as conn:
            if failure is None:
                if row_tz and row_tz != timezone:
                    try:
                        ZoneInfo(row_tz)
                        mstore.put_facts(conn, target.platform, target.account_id,
                                         currency=facts.currency, timezone=row_tz, now=now)
                        timezone = row_tz
                    except (ZoneInfoNotFoundError, ValueError):
                        pass
                count = mstore.upsert_rows(
                    conn, self._cipher, platform=target.platform,
                    account_id=target.account_id, timezone=timezone,
                    currency=facts.currency, rows=rows, pull_id=pull_id, now=now,
                    account_today=today.isoformat())
            mstore.finish_pull(conn, pull_id, result=result, now=now,
                               code=failure.code if failure else None,
                               message=failure.message if failure else None,
                               row_count=count, operations=operations)
            self._log(conn, pull_id, target, kind, dfrom, dto, result=result,
                      code=failure.code if failure else None, rows=count,
                      operations=operations, duration_ms=duration_ms, entities=entities,
                      message=failure.message if failure else None)
        log = logger.info if failure is None else logger.warning
        log("metrics %s %s %s %s..%s: %s, %d row(s), %d call(s), %d ms%s", kind,
            target.platform, target.account_id, dfrom, dto, result, count, operations,
            duration_ms, f" ({failure.code}: {failure.message})" if failure else "")
        return PullOutcome(pull_id, target.platform, target.account_id, kind, result,
                           failure.code if failure else None, count, operations,
                           dfrom.isoformat(), dto.isoformat())

    def _log(self, conn, pull_id: int, target: AccountTarget, kind: str, dfrom: date | None,
             dto: date | None, *, result: str, code: str | None, rows: int, operations: int,
             duration_ms: int, entities: int, message: str | None) -> None:
        if self._activity is None:
            return
        days = (dto - dfrom).days + 1 if dfrom and dto else 0
        span = f"{dfrom}..{dto} ({days} day(s))" if days else "no range"
        self._activity.add(conn, self._activity.make(
            "runtime", "metrics_pull", actor="engine",
            summary=(f"metrics {kind} {target.platform} account {target.account_id}: {span}, "
                     f"{entities} entit(ies), {rows} row(s), {operations} call(s), "
                     f"{duration_ms} ms → {result}" + (f" ({code})" if code else "")),
            platform=target.platform, account=target.account_id, result=result, code=code,
            duration_ms=duration_ms,
            detail={"pull_id": pull_id, "kind": kind,
                    "date_from": dfrom.isoformat() if dfrom else None,
                    "date_to": dto.isoformat() if dto else None, "days": days,
                    "entities": entities, "rows": rows, "operations": operations,
                    **({"message": message} if message else {})},
        ))

    # --- the scheduler ------------------------------------------------------------------------

    async def _wait(self, seconds: float, stop: asyncio.Event) -> None:
        if self._sleep is not None:
            await self._sleep(seconds, stop)
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.0, seconds))
        except TimeoutError:
            pass

    async def run(self, stop: asyncio.Event) -> None:
        """Tick at the schedule until ``stop``. Never raises."""
        self.next_tick = self._clock.now() + self._first_tick_delay
        try:
            while not stop.is_set():
                delay = (self.next_tick - self._clock.now()).total_seconds()
                if delay > 0:
                    await self._wait(min(delay, MAX_SLEEP_S), stop)
                    continue
                try:
                    await self.run_tick()
                except Exception:  # noqa: BLE001
                    logger.exception("metrics tick failed; next tick as scheduled")
                self.next_tick = next_tick_at(self._clock.now(), self._rng)
                logger.info("metrics: next tick at %s", self.next_tick.isoformat())
        finally:
            await self.shutdown()


__all__ = [
    "AccountTarget", "BACKFILL_CHUNK_DAYS", "EntityCampaign", "FIRST_TICK_DELAY",
    "METRICS_SUPPORTED_PLATFORMS", "MetricsCollector", "PullOutcome", "RESTATE_DAYS",
    "STOP_AFTER_FLIGHT", "STOP_AFTER_LAPSE", "TICK_HOURS_UTC", "TICK_JITTER", "backfill_floor",
    "chunks", "collecting", "next_tick_at",
]
