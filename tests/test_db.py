"""Local engine database (agent/db): durability, crash injection, migrations, invariants.

The crash tests run a child process that dies with ``os._exit`` (no cleanup, no checkpoint,
no close), which is what a kill or power cut looks like to SQLite. The parent then reopens
the file and checks that exactly the committed state survived.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import agent.db.database as dbmod
from agent.db import DB_FILENAME, LATEST_VERSION, Database, DatabaseError, DatabaseVersionError
from agent.db.database import META_FEED_CURSOR, _split_sql
from agent.db.schema import MIGRATIONS, TABLES

_REPO_ROOT = Path(__file__).resolve().parents[1]
TS = "2026-11-17T10:00:00.000Z"
TS_END = "2026-11-17T10:10:00.000Z"
CREF = "5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30"
CREF2 = "6e1d3b8f-2c4a-4d9f-8b7e-3a5c8f2d0b41"
SREF = "0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59"
WID = "c3a1e6f2-8b4d-4e7a-9c2f-1d5b8a6e3f07"


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / DB_FILENAME)
    yield database
    database.close()


def _binding(conn, campaign_ref=CREF, platform="google_ads", account="4440001111",
             slot="a1b2c3d4e5f6") -> int:
    cur = conn.execute(
        "INSERT INTO mapping_bindings (campaign_ref, platform, auth_slot_id, account_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (campaign_ref, platform, slot, account, TS, TS),
    )
    return cur.lastrowid


def _entity(conn, binding_id, entity_id="44400000101", role="triggered",
            platform="google_ads", account="4440001111") -> None:
    conn.execute(
        "INSERT INTO mapping_entities (binding_id, platform, account_id, entity_id, role, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (binding_id, platform, account, entity_id, role, TS),
    )


def _window(conn, window_id=WID, ends_at=TS_END, state="open", closed_at=None) -> None:
    conn.execute(
        "INSERT INTO windows (window_id, campaign_ref, spot_ref, channel, detected_at, "
        "last_detected_at, ends_at, ends_at_raw, state, opened_event_id, last_event_id, "
        "created_at, closed_at) VALUES (?, ?, ?, 'Pro TV', ?, ?, ?, ?, ?, 10453, 10453, ?, ?)",
        (window_id, CREF, SREF, TS, TS, ends_at, ends_at, state, TS, closed_at),
    )


def _frame(conn, event_id, type_="window_open") -> None:
    conn.execute(
        "INSERT INTO feed_frames (event_id, type, payload, received_at) VALUES (?, ?, ?, ?)",
        (event_id, type_, "{}", TS),
    )


# --- open, pragmas, migrations ------------------------------------------------------------


def test_durability_pragmas_and_schema(db: Database) -> None:
    assert db.pragma("journal_mode") == "wal"
    assert db.pragma("synchronous") == 2  # FULL
    assert db.pragma("foreign_keys") == 1
    assert db.schema_version() == LATEST_VERSION == 8
    names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(TABLES) <= names


def test_open_in_store_uses_connector_db(tmp_path: Path) -> None:
    with Database.open_in_store(tmp_path / "store") as database:
        assert database.path == tmp_path / "store" / "connector.db"
        assert database.path.exists()


def test_reopen_keeps_data_and_does_not_remigrate(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    with Database(path) as first, first.transaction() as conn:
        first.set_meta(conn, META_FEED_CURSOR, 10452)
    with Database(path) as second:
        assert second.schema_version() == LATEST_VERSION
        assert second.get_meta(META_FEED_CURSOR) == "10452"
        # pragmas are per connection: re-applied on every open
        assert second.pragma("synchronous") == 2 and second.pragma("foreign_keys") == 1


def test_newer_schema_is_refused_and_left_untouched(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    Database(path).close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(DatabaseVersionError):
        Database(path)
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 99
    raw.close()


def test_failed_migration_rolls_back_completely(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    Database(path).close()
    broken = "CREATE TABLE half_done (x INTEGER);\nNOT VALID SQL;\n"
    bad = (*MIGRATIONS, (LATEST_VERSION + 1, broken))
    with pytest.raises(sqlite3.OperationalError):
        Database(path, migrations=bad)
    with Database(path) as database:
        assert database.schema_version() == LATEST_VERSION
        tables = {r["name"] for r in database.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "half_done" not in tables


def test_migrations_must_be_consecutive(tmp_path: Path) -> None:
    with pytest.raises(DatabaseError):
        Database(tmp_path / DB_FILENAME, migrations=((1, MIGRATIONS[0][1]), (3, "SELECT 1;")))


def test_split_sql_keeps_trigger_bodies_whole() -> None:
    statements = _split_sql(MIGRATIONS[0][1])
    triggers = [s for s in statements if s.startswith("CREATE TRIGGER")]
    assert len(triggers) == 4
    assert all(s.rstrip().endswith("END;") for s in triggers)
    with pytest.raises(DatabaseError):
        _split_sql("CREATE TABLE x (a INTEGER)")  # no terminating ';'


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_db_file_is_owner_only_on_posix(tmp_path: Path) -> None:  # pragma: no cover - posix
    path = tmp_path / DB_FILENAME
    Database(path).close()
    assert (path.stat().st_mode & 0o777) == 0o600


# --- transactions ---------------------------------------------------------------------------


def test_transaction_is_all_or_nothing(db: Database) -> None:
    """Frame + window + cursor are written together or not at all (§7.1, §8.1)."""
    with pytest.raises(RuntimeError), db.transaction() as conn:
        _frame(conn, 10453)
        _window(conn)
        db.set_meta(conn, META_FEED_CURSOR, 10453)
        raise RuntimeError("crash before commit")
    assert db.query("SELECT COUNT(*) AS n FROM feed_frames")[0]["n"] == 0
    assert db.query("SELECT COUNT(*) AS n FROM windows")[0]["n"] == 0
    assert db.get_meta(META_FEED_CURSOR) is None


def test_constraint_failure_rolls_back_the_whole_transaction(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _frame(conn, 1)
        _frame(conn, 1)  # duplicate event_id (dedupe key)
    assert db.query("SELECT COUNT(*) AS n FROM feed_frames")[0]["n"] == 0


def test_nested_transaction_and_meta_outside_transaction_are_refused(db: Database) -> None:
    with db.transaction(), pytest.raises(DatabaseError), db.transaction():
        pass
    with pytest.raises(DatabaseError):
        db.set_meta(db._conn, META_FEED_CURSOR, 1)


def test_single_writer_serialises_threads(db: Database) -> None:
    spans: list[tuple[float, float]] = []

    def writer(event_id: int) -> None:
        with db.transaction() as conn:
            start = time.monotonic()
            _frame(conn, event_id)
            time.sleep(0.05)
            spans.append((start, time.monotonic()))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    spans.sort()
    assert all(a_end <= b_start for (_, a_end), (b_start, _) in zip(spans, spans[1:]))
    assert db.query("SELECT COUNT(*) AS n FROM feed_frames")[0]["n"] == 4


def test_second_connection_cannot_write_while_the_first_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / DB_FILENAME
    first = Database(path)
    monkeypatch.setattr(dbmod, "BUSY_TIMEOUT_MS", 100)
    second = Database(path)
    try:
        with first.transaction() as conn:
            _frame(conn, 1)
            with pytest.raises(sqlite3.OperationalError, match="locked"), second.transaction():
                pass
        assert second.query("SELECT COUNT(*) AS n FROM feed_frames")[0]["n"] == 1
    finally:
        first.close()
        second.close()


# --- crash injection (child process killed with os._exit) -----------------------------------


def _run_child(path: Path, body: str) -> int:
    script = textwrap.dedent(
        f"""
        import os
        from agent.db import Database
        db = Database({str(path)!r})
        def frame(conn, eid):
            conn.execute(
                "INSERT INTO feed_frames (event_id, type, payload, received_at) "
                "VALUES (?, 'window_open', '{{}}', '2026-11-17T10:00:00.000Z')", (eid,))
        """
    ) + textwrap.dedent(body)
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=_REPO_ROOT, capture_output=True, timeout=60
    )
    assert proc.returncode == 17, proc.stderr.decode(errors="replace")
    return proc.returncode


def test_killed_mid_transaction_keeps_only_the_committed_state(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    _run_child(path, """
        with db.transaction() as conn:
            frame(conn, 100)
            db.set_meta(conn, "feed_cursor", 100)
        conn = db._conn
        conn.execute("BEGIN IMMEDIATE")
        frame(conn, 101)
        conn.execute("UPDATE meta SET value = '101' WHERE key = 'feed_cursor'")
        os._exit(17)
    """)
    with Database(path) as database:
        ids = [r["event_id"] for r in database.query("SELECT event_id FROM feed_frames")]
        assert ids == [100]
        assert database.get_meta(META_FEED_CURSOR) == "100"


def test_killed_right_after_commit_keeps_the_commit(tmp_path: Path) -> None:
    """No close and no checkpoint: the commit lives only in the WAL, and must survive."""
    path = tmp_path / DB_FILENAME
    _run_child(path, """
        with db.transaction() as conn:
            frame(conn, 200)
            db.set_meta(conn, "feed_cursor", 200)
        os._exit(17)
    """)
    assert Path(str(path) + "-wal").exists()
    with Database(path) as database:
        assert [r["event_id"] for r in database.query("SELECT event_id FROM feed_frames")] == [200]
        assert database.get_meta(META_FEED_CURSOR) == "200"


def test_killed_mid_migration_leaves_the_previous_version(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    _run_child(path, """
        conn = db._conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE v2_table (x INTEGER)")
        conn.execute("PRAGMA user_version = 99")
        os._exit(17)
    """)
    with Database(path) as database:
        assert database.schema_version() == LATEST_VERSION
        tables = {r["name"] for r in database.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "v2_table" not in tables


# --- schema invariants (§7.1, §8.1) ----------------------------------------


def test_one_binding_per_campaign_and_platform(db: Database) -> None:
    with db.transaction() as conn:
        _binding(conn)
        _binding(conn, platform="meta", account="101000000000001")  # other platform: fine
        _binding(conn, campaign_ref=CREF2)  # other campaign: fine
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _binding(conn, account="1111111111")


def test_entity_never_in_both_roles_anywhere(db: Database) -> None:
    with db.transaction() as conn:
        b1 = _binding(conn)
        b2 = _binding(conn, campaign_ref=CREF2)
        _entity(conn, b1, role="triggered")
        _entity(conn, b2, role="triggered")  # same role across campaigns: allowed
    with pytest.raises(sqlite3.IntegrityError, match="other role"), db.transaction() as conn:
        b3 = _binding(conn, campaign_ref="7f2e4c9a-3d5b-4e0a-9c8f-4b6d9e3a1c52")
        _entity(conn, b3, role="untriggered")


def test_same_entity_id_in_another_account_is_a_different_entity(db: Database) -> None:
    with db.transaction() as conn:
        b1 = _binding(conn)
        b2 = _binding(conn, campaign_ref=CREF2, account="5555555555")
        _entity(conn, b1, role="triggered")
        _entity(conn, b2, role="untriggered", account="5555555555")


def test_duplicate_entity_in_one_binding_is_refused(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        b = _binding(conn)
        _entity(conn, b, role="triggered")
        _entity(conn, b, role="triggered")


def test_entity_must_match_its_binding_platform_and_account(db: Database) -> None:
    with db.transaction() as conn:
        b = _binding(conn)
    for kwargs in ({"account": "9999999999"}, {"platform": "meta"}):
        with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
            _entity(conn, b, **kwargs)


def test_binding_account_and_entity_role_are_immutable(db: Database) -> None:
    with db.transaction() as conn:
        b = _binding(conn)
        _entity(conn, b)
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute("UPDATE mapping_bindings SET account_id = '1' WHERE id = ?", (b,))
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute("UPDATE mapping_entities SET role = 'untriggered'")
    with db.transaction() as conn:  # the auth slot and names may change
        conn.execute("UPDATE mapping_bindings SET auth_slot_id = 'ffffffffffff' WHERE id = ?",
                     (b,))
        conn.execute("UPDATE mapping_entities SET entity_name = 'Brand X — Search'")


def test_removing_a_binding_cascades_to_its_entities(db: Database) -> None:
    with db.transaction() as conn:
        b = _binding(conn)
        _entity(conn, b)
    with db.transaction() as conn:
        conn.execute("DELETE FROM mapping_bindings WHERE id = ?", (b,))
    assert db.query("SELECT COUNT(*) AS n FROM mapping_entities")[0]["n"] == 0


def test_bad_platform_role_and_empty_ids_are_refused(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _binding(conn, platform="gam")
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _binding(conn, account="")
    with db.transaction() as conn:
        b = _binding(conn)
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _entity(conn, b, role="desired_state")
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _entity(conn, b, entity_id="")


def test_window_entities_need_their_window_and_cascade(db: Database) -> None:
    insert = (
        "INSERT INTO window_entities (window_id, platform, auth_slot_id, account_id, "
        "entity_id, role) VALUES (?, 'google_ads', 's', '4440001111', '44400000101', "
        "'triggered')"
    )
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute(insert, (WID,))  # no such window
    with db.transaction() as conn:
        _window(conn)
        conn.execute(insert, (WID,))
    with db.transaction() as conn:
        conn.execute("DELETE FROM windows WHERE window_id = ?", (WID,))
    assert db.query("SELECT COUNT(*) AS n FROM window_entities")[0]["n"] == 0


def test_window_checks(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _window(conn, ends_at=TS)  # ends_at must be after detected_at
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _window(conn, state="closed")  # closed needs closed_at
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        _window(conn, state="stopped")  # no other states
    with db.transaction() as conn:
        _window(conn, state="closed", closed_at=TS_END)


def test_feed_frame_checks(db: Database) -> None:
    for event_id, type_ in ((0, "event"), (-1, "event"), (5, "heartbeat"), (6, "state_change")):
        with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
            _frame(conn, event_id, type_)
    with db.transaction() as conn:
        for i, type_ in enumerate(("event", "window_open", "window_extend"), start=1):
            _frame(conn, i, type_)


def test_entity_state_attempts_never_negative(db: Database) -> None:
    sql = (
        "INSERT INTO entity_state (platform, account_id, entity_id, auth_slot_id, desired, "
        "attempts, updated_at) VALUES ('meta', '101000000000001', '120299990000000600', 's', "
        "?, ?, ?)"
    )
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute(sql, ("enabled", -1, TS))
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
        conn.execute(sql, ("activate", 0, TS))
    with db.transaction() as conn:
        conn.execute(sql, ("paused", 0, TS))


def test_v1_database_upgrades_to_v2_keeping_its_rows(tmp_path: Path) -> None:
    """Migration 2 adds window_entities.result/result_at, entity_state.role and
    last_attempt_at. A file written at schema version 1 upgrades in place with its data intact."""
    path = tmp_path / DB_FILENAME
    with Database(path, migrations=MIGRATIONS[:1]) as old:
        assert old.schema_version() == 1
        with old.transaction() as conn:
            _window(conn)
            conn.execute(
                "INSERT INTO window_entities (window_id, platform, auth_slot_id, account_id, "
                "entity_id, role) VALUES (?, 'google_ads', 's', '1', 'e', 'triggered')", (WID,))
            old.set_meta(conn, META_FEED_CURSOR, 7)
    with Database(path, migrations=MIGRATIONS[:2]) as v2:
        assert v2.schema_version() == 2
        row = v2.query("SELECT entity_id, role, result FROM window_entities")[0]
        assert (row["entity_id"], row["role"], row["result"]) == ("e", "triggered", None)
        assert v2.get_meta(META_FEED_CURSOR) == "7"
        cols = {r["name"] for r in v2.query("PRAGMA table_info(entity_state)")}
        assert {"role", "last_attempt_at"} <= cols
        with pytest.raises(sqlite3.IntegrityError), v2.transaction() as conn:
            conn.execute("UPDATE window_entities SET result = 'bogus'")
