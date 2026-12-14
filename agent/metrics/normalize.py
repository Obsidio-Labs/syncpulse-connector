"""The metrics normaliser: raw platform rows → canonical, typed metric rows.

Cost is **collected and stored locally** (encrypted) and shared only with per-metric
consent. Every row passes the per-platform whitelist and the default-deny Meta ``actions``
sanitiser.

Per row, in this order:

1. **Canonical names.** Each platform's raw keys are mapped to the canonical metric names
   (Google ``cost_micros`` → ``cost``; Meta / TikTok ``spend`` → ``cost``; Meta
   ``video_*_watched_actions`` → the integer value of their ``video_view`` action;
   Meta ``post_engagement`` from ``actions``; Google rate fractions → percent).
2. **Tripwire.** Any raw key that was not consumed by step 1 and whose name looks financial
   (``spend``, ``cpm``, ``budget``, ``revenue``, ``micros`` …) raises
   :class:`MetricsLeakError`: a financial field the build does not expect is a bug, and it
   must be loud rather than silently stored or dropped. Other unknown keys are dropped.
3. **Whitelist.** Only ``METRIC_FIELDS[platform]`` (protocol §4.3, cost included) plus
   the platform's ``LOCAL_ONLY_FIELDS`` survive.
4. **Types.** Counts → ``int``; rates and fractional values → ``float``; ``cost`` → a
   decimal string in major units (≤ 6 decimals, the §4.3 form); ``actions`` → a sanitised
   list.

**Units.** Every rate is stored in **percent (0–100)**: Google reports fractions
(``ctr`` 0.0123 = 1.23 %), which are multiplied by 100; Meta, TikTok and DV360 already
report percent.

**Local-only fields** are stored for the exact-rate definitions
(``agent/metrics/exact_rates.py``) and are **not in §4.3**: they can never be shared until a
protocol change names them. Sharing picks from ``METRIC_FIELDS`` only.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger(__name__)

PLATFORMS = ("google_ads", "meta", "dv360", "tiktok")
COST = "cost"

#: Protocol §4.3, per platform (order kept). ``agent/consent.py`` holds the same table
#: for the consent UI; a test keeps the two identical. (``agent/metrics`` may not import
#: ``agent/consent``: test_consent.py.)
METRIC_FIELDS: dict[str, tuple[str, ...]] = {
    "google_ads": (
        "impressions", "clicks", "ctr", "engagements", "interaction_rate",
        "video_trueview_views", "video_quartile_p25_rate", "video_quartile_p50_rate",
        "video_quartile_p75_rate", "video_quartile_p100_rate", "view_through_conversions",
        "conversions", "all_conversions", "cost",
    ),
    "meta": (
        "impressions", "clicks", "inline_link_clicks", "ctr", "reach", "frequency",
        "video_thruplay_watched_actions", "video_p25_watched_actions",
        "video_p50_watched_actions", "video_p75_watched_actions", "video_p100_watched_actions",
        "post_engagement", "actions", "cost",
    ),
    "tiktok": (
        "impressions", "clicks", "ctr", "reach", "frequency", "video_play_actions",
        "video_watched_2s", "video_watched_6s", "video_views_p25", "video_views_p50",
        "video_views_p75", "video_views_p100", "engagements", "cost",
    ),
    "dv360": (
        "impressions", "clicks", "ctr", "active_view_viewable_impressions", "video_views",
        "complete_views_video", "engagements", "cost",
    ),
}

#: §4.3 metrics a connector does not collect (TikTok ``reach`` / ``frequency``: not proven as
#: report metrics at campaign level; one invalid name fails the whole TikTok report).
NOT_COLLECTED: dict[str, frozenset[str]] = {
    "google_ads": frozenset(),
    "meta": frozenset(),
    "dv360": frozenset(),
    "tiktok": frozenset({"reach", "frequency"}),
}

#: Stored locally for the exact-rate definitions, never shared (not in §4.3):
#: - Google ``engagement_rate`` / ``video_trueview_view_rate`` (percent): Google divides by
#:   eligible impressions it does not expose, so the per-day denominator is num ÷ rate;
#: - Meta ``inline_post_engagement``: the backend's legacy engagement count (comparison);
#: - DV360 ``view_rate_views``: TrueView views on YouTube line items + completions on every
#:   other line item (DV360's own view rate numerator per IO).
LOCAL_ONLY_FIELDS: dict[str, tuple[str, ...]] = {
    "google_ads": ("engagement_rate", "video_trueview_view_rate"),
    "meta": ("inline_post_engagement",),
    "dv360": ("view_rate_views",),
    "tiktok": (),
}

#: Rates, in percent after normalisation.
RATE_FIELDS = frozenset({
    "ctr", "interaction_rate", "video_quartile_p25_rate", "video_quartile_p50_rate",
    "video_quartile_p75_rate", "video_quartile_p100_rate", "engagement_rate",
    "video_trueview_view_rate",
})
#: Non-negative floats that are not rates (§4.3: Google attributes conversions fractionally).
FRACTIONAL_FIELDS = frozenset({"frequency", "conversions", "all_conversions"})

#: Google Ads reports these rates as fractions; they are stored ×100.
_GOOGLE_FRACTION_RATES = frozenset({
    "ctr", "interaction_rate", "video_quartile_p25_rate", "video_quartile_p50_rate",
    "video_quartile_p75_rate", "video_quartile_p100_rate", "engagement_rate",
    "video_trueview_view_rate",
})

#: Row identity keys a connector puts on every raw row (never metrics).
IDENTITY_KEYS = frozenset({"entity_id", "date", "entity_name", "currency", "timezone"})

#: Financial-looking key names (substring, lowercase) for the step-2 tripwire.
FINANCIAL_PATTERNS: tuple[str, ...] = (
    "cost", "spend", "budget", "cpc", "cpm", "cpa", "cpv", "cpe", "cpp", "roas", "roi",
    "revenue", "micros", "bid", "value_per", "conversion_value", "purchase_value", "price",
    "fee", "margin",
)

COST_RE = re.compile(r"^\d{1,15}(\.\d{1,6})?$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_INT = 2**53

# --- Meta nested `actions` sanitiser (default-deny) -----------------------------------
#
# Meta's ``actions`` is a list of ``{"action_type", "value"}``; the value is a count or a
# *monetary* amount depending on the type. Only the protocol's non-monetary types survive
# (§4.3 "Value types"); every unknown or monetary type is dropped. Each type at most once.
SAFE_META_ACTION_TYPES: frozenset[str] = frozenset({
    "link_click", "post_engagement", "page_engagement", "post_reaction", "comment", "post",
    "like", "video_view", "landing_page_view", "post_save", "onsite_conversion.post_save",
    "photo_view", "rsvp",
})
MONETARY_ACTION_TYPE_PATTERNS: tuple[str, ...] = (
    "purchase", "_value", "revenue", "checkout", "add_payment_info", "subscribe",
    "start_trial", "cost_per", "roas",
)
_MONETARY_ACTION_RE = re.compile("|".join(re.escape(p) for p in MONETARY_ACTION_TYPE_PATTERNS))

#: Meta's video action lists, flattened to the integer ``video_view`` value.
META_VIDEO_ACTION_FIELDS = (
    "video_thruplay_watched_actions", "video_p25_watched_actions",
    "video_p50_watched_actions", "video_p75_watched_actions", "video_p100_watched_actions",
)
META_VIDEO_ACTION_TYPE = "video_view"
META_ENGAGEMENT_ACTION_TYPE = "post_engagement"


class MetricsLeakError(Exception):
    """A financial-looking field reached the normaliser unexpected (step-2 tripwire).

    The whole pull is refused (nothing from it is stored), and the field is named."""


class MetricsValueError(ValueError):
    """A row's identity is unusable (no entity id, bad date, bad currency)."""


