"""The activity log's hash chain: tamper evidence for ``connector.db``'s ``activity`` table.

Every row stores ``hash = sha256(prev_hash + canonical(row))``, where ``prev_hash`` is the
stored hash of the row before it (64 zeros for the first row) and ``canonical(row)`` is the
JSON array of the row's columns in :data:`CHAINED_COLUMNS` order (``id`` included, ``hash``
excluded), compact, UTF-8, with ``None`` as ``null``.

:func:`verify_rows` recomputes each row from the **stored** hash of its predecessor, so an
edited row fails at exactly that row and the rows after it still verify; a removed row shows
as an id gap (and a hash mismatch) at the row after it; an inserted row breaks the chain at
the insertion. What the chain cannot show on its own is the removal of the newest rows (the
tail): the UI and the export show the chain head (last id + hash) so an operator can note it
somewhere else. It is tamper *evidence*, not protection: whoever can write the file can also
rebuild the whole chain, and the encrypted store's keyfile sits next to it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: The chained columns, in canonical order. Never reorder or rename: that would change the
#: hash of every stored row. A future column is appended to the END of this tuple and to the
#: table by a new migration.
CHAINED_COLUMNS: tuple[str, ...] = (
    "id", "ts", "kind", "event", "actor", "actor_label", "campaign_ref", "window_id",
    "platform", "account", "entity", "event_id", "http_method", "http_host", "http_path",
    "http_status", "duration_ms", "mutating", "code", "dry_run", "result", "summary", "detail",
)
#: Integer columns (CSV round-trips them as text; :func:`coerce_row` restores the type).
INT_COLUMNS = frozenset({"id", "event_id", "http_status", "duration_ms", "mutating", "dry_run"})

GENESIS = "0" * 64


def canonical(row: Mapping[str, Any]) -> str:
    return json.dumps([row.get(c) for c in CHAINED_COLUMNS], ensure_ascii=False,
                      separators=(",", ":"))


def row_hash(prev_hash: str, row: Mapping[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical(row)).encode("utf-8")).hexdigest()


def coerce_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row read back from CSV (all text, '' for NULL) with the database's types."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if value == "" or value is None:
            out[key] = None
        elif key in INT_COLUMNS:
            out[key] = int(value)
        else:
            out[key] = value
    return out


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    rows: int  # rows checked
    head_id: int | None  # the last row checked
    head_hash: str | None
    first_bad_id: int | None = None
    reason: str = ""
    #: Export rows whose IP / e-mail addresses were blanked: linked, not re-hashed.
    omitted: int = 0

    def describe(self) -> str:
        if self.rows == 0:
            return "The activity log is empty: nothing to verify."
        if self.ok:
            note = (f" {self.omitted} of them had IP or e-mail addresses omitted, so only "
                    "their place in the chain was checked, not their content."
                    if self.omitted else "")
            return (f"Integrity verified: {self.rows} row(s), the chain is unbroken. Head: row "
                    f"{self.head_id}, hash {self.head_hash}.{note}")
        return (f"Integrity check FAILED at row {self.first_bad_id}: {self.reason} "
                f"({self.rows} row(s) checked before stopping).")


def verify_rows(rows: Iterable[Mapping[str, Any]], *, prev_hash: str = GENESIS,
                prev_id: int = 0, use_row_prev: bool = False) -> VerifyResult:
    """Walk rows in id order; stop at the first one that does not verify.

    ``use_row_prev`` is for an export, where each row carries the ``prev_hash`` it was
    chained on (a filtered export is not contiguous): then each row is checked on its own
    ``prev_hash``, and consecutive ids must also link (``prev_hash`` = the hash before). A
    row whose ``omitted`` column is set (an "omit IP addresses and emails" export) no
    longer matches its hash by design: its links are checked, its content is not."""
    checked = 0
    omitted = 0
    head_id: int | None = None
    head_hash: str | None = None
    expect_prev = prev_hash
    last_id = prev_id
    for row in rows:
        rid = int(row["id"])
        stored = row.get("hash")
        base = expect_prev
        if use_row_prev:
            base = row.get("prev_hash") or ""
            if last_id and rid == last_id + 1 and base != expect_prev:
                return VerifyResult(False, checked, head_id, head_hash, rid,
                                    "its prev_hash does not match the hash of row "
                                    f"{last_id}")
        elif rid != last_id + 1:
            return VerifyResult(False, checked, head_id, head_hash, rid,
                                f"row ids jump from {last_id} to {rid}: "
                                f"{rid - last_id - 1} row(s) are missing")
        if rid <= last_id:
            return VerifyResult(False, checked, head_id, head_hash, rid,
                                f"rows out of order (id {rid} after {last_id})")
        if use_row_prev and row.get("omitted"):
            omitted += 1
        elif row_hash(base, row) != stored:
            return VerifyResult(False, checked, head_id, head_hash, rid,
                                "its content does not match its stored hash (the row was "
                                "changed, or a row before it was removed or inserted)")
        checked += 1
        head_id, head_hash = rid, stored
        expect_prev = stored
        last_id = rid
    return VerifyResult(True, checked, head_id, head_hash, omitted=omitted)


def verify_db(db: Any, *, chunk: int = 5000) -> VerifyResult:
    """Verify the whole ``activity`` table of an open :class:`agent.db.Database` (or any
    object with ``query(sql, params)``), in id order, ``chunk`` rows per read."""
    cols = ", ".join((*CHAINED_COLUMNS, "hash"))

    def rows() -> Iterable[Mapping[str, Any]]:
        after = 0
        while True:
            batch = db.query(f"SELECT {cols} FROM activity WHERE id > ? ORDER BY id LIMIT ?",
                             (after, chunk))
            if not batch:
                return
            for r in batch:
                yield dict(r)
            after = batch[-1]["id"]

    return verify_rows(rows())


__all__ = [
    "CHAINED_COLUMNS",
    "GENESIS",
    "INT_COLUMNS",
    "VerifyResult",
    "canonical",
    "coerce_row",
    "row_hash",
    "verify_db",
    "verify_rows",
]
