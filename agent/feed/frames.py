"""Protocol-v3.1 feed → agent frames: explicit allowlist parsing and §10 validation.

Spec: ``docs/protocol.md`` (v3.1). This module is the only place that turns
bytes from the feed into typed objects, and it enforces three rules:

1. **Explicit allowlist (§9).** Each frame type has a fixed set of known fields, including
   nested objects (catalogue campaigns and ads, heartbeat detector and channels). Any other
   field is **discarded before validation**, never stored and never acted on. Only the names
   of dropped fields are logged, never their values.
2. **Unknown types are dropped and logged (§9, §10 item 8).** :func:`parse_frame` raises
   :class:`UnknownFrameTypeError`. That covers every verb the feed must never send (desired state,
   enable/pause/stop, config, credentials, upgrades, data requests: §10 items 1–6).
3. **Invalid frames are refused (§10 item 9).** :func:`parse_frame` raises
   :class:`FrameRejectedError` for a naive or non-UTC timestamp, an ``event_id`` ≤ 0, a
   non-canonical UUID, a ``detected_at`` more than 5 min ahead of the agent clock, or a window with
   ``ends_at <= detected_at``.

The fourth §10.9 case, a window whose ``ends_at <= now`` on receipt, depends on the local
clamp (§8.1: clamp first, then refuse). :func:`clamp_window` and :func:`expired_on_receipt`
implement both steps; the intake calls them in that order.

Nothing here performs I/O or changes platform state. Only :class:`WindowOpen` and
:class:`WindowExtend` have ``can_open_window = True`` (§5.3: the only frames that can lead to
a platform change, and only through the local mapping).
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

#: The protocol this agent speaks (sent as `Obsidio-Feed-Protocol`, §2).
PROTOCOL_VERSION = "3.1"
PROTOCOL_MAJOR = 3

#: §10 item 9: a `detected_at` more than this far ahead of the agent clock is refused.
MAX_FUTURE_SKEW = timedelta(minutes=5)

#: `event_id` is int64 > 0 (§5.2).
_INT64_MAX = 2**63 - 1

#: UTC ISO-8601 with a literal `Z` (§4). Fractional seconds are optional (the feed sends
#: milliseconds); an offset (`+00:00`, `+02:00`) or a naive value is a protocol violation.
_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class FrameError(ValueError):
    """Base class: the frame is not processed."""


class FrameRejectedError(FrameError):
    """A known frame type that fails validation (§10 item 9 and malformed bodies)."""

    def __init__(self, frame_type: str | None, reason: str) -> None:
        super().__init__(f"{frame_type or '?'} frame rejected: {reason}")
        self.frame_type = frame_type
        self.reason = reason


class UnknownFrameTypeError(FrameError):
    """A frame whose `type` is not in §4.1. Dropped and logged (§9, §10 item 8)."""

    def __init__(self, frame_type: Any) -> None:
        super().__init__(f"unknown frame type {frame_type!r} dropped")
        self.frame_type = frame_type


# --- scalar validators ---------------------------------------------------------------------


def _utc_z(value: Any) -> datetime:
    """Strict UTC `Z` timestamp. Only strings are accepted (no epoch numbers, no objects)."""
    if not isinstance(value, str) or not _UTC_Z_RE.match(value):
        raise ValueError("timestamp must be UTC ISO-8601 ending in 'Z' (naive/offset rejected)")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"invalid timestamp: {exc}") from None
    return parsed.astimezone(UTC)


def _canonical_uuid(value: Any) -> str:
    """Lowercase canonical 8-4-4-4-12 form only (§5). No braces, URNs or upper case."""
    if not isinstance(value, str) or not _UUID_RE.match(value):
        raise ValueError("must be a canonical lowercase UUID")
    if str(uuid.UUID(value)) != value:  # pragma: no cover - the regex already guarantees it
        raise ValueError("must be a canonical lowercase UUID")
    return value


def _strict_int(value: Any) -> int:
    """A JSON integer (no bool, no float, no numeric string)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be an integer")
    return value


def _event_id(value: Any) -> int:
    value = _strict_int(value)
    if value <= 0:
        raise ValueError("event_id must be > 0")
    if value > _INT64_MAX:
        raise ValueError("event_id exceeds int64")
    return value


