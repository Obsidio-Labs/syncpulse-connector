"""Tests for the encrypted local store (agent/storage/encrypted_store.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent.storage.encrypted_store import (
    KEYFILE_FILENAME,
    EncryptedStore,
    StoreDecryptionError,
    StoreError,
    StoreKeyfileMissingError,
)


def _store(tmp_path: Path) -> EncryptedStore:
    return EncryptedStore(store_dir=tmp_path / "store")


def test_dict_round_trips_cleanly(tmp_path: Path) -> None:
    store = _store(tmp_path)
    value = {"google_ads": {"refresh_token": "abc", "customer_id": "123"}, "n": 7}
    store.write("credentials:advertiser_17", value)
    assert store.read("credentials:advertiser_17") == value


def test_bytes_round_trip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write("blob", b"\x00\x01rawbytes\xff")
    assert store.read("blob") == b"\x00\x01rawbytes\xff"


def test_read_missing_key_returns_none(tmp_path: Path) -> None:
    assert _store(tmp_path).read("nope") is None


def test_delete_removes_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write("k", {"a": 1})
    store.delete("k")
    assert store.read("k") is None
    # Deleting an absent key is a no-op, not an error.
    store.delete("k")


def test_keys_reverses_filename_encoding(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write("credentials:advertiser_17", {"a": 1})
    store.write("auth_slot:pm_4471_u0", {"b": 2})
    assert set(store.keys()) == {"credentials:advertiser_17", "auth_slot:pm_4471_u0"}


def test_data_is_encrypted_on_disk(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write("credentials:advertiser_17", {"refresh_token": "SUPERSECRET"})
    raw = (tmp_path / "store").glob("*.enc")
    blob = next(raw).read_bytes()
    assert b"SUPERSECRET" not in blob
    assert b"refresh_token" not in blob


def test_keyfile_is_generated_on_first_use(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write("k", {"a": 1})
    keyfile = tmp_path / "store" / KEYFILE_FILENAME
    assert keyfile.exists()
    assert len(keyfile.read_bytes()) == 32


def test_mismatched_keyfile_raises_clear_decryption_error(tmp_path: Path) -> None:
    _store(tmp_path).write("k", {"secret": 1})
    # Overwrite the keyfile with different material (the wrong-key / corruption case).
    (tmp_path / "store" / KEYFILE_FILENAME).write_bytes(os.urandom(32))
    wrong = _store(tmp_path)
    with pytest.raises(StoreDecryptionError) as exc:
        wrong.read("k")
    assert "keyfile mismatch or corrupted store" in str(exc.value)


def test_lost_keyfile_with_existing_data_fails_loudly(tmp_path: Path) -> None:
    """A missing keyfile while encrypted data exists must NOT silently start fresh."""
    store = _store(tmp_path)
    store.write("k", {"a": 1})
    (tmp_path / "store" / KEYFILE_FILENAME).unlink()
    with pytest.raises(StoreKeyfileMissingError):
        EncryptedStore(store_dir=tmp_path / "store")


def test_corrupt_keyfile_length_refused(tmp_path: Path) -> None:
    _store(tmp_path).write("k", {"a": 1})
    (tmp_path / "store" / KEYFILE_FILENAME).write_bytes(b"too short")
    with pytest.raises(StoreError):
        EncryptedStore(store_dir=tmp_path / "store")


def test_key_is_stable_across_instances(tmp_path: Path) -> None:
    s1 = _store(tmp_path)
    s1.write("k", {"a": 1})
    # A second instance reuses the on-disk keyfile + salt, so it derives the same key.
    s2 = _store(tmp_path)
    assert s2.read("k") == {"a": 1}


def test_interrupted_write_leaves_existing_value_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.write("k", {"v": "original"})

    # Simulate a crash during the atomic rename of the *replacement* write.
    def boom(src, dst):  # noqa: ANN001
        raise OSError("simulated crash during rename")

    monkeypatch.setattr("agent.storage.encrypted_store.os.replace", boom)
    with pytest.raises(OSError):
        store.write("k", {"v": "replacement"})

    monkeypatch.undo()
    # The original value survives — no partial/corrupt file replaced it.
    assert store.read("k") == {"v": "original"}
    # And no stray .tmp file is left behind.
    assert not list((tmp_path / "store").glob("*.tmp"))


def test_interrupted_first_write_leaves_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)

    def boom(src, dst):  # noqa: ANN001
        raise OSError("simulated crash during rename")

    monkeypatch.setattr("agent.storage.encrypted_store.os.replace", boom)
    with pytest.raises(OSError):
        store.write("fresh", {"v": 1})

    monkeypatch.undo()
    assert store.read("fresh") is None
    assert not list((tmp_path / "store").glob("*.tmp"))


def test_os_replace_is_used_for_atomicity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Guard that writes go through an atomic rename rather than an in-place write.
    store = _store(tmp_path)
    calls: list[tuple] = []
    real_replace = os.replace

    def spy(src, dst):  # noqa: ANN001
        calls.append((src, dst))
        real_replace(src, dst)

    monkeypatch.setattr("agent.storage.encrypted_store.os.replace", spy)
    store.write("k", {"a": 1})
    assert calls, "write must use os.replace for atomicity"


# --- durability: fsync ordering and crash injection --------------------------

import subprocess  # noqa: E402
import sys  # noqa: E402
import textwrap  # noqa: E402

import agent.storage.encrypted_store as es  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_write_fsyncs_tmp_before_replace_then_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def spy_fsync(fd):  # noqa: ANN001
        events.append("fsync")
        real_fsync(fd)

    def spy_replace(src, dst):  # noqa: ANN001
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(es.os, "fsync", spy_fsync)
    monkeypatch.setattr(es.os, "replace", spy_replace)
    monkeypatch.setattr(es, "_fsync_directory", lambda d: events.append(f"dirsync:{d.name}"))
    store.write("k", {"v": 1})
    assert events == ["fsync", "replace", "dirsync:store"]


def test_delete_fsyncs_the_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    store.write("k", {"v": 1})
    synced: list[Path] = []
    monkeypatch.setattr(es, "_fsync_directory", synced.append)
    store.delete("k")
    store.delete("k")  # already absent: nothing to sync
    assert synced == [tmp_path / "store"]


def test_keyfile_and_salt_creation_are_fsynced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(es.os, "fsync", lambda fd: (calls.append(fd), real_fsync(fd)))
    monkeypatch.setattr(es, "_fsync_directory", lambda d: None)
    EncryptedStore(store_dir=tmp_path / "fresh")
    assert len(calls) == 2  # .keyfile and .salt


def test_directory_fsync_on_posix_opens_syncs_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(es, "_FSYNC_DIRECTORIES", True)
    monkeypatch.setattr(es.os, "open", lambda path, flags: calls.append(("open", path, flags))
                        or 99)
    monkeypatch.setattr(es.os, "fsync", lambda fd: calls.append(("fsync", fd)))
    monkeypatch.setattr(es.os, "close", lambda fd: calls.append(("close", fd)))
    es._fsync_directory(tmp_path)
    assert calls == [("open", tmp_path, os.O_RDONLY), ("fsync", 99), ("close", 99)]


def test_directory_fsync_closes_the_fd_even_if_fsync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    monkeypatch.setattr(es, "_FSYNC_DIRECTORIES", True)
    monkeypatch.setattr(es.os, "open", lambda path, flags: 7)

    def failing_fsync(fd):  # noqa: ANN001
        raise OSError("EIO")

    monkeypatch.setattr(es.os, "fsync", failing_fsync)
    monkeypatch.setattr(es.os, "close", closed.append)
    with pytest.raises(OSError):
        es._fsync_directory(tmp_path)
    assert closed == [7]


def test_directory_fsync_is_skipped_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(es, "_FSYNC_DIRECTORIES", False)

    def no_open(*args):  # noqa: ANN002
        raise AssertionError("must not open a directory on Windows")

    monkeypatch.setattr(es.os, "open", no_open)
    es._fsync_directory(tmp_path)


def test_fsync_failure_before_rename_keeps_the_old_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.write("k", {"v": "original"})

    def failing_fsync(fd):  # noqa: ANN001
        raise OSError("disk error during fsync")

    monkeypatch.setattr(es.os, "fsync", failing_fsync)
    with pytest.raises(OSError):
        store.write("k", {"v": "replacement"})
    monkeypatch.undo()
    assert store.read("k") == {"v": "original"}
    assert not list((tmp_path / "store").glob("*.tmp"))


def test_crash_mid_write_of_the_tmp_file_keeps_the_old_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that dies halfway through the temp file never reaches the real key."""
    store = _store(tmp_path)
    store.write("k", {"v": "original"})
    real_open = open

    class _HalfWriter:
        def __init__(self, path, mode):  # noqa: ANN001
            self._fh = real_open(path, mode)

        def __enter__(self):
            return self

        def __exit__(self, *exc):  # noqa: ANN002
            self._fh.close()
            return False

        def write(self, data: bytes) -> int:
            self._fh.write(data[: len(data) // 2])
            raise OSError("simulated crash mid-write")

    monkeypatch.setattr(es, "open", _HalfWriter, raising=False)
    with pytest.raises(OSError):
        store.write("k", {"v": "replacement"})
    monkeypatch.undo()
    assert store.read("k") == {"v": "original"}
    assert not list((tmp_path / "store").glob("*.tmp"))


def _run_crashing_writer(store_dir: Path, crash_at: str) -> int:
    """Child process: write 'original', then die (os._exit) at ``crash_at`` while writing
    'replacement'. ``os._exit`` skips every cleanup handler, like a kill or power cut."""
    script = textwrap.dedent(
        f"""
        import os, sys
        import agent.storage.encrypted_store as es
        store = es.EncryptedStore(store_dir={str(store_dir)!r})
        store.write("k", {{"v": "original"}})
        real_replace, real_dirsync = os.replace, es._fsync_directory
        def die(*a, **k):
            os._exit(17)
        if {crash_at!r} == "before_replace":
            es.os.replace = die
        elif {crash_at!r} == "after_replace":
            es._fsync_directory = die
        store.write("k", {{"v": "replacement"}})
        sys.exit(0)
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=_REPO_ROOT, capture_output=True, timeout=60
    )
    return proc.returncode


def test_process_killed_before_rename_keeps_the_old_value(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    assert _run_crashing_writer(store_dir, "before_replace") == 17
    reopened = EncryptedStore(store_dir=store_dir)
    assert reopened.read("k") == {"v": "original"}
    assert reopened.keys() == ["k"]  # a leftover .tmp is never listed as a key
    reopened.write("k", {"v": "after-restart"})  # and never blocks the next write
    assert reopened.read("k") == {"v": "after-restart"}


def test_process_killed_after_rename_has_the_new_value(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    assert _run_crashing_writer(store_dir, "after_replace") == 17
    assert EncryptedStore(store_dir=store_dir).read("k") == {"v": "replacement"}
