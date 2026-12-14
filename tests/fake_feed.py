"""A small, scriptable fake of the v3.1 feed for the client tests (loopback only).

It is a real Starlette app served by uvicorn on ``127.0.0.1`` (the stack the real feed uses),
so the client is exercised end to end over real sockets: the WebSocket handshake, close
codes, REST paging and headers. It never listens on anything but loopback.

What it mirrors from the real feed (docs/protocol.md §4):
- auth: ``Authorization: Bearer <key>``; WS 4401 before any data, REST 401 ``UNAUTHORIZED``;
- ``Obsidio-Feed-Protocol`` major 3, else WS ``error`` + 4426 / REST 426;
- WS order: ``hello`` → client ``subscribe`` (exactly ``{type, since}``, first) →
  ``catalogue`` → ``replay_truncated`` (``0 < since < pruned``) → replay → live;
- the client may send only ``subscribe`` once, then ``agent_heartbeat`` with exactly the three
  fields; anything else closes 4400;
- REST ``/v3/events`` (``next_since``, ``has_more``, ``oldest_event_id``, ``heartbeat``),
  ``/v3/catalogue``, ``POST /v3/agent-heartbeat`` (exactly the three fields, 204).

Scenarios (``ws_script`` entries, one per connection, then ``ws_default``):
``normal``; ``refuse`` (HTTP 403 at the upgrade, as a proxy blocking WebSockets would);
``close:<code>`` (accept, optional ``error`` frame for 4403/4426/4429, close before hello);
``close-after-hello:<code>``; ``silent`` (hello + catalogue, then nothing at all);
``mute`` (accept, never send hello).
Test controls: :meth:`push` (live frame), :meth:`drop` (close live sockets), :meth:`stop` /
:meth:`start` (kill and restart the "process" on the same port), ``rest_override``.

Run it by hand: ``python -m tests.fake_feed --port 8799`` (prints the key; ``normal``
scenario with one demo campaign and a heartbeat every 30 s).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from agent.feed.frames import format_utc

KEY = "obs_feed_" + "k" * 43
PROTOCOL = "3.1"
CREF = "5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30"
CREF_2 = "8a1f3c5e-7b9d-4e2f-a6c8-0d2e4f6a8b1c"
SPOT = "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59"
HB_FIELDS = {"agent_version", "uptime_s", "feed_lag_s"}


def wid(n: int) -> str:
    return f"c3a1e6f2-8b4d-4e7a-9c2f-{n:012d}"


def campaign(ref: str = CREF, name: str = "Brand X Winter") -> dict[str, Any]:
    return {"campaign_ref": ref, "campaign_name": name, "advertiser_name": "Brand X",
            "channels": ["Antena 1", "Pro TV"], "flight_start": "2026-11-01",
            "flight_end": "2026-12-24", "ads": [{"spot_ref": SPOT, "ad_name": "bx_30s"}]}


def event(event_id: int, detected_at: datetime, *, campaign_ref: str = CREF,
          channel: str = "Pro TV") -> dict[str, Any]:
    return {"type": "event", "event_id": event_id, "campaign_ref": campaign_ref,
            "spot_ref": SPOT, "channel": channel, "detected_at": format_utc(detected_at)}


def window(kind: str, event_id: int, window: int, detected_at: datetime, ends_at: datetime,
           *, campaign_ref: str = CREF, channel: str = "Pro TV") -> dict[str, Any]:
    return {"type": kind, "event_id": event_id, "window_id": wid(window),
            "campaign_ref": campaign_ref, "spot_ref": SPOT, "channel": channel,
            "detected_at": format_utc(detected_at), "ends_at": format_utc(ends_at)}


class _Session:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.wake = asyncio.Event()
        self.closing: asyncio.Future = asyncio.get_running_loop().create_future()
        self.client_frames: list[dict[str, Any]] = []
        self.since: Any = ...

    def request_close(self, code: int, error: str | None = None) -> None:
        if not self.closing.done():
            self.closing.set_result((code, error))

    async def send(self, frame: dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(frame))


class FakeFeed:
    def __init__(
        self,
        *,
        key: str = KEY,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        heartbeat_interval_s: float | None = None,
        server_time_offset_s: float = 0.0,
    ) -> None:
        self.key = key
        self.now = now
        self.heartbeat_interval_s = heartbeat_interval_s
        self.server_time_offset_s = server_time_offset_s
        self.frames: list[dict[str, Any]] = []
        self.oldest_retained: int | None = None  # frames below are pruned (not served)
        self.catalogue: dict[str, Any] = {"catalogue_version": 1, "campaigns": [campaign()]}
        self.ws_script: deque[str] = deque()
        self.ws_default = "normal"
        #: At-least-once redelivery (§7.1): replay from 0 whatever `since` says.
        self.replay_from_zero = False
        self.rest_override: tuple[int, Any, str] | None = None  # (status, body, content type)
        self.requests: list[dict[str, Any]] = []
        self.sessions: list[_Session] = []
        self.rest_heartbeats: list[dict[str, Any]] = []
        self.port: int | None = None
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.app = Starlette(routes=[
            WebSocketRoute("/v3/stream", self._stream),
            Route("/v3/events", self._events, methods=["GET"]),
            Route("/v3/catalogue", self._catalogue, methods=["GET"]),
            Route("/v3/agent-heartbeat", self._agent_heartbeat, methods=["POST"]),
            # Anything else (e.g. POST /v3/metrics) is recorded, then 404: the
            # The consent traffic test asserts the connector never calls it.
            Route("/{path:path}", self._other,
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]),
        ])

    # --- lifecycle ----------------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v3/stream"

    async def start(self, port: int | None = None) -> FakeFeed:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", port if port is not None else (self.port or 0)))
        self.port = sock.getsockname()[1]
        config = uvicorn.Config(self.app, lifespan="off", log_level="warning",
                                ws="websockets-sansio", timeout_graceful_shutdown=1)
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        while not self._server.started:
            if self._task.done():
                self._task.result()
            await asyncio.sleep(0.005)
        return self

    async def stop(self) -> None:
        """Stop the "process": live sockets go away and nothing listens until start()."""
        for s in list(self.sessions):
            s.request_close(1001)
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, timeout=5)
        self._server = self._task = None

    async def __aenter__(self) -> FakeFeed:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # --- controls -----------------------------------------------------------------------

    def server_time(self) -> str:
        return format_utc(self.now() + timedelta(seconds=self.server_time_offset_s))

    def push(self, *frames: dict[str, Any]) -> None:
        self.frames.extend(frames)
        self.frames.sort(key=lambda f: f["event_id"])
        for s in self.sessions:
            s.wake.set()

    def set_catalogue(self, campaigns: list[dict[str, Any]], version: int | None = None) -> None:
        self.catalogue = {
            "catalogue_version": version or self.catalogue["catalogue_version"] + 1,
            "campaigns": campaigns,
        }
        for s in self.sessions:
            s.wake.set()

    def drop(self, code: int = 1001) -> None:
        for s in self.sessions:
            s.request_close(code)

    def live(self) -> list[_Session]:
        return [s for s in self.sessions if not s.closing.done()]

    def heartbeat_body(self) -> dict[str, Any]:
        return {"server_time": self.server_time(),
                "last_event_id": self.frames[-1]["event_id"] if self.frames else None,
                "detector": {"status": "ok", "last_cycle_age_s": 4},
                "channels": [{"channel": "Pro TV", "capture": "ok", "recording_age_s": 1,
                              "segment_age_s": 3},
                             {"channel": "Antena 1", "capture": "missing",
                              "recording_age_s": None, "segment_age_s": None}]}

    def send_heartbeat(self) -> None:
        for s in self.live():
            asyncio.ensure_future(s.send({"type": "heartbeat", **self.heartbeat_body()}))

    def ws_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["transport"] == "ws"]

    def http_requests(self, path: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.requests
                if r["transport"] == "http" and (path is None or r["path"] == path)]

    def _retained(self) -> list[dict[str, Any]]:
        low = self.oldest_retained or 0
        return [f for f in self.frames if f["event_id"] >= low]

    def _catalogue_frame(self) -> dict[str, Any]:
        return {"type": "catalogue", "generated_at": self.server_time(), **self.catalogue}

    # --- shared checks ------------------------------------------------------------------

    def _record(self, transport: str, scope_headers, method: str, path: str,
                query: str = "") -> dict[str, Any]:
        entry = {"transport": transport, "method": method, "path": path, "query": query,
                 "headers": {k.lower(): v for k, v in scope_headers.items()},
                 "at": time.monotonic()}
        self.requests.append(entry)
        return entry

    def _auth_ok(self, headers) -> bool:
        return headers.get("authorization") == f"Bearer {self.key}"

    @staticmethod
    def _version_ok(headers) -> bool:
        value = headers.get("obsidio-feed-protocol") or ""
        major, dot, minor = value.partition(".")
        return bool(dot) and major == "3" and minor.isdigit()

    # --- WebSocket ----------------------------------------------------------------------

    async def _stream(self, ws: WebSocket) -> None:
        self._record("ws", ws.headers, "GET", ws.url.path)
        mode = self.ws_script.popleft() if self.ws_script else self.ws_default
        if mode == "refuse":
            await ws.close()  # before accept: an HTTP 403 to the upgrade
            return
        await ws.accept()
        if not self._auth_ok(ws.headers):
            await ws.close(code=4401)
            return
        if not self._version_ok(ws.headers):
            await ws.send_text(json.dumps({"type": "error", "code": "UNSUPPORTED_PROTOCOL",
                                           "message": "send Obsidio-Feed-Protocol: 3.1"}))
            await ws.close(code=4426)
            return
        if mode.startswith("close:"):
            code = int(mode.split(":")[1])
            names = {4403: "KEY_REVOKED", 4426: "UNSUPPORTED_PROTOCOL", 4429: "RATE_LIMITED"}
            if code in names:
                await ws.send_text(json.dumps({"type": "error", "code": names[code],
                                               "message": "scripted"}))
            await ws.close(code=code)
            return
        if mode == "mute":
            with contextlib.suppress(Exception):
                while True:
                    await ws.receive_text()
            return

        session = _Session(ws)
        self.sessions.append(session)
        await session.send({
            "type": "hello", "protocol_version": PROTOCOL, "server_time": self.server_time(),
            "last_event_id": self.frames[-1]["event_id"] if self.frames else None,
            "oldest_event_id": (self._retained() or [{"event_id": None}])[0]["event_id"],
            "heartbeat_interval_s": 30, "replay_retention_days": 7,
        })
        if mode.startswith("close-after-hello:"):
            await ws.close(code=int(mode.split(":")[1]))
            return
        subscribed: asyncio.Future = asyncio.get_running_loop().create_future()
        tasks = [asyncio.create_task(self._receiver(session, subscribed)),
                 asyncio.create_task(self._sender(session, subscribed, silent=mode == "silent"))]
        try:
            await asyncio.wait([session.closing, *tasks], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if session.closing.done():
                code, _ = session.closing.result()
                with contextlib.suppress(Exception):
                    await ws.close(code=code)

    async def _receiver(self, session: _Session, subscribed: asyncio.Future) -> None:
        while True:
            try:
                text = await session.ws.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                session.request_close(1000)
                return
            frame = json.loads(text)
            session.client_frames.append(frame)
            kind = frame.get("type")
            if kind == "subscribe" and not subscribed.done():
                since = frame.get("since", ...)
                if set(frame) != {"type", "since"} or not (
                        since is None or (isinstance(since, int) and since >= 0)):
                    session.request_close(4400)
                    return
                session.since = since
                subscribed.set_result(since)
            elif kind == "agent_heartbeat" and subscribed.done():
                if set(frame) - {"type"} != HB_FIELDS:
                    session.request_close(4400)
                    return
            else:
                session.request_close(4400)
                return

    async def _sender(self, session: _Session, subscribed: asyncio.Future, *,
                      silent: bool) -> None:
        since = await subscribed
        await session.send(self._catalogue_frame())
        sent_version = self.catalogue["catalogue_version"]
        if silent:
            await asyncio.Event().wait()
        pruned = self.oldest_retained or 0
        if self.replay_from_zero:
            position = 0
        elif since is None:
            position = self.frames[-1]["event_id"] if self.frames else 0
        elif 0 < since < pruned:
            await session.send({"type": "replay_truncated", "requested_since": since,
                                "oldest_event_id": pruned})
            position = pruned - 1
        else:
            position = since
        loop = asyncio.get_running_loop()
        next_hb = loop.time() if self.heartbeat_interval_s else None
        while not session.closing.done():
            session.wake.clear()
            if self.catalogue["catalogue_version"] != sent_version:
                await session.send(self._catalogue_frame())
                sent_version = self.catalogue["catalogue_version"]
            for f in self._retained():
                if session.closing.done():
                    return
                if f["event_id"] > position:
                    await session.send(f)
                    position = f["event_id"]
            timeout = None
            if next_hb is not None:
                if loop.time() >= next_hb:
                    await session.send({"type": "heartbeat", **self.heartbeat_body()})
                    next_hb = loop.time() + self.heartbeat_interval_s
                timeout = max(0.0, next_hb - loop.time())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(session.wake.wait(), timeout)

    # --- REST ---------------------------------------------------------------------------

    def _guard(self, request: Request) -> Response | None:
        self._record("http", request.headers, request.method, request.url.path,
                     request.url.query)
        if not self._auth_ok(request.headers):
            return JSONResponse({"error": "UNAUTHORIZED", "message": "unknown key"}, 401)
        if not self._version_ok(request.headers):
            return JSONResponse({"error": "UNSUPPORTED_PROTOCOL", "message": "send 3.1"}, 426)
        if self.rest_override is not None:
            status, body, ctype = self.rest_override
            if isinstance(body, (dict, list)):
                return JSONResponse(body, status, headers={"Retry-After": "1"})
            return Response(body, status, media_type=ctype)
        return None

    async def _events(self, request: Request) -> Response:
        if (err := self._guard(request)) is not None:
            return err
        since = int(request.query_params["since"])
        limit = int(request.query_params.get("limit", 500))
        retained = self._retained()
        rows = [f for f in retained if f["event_id"] > since]
        page = rows[:limit]
        return JSONResponse({
            "protocol_version": PROTOCOL, "server_time": self.server_time(), "events": page,
            "next_since": page[-1]["event_id"] if page else since,
            "has_more": len(rows) > limit,
            "oldest_event_id": retained[0]["event_id"] if retained else None,
            "heartbeat": self.heartbeat_body(),
        })

    async def _catalogue(self, request: Request) -> Response:
        if (err := self._guard(request)) is not None:
            return err
        return JSONResponse({"generated_at": self.server_time(), **self.catalogue})

    async def _agent_heartbeat(self, request: Request) -> Response:
        if (err := self._guard(request)) is not None:
            return err
        body = json.loads(await request.body())
        if not isinstance(body, dict) or set(body) != HB_FIELDS:
            return JSONResponse({"error": "BAD_REQUEST", "message": "fields"}, 400)
        self.rest_heartbeats.append(body)
        return Response(status_code=204)

    async def _other(self, request: Request) -> Response:
        self._record("http", request.headers, request.method, request.url.path,
                     request.url.query)
        return JSONResponse({"error": "BAD_REQUEST", "message": "no such route"}, 404)


async def _main(port: int) -> None:  # pragma: no cover - manual use
    feed = FakeFeed(heartbeat_interval_s=30)
    await feed.start(port)
    print(f"fake feed on {feed.base_url} (ws {feed.ws_url}); key {feed.key}")
    await asyncio.Event().wait()


if __name__ == "__main__":  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(prog="python -m tests.fake_feed")
    parser.add_argument("--port", type=int, default=8799)
    asyncio.run(_main(parser.parse_args().port))
