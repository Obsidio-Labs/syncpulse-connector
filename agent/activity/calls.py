"""One activity row per platform call, reads included.

- **HTTP connectors** (Meta, DV360, TikTok): :func:`instrument` adds httpx event hooks to the
  connector's ``AsyncClient``. The row has the method, host, a **path template** (numeric ids
  replaced by ``{id}``; the query string is never kept, it can carry tokens), the status and
  the duration to the response headers. Bodies and headers are never read.
- **Google Ads** (gRPC through the ``google-ads`` library, no httpx): :func:`platform_call`
  wraps each connector method that reaches the API, at the method level
  (``GoogleAdsService/Search``, ``CampaignService/MutateCampaigns``).

**Scope.** The caller states who is calling and for what with :func:`call_scope` (a context
variable, so it follows the call into asyncio tasks and ``asyncio.to_thread``). The executor
opens one per action and writes the scope's call rows in the same transaction as the
action's decision row, after stamping the §9.1 code of a failed action on the call that
failed. Rows of any other scope (mapping validation, Test connection), or of a call made
with no scope, are queued and batched.

``mutating`` = the call can change platform state: a non-GET HTTP method outside the OAuth
token endpoints and the reporting hosts, or a gRPC ``Mutate*`` method. That is the
"mutating calls only" filter, and it means entity status changes only. Reporting hosts:
DV360's Bid Manager API creates, runs and deletes *report queries*,
reporting objects with no effect on any ad entity or its delivery. Those POST/DELETE calls are
never ``mutating``; they are logged under their own kind, ``report_query`` (events
``report_query_create`` / ``_run`` / ``_delete``), so they stay visible and filterable on
/activity without looking like campaign changes. Their GETs (polls) stay ``call`` rows.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

    from agent.activity.recorder import ActivityRecorder

logger = logging.getLogger(__name__)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: OAuth token exchanges are POSTs that change nothing on the ad platform.
_TOKEN_ENDPOINTS = (("oauth2.googleapis.com", "/token"), ("", "/oauth2/access_token/"))
#: Hosts whose non-GET calls only manage report objects (never ad entities).
_REPORTING_HOSTS = frozenset({"doubleclickbidmanager.googleapis.com"})
_ID_RUN = re.compile(r"(?<![0-9A-Za-z.])\d{4,}(?![0-9])")

#: Set by the runtime: where rows go when no scope names a recorder.
_default_recorder: ActivityRecorder | None = None


def set_default_recorder(recorder: ActivityRecorder | None) -> None:
    global _default_recorder
    _default_recorder = recorder


def path_template(path: str) -> str:
    """``/v23.0/act_2200000000000334/campaigns`` → ``/v23.0/act_{id}/campaigns``."""
    return _ID_RUN.sub("{id}", path.split("?", 1)[0])


def report_query_event(method: str, host: str, path: str) -> str | None:
    """The ``report_query`` event of a report-object call, or None for any other call."""
    method = method.upper()
    if host not in _REPORTING_HOSTS or method not in _MUTATING_METHODS:
        return None
    if method == "DELETE":
        return "report_query_delete"
    if path.endswith(":run"):
        return "report_query_run"
    return "report_query_create"


def is_mutating(method: str, host: str, path: str) -> bool:
    if method.upper() not in _MUTATING_METHODS:
        return False
    if host in _REPORTING_HOSTS:
        return False
    for h, p in _TOKEN_ENDPOINTS:
        if (not h or host == h) and path.endswith(p):
            return False
    return True


@dataclass
class CallScope:
    recorder: ActivityRecorder | None
    actor: str = "engine"
    purpose: str = ""
    platform: str | None = None
    account: str | None = None
    entity: str | None = None
    campaign_ref: str | None = None
    window_id: str | None = None
    rows: list[dict[str, Any]] = field(default_factory=list)
    inflight: dict[int, dict[str, Any]] = field(default_factory=dict)
    claimed: bool = False

    def take(self, *, code: str | None = None) -> list[dict[str, Any]]:
        """Claim the scope's rows (the caller writes them). A call still waiting for its
        response when the scope ends got none (timeout, connection error): it is kept, with
        result ``no_response``. ``code`` (the §9.1 code of a failed action) is stamped on
        the last call, the one that failed."""
        if self.recorder is not None:
            for pending in list(self.inflight.values()):
                self.rows.append(_row(self.recorder, self, pending, status=None,
                                      result="no_response"))
        self.inflight.clear()
        if code and self.rows:
            last = self.rows[-1]
            last["code"] = code
            if last.get("result") != "refused":  # a refused call stays "refused"
                last["result"] = "error"
        self.claimed = True
        rows, self.rows = self.rows, []
        return rows


_scope: ContextVar[CallScope | None] = ContextVar("obsidio_call_scope", default=None)
#: Requests made with no scope, waiting for their response.
_unscoped_inflight: dict[int, dict[str, Any]] = {}


@contextmanager
def call_scope(recorder: ActivityRecorder | None, *, actor: str = "engine", purpose: str = "",
               platform: str | None = None, account: str | None = None,
               entity: str | None = None, campaign_ref: str | None = None,
               window_id: str | None = None) -> Iterator[CallScope]:
    scope = CallScope(recorder or _default_recorder, actor=actor, purpose=purpose,
                      platform=platform, account=account, entity=entity,
                      campaign_ref=campaign_ref, window_id=window_id)
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)
        if not scope.claimed and scope.recorder is not None:
            rows = scope.take()
            if rows:
                scope.recorder.queue(*rows)


def _row(recorder: ActivityRecorder, scope: CallScope | None, call: dict[str, Any], *,
         status: int | None, result: str, extra: dict[str, Any] | None = None
         ) -> dict[str, Any]:
    duration = int(round((time.perf_counter() - call["start"]) * 1000))
    method, host, path = call["method"], call["host"], call["path"]
    outcome = f"{status}" if status is not None else result
    return recorder.make(
        call.get("kind", "call"), call.get("event", "http"),
        actor=scope.actor if scope else "engine",
        summary=f"{method} {host}{path} → {outcome} ({duration} ms)",
        campaign_ref=scope.campaign_ref if scope else None,
        window_id=scope.window_id if scope else None,
        platform=call["platform"],
        account=scope.account if scope else None,
        entity=scope.entity if scope else None,
        http_method=method, http_host=host, http_path=path, http_status=status,
        duration_ms=duration, mutating=call["mutating"], result=result,
        detail={**({"purpose": scope.purpose} if scope and scope.purpose else {}),
                **(extra or {})},
    )


def _deliver(scope: CallScope | None, row: dict[str, Any]) -> None:
    if scope is not None:
        scope.rows.append(row)
    elif _default_recorder is not None:
        _default_recorder.queue(row)


def record_refused(method: str, host: str, path: str, platform: str | None) -> None:
    """One ``call`` row for a request the egress allowlist refused before any socket:
    method, host, path template, no status, ``result=refused``. In an
    executor scope it is written with the action's decision row, like any call."""
    scope = _scope.get()
    recorder = scope.recorder if scope is not None else _default_recorder
    if recorder is None:
        return
    method = method.upper()
    path = path_template(path or "/")
    call = {"method": method, "host": host, "path": path, "platform": platform,
            "mutating": is_mutating(method, host, path), "start": time.perf_counter()}
    _deliver(scope, _row(recorder, scope, call, status=None, result="refused"))


