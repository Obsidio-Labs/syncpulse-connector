"""Suite-wide safety: the tests never reach anything but loopback.

1. The network guard (:mod:`tests.netguard`) is installed before any test runs: every
   non-loopback ``connect`` and every non-loopback DNS lookup is blocked and recorded, and a
   run with any blocked attempt FAILS (exit status 1), with the attempts listed at the end.
2. Every test starts with ``OBSIDIO_FEED_URL`` pointing at a closed loopback port, so code
   that starts the real runtime without choosing a feed can never default to the live feed.
   A test that needs another value sets its own (``monkeypatch.setenv`` / ``delenv``). The
   egress allowlist is therefore in its loopback test-feed mode by default;
   each test ends with the egress policy reset and the DNS backstop removed.
"""

from __future__ import annotations

import pytest

from tests import netguard

netguard.install()

#: Port 9 (discard) on loopback: nothing listens, a connect fails at once.
DEAD_FEED_URL = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _loopback_feed_url(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OBSIDIO_FEED_URL", DEAD_FEED_URL)
    yield
    # No test leaves an egress policy or the DNS backstop behind.
    from agent.net import egress

    egress.reset()
    egress.uninstall_dns_backstop()


def pytest_runtest_setup(item: pytest.Item) -> None:
    netguard.CURRENT["id"] = item.nodeid


def pytest_terminal_summary(terminalreporter) -> None:
    terminalreporter.write_line(
        f"netguard: {len(netguard.ATTEMPTS)} blocked network attempt(s)"
    )
    for attempt in netguard.ATTEMPTS:
        terminalreporter.write_line(f"  {attempt}")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if netguard.ATTEMPTS and exitstatus == 0:
        session.exitstatus = 1
