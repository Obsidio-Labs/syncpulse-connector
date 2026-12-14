"""REST side of the feed (§2, §4.3, §7.1): the fallback used while the WebSocket fails.

- :class:`FeedRestClient`: ``GET /v3/events``, ``GET /v3/catalogue``,
  ``POST /v3/agent-heartbeat``. Every request carries ``Authorization: Bearer obs_feed_…``
  (never in a query string, §3), ``Obsidio-Feed-Protocol: 3.1`` (§2) and the explicit
  ``User-Agent: obsidio-sync-connector/<version>``. Redirects are not followed.
- :class:`RestPoller`: after 2 failed WebSocket connects the client starts it. Every 30 s it
  fetches the catalogue, drains ``/v3/events`` from the durable cursor (page by page while
  ``has_more``) through the same :class:`~agent.feed.sink.FeedSink` as the WebSocket, and
  posts the agent heartbeat (every 60 s, §7.2). It stops when the WebSocket works again.
- :func:`rest_truncated`: the §4.3 truncation rule (``since`` > 0 and ``since`` <
  ``oldest_event_id``). Conservative: event ids are gapped, so it can report a gap when
  nothing was lost; it never misses one. ``since`` = 0 is a first sync, never a gap.

**Fatal vs transient.** A 401 / 403 / 426 is fatal (the REST equivalents of close codes
4401 / 4403 / 4426) only when the body is the feed's own error body naming
``UNAUTHORIZED`` / ``KEY_REVOKED`` / ``TENANT_DISABLED`` / ``UNSUPPORTED_PROTOCOL``. Anything
else (an HTML page from a proxy or Cloudflare, a 5xx, a timeout) is transient and retried at
the next poll: stopping the connector because a CDN answered 403 would be the worse failure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from agent import __version__
from agent.feed.frames import (
    PROTOCOL_VERSION,
    Catalogue,
    EventsPage,
    FrameError,
    parse_catalogue_body,
    parse_events_page,
)
from agent.feed.health import EGRESS_FATAL_CODE, FatalFeedError, FatalInfo
from agent.feed.sink import IntakeFailedError
from agent.net import egress

if TYPE_CHECKING:
    from agent.engine.clock import Clock
    from agent.feed.sink import FeedSink

logger = logging.getLogger(__name__)

#: Sent on every HTTP and WebSocket request.
USER_AGENT = f"obsidio-sync-connector/{__version__}"
PROTOCOL_HEADER = "Obsidio-Feed-Protocol"

#: §4.3: 1..1000, default 500.
EVENTS_PAGE_LIMIT = 500
#: §7.1: poll interval while REST-only.
REST_POLL_S = 30.0
#: §7.2: agent heartbeat interval.
AGENT_HEARTBEAT_S = 60.0

_FATAL_REST = {
    (401, "UNAUTHORIZED"): 4401,
    (403, "KEY_REVOKED"): 4403,
    (403, "TENANT_DISABLED"): 4403,
    (426, "UNSUPPORTED_PROTOCOL"): 4426,
}


def feed_headers(api_key: str) -> dict[str, str]:
    """The auth and protocol headers of every feed request (§2, §3). The User-Agent is set
    by each transport."""
    if not api_key:
        raise ValueError("no feed API key")
    return {"Authorization": f"Bearer {api_key}", PROTOCOL_HEADER: PROTOCOL_VERSION}


def rest_truncated(since: int, oldest_event_id: int | None) -> bool:
    """§4.3: the replay was (possibly) truncated. ``since`` = 0 is never a gap."""
    return since > 0 and oldest_event_id is not None and since < oldest_event_id


class RestError(RuntimeError):
    """A transient REST failure: retried at the next poll."""

    def __init__(self, status: int | None, code: str | None, message: str,
                 retry_after: float | None = None) -> None:
        super().__init__(f"feed REST {status or '-'} {code or ''}: {message}".strip())
        self.status = status
        self.code = code
        self.retry_after = retry_after


class FeedRestClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        clock: Clock,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> None:
        self._clock = clock
        self._client = egress.client(
            egress.FEED,
            base_url=base_url.rstrip("/"),
            headers={**feed_headers(api_key), "User-Agent": USER_AGENT},
            timeout=timeout or httpx.Timeout(30.0, connect=10.0),
            transport=transport,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def events(self, since: int, limit: int = EVENTS_PAGE_LIMIT) -> EventsPage:
        resp = await self._request("GET", "/v3/events", params={"since": since, "limit": limit})
        try:
            return parse_events_page(resp.content, now=self._clock.now())
        except FrameError as exc:
            raise RestError(resp.status_code, "BAD_BODY", str(exc)) from None

    async def catalogue(self) -> Catalogue:
        resp = await self._request("GET", "/v3/catalogue")
        try:
            return parse_catalogue_body(resp.content, now=self._clock.now())
        except FrameError as exc:
            raise RestError(resp.status_code, "BAD_BODY", str(exc)) from None

    async def agent_heartbeat(self, *, agent_version: str, uptime_s: int,
                              feed_lag_s: float | None) -> None:
        await self._request("POST", "/v3/agent-heartbeat", json={
            "agent_version": agent_version, "uptime_s": int(uptime_s), "feed_lag_s": feed_lag_s,
        })

    @property
    def host(self) -> str:
        return self._client.base_url.host

    async def metrics(self, body: bytes) -> int:
        """``POST /v3/metrics`` (§4.3) with a body built by ``agent.sharing``. Returns the
        status (204). Raises :class:`RestError` / :class:`FatalFeedError` like every route.
        Called only by the sharing sender; nothing in ``agent/feed`` builds or triggers it."""
        resp = await self._request("POST", "/v3/metrics", content=body,
                                   headers={"Content-Type": "application/json"})
        return resp.status_code

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except egress.EgressRefusedError as exc:
            # The feed URL itself is refused: fatal, never retried as transient.
            raise FatalFeedError(FatalInfo(
                code=EGRESS_FATAL_CODE, transport="rest", error_code="EGRESS_REFUSED",
                message=exc.reason, at=self._clock.now(),
            )) from None
        except httpx.HTTPError as exc:
            raise RestError(None, type(exc).__name__, str(exc) or "transport error") from None
        if resp.status_code in (200, 204):
            return resp
        code, message = _error_body(resp)
        fatal = _FATAL_REST.get((resp.status_code, code or ""))
        if fatal is not None:
            raise FatalFeedError(FatalInfo(
                code=fatal, transport="rest", error_code=code, message=message,
                at=self._clock.now(),
            ))
        retry_after = None
        if resp.status_code == 429:
            try:
                retry_after = float(resp.headers.get("Retry-After", ""))
            except ValueError:
                retry_after = None
        raise RestError(resp.status_code, code, message, retry_after)


def _error_body(resp: httpx.Response) -> tuple[str | None, str]:
    """The feed's `{"error", "message"}` body, if that is what came back (§4.3)."""
    if "json" not in resp.headers.get("content-type", ""):
        return None, f"non-feed response ({resp.headers.get('content-type') or 'no type'})"
    try:
        body = resp.json()
    except ValueError:
        return None, "unreadable JSON error body"
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return None, "unexpected error body"
    return body["error"], str(body.get("message", ""))[:300]


