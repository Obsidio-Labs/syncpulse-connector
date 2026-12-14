"""Command-line integrity check of the activity log.

    python -m agent.activity verify [--store-dir DIR | --db PATH]
    python -m agent.activity verify-export FILE.jsonl|FILE.csv

``verify`` opens ``connector.db`` READ-ONLY (it is safe while the connector runs) and walks
the hash chain; ``verify-export`` checks an exported file row by row (each exported row
carries the ``prev_hash`` it was chained on). Exit status: 0 = intact, 1 = a broken row
(printed), 2 = could not check (missing file, not a connector database).
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

from agent.activity.chain import coerce_row, verify_db, verify_rows


class _ReadOnly:
    def __init__(self, path: Path) -> None:
        self._conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        self._conn.row_factory = sqlite3.Row

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self._conn.execute(sql, params).fetchall())

    def close(self) -> None:
        self._conn.close()


def _default_db(store_dir: str | None) -> Path:
    if store_dir is None:
        from agent.config import AgentSettings

        store_dir = AgentSettings().store_dir
    return Path(store_dir) / "connector.db"


def _verify(args: argparse.Namespace) -> int:
    path = Path(args.db) if args.db else _default_db(args.store_dir)
    if not path.exists():
        print(f"no database at {path}", file=sys.stderr)
        return 2
    db = _ReadOnly(path)
    try:
        result = verify_db(db)
    except sqlite3.Error as exc:
        print(f"could not read the activity log in {path}: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()
    print(f"{path}: {result.describe()}")
    return 0 if result.ok else 1


def _verify_export(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"no file at {path}", file=sys.stderr)
        return 2
    with path.open(encoding="utf-8", newline="") as fh:
        if path.suffix.lower() == ".csv":
            rows = [coerce_row(r) for r in csv.DictReader(fh)]
        else:
            rows = [json.loads(line) for line in fh if line.strip()]
    result = verify_rows(rows, use_row_prev=True)
    print(f"{path}: {result.describe()}")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.activity")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify", help="walk the hash chain of connector.db (read-only)")
    v.add_argument("--store-dir", help="the connector's store directory (OBSIDIO_STORE_DIR)")
    v.add_argument("--db", help="path to connector.db (overrides --store-dir)")
    e = sub.add_parser("verify-export", help="check an exported .jsonl or .csv file")
    e.add_argument("file")
    args = parser.parse_args(argv)
    return _verify(args) if args.command == "verify" else _verify_export(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
