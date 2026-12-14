"""The sharing sender: one task, withdrawals first, then shares (§E).

**Triggers (all local, §10 item 6).**
- :meth:`MetricsSharer.kick` after a successful pull (the 6-hourly tick, a DV360 background
  pull, a "Refresh now"): every campaign with an effective consent that maps one of the
  pulled accounts becomes due.
- :meth:`MetricsSharer.kick` with ``campaigns`` after a "Confirm and start sharing": the
  stored rows go out now (the confirm page says so).
- :meth:`MetricsSharer.wake` after a consent save that queued a withdrawal.

**Order.** One task works through the outbox (withdrawals due now), then the due campaigns,
one request at a time, so no older request can overtake a newer one. A campaign with a
pending withdrawal gets no row send until the withdrawal is delivered (a row send with a
re-added metric would otherwise keep history the operator withdrew).

**What a share sends.** The restate range of every mapped account; the whole mapped history
when a metric of the manifest is not yet held by the feed (first delivery, or again after a
withdrawal). No row-less share is sent: only a withdrawal goes without rows.

**Responses:**

| Response | Share | Withdrawal |
|---|---|---|
| 204 | delivered (ledger, state); next part | delivered; outbox row removed |
| 429 | nothing is sent until ``Retry-After`` (15 s without one); then the same part | same |
| 503 | the campaign again in 5 min (until the next tick) | backoff 10 s → 5 min |
| 5xx / network / non-feed answer | backoff 10 s → 5 min, until the next tick | same, forever |
| 400 ``STALE_CONSENT`` | blocked until confirmed again (``CONSENT_STALE``) | as other 400 |
| 400 other | no retry of that payload; ``METRICS_REJECTED``; next tick again | hourly + alert |
| 403 (feed body) | wait for the next tick; ``METRICS_FORBIDDEN`` alert | hourly + alert |
| 403 (feed body), campaign no longer registered | row sends stop (``METRICS_LAPSED``) | as above |
| 401 / 403 key / 426 | the feed client's fatal handling owns it (``on_fatal``) | 5 min |

**Lapsed flight.** A flight shortened into the past drops the campaign from the
catalogue before this connector sees the new end, so every row send would get ``403``. The
first such ``403`` while the campaign is no longer registered stops row sends
(``metric_share_state.lapsed_at``); withdrawals continue, and the collector stops 7 days after
it. Registered again (or a delivered row send) clears it.

**Activity log.** One ``feed`` row per request (``metrics_sent`` / ``metrics_withdrawn``)
with campaign_ref, metric names, row count, part i/n, HTTP status, error code and duration,
written in the transaction that records the outcome. Never values, entity ids or names (the
feed's error message is kept only in ``metric_share_state`` for the alert).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from agent.consent import Consent, all_consents, get_consent
from agent.engine.clock import parse_ts, ts
from agent.feed.health import FatalFeedError, FatalInfo
from agent.feed.rest import RestError
from agent.sharing import outbox
from agent.sharing import payload as pl

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database
    from agent.engine.clock import Clock
    from agent.metrics.store import MetricsCipher

logger = logging.getLogger(__name__)

PATH = "/v3/metrics"
RETRY_UNAVAILABLE = timedelta(minutes=5)
BACKOFF_START = timedelta(seconds=10)
BACKOFF_CAP = timedelta(minutes=5)
RETRY_REFUSED_WITHDRAWAL = timedelta(hours=1)
RETRY_FATAL_WITHDRAWAL = timedelta(minutes=5)
DEFAULT_RETRY_AFTER = 15.0
#: The result code of a share skipped because the campaign's flight lapsed.
LAPSED = "LAPSED"
#: Collection continues this long after the lapsed ``403`` (shown in the alert; the
#: collector has its own copy, ``agent.metrics.collector.STOP_AFTER_LAPSE``).
STOP_AFTER_LAPSE = timedelta(days=7)
#: A due share is retried at most until this long after it became due (the next tick).
SHARE_DEADLINE = timedelta(hours=6)
#: The withdrawal alert shows after this many failed attempts.
WITHDRAWAL_ALERT_AFTER = 3
MAX_SLEEP_S = 60.0


class MetricsClient(Protocol):
    host: str

    async def metrics(self, body: bytes) -> int: ...

    async def aclose(self) -> None: ...


def backoff(attempts: int) -> timedelta:
    """10 s, 20 s, 40 s … capped at 5 min (as the engine's retries). ``attempts`` = failures
    so far."""
    seconds = BACKOFF_START.total_seconds() * (2 ** max(0, attempts - 1))
    return timedelta(seconds=min(seconds, BACKOFF_CAP.total_seconds()))


@dataclass
class _Due:
    at: datetime
    created: datetime
    accounts: set[tuple[str, str]] | None  # None = every mapped account
    reason: str
    attempts: int = 0
    full_history: bool | None = None  # decided at the first attempt
    next_part: int = 1


@dataclass(frozen=True)
class _Outcome:
    status: int | None
    code: str | None
    message: str
    retry_after: float | None = None
    fatal: FatalInfo | None = None

    @property
    def ok(self) -> bool:
        return self.status == 204


@dataclass
class ShareResult:
    campaign_ref: str
    kind: str  # share | withdrawal
    result: str  # ok | retry | refused | blocked | skipped | failed
    status: int | None = None
    code: str | None = None
    rows: int = 0
    parts: int = 0
    stats: pl.BuildStats | None = None
    notes: list[str] = field(default_factory=list)


class MetricsSharer:
    def __init__(
        self,
        db: Database,
        cipher: MetricsCipher,
        clock: Clock,
        *,
        rest_factory: Callable[[], MetricsClient | None],
        activity: ActivityRecorder | None = None,
        on_fatal: Callable[[FatalInfo], None] | None = None,
        max_rows: int = pl.MAX_ROWS,
        max_bytes: int = pl.MAX_BYTES,
        sleep: Callable[[float, asyncio.Event], Any] | None = None,
    ) -> None:
        self._db = db
        self._cipher = cipher
        self._clock = clock
        self._rest_factory = rest_factory
        self._activity = activity
        self._on_fatal = on_fatal
        self._max_rows = max_rows
        self._max_bytes = max_bytes
        self._sleep = sleep
        self._due: dict[str, _Due] = {}
        self._event = asyncio.Event()
        self._lock = asyncio.Lock()
        #: After a 429 nothing is sent before this moment (the bucket is per tenant).
        self.hold_until: datetime | None = None
        self.results: list[ShareResult] = []

    # --- triggers ---------------------------------------------------------------------------

    def kick(self, *, accounts: Iterable[tuple[str, str]] | None = None,
             campaigns: Iterable[str] | None = None, reason: str = "tick") -> list[str]:
        """Make campaigns due now. ``accounts``: those with a successful pull (only campaigns
        mapping one of them, rows of those accounts only); ``campaigns``: explicit refs (every
        mapped account). Returns the refs made due."""
        now = self._clock.now()
        refs: dict[str, set[tuple[str, str]] | None] = {}
        if campaigns is not None:
            for ref in campaigns:
                refs[ref] = None
        if accounts is not None:
            wanted = set(accounts)
            if wanted:
                for r in self._db.query(
                        "SELECT campaign_ref, platform, account_id FROM mapping_bindings"):
                    key = (r["platform"], r["account_id"])
                    if key in wanted:
                        current = refs.setdefault(r["campaign_ref"], set())
                        if current is not None:
                            current.add(key)
        made = []
        for ref, accts in refs.items():
            consent = get_consent(self._db, ref)
            if consent is None or not pl.wire_manifest(consent.effective):
                continue
            previous = self._due.get(ref)
            if previous is not None and previous.accounts is not None and accts is not None:
                accts = accts | previous.accounts
            elif previous is not None and accts is not None:
                accts = None
            self._due[ref] = _Due(at=now, created=now, accounts=accts, reason=reason)
            made.append(ref)
        if made:
            self._event.set()
        return made

    def wake(self) -> None:
        self._event.set()

    def due_campaigns(self) -> dict[str, datetime]:
        return {ref: d.at for ref, d in self._due.items()}

    # --- the loop ------------------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Until ``stop``. Never raises."""
        while not stop.is_set():
            self._event.clear()
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - sharing never takes the runtime down
                logger.exception("metrics sharing: unexpected error; retried shortly")
            await self._wait(self._next_wake_s(), stop)

    async def _wait(self, seconds: float, stop: asyncio.Event) -> None:
        if self._sleep is not None:
            await self._sleep(seconds, stop)
            return
        waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(self._event.wait())]
        try:
            await asyncio.wait(waiters, timeout=max(0.0, seconds),
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()

    def _next_wake_s(self) -> float:
        now = self._clock.now()
        times = [d.at for d in self._due.values()]
        times += [parse_ts(w.next_attempt_at) for w in self._withdrawals()]
        if self.hold_until is not None:
            times = [max(t, self.hold_until) for t in times]
        if not times:
            return MAX_SLEEP_S
        return max(0.0, min(MAX_SLEEP_S, (min(times) - now).total_seconds()))

    def _withdrawals(self) -> list[outbox.Withdrawal]:
        with self._db.transaction() as conn:
            return outbox.pending_withdrawals(conn)

    async def run_once(self) -> list[ShareResult]:
        """Everything due now: withdrawals first, then shares. Returns what happened."""
        async with self._lock:
            out: list[ShareResult] = []
            client: MetricsClient | None = None
            try:
                for w in self._withdrawals():
                    if not self._may_send() or parse_ts(w.next_attempt_at) > self._clock.now():
                        continue
                    client = client or self._client()
                    if client is None:
                        out.append(self._no_client_withdrawal(w))
                        continue
                    out.append(await self._withdraw(client, w))
                for ref in sorted(self._due, key=lambda r: self._due[r].at):
                    due = self._due.get(ref)
                    if due is None or due.at > self._clock.now() or not self._may_send():
                        continue
                    if due.created + SHARE_DEADLINE <= self._clock.now():
                        self._due.pop(ref, None)
                        continue
                    client = client or self._client()
                    if client is None:
                        self._due.pop(ref, None)
                        out.append(ShareResult(ref, "share", "skipped",
                                               notes=["no feed key: nothing sent"]))
                        continue
                    out.append(await self._share(client, ref, due))
            finally:
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:  # noqa: BLE001
                        logger.debug("metrics client close failed", exc_info=True)
            self.results.extend(out)
            del self.results[:-200]
            return out

    def _may_send(self) -> bool:
        return self.hold_until is None or self._clock.now() >= self.hold_until

    def _client(self) -> MetricsClient | None:
        try:
            return self._rest_factory()
        except Exception as exc:  # noqa: BLE001 - e.g. no key: logged, nothing sent
            logger.warning("metrics sharing: no feed client (%s)", exc)
            return None

    # --- one request ----------------------------------------------------------------------------

    async def _post(self, client: MetricsClient, data: bytes) -> tuple[_Outcome, int]:
        started = time.perf_counter()
        try:
            status = await client.metrics(data)
            outcome = _Outcome(status, None, "")
        except FatalFeedError as exc:
            info = exc.info
            outcome = _Outcome({4401: 401, 4403: 403, 4426: 426}.get(info.code), info.error_code,
                               info.message or "", fatal=info)
        except RestError as exc:
            outcome = _Outcome(exc.status, exc.code, str(exc), exc.retry_after)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a true cause, never swallowed silently
            outcome = _Outcome(None, type(exc).__name__, str(exc))
        return outcome, int(round((time.perf_counter() - started) * 1000))

    def _row(self, event: str, ref: str, client: MetricsClient, outcome: _Outcome,
             duration_ms: int, *, metrics: list[str], rows: int, part: int, parts: int,
             result: str, extra: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if self._activity is None:
            return None
        what = "withdrawal" if event == "metrics_withdrawn" else "metrics sent"
        status = outcome.status if outcome.status is not None else "no answer"
        summary = (f"{what} for {ref}: {rows} row(s), metrics "
                   f"{', '.join(metrics) if metrics else '(none)'}"
                   + (f", part {part}/{parts}" if parts > 1 else "")
                   + f" → {status}" + (f" {outcome.code}" if outcome.code else ""))
        return self._activity.make(
            "feed", event, actor="engine", campaign_ref=ref, http_method="POST",
            http_host=getattr(client, "host", None), http_path=PATH,
            http_status=outcome.status, duration_ms=duration_ms, code=outcome.code,
            result=result, summary=summary,
            detail={"category": "sharing", "metrics": metrics, "rows": rows, "part": part,
                    "parts": parts, **(extra or {})})

    def _write(self, fn: Callable[[Any], None], row: dict[str, Any] | None) -> None:
        with self._db.transaction() as conn:
            fn(conn)
            if row is not None and self._activity is not None:
                self._activity.add(conn, row)

    def _hold(self, outcome: _Outcome) -> float:
        wait = outcome.retry_after if outcome.retry_after and outcome.retry_after > 0 \
            else DEFAULT_RETRY_AFTER
        wait = max(1.0, float(wait))
        self.hold_until = self._clock.now() + timedelta(seconds=wait)
        logger.warning("metrics sharing: feed rate limit; nothing sent for %.0f s", wait)
        return wait

    # --- withdrawals -----------------------------------------------------------------------------

    def _no_client_withdrawal(self, w: outbox.Withdrawal) -> ShareResult:
        now = self._clock.now()
        with self._db.transaction() as conn:
            outbox.withdrawal_failed(conn, w, status=None, code="NO_FEED_KEY", now=now,
                                     next_at=now + backoff(w.attempts + 1))
        return ShareResult(w.campaign_ref, "withdrawal", "retry", code="NO_FEED_KEY")

    async def _withdraw(self, client: MetricsClient, w: outbox.Withdrawal) -> ShareResult:
        data = pl.body(w.campaign_ref, list(w.manifest), w.granted_at, [])
        outcome, ms = await self._post(client, data)
        now = self._clock.now()
        metrics = list(w.manifest)
        if outcome.ok:
            row = self._row("metrics_withdrawn", w.campaign_ref, client, outcome, ms,
                            metrics=metrics, rows=0, part=1, parts=1, result="ok",
                            extra={"attempt": w.attempts + 1})
            self._write(lambda c: (outbox.withdrawal_delivered(c, w, now),
                                   outbox.record_attempt(c, w.campaign_ref, status=204,
                                                         code=None, rows=0, now=now, ok=True)),
                        row)
            logger.info("metrics withdrawal for %s delivered (manifest: %s)", w.campaign_ref,
                        ", ".join(metrics) or "none")
            return ShareResult(w.campaign_ref, "withdrawal", "ok", status=204)
        if outcome.status == 429:
            wait = self._hold(outcome)
            next_at = now + timedelta(seconds=wait)
        elif outcome.fatal is not None:
            next_at = now + RETRY_FATAL_WITHDRAWAL
            self._fatal(outcome.fatal)
        elif outcome.status in (400, 403) and outcome.code not in (None, "BAD_BODY"):
            next_at = now + RETRY_REFUSED_WITHDRAWAL
        else:
            next_at = now + backoff(w.attempts + 1)
        row = self._row("metrics_withdrawn", w.campaign_ref, client, outcome, ms,
                        metrics=metrics, rows=0, part=1, parts=1, result="retry",
                        extra={"attempt": w.attempts + 1,
                               "retry_in_s": int((next_at - now).total_seconds())})
        self._write(lambda c: outbox.withdrawal_failed(c, w, status=outcome.status,
                                                       code=outcome.code, now=now,
                                                       next_at=next_at), row)
        logger.warning("metrics withdrawal for %s not delivered (%s %s); retry at %s",
                       w.campaign_ref, outcome.status or "no answer", outcome.code or "",
                       ts(next_at))
        return ShareResult(w.campaign_ref, "withdrawal", "retry", status=outcome.status,
                           code=outcome.code)

    # --- shares ----------------------------------------------------------------------------------

    async def _share(self, client: MetricsClient, ref: str, due: _Due) -> ShareResult:
        consent = get_consent(self._db, ref)
        manifest = pl.wire_manifest(consent.effective) if consent is not None else []
        if consent is None or not manifest or not consent.confirmed_at:
            self._due.pop(ref, None)
            return ShareResult(ref, "share", "skipped", notes=["no confirmed consent"])
        with self._db.transaction() as conn:
            state = outbox.get_state(conn, ref)
            pending = outbox.get_withdrawal(conn, ref)
            held = outbox.held_metrics(conn, ref)
            unregistered = outbox.no_longer_registered(conn, ref)
        if state is not None and state.get("blocked") == outbox.BLOCK_STALE:
            self._due.pop(ref, None)
            return ShareResult(ref, "share", "blocked", code=outbox.BLOCK_STALE,
                               notes=["waiting for the operator to confirm again"])
        if state is not None and state.get("lapsed_at"):
            if unregistered:  # No row send; withdrawals are not affected
                self._due.pop(ref, None)
                return ShareResult(ref, "share", "blocked", code=LAPSED,
                                   notes=["no longer registered and refused by the feed "
                                          f"since {state['lapsed_at']}; rows are not sent"])
            with self._db.transaction() as conn:
                outbox.clear_lapsed(conn, ref)
            logger.info("metrics sharing for %s: the campaign is registered again; row sends "
                        "resume", ref)
        if pending is not None:
            due.at = max(parse_ts(pending.next_attempt_at), self._clock.now()
                         + timedelta(seconds=1))
            return ShareResult(ref, "share", "skipped",
                               notes=["a withdrawal is pending; rows wait for it"])
        if due.full_history is None:
            due.full_history = any(m not in held for m in manifest)
        try:
            rows, stats = pl.load_rows(
                self._db, self._cipher, ref, manifest, now=self._clock.now(),
                full_history=due.full_history,
                accounts=None if due.full_history else due.accounts)
            parts = pl.split(ref, manifest, consent.confirmed_at, rows,
                             max_rows=self._max_rows, max_bytes=self._max_bytes)
        except pl.PayloadError as exc:
            self._due.pop(ref, None)
            now = self._clock.now()
            with self._db.transaction() as conn:
                outbox.set_block(conn, ref, outbox.BLOCK_REJECTED,
                                 f"refused before sending (local check): {exc}", now)
            logger.error("metrics sharing for %s refused by the local check: %s", ref, exc)
            return ShareResult(ref, "share", "refused", code="LOCAL_CHECK", notes=[str(exc)])
        if not rows:
            self._due.pop(ref, None)
            return ShareResult(ref, "share", "skipped", stats=stats,
                               notes=["no rows to send"])
        sent_rows = 0
        for part in parts:
            if part.index < due.next_part:
                continue
            outcome, ms = await self._post(client, part.body)
            now = self._clock.now()
            if outcome.ok:
                row = self._row("metrics_sent", ref, client, outcome, ms, metrics=manifest,
                                rows=part.rows, part=part.index, parts=part.count, result="ok",
                                extra={"history": "full" if due.full_history else "restate",
                                       "reason": due.reason})

                def delivered(c, part=part, now=now):
                    outbox.record_manifest_delivered(c, ref, manifest, consent.confirmed_at,
                                                     now)
                    outbox.record_attempt(c, ref, status=204, code=None, rows=part.rows,
                                          now=now, ok=True)
                    outbox.clear_block(c, ref, only=[outbox.BLOCK_FORBIDDEN,
                                                     outbox.BLOCK_REJECTED])
                    outbox.clear_lapsed(c, ref)
                self._write(delivered, row)
                sent_rows += part.rows
                due.next_part = part.index + 1
                continue
            return self._share_failed(client, ref, due, part, outcome, ms, manifest,
                                      sent_rows, stats)
        self._due.pop(ref, None)
        logger.info("metrics sent for %s: %d row(s) in %d request(s), metrics %s (%s)", ref,
                    sent_rows, len(parts), ", ".join(manifest),
                    "full history" if due.full_history else "restate")
        return ShareResult(ref, "share", "ok", status=204, rows=sent_rows, parts=len(parts),
                           stats=stats)

    def _share_failed(self, client: MetricsClient, ref: str, due: _Due, part: pl.Part,
                      outcome: _Outcome, ms: int, manifest: list[str], sent_rows: int,
                      stats: pl.BuildStats) -> ShareResult:
        now = self._clock.now()
        block: str | None = None
        retry_at: datetime | None = None
        lapsed = False
        if outcome.status == 429:
            retry_at = now + timedelta(seconds=self._hold(outcome))
        elif outcome.fatal is not None:
            self._fatal(outcome.fatal)
        elif outcome.status == 400 and outcome.code == "STALE_CONSENT":
            block = outbox.BLOCK_STALE
        elif outcome.status == 400 and outcome.code not in (None, "BAD_BODY"):
            block = outbox.BLOCK_REJECTED
        elif outcome.status == 403 and outcome.code not in (None, "BAD_BODY"):
            with self._db.transaction() as conn:
                lapsed = outbox.no_longer_registered(conn, ref)
            if not lapsed:
                block = outbox.BLOCK_FORBIDDEN
        elif outcome.status == 503 and outcome.code == "UNAVAILABLE":
            retry_at = now + RETRY_UNAVAILABLE
        else:
            due.attempts += 1
            retry_at = now + backoff(due.attempts)
        if retry_at is not None and retry_at >= due.created + SHARE_DEADLINE:
            retry_at = None
        result = ("retry" if retry_at is not None
                  else "blocked" if block or lapsed else "failed")
        row = self._row("metrics_sent", ref, client, outcome, ms, metrics=manifest,
                        rows=part.rows, part=part.index, parts=part.count, result=result,
                        extra={"history": "full" if due.full_history else "restate",
                               "reason": due.reason,
                               **({"retry_in_s": int((retry_at - now).total_seconds())}
                                  if retry_at else {}),
                               **({"lapsed": True} if lapsed else {})})

        def failed(c):
            outbox.record_attempt(c, ref, status=outcome.status, code=outcome.code,
                                  rows=part.rows, now=now, ok=False)
            if block is not None:
                outbox.set_block(c, ref, block, _block_message(block, outcome), now)
            if lapsed:
                # The one alert for this state is METRICS_LAPSED; an older FORBIDDEN goes.
                outbox.clear_block(c, ref, only=[outbox.BLOCK_FORBIDDEN])
                outbox.mark_lapsed(c, ref, now)
        self._write(failed, row)
        if retry_at is not None:
            due.at = retry_at
        else:
            self._due.pop(ref, None)
        logger.warning("metrics sharing for %s part %d/%d: %s %s%s", ref, part.index,
                       part.count, outcome.status or "no answer", outcome.code or "",
                       f"; retry at {ts(retry_at)}" if retry_at else
                       "; no longer registered: row sends stopped (withdrawals continue)"
                       if lapsed else ("; blocked" if block else "; next tick"))
        return ShareResult(ref, "share", result, status=outcome.status, code=outcome.code,
                           rows=sent_rows, parts=part.count, stats=stats)

    def _fatal(self, info: FatalInfo) -> None:
        # Nothing more is sent this round; the feed client (same key) shows the alert.
        self._due.clear()
        if self._on_fatal is not None:
            try:
                self._on_fatal(info)
            except Exception:  # noqa: BLE001
                logger.exception("metrics sharing: fatal hand-off failed")

    # --- display ---------------------------------------------------------------------------------

    def alerts(self) -> list[dict[str, Any]]:
        return sharing_alerts(self._db)


def _block_message(block: str, outcome: _Outcome) -> str:
    text = outcome.message or ""
    if block == outbox.BLOCK_STALE:
        return ("The feed holds a newer consent for this campaign (its clock and this "
                "machine's disagree). Confirm the sharing choice again.")
    if block == outbox.BLOCK_FORBIDDEN:
        return ("The feed refused the rows: the campaign is not registered to this key, or a "
                "row is dated outside the campaign flight. " + text)[:300]
    return ("The feed refused the request as malformed (a bug in this connector): "
            + text)[:300]


def sharing_alerts(db: Database) -> list[dict[str, Any]]:
    """Dashboard alerts: blocks and withdrawals failing ≥ 3 times."""
    out: list[dict[str, Any]] = []
    with db.transaction() as conn:
        states = outbox.all_states(conn)
        pending = outbox.pending_withdrawals(conn)
    for s in states:
        block = s.get("blocked")
        if not block:
            continue
        code = {outbox.BLOCK_STALE: "CONSENT_STALE",
                outbox.BLOCK_FORBIDDEN: "METRICS_FORBIDDEN",
                outbox.BLOCK_REJECTED: "METRICS_REJECTED"}[block]
        out.append({"level": "error" if block != outbox.BLOCK_FORBIDDEN else "warning",
                    "code": code, "campaign_ref": s["campaign_ref"],
                    "message": f"Metric sharing for campaign {s['campaign_ref']}: "
                               f"{s.get('blocked_message') or block}"})
    for s in states:
        if not s.get("lapsed_at"):
            continue
        with db.transaction() as conn:
            still = outbox.lapsed_since(conn, s["campaign_ref"])
        if still:
            until = (parse_ts(still) + STOP_AFTER_LAPSE).date().isoformat()
            out.append({
                "level": "warning", "code": "METRICS_LAPSED", "campaign_ref": s["campaign_ref"],
                "message": f"Metric sharing for campaign {s['campaign_ref']}: the campaign is "
                           "no longer registered and the feed refused its rows on "
                           f"{still[:10]}, so no more rows are sent (withdrawals still are). "
                           f"Metrics collection for it stops after {until}."})
    for w in pending:
        if w.attempts >= WITHDRAWAL_ALERT_AFTER:
            out.append({"level": "error", "code": "WITHDRAWAL_PENDING",
                        "campaign_ref": w.campaign_ref,
                        "message": f"A metric withdrawal for campaign {w.campaign_ref} has not "
                                   f"reached the feed after {w.attempts} attempts (last: "
                                   f"{w.last_status or 'no answer'} {w.last_code or ''}). "
                                   "It keeps retrying."})
    return out


def consented_campaigns(db: Database) -> list[Consent]:
    return [c for c in all_consents(db) if pl.wire_manifest(c.effective)]


__all__ = [
    "BACKOFF_CAP", "BACKOFF_START", "LAPSED", "MetricsClient", "MetricsSharer", "RETRY_UNAVAILABLE",
    "SHARE_DEADLINE", "ShareResult", "backoff", "consented_campaigns", "sharing_alerts",
]
