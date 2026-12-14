"""Redaction and the in-memory stderr ring buffer.

- :func:`scrub` / :class:`ScrubbingFormatter` mask anything token-shaped. Applied to the
  persistent activity log (agent/activity/, before every write), the ring buffer and the
  stderr log.
- :class:`LogRingBuffer` — a :class:`logging.Handler` that keeps the last N formatted
  stderr lines for support. Lines are scrubbed of anything token-shaped before retention as
  defence in depth, on top of the loggers already never emitting secrets.

The dashboard's "Recent activity" panel reads the persistent activity log; the
in-memory activity list that used to back it is gone.
"""

from __future__ import annotations

import logging
import re
from collections import deque

DEFAULT_LOG_SIZE = 200

#: The replacement for anything token-shaped.
REDACTED = "***REDACTED***"

# Defensive redaction. The agent's loggers are not supposed to emit secrets, but a token
# that slipped into a third-party library's message (or an exception's repr) must never reach
# the operator's browser, the stderr log, or a later persisted/exported log. Applied to the
# activity feed, the ring buffer and the stderr handler (agent/main.py).
_SECRET_PARAMS = (
    "access_token|refresh_token|client_secret|app_secret|secret|developer_token|"
    "auth_code|code_verifier|password|api_key"
)
#: ``name=value`` (query strings, form bodies) and ``"name": "value"`` (JSON): keep the
#: name, mask the value.
_PARAM_REDACTIONS = (
    re.compile(rf"(?i)\b({_SECRET_PARAMS})=[^&\s\"',;]+"),
    re.compile(rf"(?i)([\"']({_SECRET_PARAMS})[\"']\s*:\s*[\"'])[^\"']+"),
    # An OAuth redirect's ``?code=…`` / ``&code=…``: only inside a query string,
    # so "code=CREDENTIALS_EXPIRED" in a log line is left alone.
    re.compile(r"(?<=[?&])(code)=[^&\s\"',;]+"),
)
#: Whole-token shapes, replaced entirely.
_TOKEN_REDACTIONS = (
    re.compile(r"obs_feed_[A-Za-z0-9_\-]+"),  # the feed key
    re.compile(r"obs_agent_[A-Za-z0-9_\-]+"),  # a retired key format, never to be logged
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+"),  # Authorization headers
    re.compile(r"(?<![A-Za-z0-9])1//[A-Za-z0-9_\-]{20,}"),  # Google OAuth refresh tokens
    re.compile(r"\bya29\.[A-Za-z0-9_\-.]{20,}"),  # Google OAuth access tokens
    re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]{10,}"),  # Google OAuth client secrets
    re.compile(r"(?<![A-Za-z0-9])4/0[A-Za-z0-9_\-]{20,}"),  # Google OAuth authorization codes
    re.compile(r"\bEAA[A-Za-z0-9]{20,}"),  # Meta (Facebook) access tokens
    re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{40}(?![0-9A-Za-z])"),  # TikTok access tokens
)


def scrub(text: str) -> str:
    """Return ``text`` with every token-shaped substring masked."""
    for pattern in _PARAM_REDACTIONS:
        text = pattern.sub(lambda m: (m.group(1) if m.group(1).endswith(("'", '"'))
                                      else m.group(1) + "=") + REDACTED, text)
    for pattern in _TOKEN_REDACTIONS:
        text = pattern.sub(REDACTED, text)
    return text


_scrub = scrub  # the earlier name


class ScrubbingFormatter(logging.Formatter):
    """A formatter whose output (message, arguments and traceback) is scrubbed."""

    def format(self, record: logging.LogRecord) -> str:
        return scrub(super().format(record))


class LogRingBuffer(logging.Handler):
    """A logging handler retaining the last N formatted (and scrubbed) log lines."""

    def __init__(self, maxlen: int = DEFAULT_LOG_SIZE) -> None:
        super().__init__()
        self._lines: deque[str] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # pragma: no cover - never let logging crash the agent
            self.handleError(record)
            return
        self._lines.append(scrub(line))

    def lines(self) -> list[str]:
        """Oldest-first snapshot of retained log lines (tail order, like `tail -f`)."""
        return list(self._lines)


__all__ = [
    "LogRingBuffer",
    "ScrubbingFormatter",
    "scrub",
    "REDACTED",
    "DEFAULT_LOG_SIZE",
]
