"""The coordinator (`agent.main.amain`) enforces the single-instance guard.

Verifies the wiring (not just the lock primitive): a second agent process refuses
to start with the distinct exit code, while a fresh-install / setup-mode start
still comes up with the lock held.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent import main as agent_main
from agent.single_instance import EXIT_ALREADY_RUNNING, SingleInstanceLock


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Run each test in an isolated cwd with a known store dir and no inherited config.
    monkeypatch.chdir(tmp_path)
    for var in (
        "OBSIDIO_AGENT_API_KEY",
        "OBSIDIO_FEED_API_KEY",
        "OBSIDIO_STORE_PASSPHRASE",
        "OBSIDIO_UI_ENABLED",
        "OBSIDIO_STORE_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))


async def test_amain_refuses_when_another_agent_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate a live predecessor holding the install lock.
    held = SingleInstanceLock(tmp_path / "store")
    held.acquire()
    try:
        rc = await agent_main.amain()
    finally:
        held.release()

    assert rc == EXIT_ALREADY_RUNNING


async def test_amain_setup_mode_starts_with_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh install (no key/passphrase): UI comes up in setup mode, lock acquired.

    We stub the UI runner so the test doesn't actually bind a socket; the point is
    that amain reaches the UI path (lock acquired, no AlreadyRunningError) and then
    releases the lock on exit so a subsequent start succeeds.
    """
    reached = {"ui": False, "lock_held_during_ui": False}

    async def fake_run_with_ui(controller, settings, log_buffer, stop):  # noqa: ANN001
        reached["ui"] = True
        # While the UI is "running", the lock must be held: a contender fails.
        contender = SingleInstanceLock(settings.store_dir)
        try:
            contender.acquire()
        except Exception:
            reached["lock_held_during_ui"] = True
        else:
            contender.release()
        return 0

    monkeypatch.setattr(agent_main, "_run_with_ui", fake_run_with_ui)

    rc = await agent_main.amain()
    assert rc == 0
    assert reached["ui"] is True
    assert reached["lock_held_during_ui"] is True

    # The lock was released on amain's exit — a subsequent start acquires cleanly.
    after = SingleInstanceLock(tmp_path / "store")
    after.acquire()
    after.release()


async def test_headless_start_runs_the_runtime_until_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured headless start runs store -> DB -> closer -> re-assert -> feed
    client (here against a closed loopback port) until the stop event, then exits 0 with
    connector.db created and closed."""
    import asyncio

    monkeypatch.setenv("OBSIDIO_UI_ENABLED", "false")
    monkeypatch.setenv("OBSIDIO_FEED_API_KEY", "obs_feed_test_key")
    stop_holder: dict = {}
    real_install = agent_main._install_signal_handlers

    def capture(loop, stop):  # noqa: ANN001
        stop_holder["stop"] = stop
        real_install(loop, stop)

    monkeypatch.setattr(agent_main, "_install_signal_handlers", capture)
    task = asyncio.create_task(agent_main.amain())
    for _ in range(200):
        if (tmp_path / "store" / "connector.db").exists() and "stop" in stop_holder:
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)
    assert not task.done()
    stop_holder["stop"].set()
    assert await asyncio.wait_for(task, 15) == 0
    assert (tmp_path / "store" / "connector.db").exists()


async def test_headless_start_with_an_unusable_db_exits_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.db import Database

    monkeypatch.setenv("OBSIDIO_UI_ENABLED", "false")
    monkeypatch.setenv("OBSIDIO_FEED_API_KEY", "obs_feed_test_key")
    db = Database.open_in_store(tmp_path / "store")
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 999")
    db.close()
    assert await agent_main.amain() == agent_main.EXIT_RUNTIME_FAILED


async def test_headless_start_without_a_key_is_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OBSIDIO_UI_ENABLED", "false")
    with pytest.raises(SystemExit):
        await agent_main.amain()
