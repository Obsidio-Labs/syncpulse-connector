"""Unit tests for the UI auth primitives (scrypt hashing + session management)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.ui.auth import (
    AdminPassword,
    SessionManager,
    hash_password,
    verify_password,
)


def test_hash_is_self_describing_and_verifies() -> None:
    record = hash_password("correct horse battery staple")
    assert record["algo"] == "scrypt"
    assert {"n", "r", "p", "salt", "hash"} <= set(record)
    assert verify_password("correct horse battery staple", record) is True
    assert verify_password("wrong password entirely", record) is False


def test_hash_is_salted_unique() -> None:
    a = hash_password("same-password-12345")
    b = hash_password("same-password-12345")
    assert a["salt"] != b["salt"]
    assert a["hash"] != b["hash"]
    assert verify_password("same-password-12345", a)
    assert verify_password("same-password-12345", b)


def test_admin_password_file_roundtrip(tmp_path: Path) -> None:
    admin = AdminPassword(tmp_path)
    assert admin.is_set() is False
    admin.set_password("a-strong-admin-pw")
    assert admin.is_set() is True
    assert admin.path.exists()
    assert admin.verify("a-strong-admin-pw") is True
    assert admin.verify("nope") is False


def test_admin_password_rejects_short(tmp_path: Path) -> None:
    admin = AdminPassword(tmp_path)
    try:
        admin.set_password("short")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError for short password")
    assert admin.is_set() is False


def test_session_lifecycle_and_idle_expiry() -> None:
    now = {"t": datetime(2026, 6, 17, 12, 0, tzinfo=UTC)}
    mgr = SessionManager(idle_timeout=timedelta(hours=2), time_source=lambda: now["t"])

    sid = mgr.create()
    assert mgr.validate(sid) is True
    assert mgr.validate(None) is False
    assert mgr.validate("not-a-real-session") is False

    # Within the idle window, activity refreshes last-seen.
    now["t"] += timedelta(hours=1, minutes=50)
    assert mgr.validate(sid) is True
    now["t"] += timedelta(hours=1, minutes=50)
    assert mgr.validate(sid) is True

    # Idle past the timeout → invalid and dropped.
    now["t"] += timedelta(hours=2, minutes=1)
    assert mgr.validate(sid) is False
    assert mgr.active_count() == 0


def test_session_absolute_lifetime_is_12h_even_when_active() -> None:
    """Activity never extends a session past 12 h after login."""
    now = {"t": datetime(2026, 6, 17, 12, 0, tzinfo=UTC)}
    mgr = SessionManager(idle_timeout=timedelta(hours=24), time_source=lambda: now["t"])
    sid = mgr.create()
    for _ in range(11):
        now["t"] += timedelta(hours=1)
        assert mgr.validate(sid) is True
    now["t"] += timedelta(minutes=59)
    assert mgr.validate(sid) is True  # 11 h 59 min
    now["t"] += timedelta(minutes=2)
    assert mgr.validate(sid) is False  # 12 h 01 min, though active a minute ago
    assert mgr.csrf_token(sid) is None


def test_poll_validation_does_not_extend_the_idle_timer() -> None:
    """The dashboard's 5-second polls (touch=False) never keep a session alive."""
    now = {"t": datetime(2026, 6, 17, 12, 0, tzinfo=UTC)}
    mgr = SessionManager(idle_timeout=timedelta(hours=1), time_source=lambda: now["t"])
    sid = mgr.create()
    for _ in range(11):  # 55 min of polling
        now["t"] += timedelta(minutes=5)
        assert mgr.validate(sid, touch=False) is True
    now["t"] += timedelta(minutes=6)
    assert mgr.validate(sid, touch=False) is False


def test_each_session_has_its_own_csrf_token() -> None:
    mgr = SessionManager(idle_timeout=timedelta(hours=1))
    a, b = mgr.create(), mgr.create()
    ta, tb = mgr.csrf_token(a), mgr.csrf_token(b)
    assert ta and tb and ta != tb and len(ta) >= 32
    assert mgr.csrf_token("nope") is None
    mgr.rotate_all()
    assert mgr.csrf_token(a) is None


def test_session_destroy_and_rotate() -> None:
    mgr = SessionManager(idle_timeout=timedelta(hours=24))
    a, b = mgr.create(), mgr.create()
    mgr.destroy(a)
    assert mgr.validate(a) is False
    assert mgr.validate(b) is True
    mgr.rotate_all()
    assert mgr.validate(b) is False
    assert mgr.active_count() == 0
