"""UI authentication: admin password hashing + in-memory session management.

Two independent concerns live here:

1. **Admin password** for the local UI. Hashed with **scrypt** (memory-hard) via the
   already-bundled ``cryptography`` library — no new dependency, and stronger than
   bcrypt. The hash is stored as a **self-describing JSON record** (algorithm + scrypt
   cost parameters + salt + digest) so it stays verifiable years later regardless of
   what library defaults shift to.

   **Why a file and not the encrypted store.** An earlier design kept this hash "in the
   encrypted store under key ``ui:admin_password_hash``". The admin record is instead
   written to a **standalone file** (``<store_dir>/ui_admin.json``), keeping UI auth
   independent of store state. A one-way password hash needs no encryption
   (the hash *is* the protection), so this loses nothing security-wise. The file is
   chmod 600 (best-effort; a no-op on Windows but good hygiene in Linux containers).
   (Historically this also broke a bootstrap cycle with the now-removed store passphrase;
   the store now opens via an auto-generated keyfile, so there is no such cycle anymore.)

2. **Sessions.** Opaque high-entropy random session ids (``secrets.token_urlsafe``) held
   in memory, each with its creation time, last activity and its own CSRF token. There is
   no signing secret to manage: an unguessable random token in an HttpOnly/SameSite=Strict
   cookie gives equivalent protection for a single-operator tool. Sessions expire after a
   configurable idle timeout, and always 12 h after login; background polls
   don't count as activity. All are dropped on process restart (re-login after restart is
   fine), on a password change, and on "Sign out everywhere".
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

logger = logging.getLogger(__name__)

ADMIN_FILENAME = "ui_admin.json"
MIN_PASSWORD_LENGTH = 12

# scrypt cost parameters. n=2**15 (r=8, p=1) ≈ 32 MiB / a few tens of ms per hash —
# comfortable for an interactive login and well above bcrypt's work factor.
_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_LENGTH = 32

SESSION_COOKIE = "obsidio_ui_session"


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _now() -> datetime:
    return datetime.now(UTC)


def hash_password(password: str) -> dict:
    """Return a self-describing scrypt hash record for ``password``."""
    salt = os.urandom(16)
    kdf = Scrypt(salt=salt, length=_SCRYPT_LENGTH, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    digest = kdf.derive(password.encode("utf-8"))
    return {
        "algo": "scrypt",
        "n": _SCRYPT_N,
        "r": _SCRYPT_R,
        "p": _SCRYPT_P,
        "salt": _b64e(salt),
        "hash": _b64e(digest),
        "created_at": _now().isoformat(),
    }


def verify_password(password: str, record: dict) -> bool:
    """Constant-time verify ``password`` against a stored scrypt record."""
    try:
        if record.get("algo") != "scrypt":
            logger.warning("unknown admin password hash algo=%r", record.get("algo"))
            return False
        kdf = Scrypt(
            salt=_b64d(record["salt"]),
            length=len(_b64d(record["hash"])),
            n=int(record["n"]),
            r=int(record["r"]),
            p=int(record["p"]),
        )
        kdf.verify(password.encode("utf-8"), _b64d(record["hash"]))
        return True
    except InvalidKey:
        return False
    except (KeyError, ValueError, TypeError):
        logger.exception("malformed admin password record")
        return False


class AdminPassword:
    """Persistence for the single UI admin password hash (standalone JSON file)."""

    def __init__(self, store_dir: str | Path) -> None:
        self._path = Path(store_dir) / ADMIN_FILENAME

    @property
    def path(self) -> Path:
        return self._path

    def is_set(self) -> bool:
        return self._path.exists()

    def set_password(self, password: str) -> None:
        """Hash and persist ``password`` (atomic write + best-effort chmod 600)."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(
                f"admin password must be at least {MIN_PASSWORD_LENGTH} characters"
            )
        record = hash_password(password)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)
        # Lock down to owner-only where the OS honours it (Linux containers). Best-effort:
        # on Windows the POSIX bits are largely cosmetic, so a failure here is non-fatal.
        try:
            os.chmod(self._path, 0o600)
        except OSError:  # pragma: no cover - platform dependent
            logger.debug("could not chmod 600 %s (non-POSIX filesystem?)", self._path)

    def verify(self, password: str) -> bool:
        try:
            record = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return verify_password(password, record)


#: Every session ends this long after login, whatever the idle timeout says.
SESSION_ABSOLUTE_LIFETIME = timedelta(hours=12)


@dataclass
class _Session:
    created: datetime
    last_activity: datetime
    #: The per-session synchroniser CSRF token, sent with every POST.
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))


class SessionManager:
    """In-memory session store keyed by opaque random ids.

    A session ends after ``idle_timeout`` without activity, and in any case
    ``absolute_lifetime`` after it was created (12 h). Validating with ``touch=False``
    (the dashboard's background polls) never extends it. Each session carries its own
    random CSRF token."""

    def __init__(
        self,
        *,
        idle_timeout: timedelta,
        absolute_lifetime: timedelta = SESSION_ABSOLUTE_LIFETIME,
        time_source: Callable[[], datetime] | None = None,
    ) -> None:
        self._idle = idle_timeout
        self._absolute = absolute_lifetime
        self._now = time_source or _now
        self._sessions: dict[str, _Session] = {}

    def create(self) -> str:
        sid = secrets.token_urlsafe(32)
        now = self._now()
        self._sessions[sid] = _Session(created=now, last_activity=now)
        return sid

    def _live(self, sid: str | None) -> _Session | None:
        if not sid:
            return None
        session = self._sessions.get(sid)
        if session is None:
            return None
        now = self._now()
        if now - session.created > self._absolute or now - session.last_activity > self._idle:
            self._sessions.pop(sid, None)
            return None
        return session

    def validate(self, sid: str | None, *, touch: bool = True) -> bool:
        """Return True if ``sid`` is a live session. ``touch`` counts this request as
        activity (refreshing the idle timer, never the absolute lifetime)."""
        session = self._live(sid)
        if session is None:
            return False
        if touch:
            session.last_activity = self._now()
        return True

    def csrf_token(self, sid: str | None) -> str | None:
        """The CSRF token of a live session, else None."""
        session = self._live(sid)
        return session.csrf if session is not None else None

    def destroy(self, sid: str | None) -> None:
        if sid:
            self._sessions.pop(sid, None)

    def rotate_all(self) -> None:
        """Invalidate every active session (password change, 'Sign out everywhere')."""
        self._sessions.clear()

    def active_count(self) -> int:
        now = self._now()
        return sum(1 for s in self._sessions.values()
                   if now - s.created <= self._absolute and now - s.last_activity <= self._idle)


__all__ = [
    "AdminPassword",
    "SessionManager",
    "hash_password",
    "verify_password",
    "MIN_PASSWORD_LENGTH",
    "SESSION_COOKIE",
    "SESSION_ABSOLUTE_LIFETIME",
]