# --- httpx (Meta, DV360, TikTok) ---------------------------------------------------------

def instrument(client: httpx.AsyncClient, platform: str) -> httpx.AsyncClient:
    """Add the activity hooks to a connector's httpx client (idempotent)."""
    if getattr(client, "_obsidio_activity", False):
        return client

    async def on_request(request: httpx.Request) -> None:
        scope = _scope.get()
        if scope is None and _default_recorder is None:
            return
        if scope is not None and scope.recorder is None:
            return
        method = request.method.upper()
        host = request.url.host or ""
        path = path_template(request.url.path or "/")
        call = {"method": method, "host": host, "path": path, "platform": platform,
                "mutating": is_mutating(method, host, path), "start": time.perf_counter()}
        report_event = report_query_event(method, host, path)
        if report_event is not None:
            call["kind"], call["event"] = "report_query", report_event
        (scope.inflight if scope is not None else _unscoped_inflight)[id(request)] = call

    async def on_response(response: httpx.Response) -> None:
        scope = _scope.get()
        inflight = scope.inflight if scope is not None else _unscoped_inflight
        call = inflight.pop(id(response.request), None)
        recorder = scope.recorder if scope is not None else _default_recorder
        if call is None or recorder is None:
            return
        status = response.status_code
        _deliver(scope, _row(recorder, scope, call, status=status,
                             result="ok" if status < 400 else "error"))

    try:
        hooks = client.event_hooks
        client.event_hooks = {
            "request": [*hooks.get("request", []), on_request],
            "response": [*hooks.get("response", []), on_response],
        }
        client._obsidio_activity = True  # type: ignore[attr-defined]
    except (AttributeError, TypeError):  # not an httpx client (a test double): no hooks
        pass
    return client


# --- Google Ads (gRPC, method level) -----------------------------------------------------

GOOGLE_ADS_HOST = "googleads.googleapis.com"


@asynccontextmanager
async def platform_call(platform: str, rpc: str, *, host: str = GOOGLE_ADS_HOST,
                        mutating: bool | None = None) -> AsyncIterator[None]:
    """Record one method-level platform call (no HTTP layer to hook)."""
    scope = _scope.get()
    recorder = scope.recorder if scope is not None else _default_recorder
    if recorder is None:
        yield
        return
    is_mut = mutating if mutating is not None else rpc.split("/")[-1].startswith("Mutate")
    call = {"method": "gRPC", "host": host, "path": rpc, "platform": platform,
            "mutating": is_mut, "start": time.perf_counter(), "event": "rpc"}
    try:
        yield
    except BaseException as exc:
        row = _row(recorder, scope, call, status=None, result="error")
        row["detail"] = row["detail"][:-1] + ("," if row["detail"] != "{}" else "") + \
            f'"error":"{type(exc).__name__}"}}'
        _deliver(scope, row)
        raise
    _deliver(scope, _row(recorder, scope, call, status=None, result="ok"))


def current_scope() -> CallScope | None:
    return _scope.get()


__all__ = [
    "CallScope",
    "GOOGLE_ADS_HOST",
    "call_scope",
    "current_scope",
    "instrument",
    "is_mutating",
    "path_template",
    "platform_call",
    "record_refused",
    "report_query_event",
    "set_default_recorder",
]