class _StoppedError(Exception):
    pass


class RestPoller:
    """Polls the feed over REST until ``stop`` is set (§7.1 fallback)."""

    def __init__(
        self,
        rest: FeedRestClient,
        sink: FeedSink,
        *,
        agent_version: str,
        uptime_s: Callable[[], int],
        interval_s: float = REST_POLL_S,
        heartbeat_s: float = AGENT_HEARTBEAT_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rest = rest
        self._sink = sink
        self._agent_version = agent_version
        self._uptime_s = uptime_s
        self._interval = interval_s
        self._heartbeat_s = heartbeat_s
        self._monotonic = monotonic
        self._last_heartbeat: float | None = None
        self.cycles = 0

    async def run(self, stop: asyncio.Event) -> None:
        """Raises :class:`FatalFeedError` on a fatal REST answer; never raises otherwise."""
        health = self._sink.health
        health.on_rest(True)
        self._sink.new_connection("rest")
        logger.warning("feed WebSocket unavailable: polling REST every %.0fs", self._interval)
        try:
            while not stop.is_set():
                try:
                    delay = await self.poll_once(stop)
                except _StoppedError:
                    return
                await _wait(stop, delay)
        finally:
            health.on_rest(False)
            logger.info("REST polling stopped")

    async def poll_once(self, stop: asyncio.Event | None = None) -> float:
        """One cycle. Returns the delay before the next one."""
        stop = stop or asyncio.Event()
        self.cycles += 1
        health = self._sink.health
        try:
            cat = await _interruptible(stop, self._rest.catalogue())
            health.on_contact("rest")
            self._sink.catalogue(cat, "rest")
        except RestError as exc:
            if _feed_answered(exc):
                health.on_contact("rest")
            else:
                health.on_unreachable("rest", str(exc))
            if exc.status == 429:
                return self._rate_limited(exc)
            if exc.status is None:
                logger.warning("REST catalogue failed: %s", exc)
                return self._interval
            logger.warning("REST catalogue failed: %s", exc)  # e.g. 503: events still come

        try:
            await self._drain_events(stop)
            health.on_contact("rest")
            self._sink.mark_caught_up()
        except RestError as exc:
            if not _feed_answered(exc):
                health.on_unreachable("rest", str(exc))
            if exc.status == 429:
                return self._rate_limited(exc)
            logger.warning("REST events failed: %s", exc)
        except IntakeFailedError:
            return self._interval  # resume from the durable cursor next cycle

        await self._heartbeat(stop)
        return self._interval

    async def _drain_events(self, stop: asyncio.Event) -> None:
        since = self._sink.cursor()
        first = True
        while True:
            page = await _interruptible(stop, self._rest.events(since))
            if first:
                first = False
                self._sink.server_time(page.server_time)
                if page.heartbeat is not None:
                    self._sink.heartbeat(page.heartbeat, "rest")
                if rest_truncated(since, page.oldest_event_id):
                    self._sink.gap(transport="rest", requested_since=since,
                                   oldest_event_id=page.oldest_event_id, exact=False)
            for reason in page.skipped:
                logger.warning("REST events page: skipped %s", reason)
            for frame in page.events:
                if stop.is_set():
                    raise _StoppedError
                await self._sink.replayable(frame, "rest")
            if not page.has_more or page.next_since is None or page.next_since <= since:
                return
            since = page.next_since  # page on, even past frames that were skipped

    async def _heartbeat(self, stop: asyncio.Event) -> None:
        now = self._monotonic()
        if self._last_heartbeat is not None and now - self._last_heartbeat < self._heartbeat_s:
            return
        try:
            await _interruptible(stop, self._rest.agent_heartbeat(
                agent_version=self._agent_version, uptime_s=self._uptime_s(),
                feed_lag_s=self._sink.feed_lag_s,
            ))
            self._last_heartbeat = now
        except RestError as exc:
            logger.warning("REST agent heartbeat failed: %s", exc)

    def _rate_limited(self, exc: RestError) -> float:
        delay = max(self._interval, exc.retry_after or 0.0)
        logger.warning("feed REST rate limited; next poll in %.0fs", delay)
        return delay


def _feed_answered(exc: RestError) -> bool:
    """The feed itself answered (its own JSON error body, e.g. 503 ``UNAVAILABLE`` or
    429), as opposed to a transport error or a non-feed page (proxy / CDN HTML)."""
    return exc.status is not None and exc.code is not None and exc.code != "BAD_BODY"


async def _interruptible(stop: asyncio.Event, aw: Awaitable[Any]) -> Any:
    """Await an HTTP call, abandoning it if ``stop`` is set first (no state was written)."""
    task = asyncio.ensure_future(aw)
    stopper = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
    if task in done:
        return task.result()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    raise _StoppedError


async def _wait(stop: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=max(0.0, delay))
    except TimeoutError:
        pass


__all__ = [
    "USER_AGENT",
    "PROTOCOL_HEADER",
    "EVENTS_PAGE_LIMIT",
    "REST_POLL_S",
    "AGENT_HEARTBEAT_S",
    "FeedRestClient",
    "RestPoller",
    "RestError",
    "feed_headers",
    "rest_truncated",
]
