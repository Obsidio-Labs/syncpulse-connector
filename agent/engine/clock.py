"""Engine clock. Production uses the system UTC clock; tests inject a fake one."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from agent.feed.frames import format_utc


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time, timezone-aware UTC."""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def ts(value: datetime) -> str:
    """The DB/wire text form (UTC, milliseconds, ``Z``); fixed width, so text order = time
    order. Sub-millisecond parts are truncated, as on the wire."""
    return format_utc(value)


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


__all__ = ["Clock", "SystemClock", "ts", "parse_ts"]