def _cursor(value: Any) -> int | None:
    """A cursor-like id (≥ 0) or null: `last_event_id`, `oldest_event_id`, `requested_since`."""
    if value is None:
        return None
    value = _strict_int(value)
    if value < 0 or value > _INT64_MAX:
        raise ValueError("must be between 0 and int64 max")
    return value


def _calendar_date(value: Any) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError("must be YYYY-MM-DD or null")
    return date.fromisoformat(value)


def _non_negative_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("must be a finite number or null")
    if value < 0:
        raise ValueError("must be >= 0")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("must be a string")
    return value


UtcZ = Annotated[datetime, BeforeValidator(_utc_z)]
CanonicalUuid = Annotated[str, BeforeValidator(_canonical_uuid)]
EventId = Annotated[int, BeforeValidator(_event_id)]
Cursor = Annotated[int | None, BeforeValidator(_cursor)]
CalendarDate = Annotated[date | None, BeforeValidator(_calendar_date)]
OptNumber = Annotated[float | None, BeforeValidator(_non_negative_number)]
Text = Annotated[str, BeforeValidator(_text)]
PositiveInt = Annotated[int, BeforeValidator(_strict_int), Field(gt=0)]
NonNegInt = Annotated[int, BeforeValidator(_strict_int), Field(ge=0)]


def format_utc(value: datetime) -> str:
    """Render an aware datetime as the wire form: UTC, millisecond precision, `Z`."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime cannot be rendered as a feed timestamp")
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- models --------------------------------------------------------------------------------


class _Strict(BaseModel):
    """Every model forbids extras: the allowlist pass has already removed unknown keys, so an
    extra here would be a bug in the allowlist, not a feed problem."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class CatalogueAd(_Strict):
    spot_ref: CanonicalUuid
    ad_name: Text


class CatalogueCampaign(_Strict):
    campaign_ref: CanonicalUuid
    campaign_name: Text
    advertiser_name: Text
    channels: list[Text]
    flight_start: CalendarDate = None
    flight_end: CalendarDate = None
    ads: list[CatalogueAd]


class HeartbeatDetector(_Strict):
    status: Text  # ok | stale | unknown (display-only; a future value must not break parsing)
    last_cycle_age_s: OptNumber = None


class HeartbeatChannel(_Strict):
    channel: Text
    capture: Text  # ok | stale | missing (display-only)
    recording_age_s: OptNumber = None
    segment_age_s: OptNumber = None


class FeedFrame(_Strict):
    """Base for feed → agent frames."""

    type: str
    #: True only for the frames that may lead to a platform change (§5.3, §10).
    can_open_window: ClassVar[bool] = False
    #: True for frames in the replay sequence (§4: `event`, `window_open`, `window_extend`).
    replayable: ClassVar[bool] = False

    def to_record(self) -> dict[str, Any]:
        """The allowlisted frame as JSON-safe data (timestamps in wire form). This is what may
        be stored; unknown fields were already discarded and cannot appear here."""
        return _jsonable(self.model_dump())


class Hello(FeedFrame):
    type: Literal["hello"]
    protocol_version: Text
    server_time: UtcZ
    last_event_id: Cursor = None
    oldest_event_id: Cursor = None
    heartbeat_interval_s: PositiveInt
    replay_retention_days: PositiveInt

    @property
    def protocol_major(self) -> int | None:
        head = self.protocol_version.split(".", 1)[0]
        return int(head) if head.isdigit() else None


class Catalogue(FeedFrame):
    type: Literal["catalogue"]
    catalogue_version: NonNegInt
    generated_at: UtcZ
    campaigns: list[CatalogueCampaign]


class Event(FeedFrame):
    """A detection fact: record-only, never opens/extends/closes anything (§8.7)."""

    type: Literal["event"]
    replayable: ClassVar[bool] = True
    event_id: EventId
    campaign_ref: CanonicalUuid
    spot_ref: CanonicalUuid
    channel: Text
    detected_at: UtcZ


