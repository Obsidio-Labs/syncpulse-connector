"""The stderr ring buffer (bounded, secrets scrubbed). The in-memory activity list it used
to sit beside is gone: the dashboard reads the persistent activity log."""

from __future__ import annotations

import logging

from agent.ui.activity_log import LogRingBuffer, scrub


def test_log_ring_buffer_scrubs_and_bounds() -> None:
    buf = LogRingBuffer(maxlen=2)
    buf.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.ring")
    logger.setLevel(logging.INFO)
    logger.addHandler(buf)
    try:
        logger.info("first line")
        logger.info("Authorization: Bearer abc.def.ghi token")
        logger.info("third line")
    finally:
        logger.removeHandler(buf)
    lines = buf.lines()
    assert len(lines) == 2  # bounded
    assert "abc.def.ghi" not in "\n".join(lines)
    for line in lines:
        assert scrub(line) == line