@dataclass(frozen=True)
class MetricRow:
    """One canonical (entity, account day) row. ``values`` holds every metric, cost as a
    decimal string. ``entity_name`` is the platform's current name (may be None)."""

    entity_id: str
    date: str
    entity_name: str | None
    currency: str | None
    values: dict[str, Any] = field(default_factory=dict)


def allowed_fields(platform: str) -> frozenset[str]:
    """What a stored row may hold for ``platform``: §4.3 + the local-only fields."""
    if platform not in METRIC_FIELDS:
        raise MetricsLeakError(f"no whitelist for platform {platform!r}")
    return frozenset(METRIC_FIELDS[platform]) | frozenset(LOCAL_ONLY_FIELDS[platform])


def collected_metrics(platform: str) -> tuple[str, ...]:
    """The §4.3 metrics this build collects for ``platform`` (cost included)."""
    hidden = NOT_COLLECTED.get(platform, frozenset())
    return tuple(m for m in METRIC_FIELDS.get(platform, ()) if m not in hidden)


def is_financial_name(key: str) -> bool:
    low = key.lower()
    return any(p in low for p in FINANCIAL_PATTERNS)


# --- coercion helpers ------------------------------------------------------------------------

def _clean_number_text(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("%", "")
        return text
    return value


def to_int(value: Any) -> int | None:
    """A non-negative count, or None when the value is missing or unusable."""
    if value is None or isinstance(value, bool):
        return None
    value = _clean_number_text(value)
    if value in ("", "-", "--"):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number < 0:
        return None
    result = int(number.to_integral_value(rounding=ROUND_HALF_EVEN))
    return result if result <= _MAX_INT else None


def to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    value = _clean_number_text(value)
    if value in ("", "-", "--"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _percent_from_fraction(value: Any) -> float | None:
    number = to_float(value)
    if number is None:
        return None
    return float(Decimal(repr(number)) * 100)


def to_cost(value: Any, *, micros: bool = False) -> str | None:
    """Major-unit decimal string (``"184.2"``), ≤ 6 decimals, or None when unusable."""
    if value is None or isinstance(value, bool):
        return None
    value = _clean_number_text(value)
    if value in ("", "-", "--"):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number < 0:
        return None
    if micros:
        number = number.scaleb(-6)
    number = number.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
    text = format(number.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    text = text or "0"
    return text if COST_RE.match(text) else None


def sanitize_meta_actions(actions: Any) -> list[dict[str, Any]]:
    """Default-deny filter of Meta's ``actions`` to the non-monetary types, each once."""
    if not isinstance(actions, list):
        return []
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in actions:
        if not isinstance(entry, Mapping):
            continue
        action_type = entry.get("action_type")
        if not isinstance(action_type, str) or action_type in seen:
            continue
        if _MONETARY_ACTION_RE.search(action_type.lower()):
            continue
        if action_type not in SAFE_META_ACTION_TYPES:
            continue
        value = to_float(entry.get("value"))
        if value is None:
            continue
        seen.add(action_type)
        kept.append({"action_type": action_type,
                     "value": int(value) if float(value).is_integer() else value})
    return kept


def meta_action_value(actions: Any, action_type: str) -> int:
    """The integer value of one action type in a Meta action list (Meta omits a type whose
    count is 0, so a missing type is 0)."""
    if not isinstance(actions, list):
        return 0
    for entry in actions:
        if isinstance(entry, Mapping) and entry.get("action_type") == action_type:
            return to_int(entry.get("value")) or 0
    return 0


# --- per-platform canonical mapping (step 1) ------------------------------------------------

def _google(raw: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    out: dict[str, Any] = {}
    used: set[str] = set()
    for key in (*METRIC_FIELDS["google_ads"], *LOCAL_ONLY_FIELDS["google_ads"]):
        if key == COST or key not in raw:
            continue
        used.add(key)
        if key in _GOOGLE_FRACTION_RATES:
            out[key] = _percent_from_fraction(raw[key])
        else:
            out[key] = raw[key]
    if "cost_micros" in raw:
        used.add("cost_micros")
        out[COST] = to_cost(raw["cost_micros"], micros=True)
    return out, used


def _meta(raw: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    out: dict[str, Any] = {}
    used: set[str] = set()
    plain = ("impressions", "clicks", "inline_link_clicks", "ctr", "reach", "frequency",
             "inline_post_engagement")
    for key in plain:
        if key in raw:
            used.add(key)
            out[key] = raw[key]
    for key in META_VIDEO_ACTION_FIELDS:
        if key in raw:
            used.add(key)
            out[key] = meta_action_value(raw[key], META_VIDEO_ACTION_TYPE)
    if "actions" in raw:
        used.add("actions")
        out["actions"] = sanitize_meta_actions(raw["actions"])
        out["post_engagement"] = meta_action_value(raw["actions"], META_ENGAGEMENT_ACTION_TYPE)
    elif "impressions" in raw:
        out["post_engagement"] = 0  # Meta omits `actions` when no action happened
    if "spend" in raw:
        used.add("spend")
        out[COST] = to_cost(raw["spend"])
    # Structural Meta keys returned on every insights row.
    used.update(k for k in ("campaign_id", "campaign_name", "date_start", "date_stop",
                            "account_currency", "account_id") if k in raw)
    return out, used


def _tiktok(raw: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    out: dict[str, Any] = {}
    used: set[str] = set()
    for key in METRIC_FIELDS["tiktok"]:
        if key == COST or key not in raw:
            continue
        used.add(key)
        out[key] = raw[key]
    if "spend" in raw:
        used.add("spend")
        out[COST] = to_cost(raw["spend"])
    used.update(k for k in ("campaign_id", "campaign_name", "stat_time_day") if k in raw)
    return out, used


def _dv360(raw: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    out: dict[str, Any] = {}
    used: set[str] = set()
    for key in (*METRIC_FIELDS["dv360"], *LOCAL_ONLY_FIELDS["dv360"]):
        if key == COST or key not in raw:
            continue
        used.add(key)
        out[key] = raw[key]
    if "media_cost" in raw:
        used.add("media_cost")
        out[COST] = to_cost(raw["media_cost"])
    return out, used


_CANONICAL = {"google_ads": _google, "meta": _meta, "tiktok": _tiktok, "dv360": _dv360}


# --- the normaliser ----------------------------------------------------------------------------

def normalize_row(platform: str, raw: Mapping[str, Any]) -> MetricRow:
    """One raw connector row → a :class:`MetricRow` (steps 1–4, module docstring).

    Raises :class:`MetricsLeakError` (tripwire) or :class:`MetricsValueError` (unusable
    identity). A single unusable metric value is left out of the row (and logged), never
    stored as 0.
    """
    mapper = _CANONICAL.get(platform)
    if mapper is None:
        raise MetricsLeakError(f"no whitelist for platform {platform!r}")
    entity_id = str(raw.get("entity_id") or "").strip()
    if not entity_id:
        raise MetricsValueError(f"{platform} row without an entity id")
    day = str(raw.get("date") or "").strip()
    if not DATE_RE.match(day):
        raise MetricsValueError(f"{platform} row for {entity_id} has no usable date {day!r}")
    currency = raw.get("currency")
    currency = str(currency).strip().upper() if currency else None
    if currency is not None and not CURRENCY_RE.match(currency):
        raise MetricsValueError(f"{platform} row for {entity_id} has a bad currency")
    name = raw.get("entity_name")
    name = str(name) if name not in (None, "") else None

    # 1. canonical names
    canonical, used = mapper(raw)
    # 2. tripwire on every raw key that was not consumed
    for key in raw:
        if key in IDENTITY_KEYS or key in used:
            continue
        if is_financial_name(key):
            raise MetricsLeakError(
                f"unexpected financial field {key!r} in a {platform} row (step-2 tripwire); "
                "the pull is refused"
            )
    for key in canonical:
        if key != COST and is_financial_name(key):  # pragma: no cover - fixed lists
            raise MetricsLeakError(f"canonical field {key!r} looks financial")
    # 3. whitelist
    allowed = allowed_fields(platform)
    # 4. types
    values: dict[str, Any] = {}
    for key, value in canonical.items():
        if key not in allowed:
            continue
        if key == COST:
            typed: Any = value  # already a decimal string or None
        elif key == "actions":
            typed = value
        elif key in RATE_FIELDS or key in FRACTIONAL_FIELDS:
            typed = to_float(value)
        else:
            typed = to_int(value)
        if typed is None:
            if value not in (None, "", "-", "--"):
                logger.warning("%s %s %s: unusable value for %s dropped", platform,
                               entity_id, day, key)
            continue
        values[key] = typed
    return MetricRow(entity_id=entity_id, date=day, entity_name=name, currency=currency,
                     values=values)


def required_raw_fields(platform: str) -> frozenset[str]:
    """The raw keys a connector must request for every collected metric (test aid)."""
    raw: set[str] = set()
    for metric in (*collected_metrics(platform), *LOCAL_ONLY_FIELDS[platform]):
        if metric == COST:
            raw.add({"google_ads": "cost_micros", "meta": "spend", "tiktok": "spend",
                     "dv360": "media_cost"}[platform])
        elif platform == "meta" and metric == "post_engagement":
            raw.add("actions")
        else:
            raw.add(metric)
    return frozenset(raw)


__all__ = [
    "COST", "COST_RE", "FINANCIAL_PATTERNS", "FRACTIONAL_FIELDS", "LOCAL_ONLY_FIELDS",
    "METRIC_FIELDS", "MetricRow", "MetricsLeakError", "MetricsValueError", "NOT_COLLECTED",
    "PLATFORMS", "RATE_FIELDS", "SAFE_META_ACTION_TYPES", "allowed_fields",
    "collected_metrics", "is_financial_name", "meta_action_value", "normalize_row",
    "required_raw_fields", "sanitize_meta_actions", "to_cost", "to_float", "to_int",
]