class _Window(FeedFrame):
    can_open_window: ClassVar[bool] = True
    replayable: ClassVar[bool] = True
    event_id: EventId
    window_id: CanonicalUuid
    campaign_ref: CanonicalUuid
    spot_ref: CanonicalUuid
    channel: Text
    detected_at: UtcZ
    ends_at: UtcZ


class WindowOpen(_Window):
    type: Literal["window_open"]


class WindowExtend(_Window):
    type: Literal["window_extend"]


class Heartbeat(FeedFrame):
    """Capture health: display-only, never drives platform state (§6, §10 item 7)."""

    type: Literal["heartbeat"]
    server_time: UtcZ
    last_event_id: Cursor = None
    detector: HeartbeatDetector
    channels: list[HeartbeatChannel]


class ReplayTruncated(FeedFrame):
    type: Literal["replay_truncated"]
    requested_since: Cursor
    oldest_event_id: Cursor = None


class ErrorFrame(FeedFrame):
    """Always followed by a close (§4.1). Display-only."""

    type: Literal["error"]
    code: Text
    message: Text


#: §4.1 frame types → model. Anything else is an unknown type.
FRAME_TYPES: dict[str, type[FeedFrame]] = {
    "hello": Hello,
    "catalogue": Catalogue,
    "event": Event,
    "window_open": WindowOpen,
    "window_extend": WindowExtend,
    "heartbeat": Heartbeat,
    "replay_truncated": ReplayTruncated,
    "error": ErrorFrame,
}

#: Replayable frame types allowed inside a REST `events` page (§4.3).
REPLAYABLE_TYPES = frozenset({"event", "window_open", "window_extend"})

Frame = (
    Hello | Catalogue | Event | WindowOpen | WindowExtend | Heartbeat | ReplayTruncated | ErrorFrame
)


# --- allowlist -----------------------------------------------------------------------------


def _fields_of(model: type[BaseModel]) -> frozenset[str]:
    return frozenset(model.model_fields)


#: Nested allowlists: (frame type, field) → (model of each element, is_list).
_NESTED: dict[tuple[str, str], tuple[type[BaseModel], bool]] = {
    ("catalogue", "campaigns"): (CatalogueCampaign, True),
    ("heartbeat", "detector"): (HeartbeatDetector, False),
    ("heartbeat", "channels"): (HeartbeatChannel, True),
}
_NESTED_IN_CAMPAIGN = {"ads": CatalogueAd}


def _strip(obj: Any, model: type[BaseModel], path: str, dropped: list[str]) -> Any:
    """Keep only `model`'s fields of a dict (non-dicts pass through for validation to reject)."""
    if not isinstance(obj, Mapping):
        return obj
    allowed = _fields_of(model)
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if key in allowed:
            out[key] = value
        else:
            dropped.append(f"{path}.{key}" if path else str(key))
    return out


