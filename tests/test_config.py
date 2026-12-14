"""Agent settings (agent/config.py).

- The feed URL replaces the backend URL; the WS and REST endpoints are derived from it.
- The local maximum window length defaults to 60 min (§8.1) and is local-only.
- DRY_RUN defaults to TRUE (§8.9).
- The key is the feed key (OBSIDIO_FEED_API_KEY); a retired key variable is ignored.
- No store passphrase exists (keyfile model).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.config import AgentSettings, load_settings, runtime_blockers

_ENV = (
    "OBSIDIO_FEED_URL",
    "OBSIDIO_FEED_API_KEY",
    "OBSIDIO_AGENT_API_KEY",
    "OBSIDIO_BACKEND_URL",
    "OBSIDIO_DRY_RUN",
    "OBSIDIO_MAX_WINDOW_MINUTES",
    "OBSIDIO_STORE_PASSPHRASE",
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # no stray .env
    for var in _ENV:
        monkeypatch.delenv(var, raising=False)


def test_defaults() -> None:
    s = AgentSettings()  # type: ignore[call-arg]
    assert s.dry_run is True, "DRY_RUN defaults to true during development"
    assert s.max_window_minutes == 60
    assert s.max_window_seconds == 3600
    assert s.feed_url == "https://feed.obsidiolabs.com"
    assert s.feed_ws_url == "wss://feed.obsidiolabs.com/v3/stream"
    assert s.feed_rest_url("/v3/events") == "https://feed.obsidiolabs.com/v3/events"
    assert s.has_api_key is False


def test_v1_settings_are_gone() -> None:
    for name in ("backend_url", "reconciliation_interval_seconds", "credentials_dir",
                 "metrics_lookback_days", "agent_api_key", "store_passphrase"):
        assert name not in AgentSettings.model_fields
    for attr in ("ws_url", "metrics_url", "reconcile_url"):
        assert not hasattr(AgentSettings, attr)


def test_feed_url_override_and_scheme_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSIDIO_FEED_URL", "http://127.0.0.1:8765/")
    s = AgentSettings()  # type: ignore[call-arg]
    assert s.feed_url == "http://127.0.0.1:8765"
    assert s.feed_ws_url == "ws://127.0.0.1:8765/v3/stream"
    assert s.feed_rest_url("/v3/catalogue") == "http://127.0.0.1:8765/v3/catalogue"
    with pytest.raises(ValueError):
        s.feed_rest_url("/api/agent/metrics")


@pytest.mark.parametrize(
    "bad",
    ["wss://feed.obsidiolabs.com", "ftp://x", "feed.obsidiolabs.com", "https://",
     "https://feed.obsidiolabs.com/?k=v", "https://user:pw@feed.obsidiolabs.com"],
)
def test_bad_feed_url_is_rejected(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("OBSIDIO_FEED_URL", bad)
    with pytest.raises(SystemExit):
        load_settings(strict=False)


def test_max_window_override_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSIDIO_MAX_WINDOW_MINUTES", "30")
    assert AgentSettings().max_window_minutes == 30  # type: ignore[call-arg]
    for bad in ("0", "-5", "1441", "abc"):
        monkeypatch.setenv("OBSIDIO_MAX_WINDOW_MINUTES", bad)
        with pytest.raises(SystemExit):
            load_settings(strict=False)


def test_dry_run_can_be_turned_off_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSIDIO_DRY_RUN", "false")
    assert AgentSettings().dry_run is False  # type: ignore[call-arg]


def test_strict_load_requires_the_feed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as exc:
        load_settings()
    assert "OBSIDIO_FEED_API_KEY" in str(exc.value)


def test_v1_agent_key_variable_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leftover retired OBSIDIO_AGENT_API_KEY must not count as (or override) the feed key."""
    monkeypatch.setenv("OBSIDIO_AGENT_API_KEY", "obs_agent_leftover")
    settings = load_settings(strict=False)
    assert settings.has_api_key is False
    assert runtime_blockers(settings) != []


def test_feed_key_from_env_satisfies_strict_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBSIDIO_FEED_API_KEY", "obs_feed_test_key")
    settings = load_settings()
    assert settings.has_api_key
    assert settings.bearer_header == "Bearer obs_feed_test_key"
    assert runtime_blockers(settings) == []
