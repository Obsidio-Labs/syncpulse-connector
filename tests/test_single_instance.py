"""Single-instance guard — at most one agent process per install.

Covers the acquire/contend/stale/release lifecycle of :class:`SingleInstanceLock`
and that the foot-gun it closes (two agents racing on one store) is actually
blocked. The critical property is the anti-deadlock one: a *stale* lock left by a
hard-killed predecessor must NOT block a new start (the Docker-restart case).
"""

from __future__ import annotations

import multiprocessing
import os
import sys
import time
from pathlib import Path

import pytest

from agent.single_instance import (
    EXIT_ALREADY_RUNNING,
    LOCK_FILENAME,
    AlreadyRunningError,
    SingleInstanceLock,
)


def test_acquire_succeeds_when_nobody_holds_it(tmp_path: Path) -> None:
    lock = SingleInstanceLock(tmp_path)
    lock.acquire()
    try:
        assert (tmp_path / LOCK_FILENAME).exists()
    finally:
        lock.release()


def test_acquire_creates_missing_store_dir(tmp_path: Path) -> None:
    # A fresh install acquires the lock before the store directory exists.
    store_dir = tmp_path / "config" / "store"
    assert not store_dir.exists()
    lock = SingleInstanceLock(store_dir)
    lock.acquire()
    try:
        assert store_dir.is_dir()
        assert (store_dir / LOCK_FILENAME).exists()
    finally:
        lock.release()


def test_second_acquisition_while_held_fails(tmp_path: Path) -> None:
    first = SingleInstanceLock(tmp_path)
    first.acquire()
    try:
        second = SingleInstanceLock(tmp_path)
        with pytest.raises(AlreadyRunningError) as exc:
            second.acquire()
        # The message names the lock path so the operator knows where to look.
        assert str(tmp_path / LOCK_FILENAME) in str(exc.value)
        assert exc.value.lock_path == tmp_path / LOCK_FILENAME
    finally:
        first.release()


def test_release_frees_the_lock_for_a_later_start(tmp_path: Path) -> None:
    first = SingleInstanceLock(tmp_path)
    first.acquire()
    first.release()

    # A subsequent start succeeds — clean shutdown released the lock.
    second = SingleInstanceLock(tmp_path)
    second.acquire()  # must not raise
    second.release()


def test_release_is_idempotent(tmp_path: Path) -> None:
    lock = SingleInstanceLock(tmp_path)
    lock.acquire()
    lock.release()
    lock.release()  # no-op, must not raise


def test_acquire_is_idempotent_within_one_process(tmp_path: Path) -> None:
    lock = SingleInstanceLock(tmp_path)
    lock.acquire()
    lock.acquire()  # same holder re-acquiring is a no-op, not a self-deadlock
    lock.release()


def test_context_manager_acquires_and_releases(tmp_path: Path) -> None:
    with SingleInstanceLock(tmp_path):
        contender = SingleInstanceLock(tmp_path)
        with pytest.raises(AlreadyRunningError):
            contender.acquire()
    # After the block, the lock is free again.
    after = SingleInstanceLock(tmp_path)
    after.acquire()
    after.release()


# --- the anti-deadlock property: a stale lock from a DEAD process must not block --------


def _hold_lock_until_signaled(store_dir: str, ready_path: str) -> None:
    """Child process: grab the lock, signal readiness, then spin until killed."""
    lock = SingleInstanceLock(store_dir)
    lock.acquire()
    Path(ready_path).write_text("held", encoding="utf-8")
    # Deliberately never release — the parent hard-kills us to simulate a crash.
    while True:
        time.sleep(0.05)


def test_stale_lock_from_dead_process_does_not_deadlock(tmp_path: Path) -> None:
    """A hard-killed predecessor's lock auto-frees — no restart deadlock.

    This is the Docker-restart foot-gun: the old container is killed (not cleanly
    shut down) and a new one must be able to start. The OS releases the advisory
    lock when the holding process dies, so re-acquiring the same lock file succeeds.
    """
    ready = tmp_path / "ready"
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(
        target=_hold_lock_until_signaled, args=(str(tmp_path), str(ready))
    )
    proc.start()
    try:
        # Wait for the child to actually hold the lock.
        deadline = time.monotonic() + 30
        while not ready.exists():
            if time.monotonic() > deadline:
                pytest.fail("child never acquired the lock")
            time.sleep(0.05)

        # While the child is alive, we cannot acquire — proves the lock is real
        # across processes (not just within one interpreter).
        contender = SingleInstanceLock(tmp_path)
        with pytest.raises(AlreadyRunningError):
            contender.acquire()

        # Hard-kill the child (SIGKILL / TerminateProcess) — no clean release.
        proc.kill()
        proc.join(timeout=30)
        assert proc.exitcode is not None

        # The stale lock file still exists on disk...
        assert (tmp_path / LOCK_FILENAME).exists()
        # ...but the OS freed the lock on death, so a new start acquires cleanly.
        revived = SingleInstanceLock(tmp_path)
        revived.acquire()  # must NOT deadlock / raise
        revived.release()
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=10)


def test_exit_code_constant_is_distinct() -> None:
    # Distinct from config/auth-fatal (2) and KeyboardInterrupt (130).
    assert EXIT_ALREADY_RUNNING not in (0, 2, 130)
