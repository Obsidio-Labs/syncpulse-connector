"""Single-instance guard — at most one agent process per install.

Two agent processes pointed at the same local store race on one platform-auth
identity: both connect with the same feed key, both switch the same real ad
accounts, and both fight over the encrypted store and the local database. The
classic way to hit this is a container restart that brings up a new agent before
the old one has actually exited (or an operator double-launch). This module
closes that foot-gun with a local advisory lock tied to the install's
**store directory** — the natural per-install identity (the same directory that
holds the encrypted store and connector.db).

**Mechanism — an OS advisory lock on a held-open file descriptor.** The lock
file (``<store_dir>/.agent.lock``) is opened once and an exclusive, non-blocking
OS lock is taken on it; the descriptor is held for the whole process lifetime.

- POSIX: ``fcntl.flock(fd, LOCK_EX | LOCK_NB)``.
- Windows: ``msvcrt.locking(fd, LK_NBLCK, 1)``.

**Why an OS lock and not a PID file:** the OS releases the lock automatically
when the holding process dies — for *any* reason, including ``SIGKILL`` /
``taskkill /F`` / a container OOM-kill. So a hard-killed predecessor leaves a
lock file on disk but **no held lock**: the next start re-opens that same file
and acquires cleanly. There is no stale-lock deadlock to reclaim, which is
exactly the Docker-restart case that motivates the guard. A PID file would
instead require liveness-checking and reclaiming a dead PID — more code and more
ways to get the race wrong.

The lock file is never deleted on release (only unlocked + closed): its mere
presence means nothing — only a *held* lock blocks a second start — so leaving it
in place across restarts is harmless and avoids an unlink/recreate race.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

#: Lock file name, created inside the install's store directory.
LOCK_FILENAME = ".agent.lock"

#: Process exit code used when another agent already holds the lock. Distinct
#: from the config/auth-fatal code (2) and the KeyboardInterrupt code (130) so an
#: operator / orchestrator can tell "already running" apart from a real failure.
EXIT_ALREADY_RUNNING = 3


class AlreadyRunningError(RuntimeError):
    """Raised when another live agent process already holds the install lock."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        super().__init__(
            "Another Obsidio agent is already running for this install "
            f"(lock held at {lock_path}). Stop it before starting a new one."
        )


class SingleInstanceLock:
    """An exclusive, OS-released advisory lock tied to the install's store dir.

    Usage::

        lock = SingleInstanceLock(store_dir)
        lock.acquire()          # raises AlreadyRunningError if another agent holds it
        try:
            ...                 # run the process
        finally:
            lock.release()      # belt-and-suspenders; the OS also frees it on exit

    Also usable as a context manager (``with SingleInstanceLock(store_dir): ...``).
    Acquiring is non-blocking: if the lock is held it fails fast rather than
    queueing behind the other process.
    """

    def __init__(self, store_dir: str | Path) -> None:
        self._dir = Path(store_dir)
        self.lock_path = self._dir / LOCK_FILENAME
        self._fd: int | None = None

    def acquire(self) -> None:
        """Take the lock or raise :class:`AlreadyRunningError`.

        The store directory is created if missing (a fresh install acquires the
        lock before the encrypted store itself exists). The descriptor is held
        open for the process lifetime so the OS frees the lock on exit/death.
        """
        if self._fd is not None:
            return  # already held by this process
        self._dir.mkdir(parents=True, exist_ok=True)
        # O_RDWR|O_CREAT (shared open) — a second process can open the same file;
        # only the OS lock below decides who wins.
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_exclusive_nonblocking(fd)
        except OSError as exc:
            os.close(fd)
            logger.warning("single-instance lock already held at %s", self.lock_path)
            raise AlreadyRunningError(self.lock_path) from exc
        self._fd = fd
        # Record our PID for operator diagnostics only — the lock decision never
        # reads it (the held OS lock is the source of truth, not this content).
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass  # diagnostics are best-effort; the lock itself is what matters
        logger.debug("single-instance lock acquired at %s (pid=%s)", self.lock_path, os.getpid())

    def release(self) -> None:
        """Release the lock and close the descriptor. Safe to call more than once.

        The file is intentionally left on disk (its presence is not the lock).
        The OS also releases the lock on process exit, so this is belt-and-
        suspenders for the clean-shutdown path.
        """
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        logger.debug("single-instance lock released at %s", self.lock_path)

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


if sys.platform == "win32":  # pragma: no cover - platform-specific branch
    import msvcrt

    def _lock_exclusive_nonblocking(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        # LK_NBLCK: non-blocking exclusive lock of 1 byte; raises OSError if held.
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:  # POSIX
    import fcntl

    def _lock_exclusive_nonblocking(fd: int) -> None:
        # LOCK_EX | LOCK_NB: exclusive, fail immediately (raises OSError) if held.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


__all__ = [
    "SingleInstanceLock",
    "AlreadyRunningError",
    "EXIT_ALREADY_RUNNING",
    "LOCK_FILENAME",
]
