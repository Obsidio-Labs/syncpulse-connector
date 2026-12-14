"""The feed client: WebSocket ``/v3/stream`` with a REST fallback.

The reconnect loop uses ``min(60, 2^n) + rand(0, 1)`` backoff, with fatal close codes, a
silence watchdog and a fatal error state. The agent sends only what §4.2 lists.

**Connection (§2, §3, §4.1, §4.2).** Every handshake carries ``Authorization: Bearer
obs_feed_…``, ``Obsidio-Feed-Protocol: 3.1`` and ``User-Agent: obsidio-sync-connector/<ver>``.
The feed sends ``hello``; the client then sends ``subscribe{since}`` as its first frame, with
the durable cursor, and ``agent_heartbeat`` (agent_version, uptime_s, feed_lag_s) right away
and every 60 s. Nothing else is ever sent on the socket.

**Inbound.** Every frame goes through the explicit allowlist parser
(:func:`agent.feed.frames.parse_frame`); unknown types and invalid frames are dropped and
logged. Accepted frames go to one :class:`~agent.feed.sink.FeedSink`, shared with the REST
path. Only ``window_open`` / ``window_extend`` can lead to a platform change, and only via
the local mapping. Heartbeats, the catalogue, close codes and silence never change platform
state (§10 item 7).

**Liveness (§7.2).** No frame for 90 s means the link is dead: close and reconnect. The UI
alert after 5 min without a heartbeat lives in :class:`~agent.feed.health.FeedHealth`.

**Close codes (§4.4).**

| Code | Behaviour |
|---|---|
| 4401 / 4403 / 4426 | fatal: persistent alert, stop until the operator acts |
| 4409 | reconnect with backoff; "another agent is using this key" once repeated |
| 4429 | reconnect after a backoff of at least 60 s |
| 4400 | logged as a connector bug; reconnect with backoff |
| 1000 / 1001 / 4408 / other | reconnect with backoff |

**REST fallback (§7.1).** After 2 consecutive failed WebSocket connects (no ``hello``), the
:class:`~agent.feed.rest.RestPoller` starts, while the WebSocket keeps retrying. Once a
WebSocket delivers ``hello`` again, the poller is stopped **before** ``subscribe`` is sent, so
the two transports never deliver at the same time and the cursor moves through one ordered
stream (no frame can be skipped by an interleaving).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from agent.feed.frames import (
    PROTOCOL_MAJOR,
    Catalogue,
    ErrorFrame,
    Event,
    FrameError,
    Heartbeat,
    Hello,
    ReplayTruncated,
    WindowExtend,
    WindowOpen,
    parse_frame,
)
from agent.feed.health import EGRESS_FATAL_CODE, FATAL_CLOSE_CODES, FatalFeedError, FatalInfo
from agent.feed.rest import USER_AGENT, FeedRestClient, RestPoller, feed_headers
from agent.feed.sink import FeedSink, IntakeFailedError
from agent.net import egress

if TYPE_CHECKING:
    from agent.engine.clock import Clock

logger = logging.getLogger(__name__)

CLOSE_SUPERSEDED = 4409
CLOSE_RATE_LIMITED = 4429
CLOSE_PROTOCOL = 4400


@dataclass(frozen=True)
class FeedTimings:
    """Every interval of the client (protocol defaults). Tests shrink them."""

    agent_heartbeat_s: float = 60.0  # §4.2 / §7.2
    silence_s: float = 90.0  # §7.2: no frame for this long → reconnect
    rest_poll_s: float = 30.0  # §7.1
    rest_after_failures: int = 2  # §7.1: failed WS connects before REST polling starts
    backoff_base_s: float = 1.0  # §7.1: min(60, 1 s × 2^attempt) + rand(0, 1 s)
    backoff_cap_s: float = 60.0
    jitter_s: float = 1.0
    rate_limited_min_s: float = 60.0  # §4.4: 4429 → at least 60 s
    open_timeout_s: float = 10.0  # TCP + TLS + HTTP upgrade
    hello_timeout_s: float = 30.0  # upgrade done, no hello: a failed connect
    stable_after_s: float = 30.0  # a session this long resets the backoff
    close_timeout_s: float = 5.0
    watchdog_tick_s: float = 5.0


def backoff_delay(attempt: int, timings: FeedTimings, rand: Callable[[], float]) -> float:
    """§7.1: ``min(cap, base × 2^attempt) + random(0, jitter)``."""
    return min(timings.backoff_cap_s, timings.backoff_base_s * (2 ** min(attempt, 30))) + (
        rand() * timings.jitter_s
    )


@dataclass
class _Session:
    established: bool = False  # `hello` received
    code: int | None = None  # close code (received, else sent), None if the socket never opened
    reason: str = ""
    duration_s: float = 0.0
    fatal: FatalInfo | None = None
    error_code: str | None = None  # from an `error` frame on this session (§4.1)


class FeedClient:
    def __init__(
        self,
        *,
        ws_url: str,
        api_key: str,
        rest: FeedRestClient,
        sink: FeedSink,
        clock: Clock,
        agent_version: str,
        timings: FeedTimings | None = None,
        rand: Callable[[], float] = random.random,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ws_url = ws_url
        self._headers = feed_headers(api_key)
        self._rest = rest
        self._sink = sink
        self._health = sink.health
        self._clock = clock
        self._agent_version = agent_version
        self._t = timings or FeedTimings()
        self._rand = rand
        self._monotonic = monotonic
        self._started = monotonic()
        self._rest_task: asyncio.Task | None = None
        self._rest_stop: asyncio.Event | None = None
        self._fatal_from_rest: FatalInfo | None = None
        self.connects = 0  # WS attempts (for tests and the UI)
        self.sessions = 0  # established WS sessions

    # --- public -------------------------------------------------------------------------

    def uptime_s(self) -> int:
        return max(0, int(self._monotonic() - self._started))

    async def aclose(self) -> None:
        """Close the REST client's HTTP pool (the runtime calls this after :meth:`run`)."""
        await self._rest.aclose()

    @property
    def rest_active(self) -> bool:
        return self._rest_task is not None and not self._rest_task.done()

    async def run(self, stop: asyncio.Event) -> None:
        """Connect, deliver, reconnect, until ``stop`` is set. Raises :class:`FatalFeedError`
        on 4401/4403/4426 (WS) or their REST equivalents, after stopping the REST poller."""
        attempt = 0
        failed = 0
        try:
            while not stop.is_set():
                self._raise_if_rest_fatal()
                self._health.on_connecting()
                session = await self._connect_once(stop)
                if stop.is_set():
                    return
                if session.fatal is not None:
                    await self._stop_rest()
                    self._health.on_fatal(session.fatal)
                    raise FatalFeedError(session.fatal)
                self._health.on_disconnected(
                    code=session.code, reason=session.reason, established=session.established,
                )
                failed = 0 if session.established else failed + 1
                if session.code == CLOSE_SUPERSEDED:
                    self._health.on_superseded()
                if session.code == CLOSE_PROTOCOL:
                    logger.error(
                        "feed closed 4400 (malformed or unexpected client frame): this is a "
                        "connector bug; reconnecting"
                    )
                if failed >= self._t.rest_after_failures:
                    self._start_rest()

                stable = session.established and session.duration_s >= self._t.stable_after_s
                if stable and session.code not in (
                    CLOSE_SUPERSEDED, CLOSE_RATE_LIMITED, CLOSE_PROTOCOL
                ):
                    attempt = 0
                delay = backoff_delay(attempt, self._t, self._rand)
                attempt += 1
                if session.code == CLOSE_RATE_LIMITED:
                    delay = max(delay, self._t.rate_limited_min_s)
                logger.info(
                    "feed WebSocket %s (code %s%s); reconnecting in %.1fs",
                    "closed" if session.established else "connect failed", session.code,
                    f", {session.reason}" if session.reason else "", delay,
                )
                await self._wait(stop, delay)
            self._raise_if_rest_fatal()
        finally:
            await self._stop_rest()
            if stop.is_set():
                self._health.on_stopped()

    # --- one WebSocket session ----------------------------------------------------------

    async def _connect_once(self, stop: asyncio.Event) -> _Session:
        session = _Session()
        started = self._monotonic()
        self.connects += 1
        try:
            async with egress.ws_connect(
                self._ws_url,
                additional_headers=self._headers,
                user_agent_header=USER_AGENT,
                open_timeout=self._t.open_timeout_s,
                close_timeout=self._t.close_timeout_s,
                ping_interval=None,  # liveness is the feed's JSON heartbeat (§7.2)
                ping_timeout=None,
                max_size=8 * 1024 * 1024,
                compression=None,
            ) as ws:
                await self._serve(ws, session, stop)
            session.code = session.code or _close_code(ws)
        except egress.EgressRefusedError as exc:
            # The feed URL itself is refused: fatal, never retried as transient.
            session.fatal = FatalInfo(
                code=EGRESS_FATAL_CODE, transport="ws", error_code="EGRESS_REFUSED",
                message=exc.reason, at=self._clock.now(),
            )
        except ConnectionClosed as exc:
            session.code = _closed_code(exc)
            session.reason = session.reason or (exc.rcvd.reason if exc.rcvd else "")
        except (OSError, TimeoutError, InvalidHandshake, InvalidURI) as exc:
            session.reason = f"{type(exc).__name__}: {exc}"
        except FatalFeedError as exc:
            session.fatal = exc.info
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything
            logger.exception("unexpected error in the feed WebSocket session")
            session.reason = f"unexpected {type(exc).__name__}"
        session.duration_s = self._monotonic() - started
        if session.fatal is None and session.code in FATAL_CLOSE_CODES:
            session.fatal = FatalInfo(
                code=session.code, transport="ws", error_code=session.error_code,
                message=session.reason, at=self._clock.now(),
            )
        return session

    async def _serve(self, ws: Any, session: _Session, stop: asyncio.Event) -> None:
        # 1. hello (§4.1). A socket that closes or stays mute before it is a failed connect.
        #    An `error` frame before it (4403 / 4426 / 4429 are sent that way) is recorded and
        #    the close that follows is awaited, so its close code is not lost.
        deadline = self._monotonic() + self._t.hello_timeout_s
        hello: Any = None
        while True:
            try:
                raw = await asyncio.wait_for(
                    ws.recv(), timeout=max(0.0, deadline - self._monotonic())
                )
            except TimeoutError:
                session.reason = "no hello"
                await ws.close(code=1000, reason="no hello")
                return
            hello = self._parse(raw)
            if isinstance(hello, ErrorFrame):
                self._record_error(hello, session)
                continue
            break
        if not isinstance(hello, Hello):
            session.reason = "first frame was not hello"
            await ws.close(code=1000, reason="expected hello")
            return
        if hello.protocol_major != PROTOCOL_MAJOR:
            session.fatal = FatalInfo(
                code=4426, transport="ws", error_code="UNSUPPORTED_PROTOCOL",
                message=f"feed speaks protocol {hello.protocol_version}",
                at=self._clock.now(),
            )
            await ws.close(code=1000, reason="unsupported protocol")
            return
        session.established = True
        self.sessions += 1
        self._sink.server_time(hello.server_time)
        self._health.on_frame()

        # 2. One delivering transport at a time: stop REST before subscribing.
        await self._stop_rest()
        self._health.on_connected("ws")
        self._sink.new_connection("ws", live_after=hello.last_event_id or 0)
        since = self._sink.cursor()
        await ws.send(json.dumps({"type": "subscribe", "since": since}))
        logger.info("feed WebSocket connected (protocol %s); subscribed since=%d",
                    hello.protocol_version, since)

        # 3. Receive, heartbeat and watchdog until one of them ends.
        last_frame = [self._monotonic()]
        tasks = {
            asyncio.create_task(self._receiver(ws, session, last_frame), name="feed-recv"),
            asyncio.create_task(self._heartbeats(ws), name="feed-heartbeat"),
            asyncio.create_task(self._watchdog(ws, session, last_frame), name="feed-watchdog"),
            asyncio.create_task(stop.wait(), name="feed-stop"),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.cancelled() or task.get_name() == "feed-stop":
                    continue
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if stop.is_set():
                await ws.close(code=1001, reason="connector stopping")

    async def _receiver(self, ws: Any, session: _Session, last_frame: list[float]) -> None:
        async for raw in ws:
            last_frame[0] = self._monotonic()
            frame = self._parse(raw)
            if frame is None:
                continue
            if isinstance(frame, (Event, WindowOpen, WindowExtend)):
                try:
                    await self._sink.replayable(frame, "ws")
                except IntakeFailedError:
                    # Resume from the durable cursor: the frame is redelivered, never skipped.
                    session.reason = "intake failed"
                    await ws.close(code=1011, reason="intake failed")
                    return
            elif isinstance(frame, Heartbeat):
                self._sink.heartbeat(frame, "ws")
            elif isinstance(frame, Catalogue):
                self._sink.catalogue(frame, "ws")
            elif isinstance(frame, ReplayTruncated):
                self._sink.gap(transport="ws", requested_since=frame.requested_since,
                               oldest_event_id=frame.oldest_event_id, exact=True)
            elif isinstance(frame, ErrorFrame):
                self._record_error(frame, session)
            elif isinstance(frame, Hello):
                logger.warning("ignoring a second hello frame")

    async def _heartbeats(self, ws: Any) -> None:
        """§4.2: right after subscribe, then every 60 s. Exactly the three fields."""
        while True:
            await ws.send(json.dumps({
                "type": "agent_heartbeat", "agent_version": self._agent_version,
                "uptime_s": self.uptime_s(), "feed_lag_s": self._sink.feed_lag_s,
            }))
            await asyncio.sleep(self._t.agent_heartbeat_s)

    async def _watchdog(self, ws: Any, session: _Session, last_frame: list[float]) -> None:
        tick = min(self._t.watchdog_tick_s, self._t.silence_s / 3)
        while True:
            await asyncio.sleep(tick)
            silent = self._monotonic() - last_frame[0]
            if silent > self._t.silence_s:
                logger.warning(
                    "no feed frame for %.0fs (> %.0fs): reconnecting. Platform state is "
                    "unchanged; open windows still end on time", silent, self._t.silence_s,
                )
                session.reason = "feed silent"
                await ws.close(code=1000, reason="feed silent")
                return

    def _record_error(self, frame: ErrorFrame, session: _Session) -> None:
        """An `error` frame is always followed by a close (§4.1). Display only."""
        logger.warning("feed error frame %s: %s", frame.code, frame.message[:300])
        session.error_code = frame.code
        session.reason = session.reason or frame.code
        self._health.on_error_frame(frame.code, frame.message)

    def _parse(self, raw: str | bytes) -> Any:
        try:
            return parse_frame(raw, now=self._clock.now())
        except FrameError:
            return None  # logged by the parser (type or field names only, never values)

    # --- REST fallback ------------------------------------------------------------------

    def _start_rest(self) -> None:
        if self.rest_active:
            return
        self._rest_stop = asyncio.Event()
        poller = RestPoller(
            self._rest, self._sink, agent_version=self._agent_version, uptime_s=self.uptime_s,
            interval_s=self._t.rest_poll_s, heartbeat_s=self._t.agent_heartbeat_s,
            monotonic=self._monotonic,
        )
        self._rest_task = asyncio.create_task(poller.run(self._rest_stop), name="feed-rest")

    async def _stop_rest(self) -> None:
        task, stop = self._rest_task, self._rest_stop
        if task is None:
            return
        if stop is not None:
            stop.set()
        try:
            await task  # finishes the frame in hand, then returns
        except FatalFeedError:
            pass  # surfaced by _raise_if_rest_fatal when it matters
        except Exception:  # noqa: BLE001
            logger.exception("REST poller failed")
        finally:
            if self._rest_task is task:
                self._fatal_from_rest = _task_fatal(task)
                self._rest_task = None
                self._rest_stop = None

    def _raise_if_rest_fatal(self) -> None:
        task = self._rest_task
        info = _task_fatal(task) if task is not None and task.done() else None
        info = info or self._fatal_from_rest
        if info is not None:
            self._fatal_from_rest = None
            self._health.on_fatal(info)
            raise FatalFeedError(info)

    async def _wait(self, stop: asyncio.Event, delay: float) -> None:
        """Back off, but wake early on stop or when the REST poller died fatally."""
        waiters = {asyncio.ensure_future(stop.wait())}
        if self._rest_task is not None:
            waiters.add(self._rest_task)
        try:
            await asyncio.wait(waiters, timeout=max(0.0, delay),
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                if w is not self._rest_task:
                    w.cancel()


def _task_fatal(task: asyncio.Task | None) -> FatalInfo | None:
    if task is None or not task.done() or task.cancelled():
        return None
    exc = task.exception()
    return exc.info if isinstance(exc, FatalFeedError) else None


def _closed_code(exc: ConnectionClosed) -> int:
    if exc.rcvd is not None:
        return exc.rcvd.code
    if exc.sent is not None:
        return exc.sent.code
    return 1006


def _close_code(ws: Any) -> int | None:
    code = getattr(ws, "close_code", None)
    return int(code) if code is not None else None


def build_feed_client(
    settings: Any,
    *,
    api_key: str,
    sink: FeedSink,
    clock: Clock,
    timings: FeedTimings | None = None,
) -> FeedClient:
    """Wire a client from :class:`agent.config.AgentSettings` (used by :mod:`agent.runtime`)."""
    rest = FeedRestClient(settings.feed_http_base, api_key, clock)
    return FeedClient(
        ws_url=settings.feed_ws_url, api_key=api_key, rest=rest, sink=sink, clock=clock,
        agent_version=settings.agent_version, timings=timings,
    )


__all__ = ["FeedClient", "FeedTimings", "backoff_delay", "build_feed_client", "USER_AGENT"]
