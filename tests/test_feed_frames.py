"""Feed → agent frame parsing (agent/feed/frames.py): allowlist and every §10 case.

docs/protocol.md §10 lists what the agent must never accept. Each item has a test group here:

- §10.1 no desired-state verbs, no window form other than open/extend, no config-as-window
- §10.2 no platform / account / entity identifiers, no mappings
- §10.3 no configuration change
- §10.4 no credentials or rotation instructions
- §10.5 no code, update URLs or upgrade instructions
- §10.6 no data requests
- §10.7 only window frames can lead to a platform change
- §10.8 unknown types dropped and logged; unknown fields discarded before processing
- §10.9 invalid frames refused (naive/offset timestamps, event_id ≤ 0, non-canonical UUIDs,
  detected_at > now + 5 min, ends_at ≤ detected_at, ends_at ≤ now on receipt after clamp)
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta

import pytest

from agent.feed.frames import (
    FRAME_TYPES,
    Catalogue,
    ErrorFrame,
    Event,
    FrameRejectedError,
    Heartbeat,
    Hello,
    ReplayTruncated,
    UnknownFrameTypeError,
    WindowExtend,
    WindowOpen,
    clamp_window,
    decode_json,
    expired_on_receipt,
    format_utc,
    parse_catalogue_body,
    parse_events_page,
    parse_frame,
)

NOW = datetime(2026, 11, 15, 14, 5, 0, tzinfo=UTC)
CREF = "5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30"
SREF = "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59"
SREF2 = "7e2a9c41-3d5b-4f0e-8a1c-6b9d2e4f7a13"
WID = "c3a1e6f2-8b4d-4e7a-9c2f-1d5b8a6e3f07"
MAX = timedelta(minutes=60)


def _event(**over) -> dict:
    return {"type": "event", "event_id": 10452, "campaign_ref": CREF, "spot_ref": SREF,
            "channel": "Pro TV", "detected_at": "2026-11-15T14:03:27.512Z", **over}


def _window(type_: str = "window_open", **over) -> dict:
    return {"type": type_, "event_id": 10453, "window_id": WID, "campaign_ref": CREF,
            "spot_ref": SREF, "channel": "Pro TV", "detected_at": "2026-11-15T14:03:27.512Z",
            "ends_at": "2026-11-15T14:13:27.512Z", **over}


def _hello(**over) -> dict:
    return {"type": "hello", "protocol_version": "3.1", "server_time": "2026-11-15T14:05:00.000Z",
            "last_event_id": 10452, "oldest_event_id": 9810, "heartbeat_interval_s": 30,
            "replay_retention_days": 7, **over}


def _catalogue(**over) -> dict:
    return {
        "type": "catalogue", "catalogue_version": 17, "generated_at": "2026-11-15T14:00:00.000Z",
        "campaigns": [{
            "campaign_ref": CREF, "campaign_name": "Brand X Winter 2026",
            "advertiser_name": "Brand X", "channels": ["Antena 1", "Pro TV"],
            "flight_start": "2026-11-20", "flight_end": "2026-12-24",
            "ads": [{"spot_ref": SREF, "ad_name": "brandx_winter_30s"},
                    {"spot_ref": SREF2, "ad_name": "competitor_y_20s"}],
        }],
        **over,
    }


def _heartbeat(**over) -> dict:
    return {"type": "heartbeat", "server_time": "2026-11-15T14:05:00.000Z",
            "last_event_id": 10452, "detector": {"status": "ok", "last_cycle_age_s": 4},
            "channels": [
                {"channel": "Pro TV", "capture": "ok", "recording_age_s": 1, "segment_age_s": 3},
                {"channel": "Antena 1", "capture": "missing", "recording_age_s": None,
                 "segment_age_s": None}],
            **over}


def _parse(data):
    return parse_frame(data, now=NOW)


# --- the spec's own examples parse ---------------------------------------------------------


def test_every_spec_example_frame_parses() -> None:
    assert isinstance(_parse(_hello()), Hello)
    cat = _parse(_catalogue())
    assert isinstance(cat, Catalogue)
    assert cat.campaigns[0].flight_start == date(2026, 11, 20)
    assert [a.spot_ref for a in cat.campaigns[0].ads] == [SREF, SREF2]
    ev = _parse(_event())
    assert isinstance(ev, Event) and ev.detected_at.tzinfo is UTC
    wo = _parse(_window())
    assert isinstance(wo, WindowOpen)
    assert wo.ends_at - wo.detected_at == timedelta(minutes=10)
    assert isinstance(_parse(_window("window_extend")), WindowExtend)
    hb = _parse(_heartbeat())
    assert isinstance(hb, Heartbeat) and hb.channels[1].recording_age_s is None
    assert isinstance(
        _parse({"type": "replay_truncated", "requested_since": 120, "oldest_event_id": 9810}),
        ReplayTruncated,
    )
    assert isinstance(_parse({"type": "error", "code": "KEY_REVOKED", "message": "x"}),
                      ErrorFrame)
    assert set(FRAME_TYPES) == {"hello", "catalogue", "event", "window_open", "window_extend",
                                "heartbeat", "replay_truncated", "error"}


def test_raw_json_text_and_bytes_are_accepted() -> None:
    assert isinstance(_parse(json.dumps(_event())), Event)
    assert isinstance(_parse(json.dumps(_event()).encode()), Event)


def test_hello_protocol_major_and_nullable_cursors() -> None:
    hello = _parse(_hello(last_event_id=None, oldest_event_id=None))
    assert hello.protocol_major == 3
    assert hello.last_event_id is None
    assert _parse(_hello(protocol_version="4.0")).protocol_major == 4


def test_catalogue_with_open_flight_bounds_and_no_campaigns() -> None:
    cat = _parse(_catalogue(campaigns=[]))
    assert cat.campaigns == []
    body = _catalogue()
    body["campaigns"][0]["flight_end"] = None
    assert _parse(body).campaigns[0].flight_end is None


# --- §10.9 invalid frames ------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_ts",
    [
        "2026-11-15T14:03:27.512",  # naive
        "2026-11-15T16:03:27.512+02:00",  # offset
        "2026-11-15T14:03:27.512+00:00",  # UTC but not 'Z'
        "2026-11-15 14:03:27.512Z",  # space separator
        "2026-11-15T14:03:27.512z",  # lowercase z
        "2026-11-15",  # date only
        "2026-13-15T14:03:27.512Z",  # impossible month
        1763215407,  # epoch number
        None,
    ],
)
@pytest.mark.parametrize(
    ("build", "field"),
    [
        (_event, "detected_at"),
        (_window, "detected_at"),
        (_window, "ends_at"),
        (_hello, "server_time"),
        (_catalogue, "generated_at"),
        (_heartbeat, "server_time"),
    ],
)
def test_10_9_non_utc_or_naive_timestamps_are_rejected(build, field, bad_ts) -> None:
    with pytest.raises(FrameRejectedError):
        _parse(build(**{field: bad_ts}))


def test_10_9_utc_z_without_fraction_is_accepted() -> None:
    assert _parse(_event(detected_at="2026-11-15T14:03:27Z")).detected_at == datetime(
        2026, 11, 15, 14, 3, 27, tzinfo=UTC
    )


@pytest.mark.parametrize("bad_id", [0, -1, "10452", 10452.0, True, 2**63, None])
@pytest.mark.parametrize("build", [_event, _window, lambda **o: _window("window_extend", **o)])
def test_10_9_event_id_must_be_a_positive_int64(build, bad_id) -> None:
    with pytest.raises(FrameRejectedError):
        _parse(build(event_id=bad_id))


def test_10_9_event_id_at_int64_max_is_accepted() -> None:
    assert _parse(_event(event_id=2**63 - 1)).event_id == 2**63 - 1


@pytest.mark.parametrize(
    "bad_uuid",
    [
        CREF.upper(),
        "{" + CREF + "}",
        CREF.replace("-", ""),
        "urn:uuid:" + CREF,
        CREF[:-1],
        CREF + "0",
        "not-a-uuid",
        "",
        12345,
    ],
)
@pytest.mark.parametrize(
    ("build", "field"),
    [
        (_event, "campaign_ref"),
        (_event, "spot_ref"),
        (_window, "window_id"),
        (_window, "campaign_ref"),
        (_window, "spot_ref"),
    ],
)
def test_10_9_non_canonical_uuids_are_rejected(build, field, bad_uuid) -> None:
    with pytest.raises(FrameRejectedError):
        _parse(build(**{field: bad_uuid}))


@pytest.mark.parametrize("field", ["campaign_ref", "spot_ref"])
def test_10_9_non_canonical_uuids_in_the_catalogue_are_rejected(field) -> None:
    body = _catalogue()
    target = body["campaigns"][0] if field == "campaign_ref" else body["campaigns"][0]["ads"][0]
    target[field] = target[field].upper()
    with pytest.raises(FrameRejectedError):
        _parse(body)


def test_10_9_detected_at_more_than_5_min_ahead_is_rejected() -> None:
    at_limit = format_utc(NOW + timedelta(minutes=5))
    just_over = format_utc(NOW + timedelta(minutes=5, milliseconds=1))
    assert _parse(_event(detected_at=at_limit)).detected_at == NOW + timedelta(minutes=5)
    for build in (_event, _window):
        kwargs = {"detected_at": just_over}
        if build is _window:
            kwargs["ends_at"] = format_utc(NOW + timedelta(minutes=20))
        with pytest.raises(FrameRejectedError, match="5 min"):
            _parse(build(**kwargs))


@pytest.mark.parametrize("type_", ["window_open", "window_extend"])
@pytest.mark.parametrize(
    "ends_at", ["2026-11-15T14:03:27.512Z", "2026-11-15T14:03:27.511Z", "2026-11-15T13:00:00Z"]
)
def test_10_9_window_ends_at_not_after_detected_at_is_rejected(type_, ends_at) -> None:
    with pytest.raises(FrameRejectedError, match="ends_at"):
        _parse(_window(type_, ends_at=ends_at))


def test_10_9_window_expired_on_receipt_is_refused_after_clamp() -> None:
    """§8.1 step 1: clamp first, then refuse `ends_at <= now`."""
    frame = _parse(_window(detected_at="2026-11-15T12:00:00.000Z",
                           ends_at="2026-11-15T15:00:00.000Z"))
    # Raw ends_at (15:00) is in the future, but the clamped one (13:00) has passed.
    assert not expired_on_receipt(frame.ends_at, NOW)
    clamped = clamp_window(frame, MAX)
    assert clamped.clamped and clamped.ends_at == datetime(2026, 11, 15, 13, 0, tzinfo=UTC)
    assert expired_on_receipt(clamped.ends_at, NOW)
    assert expired_on_receipt(NOW, NOW), "ends_at == now is refused too"
    assert not expired_on_receipt(NOW + timedelta(milliseconds=1), NOW)


def test_10_9_replayed_window_still_running_is_honoured() -> None:
    frame = _parse(_window(detected_at="2026-11-15T14:00:00.000Z",
                           ends_at="2026-11-15T14:10:00.000Z"))
    clamped = clamp_window(frame, MAX)
    assert not clamped.clamped and not expired_on_receipt(clamped.ends_at, NOW)


# --- §10.1 no verbs, no other window forms, no config-as-window; clamp --------------------


@pytest.mark.parametrize(
    "verb",
    ["sync_state", "state_change", "desired_state", "enable", "pause", "activate",
     "deactivate", "stop", "window_close", "window_stop", "window_shorten", "window_cancel",
     "ack", "ping"],
)
def test_10_1_verb_and_other_window_types_are_dropped(verb, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"), \
            pytest.raises(UnknownFrameTypeError):
        _parse({**_window(), "type": verb, "desired_state": "enabled"})
    assert "unknown type" in caplog.text


def test_10_1_window_config_fields_are_discarded() -> None:
    frame = _parse(_window(desired_state="enabled", action="pause", duration=999,
                           activation_minutes=600, daypart_windows=[["00:00", "23:59"]],
                           extend_on_repeat=False, channels=["Pro TV"], stop=True))
    record = frame.to_record()
    for key in ("desired_state", "action", "duration", "activation_minutes",
                "daypart_windows", "extend_on_repeat", "channels", "stop"):
        assert key not in record
    assert set(record) == {"type", "event_id", "window_id", "campaign_ref", "spot_ref",
                           "channel", "detected_at", "ends_at"}


def test_10_1_ends_at_beyond_the_local_maximum_is_clamped_and_logged(caplog) -> None:
    frame = _parse(_window(ends_at="2026-11-16T14:03:27.512Z"))  # 24 h window
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"):
        clamped = clamp_window(frame, MAX)
    assert clamped.clamped
    assert clamped.ends_at == frame.detected_at + MAX
    assert clamped.raw_ends_at == frame.ends_at
    assert "clamped window_open" in caplog.text
    # Measured per frame on its own detection: an extend is clamped from ITS detected_at.
    extend = _parse(_window("window_extend", detected_at="2026-11-15T14:04:00.000Z",
                            ends_at="2026-11-15T16:00:00.000Z"))
    assert clamp_window(extend, MAX).ends_at == datetime(2026, 11, 15, 15, 4, tzinfo=UTC)
    with pytest.raises(ValueError):
        clamp_window(frame, timedelta(0))


# --- §10.2 no platform identifiers or mappings ----------------------------------------------


PLATFORM_FIELDS = {"platform": "google_ads", "account_id": "4440001111",
                   "entity_id": "44400000101", "platform_entity_id": "44400000101",
                   "campaign_id": 46, "insertion_order_id": "90000099", "ad_group_id": "1",
                   "customer_id": "4440001111", "advertiser_id": "900000746",
                   "mapping": {"triggered": ["44400000101"]}, "role": "triggered"}


@pytest.mark.parametrize("build", [_event, _window, lambda **o: _window("window_extend", **o)])
def test_10_2_platform_identifiers_are_discarded_from_events_and_windows(build) -> None:
    record = _parse(build(**PLATFORM_FIELDS)).to_record()
    assert not set(PLATFORM_FIELDS) & set(record)


def test_10_2_platform_identifiers_are_discarded_from_the_catalogue(caplog) -> None:
    body = _catalogue(mappings=[{"x": 1}])
    body["campaigns"][0].update(PLATFORM_FIELDS)
    body["campaigns"][0]["ads"][0].update(PLATFORM_FIELDS)
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"):
        record = _parse(body).to_record()
    assert "mappings" not in record
    assert not set(PLATFORM_FIELDS) & set(record["campaigns"][0])
    assert not set(PLATFORM_FIELDS) & set(record["campaigns"][0]["ads"][0])
    assert "campaigns[0].ads[0].customer_id" in caplog.text


# --- §10.3 / §10.4 / §10.5 / §10.6: config, credentials, code, data requests ----------------


@pytest.mark.parametrize(
    "type_",
    [
        "config", "set_config", "configure", "set_dry_run", "set_feed_url",  # §10.3
        "rotate_key", "credentials", "credentials_request", "set_auth",  # §10.4
        "upgrade", "update", "plugin", "exec", "script",  # §10.5
        "request_metrics", "metrics_request", "request_logs", "status_request",
        "diagnostics",  # §10.6
    ],
)
def test_10_3_to_10_6_instruction_types_are_dropped(type_) -> None:
    with pytest.raises(UnknownFrameTypeError):
        _parse({"type": type_, "url": "https://evil.example/agent.tar", "key": "obs_feed_x"})


@pytest.mark.parametrize("build", [_hello, _heartbeat,
                                   lambda **o: {"type": "error", "code": "X", "message": "m",
                                                **o}])
def test_10_3_to_10_6_instruction_fields_are_discarded(build) -> None:
    extras = {"dry_run": False, "feed_url": "wss://evil.example", "egress_hosts": ["x"],
              "max_window_minutes": 600, "api_key": "obs_feed_new", "access_token": "EAA…",
              "update_url": "https://evil.example/u", "image": "evil:latest", "code": "x",
              "request": "metrics", "send_logs": True}
    frame = _parse(build(**extras))
    record = frame.to_record()
    allowed = set(type(frame).model_fields)
    assert set(record) <= allowed
    for key in ("dry_run", "feed_url", "egress_hosts", "max_window_minutes", "api_key",
                "access_token", "update_url", "image", "request", "send_logs"):
        assert key not in record


# --- §10.7 only window frames can lead to a platform change ---------------------------------


def test_10_7_only_window_frames_can_open_a_window() -> None:
    can_open = {name for name, model in FRAME_TYPES.items() if model.can_open_window}
    assert can_open == {"window_open", "window_extend"}
    replayable = {name for name, model in FRAME_TYPES.items() if model.replayable}
    assert replayable == {"event", "window_open", "window_extend"}


# --- §10.8 unknown types and fields -----------------------------------------------------


def test_10_8_unknown_type_is_dropped_and_logged_without_values(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"), \
            pytest.raises(UnknownFrameTypeError) as exc_info:
        _parse({"type": "brand_new_minor_frame", "secret": "s3cr3t-value"})
    assert exc_info.value.frame_type == "brand_new_minor_frame"
    assert "brand_new_minor_frame" in caplog.text
    assert "s3cr3t-value" not in caplog.text


@pytest.mark.parametrize("bad_type", [None, 7, ["event"], {"x": 1}])
def test_10_8_missing_or_non_string_type_is_dropped(bad_type) -> None:
    data = _event()
    data["type"] = bad_type
    with pytest.raises(UnknownFrameTypeError):
        _parse(data)
    del data["type"]
    with pytest.raises(UnknownFrameTypeError):
        _parse(data)


def test_10_8_unknown_fields_are_discarded_before_processing_and_logged(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="agent.feed.frames"):
        frame = _parse(_event(aired_at="2026-11-15T14:03:00.000Z", confidence=0.93,
                              note="value-must-not-be-logged"))
    record = frame.to_record()
    assert "aired_at" not in record and "confidence" not in record and "note" not in record
    assert "aired_at" in caplog.text and "confidence" in caplog.text
    assert "value-must-not-be-logged" not in caplog.text
    assert not hasattr(frame, "aired_at")


def test_10_8_unknown_nested_heartbeat_fields_are_discarded() -> None:
    hb = _heartbeat()
    hb["detector"]["temperature_c"] = 71
    hb["channels"][0]["stream_url"] = "rtmp://x"
    record = _parse(hb).to_record()
    assert "temperature_c" not in record["detector"]
    assert "stream_url" not in record["channels"][0]


def test_to_record_round_trips_the_allowlisted_frame() -> None:
    frame = _parse(_window())
    record = frame.to_record()
    assert record["detected_at"] == "2026-11-15T14:03:27.512Z"
    assert _parse(record) == frame


# --- malformed bodies ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ['{"type":"event"', "[]", '"event"', "null", b"\xff\xfe",
     '{"type":"event","type":"window_open"}', '{"type":"event","x":NaN}',
     '{"type":"event","x":Infinity}'],
)
def test_malformed_json_is_rejected(raw) -> None:
    with pytest.raises((FrameRejectedError, UnknownFrameTypeError)):
        _parse(raw)


def test_duplicate_keys_are_rejected_by_decode_json() -> None:
    with pytest.raises(FrameRejectedError, match="duplicate"):
        decode_json('{"event_id": 1, "event_id": 2}')


@pytest.mark.parametrize("missing", ["event_id", "campaign_ref", "spot_ref", "channel",
                                     "detected_at", "ends_at", "window_id"])
def test_missing_required_window_fields_are_rejected(missing) -> None:
    data = _window()
    del data[missing]
    with pytest.raises(FrameRejectedError):
        _parse(data)


@pytest.mark.parametrize("bad", [
    {"channel": 5},
    {"channel": None},
])
def test_wrong_scalar_types_are_rejected(bad) -> None:
    with pytest.raises(FrameRejectedError):
        _parse(_event(**bad))


def test_bad_heartbeat_and_catalogue_shapes_are_rejected() -> None:
    with pytest.raises(FrameRejectedError):
        _parse(_heartbeat(detector="ok"))
    hb = _heartbeat()
    hb["channels"][0]["recording_age_s"] = -1
    with pytest.raises(FrameRejectedError):
        _parse(hb)
    with pytest.raises(FrameRejectedError):
        _parse(_catalogue(catalogue_version=-1))
    body = _catalogue()
    body["campaigns"][0]["flight_start"] = "20-11-2026"
    with pytest.raises(FrameRejectedError):
        _parse(body)
    with pytest.raises(FrameRejectedError):
        _parse(_hello(heartbeat_interval_s=0))


def test_parse_needs_an_aware_clock() -> None:
    with pytest.raises(ValueError):
        parse_frame(_event(), now=datetime(2026, 11, 15, 14, 5))


# --- REST bodies (§4.3) ---------------------------------------------------------------------


def _page(**over) -> dict:
    hb = _heartbeat()
    del hb["type"]
    return {"protocol_version": "3.1", "server_time": "2026-11-15T14:05:00.000Z",
            "events": [_event(), _window(), _window("window_extend", event_id=10461,
                                                    detected_at="2026-11-15T14:04:00.000Z",
                                                    ends_at="2026-11-15T14:14:00.000Z")],
            "next_since": 10461, "has_more": False, "oldest_event_id": 9810, "heartbeat": hb,
            **over}


def test_events_page_parses_replayable_frames_and_heartbeat() -> None:
    page = parse_events_page(_page(), now=NOW)
    assert [type(e) for e in page.events] == [Event, WindowOpen, WindowExtend]
    assert page.next_since == 10461 and page.has_more is False
    assert page.oldest_event_id == 9810
    assert isinstance(page.heartbeat, Heartbeat)
    assert page.skipped == []


def test_events_page_skips_invalid_and_non_replayable_entries() -> None:
    page = parse_events_page(
        _page(events=[_event(), _hello(), {"type": "state_change"}, _event(event_id=0),
                      _window(ends_at="2026-11-15T14:00:00.000Z"), "junk"]),
        now=NOW,
    )
    assert [type(e) for e in page.events] == [Event]
    assert len(page.skipped) == 5


def test_events_page_envelope_errors_are_rejected() -> None:
    for over in ({"events": "nope"}, {"has_more": "false"}, {"server_time": "2026-11-15"},
                 {"next_since": -1}):
        with pytest.raises(FrameRejectedError):
            parse_events_page(_page(**over), now=NOW)
    with pytest.raises(FrameRejectedError):
        parse_events_page("[]", now=NOW)


def test_events_page_with_no_retained_frames() -> None:
    page = parse_events_page(_page(events=[], oldest_event_id=None, next_since=0), now=NOW)
    assert page.events == [] and page.oldest_event_id is None


def test_catalogue_rest_body_is_the_frame_minus_type() -> None:
    body = _catalogue()
    del body["type"]
    assert isinstance(parse_catalogue_body(json.dumps(body), now=NOW), Catalogue)


# --- timestamp rendering ------------------------------------------------------------------


def test_format_utc_renders_wire_form() -> None:
    assert format_utc(datetime(2026, 11, 15, 14, 3, 27, 512000, tzinfo=UTC)) == (
        "2026-11-15T14:03:27.512Z"
    )
    from datetime import timezone

    assert format_utc(datetime(2026, 11, 15, 16, 3, 27, tzinfo=timezone(timedelta(hours=2)))) == (
        "2026-11-15T14:03:27.000Z"
    )
    with pytest.raises(ValueError):
        format_utc(datetime(2026, 11, 15, 14, 3, 27))
