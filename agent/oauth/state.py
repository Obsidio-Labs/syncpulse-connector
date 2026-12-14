"""Pending sign-ins: the OAuth ``state`` and the PKCE verifier.

A sign-in starts on an auth slot's page. :meth:`OAuthStates.start` makes a random ``state``
(bound to the UI session, the slot and the platform) and, for Google, a PKCE verifier. The
entry lives in memory only, for :data:`STATE_TTL_S`, and is **single-use**:

- the provider's redirect (``/oauth/{provider}/callback``) arrives without the session
  cookie (it is SameSite=Strict and the redirect is cross-site), so the callback only
  *parks* the returned parameters on the entry (:meth:`park`, once) and sends the browser
  on to a same-site page;
- that page, or the "paste the URL you landed on" form, *takes* the entry
  (:meth:`take`): the session must be the one that started the sign-in. A wrong session is
  refused without consuming the entry (the right browser can still finish); every other
  outcome consumes it, and a used state is remembered so a replay is reported as such.

Nothing here is persisted: a restart forgets every pending sign-in (start again).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: How long a sign-in may take, from "Start" to finishing it (10 minutes).
STATE_TTL_S = 600
#: At most this many sign-ins wait at once (oldest dropped first).
MAX_PENDING = 64


def pkce_verifier() -> str:
    """A PKCE ``code_verifier``: 64 URL-safe characters (RFC 7636 allows 43-128)."""
    return secrets.token_urlsafe(48)


def pkce_challenge(verifier: str) -> str:
    """The S256 ``code_challenge`` for ``verifier`` (base64url, no padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class PendingAuth:
    state: str
    session_id: str
    slot_id: str
    platform: str
    provider: str  # "google" | "tiktok"
    redirect_uri: str
    verifier: str | None
    created: float
    #: The callback's query parameters, parked until the same-site page takes them.
    parked: dict[str, str] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class Refusal:
    """Why a state could not be used (shown to the operator and logged)."""

    MISSING = "missing"  # no state at all
    UNKNOWN = "unknown"  # never issued here (or this process restarted)
    USED = "used"  # already used once (a replay)
    EXPIRED = "expired"  # older than STATE_TTL_S
    OTHER_SESSION = "other_session"  # started by another browser session
    OTHER_SLOT = "other_slot"  # pasted on another auth slot's page
    NOT_RETURNED = "not_returned"  # the provider has not redirected back yet

    MESSAGES = {
        MISSING: "The address has no sign-in state, so it can't be matched to a sign-in "
                 "started here.",
        UNKNOWN: "This sign-in was not started by this connector (or the connector was "
                 "restarted since). Start the sign-in again from the auth slot's page.",
        USED: "This sign-in was already used. Each sign-in works once: start a new one.",
        EXPIRED: "This sign-in took longer than 10 minutes and expired. Start it again.",
        OTHER_SESSION: "This sign-in was started from another browser session. Finish it "
                       "in the browser where you clicked the sign-in button, or start again "
                       "here.",
        OTHER_SLOT: "This address belongs to a sign-in started for another auth slot.",
        NOT_RETURNED: "The platform has not sent this sign-in back yet. Finish signing in "
                      "on the platform's page, or paste the address you landed on.",
    }


class OAuthStates:
    """In-memory, single-use pending sign-ins (see the module docstring)."""

    def __init__(self, *, ttl_s: float = STATE_TTL_S,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_s
        self._now = now
        self._pending: dict[str, PendingAuth] = {}
        self._used: dict[str, float] = {}

    def start(self, *, session_id: str, slot_id: str, platform: str, provider: str,
              redirect_uri: str, pkce: bool) -> PendingAuth:
        self._sweep()
        while len(self._pending) >= MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        entry = PendingAuth(
            state=secrets.token_urlsafe(32), session_id=session_id, slot_id=slot_id,
            platform=platform, provider=provider, redirect_uri=redirect_uri,
            verifier=pkce_verifier() if pkce else None, created=self._now())
        self._pending[entry.state] = entry
        return entry

    def _expired(self, entry: PendingAuth) -> bool:
        return self._now() - entry.created > self._ttl

    def _sweep(self) -> None:
        now = self._now()
        for state, entry in list(self._pending.items()):
            if now - entry.created > self._ttl:
                self._pending.pop(state, None)
                self._used[state] = now
        for state, at in list(self._used.items()):
            if now - at > 2 * self._ttl:
                self._used.pop(state, None)

    def _lookup(self, state: str) -> tuple[PendingAuth | None, str | None]:
        if not state:
            return None, Refusal.MISSING
        entry = self._pending.get(state)
        if entry is None:
            return None, Refusal.USED if state in self._used else Refusal.UNKNOWN
        if self._expired(entry):
            self._consume(state)
            return None, Refusal.EXPIRED
        return entry, None

    def _consume(self, state: str) -> None:
        self._pending.pop(state, None)
        self._used[state] = self._now()

    def park(self, state: str, params: dict[str, str], *,
             provider: str | None = None) -> tuple[PendingAuth | None, str | None]:
        """The provider's redirect: keep its parameters on the entry, once. No session
        check here (the redirect carries no session cookie); :meth:`take` does it."""
        entry, refusal = self._lookup(state)
        if entry is None:
            return None, refusal
        if provider is not None and entry.provider != provider:
            return None, Refusal.UNKNOWN
        if entry.parked is not None:
            self._consume(state)  # a second redirect with the same state: a replay
            return None, Refusal.USED
        entry.parked = dict(params)
        return entry, None

    def take(self, state: str, session_id: str | None, *, slot_id: str | None = None,
             params: dict[str, str] | None = None) -> tuple[PendingAuth | None, str | None]:
        """Use the entry (single-use). ``params`` are the pasted address's parameters;
        without them the parked callback parameters are used."""
        entry, refusal = self._lookup(state)
        if entry is None:
            return None, refusal
        if not session_id or not secrets.compare_digest(entry.session_id, session_id):
            return None, Refusal.OTHER_SESSION  # not consumed: the right browser may finish
        if slot_id is not None and entry.slot_id != slot_id:
            return None, Refusal.OTHER_SLOT
        if params is None and entry.parked is None:
            return None, Refusal.NOT_RETURNED
        self._consume(state)
        if params is not None:
            entry.parked = dict(params)
        return entry, None

    def pending_count(self) -> int:
        self._sweep()
        return len(self._pending)


__all__ = ["OAuthStates", "PendingAuth", "Refusal", "STATE_TTL_S", "pkce_challenge",
           "pkce_verifier"]
