"""View rate and engagement rate definitions per platform.

Production SyncPulse runs with ``META_EXACT_RATES``, ``DV360_EXACT_RATES``,
``TIKTOK_EXACT_RATES`` and ``GOOGLE_EXACT_RATES`` all true, so the connector's default is
the **exact** definitions for all four platforms, matching SyncPulse's own reporting. The
**legacy** definitions (SyncPulse's earlier formulas) are kept behind
``OBSIDIO_RATE_DEFINITIONS=legacy``, for comparison tests only.

Every definition is a sum over the stored daily rows of one entity set and date range, so a
range or group rate is ``Σ numerator ÷ Σ denominator × 100`` (percent):

==========  ======================================  ==========================================
platform    exact (default)                          legacy
==========  ======================================  ==========================================
google_ads  engagements ÷ eligible impressions;      engagements ÷ impressions;
            TrueView views ÷ video impressions;      TrueView views ÷ impressions of the days
            both denominators per day = numerator    that had views
            ÷ Google's own daily rate
meta        post engagements ÷ impressions;          inline post engagements ÷ impressions;
            ThruPlays ÷ impressions                  ThruPlays ÷ impressions of days with views
tiktok      engagements ÷ impressions;               0 engagements (the backend stored none);
            6-second views ÷ impressions             video plays ÷ impressions of days with views
dv360       engagement: legacy formula (the backend  engagements ÷ impressions;
            defers it, COUNT_METRICS); view rate:    completions ÷ impressions of days with views
            TrueView views on YouTube line items +
            completions elsewhere ÷ all impressions
==========  ======================================  ==========================================

**Google zero days.** Google's daily rate is 0 on a day whose numerator is 0, so that day's
denominator cannot be rebuilt. The backend resolves such days with extra pairing queries;
this build counts them as 0 eligible impressions (the backend's own "zero-only" assumption)
and reports how many days it did so (``RateInputs.unknown_days``), so the report can say so.

Rates are computed by the reports; this module is the single place that says what they mean.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

EXACT = "exact"
LEGACY = "legacy"
MODES = (EXACT, LEGACY)
DEFAULT_MODE = EXACT

ENGAGEMENT = "engagement"
VIEW = "view"


@dataclass(frozen=True)
class RateDefinition:
    """``numerator`` ÷ denominator × 100 over stored daily rows.

    ``numerator`` None means the rate's numerator is 0 by definition (TikTok legacy
    engagements). ``reported_rate`` (Google exact): each day's denominator is the day's
    numerator ÷ that platform-reported percent. ``days_with_numerator``: the denominator
    counts only days whose numerator is above 0 (the backend's legacy view rate).
    """

    platform: str
    rate: str
    numerator: str | None
    denominator: str = "impressions"
    reported_rate: str | None = None
    days_with_numerator: bool = False
    label: str = ""

    def fields(self) -> frozenset[str]:
        out = {self.denominator}
        if self.numerator:
            out.add(self.numerator)
        if self.reported_rate:
            out.add(self.reported_rate)
        return frozenset(out)


@dataclass(frozen=True)
class RateInputs:
    numerator: Decimal
    denominator: Decimal
    days: int
    unknown_days: int  # Google exact: days whose denominator could not be rebuilt

    @property
    def percent(self) -> float | None:
        if self.denominator <= 0:
            return None
        return float(self.numerator / self.denominator * 100)


def _d(platform: str, rate: str, numerator: str | None, label: str, **kw: Any) -> RateDefinition:
    return RateDefinition(platform=platform, rate=rate, numerator=numerator, label=label, **kw)


DEFINITIONS: dict[str, dict[str, dict[str, RateDefinition]]] = {
    EXACT: {
        "google_ads": {
            ENGAGEMENT: _d("google_ads", ENGAGEMENT, "engagements",
                           "Engagements ÷ engagement-eligible impressions (Google's rate)",
                           reported_rate="engagement_rate"),
            VIEW: _d("google_ads", VIEW, "video_trueview_views", "TrueView view rate",
                     reported_rate="video_trueview_view_rate"),
        },
        "meta": {
            ENGAGEMENT: _d("meta", ENGAGEMENT, "post_engagement",
                           "Post engagements ÷ impressions"),
            VIEW: _d("meta", VIEW, "video_thruplay_watched_actions", "ThruPlays ÷ impressions"),
        },
        "tiktok": {
            ENGAGEMENT: _d("tiktok", ENGAGEMENT, "engagements", "Engagements ÷ impressions"),
            VIEW: _d("tiktok", VIEW, "video_watched_6s", "6-second views ÷ impressions"),
        },
        "dv360": {
            ENGAGEMENT: _d("dv360", ENGAGEMENT, "engagements", "Engagements ÷ impressions"),
            VIEW: _d("dv360", VIEW, "view_rate_views",
                     "Completion rate (video); TrueView view rate on YouTube line items"),
        },
    },
    LEGACY: {
        "google_ads": {
            ENGAGEMENT: _d("google_ads", ENGAGEMENT, "engagements",
                           "Engagements ÷ impressions (legacy)"),
            VIEW: _d("google_ads", VIEW, "video_trueview_views",
                     "TrueView views ÷ impressions of days with views (legacy)",
                     days_with_numerator=True),
        },
        "meta": {
            ENGAGEMENT: _d("meta", ENGAGEMENT, "inline_post_engagement",
                           "Inline post engagements ÷ impressions (legacy)"),
            VIEW: _d("meta", VIEW, "video_thruplay_watched_actions",
                     "ThruPlays ÷ impressions of days with views (legacy)",
                     days_with_numerator=True),
        },
        "tiktok": {
            ENGAGEMENT: _d("tiktok", ENGAGEMENT, None, "No engagements (legacy)"),
            VIEW: _d("tiktok", VIEW, "video_play_actions",
                     "Video plays ÷ impressions of days with views (legacy)",
                     days_with_numerator=True),
        },
        "dv360": {
            ENGAGEMENT: _d("dv360", ENGAGEMENT, "engagements",
                           "Engagements ÷ impressions (legacy)"),
            VIEW: _d("dv360", VIEW, "complete_views_video",
                     "Completions ÷ impressions of days with views (legacy)",
                     days_with_numerator=True),
        },
    },
}


def resolve_mode(value: str | None) -> str:
    mode = (value or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        raise ValueError(f"rate definitions must be one of {MODES}, not {value!r}")
    return mode


def definition(platform: str, rate: str, mode: str = DEFAULT_MODE) -> RateDefinition:
    return DEFINITIONS[resolve_mode(mode)][platform][rate]


def required_fields(platform: str, mode: str = DEFAULT_MODE) -> frozenset[str]:
    """The stored metrics both rates of ``platform`` need under ``mode``."""
    out: set[str] = set()
    for rate_def in DEFINITIONS[resolve_mode(mode)][platform].values():
        out |= rate_def.fields()
    return frozenset(out)


def _num(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - a stored value is always a number; be safe
        return Decimal(0)


def rate_inputs(rate_def: RateDefinition, rows: Iterable[Mapping[str, Any]]) -> RateInputs:
    """Σ numerator and Σ denominator over daily metric value dicts (one per entity-day)."""
    num = den = Decimal(0)
    days = unknown = 0
    for values in rows:
        days += 1
        n = _num(values.get(rate_def.numerator)) if rate_def.numerator else Decimal(0)
        num += n
        if rate_def.reported_rate:
            # As in SyncPulse's own reporting: a day with
            # no impressions and no numerator is a known 0; otherwise the denominator is
            # round(numerator / rate) (an integer; Python's round = half to even).
            rate = _num(values.get(rate_def.reported_rate))
            if n > 0 and rate > 0:
                den += (n / (rate / 100)).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
            elif n <= 0 and _num(values.get("impressions")) <= 0:
                pass  # no impressions that day: 0 eligible impressions, known
            else:
                unknown += 1  # zero-only assumption: 0 eligible impressions that day
            continue
        if rate_def.days_with_numerator and n <= 0:
            continue
        den += _num(values.get(rate_def.denominator))
    return RateInputs(numerator=num, denominator=den, days=days, unknown_days=unknown)


__all__ = [
    "DEFAULT_MODE", "DEFINITIONS", "ENGAGEMENT", "EXACT", "LEGACY", "MODES", "RateDefinition",
    "RateInputs", "VIEW", "definition", "rate_inputs", "required_fields", "resolve_mode",
]
