"""The local maximum window length (§8.1) and its Settings-page value.

Two local sources, never the feed (§10):

- ``OBSIDIO_MAX_WINDOW_MINUTES`` (env / ``.env``; default 60): the deployment's ceiling.
- The Settings page value, stored in ``connector.db`` (``meta`` key ``max_window_minutes``),
  range **1–60**: it may only make the clamp shorter.

The active value is the shorter of the two (the env value alone when nothing is stored). The
intake reads it inside each frame's transaction, so a change applies to **new frames only**:
a stored window keeps the end it was given, and an extend never shortens a window.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta

from agent.db.database import Database

#: The ``meta`` key holding the Settings-page value (whole minutes, as text).
META_MAX_WINDOW = "max_window_minutes"

#: The Settings page accepts 1..60 minutes.
UI_MIN_MINUTES = 1
UI_MAX_MINUTES = 60

SOURCE_SETTINGS = "settings"
SOURCE_ENV = "env"
SOURCE_DEFAULT = "default"

SOURCE_LABELS = {
    SOURCE_SETTINGS: "the Settings page (stored in connector.db)",
    SOURCE_ENV: "OBSIDIO_MAX_WINDOW_MINUTES",
    SOURCE_DEFAULT: "the built-in default",
}


@dataclass(frozen=True)
class MaxWindow:
    """The active local maximum and where it comes from (always shown)."""

    minutes: int
    source: str
    stored: int | None
    env_minutes: int
    env_set: bool

    @property
    def delta(self) -> timedelta:
        return timedelta(minutes=self.minutes)

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS[self.source]

    @property
    def stored_ignored(self) -> bool:
        """A stored value that is not active because the env ceiling is shorter."""
        return self.stored is not None and self.source != SOURCE_SETTINGS


def resolve(stored: int | None, env_minutes: int, env_set: bool) -> MaxWindow:
    env_source = SOURCE_ENV if env_set else SOURCE_DEFAULT
    if stored is not None and stored <= env_minutes:
        return MaxWindow(stored, SOURCE_SETTINGS, stored, env_minutes, env_set)
    return MaxWindow(env_minutes, env_source, stored, env_minutes, env_set)


def _parse_stored(value: str | None) -> int | None:
    """A stored value; anything unreadable or out of range counts as not set (the env ceiling
    then applies, which is never longer than what the operator could have stored)."""
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if UI_MIN_MINUTES <= n <= UI_MAX_MINUTES else None


def read_stored(db: Database) -> int | None:
    return _parse_stored(db.get_meta(META_MAX_WINDOW))


def read_stored_conn(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_MAX_WINDOW,)).fetchone()
    return _parse_stored(row["value"] if row else None)


def parse_ui_value(raw: object) -> int:
    """The Settings form value → minutes. Raises ValueError with a plain-language message."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        raise ValueError("Enter a number of minutes between 1 and 60.")
    if not text.isdecimal() or not text.isascii():
        raise ValueError(f"“{text[:20]}” is not a whole number of minutes. "
                         "Enter a number between 1 and 60.")
    n = int(text)
    if n < UI_MIN_MINUTES or n > UI_MAX_MINUTES:
        raise ValueError(f"{n} min is outside the allowed range: enter 1 to 60 minutes.")
    return n


def store(db: Database, minutes: int | None) -> None:
    """Save (or, with None, clear) the Settings value. Validated by the caller."""
    with db.transaction() as conn:
        if minutes is None:
            conn.execute("DELETE FROM meta WHERE key = ?", (META_MAX_WINDOW,))
        else:
            if not UI_MIN_MINUTES <= minutes <= UI_MAX_MINUTES:
                raise ValueError("max window out of range")
            db.set_meta(conn, META_MAX_WINDOW, minutes)


__all__ = [
    "META_MAX_WINDOW", "UI_MIN_MINUTES", "UI_MAX_MINUTES", "MaxWindow", "SOURCE_DEFAULT",
    "SOURCE_ENV", "SOURCE_SETTINGS", "parse_ui_value", "read_stored", "read_stored_conn",
    "resolve", "store",
]