def _apply_allowlist(frame_type: str, data: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return the frame restricted to known fields (recursively), plus the dropped names."""
    model = FRAME_TYPES[frame_type]
    dropped: list[str] = []
    top = _strip(data, model, "", dropped)
    for (ftype, field), (sub_model, is_list) in _NESTED.items():
        if ftype != frame_type or field not in top:
            continue
        value = top[field]
        if is_list and isinstance(value, list):
            items = []
            for i, item in enumerate(value):
                stripped = _strip(item, sub_model, f"{field}[{i}]", dropped)
                if sub_model is CatalogueCampaign and isinstance(stripped, dict):
                    for inner, inner_model in _NESTED_IN_CAMPAIGN.items():
                        ads = stripped.get(inner)
                        if isinstance(ads, list):
                            stripped[inner] = [
                                _strip(ad, inner_model, f"{field}[{i}].{inner}[{j}]", dropped)
                                for j, ad in enumerate(ads)
                            ]
                items.append(stripped)
            top[field] = items
        elif not is_list:
            top[field] = _strip(value, sub_model, field, dropped)
    return top, dropped


# --- parsing -------------------------------------------------------------------------------


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token} rejected")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def decode_json(raw: str | bytes) -> Any:
    """Strict JSON decode: rejects duplicate keys and NaN/Infinity. Raises FrameRejectedError."""
    try:
        return json.loads(
            raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant
        )
    except (ValueError, TypeError) as exc:
        raise FrameRejectedError(None, f"invalid JSON: {exc}") from None


def _first_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    loc = ".".join(str(p) for p in err.get("loc", ())) or "frame"
    return f"{loc}: {err.get('msg', 'invalid')}"


def parse_frame(data: Any, *, now: datetime) -> Frame:
    """Parse one feed → agent frame (a decoded JSON object, or raw text/bytes).

    ``now`` is the agent clock (aware). Returns the typed frame, or raises
    :class:`UnknownFrameTypeError` (dropped) / :class:`FrameRejectedError` (invalid). Callers
    log and move on; a refused frame never changes platform state.
    """
    if isinstance(data, (str, bytes, bytearray)):
        data = decode_json(data)
    if not isinstance(data, Mapping):
        raise FrameRejectedError(None, "frame is not a JSON object")
    frame_type = data.get("type")
    if not isinstance(frame_type, str) or frame_type not in FRAME_TYPES:
        logger.warning("dropping feed frame of unknown type %r", _safe_type(frame_type))
        raise UnknownFrameTypeError(_safe_type(frame_type))

    allowed, dropped = _apply_allowlist(frame_type, data)
    if dropped:
        # Names only: an unknown field's value is never logged or stored (§9).
        logger.warning(
            "discarded %d unknown field(s) from %s frame: %s",
            len(dropped), frame_type, ", ".join(sorted(dropped)[:20]),
        )
    try:
        frame = FRAME_TYPES[frame_type].model_validate(allowed)
    except ValidationError as exc:
        reason = _first_error(exc)
        logger.warning("rejected %s frame: %s", frame_type, reason)
        raise FrameRejectedError(frame_type, reason) from None

    _check_semantics(frame, now)
    return frame  # type: ignore[return-value]


def _safe_type(value: Any) -> str | None:
    """A loggable rendering of an unknown `type` value (bounded, never a nested object)."""
    if isinstance(value, str):
        return value[:64]
    return None if value is None else type(value).__name__


def _check_semantics(frame: FeedFrame, now: datetime) -> None:
    """§10 item 9 checks that need more than one field or the agent clock."""
    if now.tzinfo is None:
        raise ValueError("parse_frame needs an aware `now`")
    detected_at = getattr(frame, "detected_at", None)
    if detected_at is not None and detected_at > now + MAX_FUTURE_SKEW:
        _reject(frame, "detected_at is more than 5 min ahead of the agent clock")
    if isinstance(frame, _Window) and frame.ends_at <= frame.detected_at:
        _reject(frame, "ends_at must be later than detected_at")


def _reject(frame: FeedFrame, reason: str) -> None:
    logger.warning("rejected %s frame: %s", frame.type, reason)
    raise FrameRejectedError(frame.type, reason)


# --- REST bodies (§4.3) --------------------------------------------------------------------


@dataclass(frozen=True)
class EventsPage:
    """`GET /v3/events` body, allowlisted. Invalid or unknown entries are skipped, not fatal:
    each is reported in ``skipped`` so the client can log it and still advance the cursor."""

    protocol_version: str
    server_time: datetime
    events: list[Event | WindowOpen | WindowExtend]
    skipped: list[str]
    next_since: int | None
    has_more: bool
    oldest_event_id: int | None
    heartbeat: Heartbeat | None


class _EventsPageHeader(_Strict):
    protocol_version: Text
    server_time: UtcZ
    next_since: Cursor = None
    has_more: Annotated[bool, Field(strict=True)]
    oldest_event_id: Cursor = None


def parse_events_page(data: Any, *, now: datetime) -> EventsPage:
    """Parse a REST replay page. Raises :class:`FrameRejectedError` if the envelope is invalid."""
    if isinstance(data, (str, bytes, bytearray)):
        data = decode_json(data)
    if not isinstance(data, Mapping):
        raise FrameRejectedError("events_page", "body is not a JSON object")
    header_fields = _fields_of(_EventsPageHeader)
    try:
        header = _EventsPageHeader.model_validate(
            {k: v for k, v in data.items() if k in header_fields}
        )
    except ValidationError as exc:
        raise FrameRejectedError("events_page", _first_error(exc)) from None
    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        raise FrameRejectedError("events_page", "events must be a list")

    events: list[Event | WindowOpen | WindowExtend] = []
    skipped: list[str] = []
    for i, item in enumerate(raw_events):
        item_type = item.get("type") if isinstance(item, Mapping) else None
        if item_type not in REPLAYABLE_TYPES:
            skipped.append(f"events[{i}]: type {_safe_type(item_type)!r} is not replayable")
            continue
        try:
            events.append(parse_frame(item, now=now))  # type: ignore[arg-type]
        except FrameError as exc:
            skipped.append(f"events[{i}]: {exc}")

    heartbeat: Heartbeat | None = None
    raw_hb = data.get("heartbeat")
    if isinstance(raw_hb, Mapping):
        try:
            heartbeat = parse_frame({**raw_hb, "type": "heartbeat"}, now=now)  # type: ignore[assignment]
        except FrameError as exc:
            skipped.append(f"heartbeat: {exc}")

    return EventsPage(
        protocol_version=header.protocol_version,
        server_time=header.server_time,
        events=events,
        skipped=skipped,
        next_since=header.next_since,
        has_more=header.has_more,
        oldest_event_id=header.oldest_event_id,
        heartbeat=heartbeat,
    )


def parse_catalogue_body(data: Any, *, now: datetime) -> Catalogue:
    """`GET /v3/catalogue` body: the catalogue frame minus `type` (§4.3)."""
    if isinstance(data, (str, bytes, bytearray)):
        data = decode_json(data)
    if not isinstance(data, Mapping):
        raise FrameRejectedError("catalogue", "body is not a JSON object")
    return parse_frame({**data, "type": "catalogue"}, now=now)  # type: ignore[return-value]


# --- window clamp and receipt check (§8.1, §10 items 1 and 9) -------------------------------


@dataclass(frozen=True)
class ClampedWindow:
    ends_at: datetime  # the effective end the engine uses
    raw_ends_at: datetime  # the frame's own value, kept for reporting
    clamped: bool


def clamp_window(frame: WindowOpen | WindowExtend, max_window: timedelta) -> ClampedWindow:
    """Clamp `ends_at` to `detected_at + max_window` (§8.1), measured per frame on that
    frame's own detection. Logs a WARNING when it clamps."""
    if max_window <= timedelta(0):
        raise ValueError("max_window must be positive")
    limit = frame.detected_at + max_window
    if frame.ends_at > limit:
        logger.warning(
            "clamped %s window_id=%s: ends_at %s is %.0fs after detected_at, above the local "
            "maximum of %.0fs",
            frame.type, frame.window_id, format_utc(frame.ends_at),
            (frame.ends_at - frame.detected_at).total_seconds(), max_window.total_seconds(),
        )
        return ClampedWindow(ends_at=limit, raw_ends_at=frame.ends_at, clamped=True)
    return ClampedWindow(ends_at=frame.ends_at, raw_ends_at=frame.ends_at, clamped=False)


def expired_on_receipt(ends_at: datetime, now: datetime) -> bool:
    """§8.1 step 1 / §10.9: a window whose (clamped) `ends_at <= now` on receipt is refused."""
    return ends_at <= now


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return format_utc(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


__all__ = [
    "PROTOCOL_VERSION",
    "PROTOCOL_MAJOR",
    "MAX_FUTURE_SKEW",
    "FRAME_TYPES",
    "REPLAYABLE_TYPES",
    "Frame",
    "FeedFrame",
    "Hello",
    "Catalogue",
    "CatalogueCampaign",
    "CatalogueAd",
    "Event",
    "WindowOpen",
    "WindowExtend",
    "Heartbeat",
    "HeartbeatDetector",
    "HeartbeatChannel",
    "ReplayTruncated",
    "ErrorFrame",
    "EventsPage",
    "ClampedWindow",
    "FrameError",
    "FrameRejectedError",
    "UnknownFrameTypeError",
    "parse_frame",
    "parse_events_page",
    "parse_catalogue_body",
    "decode_json",
    "clamp_window",
    "expired_on_receipt",
    "format_utc",
]
