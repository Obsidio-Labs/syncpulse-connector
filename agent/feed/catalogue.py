"""The campaign catalogue on the agent side (§5.1, §8.6). Display only.

- Every ``catalogue`` frame (WS) and ``GET /v3/catalogue`` body (REST) is a **full snapshot**:
  :meth:`CatalogueStore.replace` makes the stored copy equal to it, in one transaction.
- A ``campaign_ref`` missing from the newest snapshot keeps its row with ``registered = 0``
  ("no longer registered"). Its local mapping is untouched, its open windows still end at
  ``ends_at``, and no new windows will arrive (§8.6).
- The catalogue never changes platform state and never touches the mapping tables (§10 items
  3 and 7). Catalogue content is not configuration: channels and flight dates are shown, not
  applied.

An identical re-send (same version and content, e.g. every REST poll) writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agent.db.database import META_CATALOGUE_HASH, META_CATALOGUE_VERSION
from agent.engine.clock import Clock, ts

if TYPE_CHECKING:
    from agent.db import Database
    from agent.feed.frames import Catalogue

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CatalogueChange:
    version: int
    unchanged: bool = False
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)  # flagged "no longer registered"
    reregistered: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)


def _content_hash(cat: Catalogue) -> str:
    body = cat.to_record()
    body.pop("generated_at", None)  # a rebuild with the same content is the same catalogue
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


class CatalogueStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    def version(self) -> int | None:
        raw = self._db.get_meta(META_CATALOGUE_VERSION)
        return int(raw) if raw else None

    def replace(self, cat: Catalogue) -> CatalogueChange:
        """Make the stored catalogue equal to ``cat`` (full-snapshot replace)."""
        digest = _content_hash(cat)
        now_s = ts(self._clock.now())
        stored_version = self.version()
        if stored_version == cat.catalogue_version and (
            self._db.get_meta(META_CATALOGUE_HASH) == digest
        ):
            return CatalogueChange(cat.catalogue_version, unchanged=True)
        if stored_version is not None and cat.catalogue_version < stored_version:
            # The snapshot is still authoritative (e.g. the feed restored its database);
            # replace anyway, but say so.
            logger.warning(
                "catalogue version went back from %d to %d; replacing with the feed's snapshot",
                stored_version, cat.catalogue_version,
            )

        added: list[str] = []
        reregistered: list[str] = []
        updated: list[str] = []
        with self._db.transaction() as conn:
            existing = {
                r["campaign_ref"]: r for r in conn.execute("SELECT * FROM catalogue").fetchall()
            }
            incoming = set()
            for c in cat.campaigns:
                incoming.add(c.campaign_ref)
                values = (
                    c.campaign_name, c.advertiser_name,
                    json.dumps(list(c.channels)),
                    c.flight_start.isoformat() if c.flight_start else None,
                    c.flight_end.isoformat() if c.flight_end else None,
                    json.dumps([{"spot_ref": a.spot_ref, "ad_name": a.ad_name} for a in c.ads]),
                    cat.catalogue_version,
                )
                old = existing.get(c.campaign_ref)
                if old is None:
                    added.append(c.campaign_ref)
                    conn.execute(
                        "INSERT INTO catalogue (campaign_name, advertiser_name, channels_json, "
                        "flight_start, flight_end, ads_json, catalogue_version, campaign_ref, "
                        "registered, first_seen_at, last_seen_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                        (*values, c.campaign_ref, now_s, now_s),
                    )
                    continue
                if not old["registered"]:
                    reregistered.append(c.campaign_ref)
                elif (old["campaign_name"], old["advertiser_name"], old["channels_json"],
                      old["flight_start"], old["flight_end"], old["ads_json"]) != values[:6]:
                    updated.append(c.campaign_ref)
                conn.execute(
                    "UPDATE catalogue SET campaign_name = ?, advertiser_name = ?, "
                    "channels_json = ?, flight_start = ?, flight_end = ?, ads_json = ?, "
                    "catalogue_version = ?, registered = 1, last_seen_at = ? "
                    "WHERE campaign_ref = ?",
                    (*values, now_s, c.campaign_ref),
                )
            removed = sorted(
                ref for ref, row in existing.items() if ref not in incoming and row["registered"]
            )
            if removed:
                marks = ",".join("?" for _ in removed)
                conn.execute(
                    f"UPDATE catalogue SET registered = 0 WHERE campaign_ref IN ({marks})",
                    tuple(removed),
                )
            self._db.set_meta(conn, META_CATALOGUE_VERSION, cat.catalogue_version)
            self._db.set_meta(conn, META_CATALOGUE_HASH, digest)

        change = CatalogueChange(
            cat.catalogue_version, added=sorted(added), removed=removed,
            reregistered=sorted(reregistered), updated=sorted(updated),
        )
        logger.info(
            "catalogue v%d: %d campaign(s); %d added, %d updated, %d re-registered, "
            "%d no longer registered", cat.catalogue_version, len(cat.campaigns), len(added),
            len(updated), len(reregistered), len(removed),
        )
        mapped = _mapped_refs(self._db)
        for ref in removed:
            if ref in mapped:
                logger.warning(
                    "mapped campaign %s is no longer registered in the feed catalogue; its "
                    "mapping is kept and open windows still end on time", ref,
                )
        return change

    def campaigns(self) -> list[dict[str, Any]]:
        """The stored catalogue for display, registered first, with the mapping flag."""
        mapped = _mapped_refs(self._db)
        out = []
        for r in self._db.query(
            "SELECT * FROM catalogue ORDER BY registered DESC, advertiser_name, campaign_name"
        ):
            out.append({
                "campaign_ref": r["campaign_ref"],
                "campaign_name": r["campaign_name"],
                "advertiser_name": r["advertiser_name"],
                "channels": json.loads(r["channels_json"]),
                "flight_start": r["flight_start"],
                "flight_end": r["flight_end"],
                "ads": json.loads(r["ads_json"]),
                "catalogue_version": r["catalogue_version"],
                "registered": bool(r["registered"]),
                "mapped": r["campaign_ref"] in mapped,
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
            })
        return out


def _mapped_refs(db: Database) -> set[str]:
    rows = db.query("SELECT DISTINCT campaign_ref FROM mapping_bindings")
    return {r["campaign_ref"] for r in rows}


def unregistered_mapped_campaigns(db: Database) -> list[str]:
    """Mapped campaign_refs flagged "no longer registered" (§8.6): removed from the latest
    catalogue. A ref that was never in any catalogue is not flagged: before the first
    catalogue arrives every ref would otherwise look unregistered."""
    return [
        r["campaign_ref"]
        for r in db.query(
            "SELECT DISTINCT b.campaign_ref FROM mapping_bindings b "
            "JOIN catalogue c ON c.campaign_ref = b.campaign_ref "
            "WHERE c.registered = 0 ORDER BY b.campaign_ref"
        )
    ]


__all__ = ["CatalogueStore", "CatalogueChange", "unregistered_mapped_campaigns"]
