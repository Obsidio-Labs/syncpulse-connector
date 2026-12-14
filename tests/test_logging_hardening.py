"""Log redaction samples, UTF-8 stderr, replay summary."""

from __future__ import annotations

import io
import logging
import sys
from datetime import timedelta

import pytest

from agent.config import load_settings
from agent.feed.frames import format_utc, parse_frame
from agent.main import _configure_logging
from agent.ui.activity_log import (
    REDACTED,
    LogRingBuffer,
    ScrubbingFormatter,
    scrub,
)
from tests.engine_support import CREF_A, Engine

# --- redaction samples (real-world shapes, invented values) ---------------------------

SAMPLES = {
    "feed key": "obs_feed_Zq3xK9mN2pL7vR4tY8wB1cD6fH0jS5uE",
    "retired key format": "obs_agent_A1b2C3d4E5f6G7h8",
    "google refresh token": "1//0gLQx7Hb3yVn2CgYIARAAGBASNwF-L9IrW3kZ8pQmT5vXcRtY2uN",
    "google refresh token (03)": "1//03aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789-_xyz",
    "google access token": "ya29.a0AfB_byC1d2E3f4G5h6I7j8K9l0MnOpQrStUvWx",
    "google client secret": "GOCSPX-4kT9zQ1wR7yU3iO5pA2sD8fG6hJ",
    "meta token": "EAAGm0PX4ZCpsBAKQx7ZBf3vZCtqL9yN2wXZAbC8dE1fG2hI3jK4lM5nO6pQ7r",
    "tiktok token": "9f3b2c1d0e8a7f6b5c4d3e2f1a0b9c8d7e6f5a4b",
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_each_secret_shape_is_scrubbed(name: str) -> None:
    secret = SAMPLES[name]
    for text in (f"error calling platform with {secret} attached",
                 f"{secret}", f"token={secret}&x=1", f'{{"token": "{secret}"}}'):
        out = scrub(text)
        assert secret not in out, (name, out)
        assert REDACTED in out


@pytest.mark.parametrize("line, kept", [
    ("GET https://graph.facebook.com/v23.0/me?access_token=abc123secret&fields=id",
     "fields=id"),
    ("POST /token body: client_secret=shh-123&refresh_token=rt-456&grant_type=refresh_token",
     "grant_type=refresh_token"),
    ('{"access_token": "act-789", "advertiser_ids": ["7000000000000009506"]}',
     "7000000000000009506"),
    ("Authorization: Bearer abc.def-ghi_jkl", "Authorization:"),
    ("app_secret=tiktok-app-secret-value", "app_secret="),
])
def test_named_secret_params_are_masked_and_the_rest_kept(line: str, kept: str) -> None:
    out = scrub(line)
    for secret in ("abc123secret", "shh-123", "rt-456", "act-789", "abc.def-ghi_jkl",
                   "tiktok-app-secret-value"):
        assert secret not in out
    assert kept in out


def test_ordinary_log_lines_are_untouched() -> None:
    lines = [
        "opened window 7c9e6679-7425-40de-944b-e07fc1f90ae7 (campaign 5f0c2d1a-1b2c) until "
        "2026-11-19T12:00:00.000Z, 2 entities",
        "GET https://graph.facebook.com/v23.0/120299990000000658?fields=status,name 200",
        "DV360 insertion order 90000099 under advertiser 900000746: PAUSED",
        "sha256 " + "a" * 64,  # a hash-chain digest must survive
        "TikTok campaign 1800000000001074 (advertiser 7000000000000009506): DISABLE",
    ]
    for line in lines:
        assert scrub(line) == line


def test_activity_log_and_ring_buffer_scrub() -> None:
    from agent.activity.recorder import ActivityRecorder

    rec = ActivityRecorder(dry_run=True)
    row = rec.make("operator", "auth_slot_saved", actor="operator",
                   summary=f"saved {SAMPLES['meta token']}",
                   detail={"error": SAMPLES["google client secret"]})
    assert SAMPLES["meta token"] not in row["summary"]
    assert SAMPLES["google client secret"] not in row["detail"]

    buf = LogRingBuffer()
    buf.setFormatter(ScrubbingFormatter("%(message)s"))
    lg = logging.getLogger("test.e8.ring")
    lg.addHandler(buf)
    lg.propagate = False
    try:
        lg.error("refresh failed for %s", SAMPLES["google refresh token"])
        try:
            raise RuntimeError(f"tiktok said no to {SAMPLES['tiktok token']}")
        except RuntimeError:
            lg.exception("connector crashed")
    finally:
        lg.removeHandler(buf)
    text = "\n".join(buf.lines())
    assert SAMPLES["google refresh token"] not in text
    assert SAMPLES["tiktok token"] not in text  # tracebacks are scrubbed too
    assert "connector crashed" in text


# --- UTF-8 stderr; the stderr handler scrubs too ------------------------------------------


def test_stderr_log_is_utf8_and_scrubbed(monkeypatch, env_settings) -> None:
    raw = io.BytesIO()
    cp1252 = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stderr", cp1252)
    root = logging.getLogger()
    before = list(root.handlers), root.level
    handler = _configure_logging(env_settings, LogRingBuffer())
    try:
        assert sys.stderr.encoding.lower().replace("-", "") == "utf8"
        logging.getLogger("agent.test").warning(
            "window ends — clamped; key %s; ☃", SAMPLES["feed key"])
        handler.flush()
    finally:
        for h in list(root.handlers):
            if h not in before[0]:
                root.removeHandler(h)
        root.setLevel(before[1])
    out = raw.getvalue().decode("utf-8")
    assert "window ends — clamped" in out and "☃" in out
    assert SAMPLES["feed key"] not in out and REDACTED in out


@pytest.fixture
def env_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    return load_settings(strict=False)


# --- one summary line per replay drain --------------------------------------------------


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


def _sink(eng):
    from agent.feed.catalogue import CatalogueStore
    from agent.feed.health import FeedHealth
    from agent.feed.sink import FeedSink

    return FeedSink(eng.intake, CatalogueStore(eng.db, eng.clock), FeedHealth(eng.clock, eng.db),
                    eng.clock)


def _expired_open(eng, event_id: int):
    detected = eng.clock.now() - timedelta(hours=3)
    return parse_frame({
        "type": "window_open", "event_id": event_id,
        "window_id": f"00000000-0000-4000-8000-{event_id:012d}", "campaign_ref": CREF_A,
        "spot_ref": "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59", "channel": "Pro TV",
        "detected_at": format_utc(detected),
        "ends_at": format_utc(detected + timedelta(minutes=10)),
    }, now=eng.clock.now())


def _warnings(caplog, needle: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if needle in r.getMessage()]


async def test_first_sync_replay_logs_one_info_summary(eng, caplog) -> None:
    sink = _sink(eng)
    with caplog.at_level(logging.DEBUG):
        sink.new_connection("ws", live_after=158)  # since=0: a fresh install
        for i in range(1, 159):
            await sink.replayable(_expired_open(eng, i), "ws")
    per_frame = [r for r in caplog.records if "refused_expired" in r.getMessage()]
    assert all(r.levelno == logging.DEBUG for r in per_frame) and len(per_frame) == 158
    summary = _warnings(caplog, "replay: refused")
    assert len(summary) == 1 and summary[0].levelno == logging.INFO
    assert "158 expired frame(s), event_ids 1 to 158" in summary[0].getMessage()
    assert "since=0" in summary[0].getMessage()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_reconnect_replay_summary_is_a_warning_and_live_frames_warn_each(eng,
                                                                              caplog) -> None:
    sink = _sink(eng)
    sink.new_connection("ws", live_after=3)
    for i in (1, 2, 3):
        await sink.replayable(_expired_open(eng, i), "ws")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        sink.new_connection("ws", live_after=6)  # cursor 3: a reconnect, not a first sync
        for i in (4, 5, 6):
            await sink.replayable(_expired_open(eng, i), "ws")
        summary = _warnings(caplog, "replay: refused")
        assert len(summary) == 1 and summary[0].levelno == logging.WARNING
        assert "event_ids 4 to 6" in summary[0].getMessage()
        await sink.replayable(_expired_open(eng, 7), "ws")  # live (above last_event_id)
    live = _warnings(caplog, "event_id=7")
    assert len(live) == 1 and live[0].levelno == logging.WARNING
    assert len(_warnings(caplog, "replay: refused")) == 1


async def test_rest_drain_summary_at_caught_up(eng, caplog) -> None:
    sink = _sink(eng)
    with caplog.at_level(logging.INFO):
        sink.new_connection("rest")
        for i in (1, 2):
            await sink.replayable(_expired_open(eng, i), "rest")
        assert not _warnings(caplog, "replay: refused")
        sink.mark_caught_up()
    summary = _warnings(caplog, "replay: refused")
    assert len(summary) == 1 and "2 expired frame(s)" in summary[0].getMessage()
