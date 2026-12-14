"""Display-only timestamp formatting for the local UI.

Every human-facing timestamp the UI renders is shown in **Romania time**
(``Europe/Bucharest``). This is a *presentation* transformation and nothing more:

- The agent stores, compares, and reasons about time in UTC everywhere internally
  (``datetime.now(UTC)`` in the window and restore logic).
  That is correct and is **not** touched by this module.
- Only the rendered strings change. This module parses a wire/ISO timestamp (already
  tz-aware) and renders it in the display zone — it never feeds back into any comparison.

Registered as the Jinja ``ro_time`` filter in ``agent.ui.server.create_app`` and applied
to every timestamp shown in a template. The IANA zone needs the ``tzdata`` package on
Windows / slim Docker (declared as a core dependency).
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

#: The single display zone for all UI timestamps (display-only — see module docstring).
DISPLAY_TZ = ZoneInfo("Europe/Bucharest")

#: Human-readable format. Includes the zone abbreviation so EET/EEST is explicit.
_FMT = "%Y-%m-%d %H:%M:%S %Z"


def to_ro(value: str | datetime | None) -> str:
    """Render an ISO string or datetime in Romania time, for DISPLAY only.

    Accepts an ISO-8601 string (what the UI snapshots carry, from ``.isoformat()``) or a
    ``datetime``. A naive value is assumed UTC (defensive — wire values are always
    tz-aware). Returns an em dash for ``None``/empty, and falls back to the original string
    if it can't be parsed, so a bad value never breaks a page render.
    """
    if value in (None, "", "—"):
        return "—"
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return value
    else:
        dt = value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(DISPLAY_TZ).strftime(_FMT)


__all__ = ["to_ro", "DISPLAY_TZ"]
