"""Per-day detections / windows overlay for a report.

Pure functions over what the feed sent and the engine kept:

- **Detections** = the ``event`` frames of the campaign (§5.5: one selected detection
  produces exactly one ``event``; ``window_open`` / ``window_extend`` are derived from the
  same detections, so they are not counted again). Per day, and per (spot_ref, channel).
- **Windows opened** = ``windows`` rows whose ``detected_at`` (the opening detection) falls
  on the day.
- **Window minutes** = the union of ``[detected_at, ends_at)`` over the campaign's windows
  (``ends_at`` is the effective, clamped end), clipped to each day and to *now* (an open
  window's future minutes are not counted). Overlapping windows are counted once.

Days are calendar days in the report's time zone (the platform account's), so the
overlay lines up with the platform's daily rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Detection:
    detected_at: datetime  # aware UTC
    spot_ref: str
    channel: str


@dataclass(frozen=True)
class WindowSpan:
    detected_at: datetime  # aware UTC
    ends_at: datetime  # effective (clamped) end


@dataclass(frozen=True)
class DayOverlay:
    date: str
    detections: int
    windows_opened: int
    window_minutes: float


def _day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0), tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    return start, end


def _merge(spans: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if out and start <= out[-1][1]:
            if end > out[-1][1]:
                out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def overlay_by_day(detections: Iterable[Detection], windows: Iterable[WindowSpan], *,
                   timezone: str, now: datetime, date_from: str | None = None,
                   date_to: str | None = None) -> dict[str, DayOverlay]:
    """``{day: DayOverlay}`` for every day with a detection, an opened window or window
    minutes, inside the optional inclusive range."""
    tz = ZoneInfo(timezone)
    det: dict[str, int] = {}
    opened: dict[str, int] = {}
    minutes: dict[str, float] = {}

    def keep(day: str) -> bool:
        return (date_from is None or day >= date_from) and (date_to is None or day <= date_to)

    for d in detections:
        day = d.detected_at.astimezone(tz).date().isoformat()
        if keep(day):
            det[day] = det.get(day, 0) + 1
    spans: list[tuple[datetime, datetime]] = []
    for w in windows:
        day = w.detected_at.astimezone(tz).date().isoformat()
        if keep(day):
            opened[day] = opened.get(day, 0) + 1
        spans.append((w.detected_at, min(w.ends_at, now)))
    for start, end in _merge(spans):
        day = start.astimezone(tz).date()
        last = end.astimezone(tz).date()
        while day <= last:
            lo, hi = _day_bounds(day, tz)
            part = (min(end, hi) - max(start, lo)).total_seconds()
            key = day.isoformat()
            if part > 0 and keep(key):
                minutes[key] = minutes.get(key, 0.0) + part / 60
            day += timedelta(days=1)
    days = set(det) | set(opened) | set(minutes)
    return {day: DayOverlay(date=day, detections=det.get(day, 0),
                            windows_opened=opened.get(day, 0),
                            window_minutes=round(minutes.get(day, 0.0), 1))
            for day in sorted(days)}


def detections_by_spot(detections: Iterable[Detection], *, timezone: str,
                       date_from: str | None = None,
                       date_to: str | None = None) -> list[tuple[str, str, int]]:
    """``[(spot_ref, channel, count)]`` inside the range, most detections first."""
    tz = ZoneInfo(timezone)
    counts: dict[tuple[str, str], int] = {}
    for d in detections:
        day = d.detected_at.astimezone(tz).date().isoformat()
        if (date_from is None or day >= date_from) and (date_to is None or day <= date_to):
            counts[(d.spot_ref, d.channel)] = counts.get((d.spot_ref, d.channel), 0) + 1
    return sorted(((s, c, n) for (s, c), n in counts.items()),
                  key=lambda x: (-x[2], x[0], x[1]))


__all__ = ["DayOverlay", "Detection", "WindowSpan", "detections_by_spot", "overlay_by_day"]
