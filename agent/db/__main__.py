"""Read-only checks for the install scripts.

    python -m agent.db open-windows [--store-dir DIR | --db PATH]
    python -m agent.db mode [--store-dir DIR | --db PATH]

Opens ``connector.db`` READ-ONLY (safe while the connector runs) and prints three lines:

    open_windows=<n>          windows still in state 'open' (an expired one not yet closed counts)
    next_ends_at=<UTC>|-      the earliest ends_at among them
    restores_pending=<n>      entities whose last restore failed and is being retried

``deploy/gcp/update.sh`` and ``uninstall.sh`` run it over the IAP tunnel and never stop the VM
while ``open_windows`` is above 0 (unless ``--force``): never stop the connector while a window is
open.
Exit status: 0 = printed, 2 = could not read (missing file, not a connector database).

``mode`` prints the DRY_RUN mode, used by ``deploy/gcp/mode.sh`` and ``status.sh``:

    dry_run_configured=true|false   what this process's environment sets (OBSIDIO_DRY_RUN),
                                    i.e. what the connector in the same container runs with
    dry_run_recorded=true|false|-   the mode of the last runtime start (meta dry_run_last)
    recorded_at=<UTC>|-             since when (the start that recorded it)

A missing ``connector.db`` is not an error for ``mode`` (setup not finished): ``-`` is printed.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path


def _default_db(store_dir: str | None) -> Path:
    if store_dir is None:
        from agent.config import AgentSettings

        store_dir = AgentSettings().store_dir
    return Path(store_dir) / "connector.db"


def open_windows_report(path: Path) -> dict[str, object]:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        count, next_end = conn.execute(
            "SELECT COUNT(*), MIN(ends_at) FROM windows WHERE state = 'open'"
        ).fetchone()
        (pending,) = conn.execute(
            "SELECT COUNT(*) FROM entity_state WHERE last_result = 'failed' "
            "AND role IS NOT NULL "
            "AND desired = CASE role WHEN 'triggered' THEN 'paused' ELSE 'enabled' END"
        ).fetchone()
    finally:
        conn.close()
    return {"open_windows": count, "next_ends_at": next_end or "-", "restores_pending": pending}


def _open_windows(args: argparse.Namespace) -> int:
    path = Path(args.db) if args.db else _default_db(args.store_dir)
    if not path.exists():
        print(f"no database at {path}", file=sys.stderr)
        return 2
    try:
        report = open_windows_report(path)
    except sqlite3.Error as exc:
        print(f"could not read windows from {path}: {exc}", file=sys.stderr)
        return 2
    for key, value in report.items():
        print(f"{key}={value}")
    return 0


def mode_report(path: Path | None, dry_run: bool) -> dict[str, str]:
    recorded, since = "-", "-"
    if path is not None and path.exists():
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            rows = dict(conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('dry_run_last', 'dry_run_since')"
            ).fetchall())
        finally:
            conn.close()
        if rows.get("dry_run_last") in ("true", "false"):
            recorded = rows["dry_run_last"]
            since = rows.get("dry_run_since") or "-"
    return {"dry_run_configured": "true" if dry_run else "false",
            "dry_run_recorded": recorded, "recorded_at": since}


def _mode(args: argparse.Namespace) -> int:
    from agent.config import AgentSettings

    settings = AgentSettings()
    path = Path(args.db) if args.db else Path(args.store_dir or settings.store_dir) / (
        "connector.db")
    try:
        report = mode_report(path, settings.dry_run)
    except sqlite3.Error as exc:
        print(f"could not read the mode from {path}: {exc}", file=sys.stderr)
        return 2
    for key, value in report.items():
        print(f"{key}={value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent.db")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("open-windows", help="print open windows (read-only)")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--store-dir")
    where.add_argument("--db")
    p.set_defaults(func=_open_windows)
    m = sub.add_parser("mode", help="print the DRY_RUN mode (read-only)")
    where = m.add_mutually_exclusive_group()
    where.add_argument("--store-dir")
    where.add_argument("--db")
    m.set_defaults(func=_mode)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
