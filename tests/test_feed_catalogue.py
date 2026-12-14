"""Catalogue store: full-snapshot replace, "no longer registered", display only."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from agent.db.database import META_CATALOGUE_VERSION
from agent.feed.catalogue import CatalogueStore, unregistered_mapped_campaigns
from agent.feed.frames import format_utc, parse_catalogue_body
from tests.engine_support import T0, Engine
from tests.fake_feed import CREF, CREF_2, campaign

CREF_3 = "1c3e5a7b-9d0f-4b2c-8e4a-6f8a0c2e4b6d"


def cat(version: int, *campaigns, generated=T0):
    body = {"catalogue_version": version, "generated_at": format_utc(generated),
            "campaigns": list(campaigns)}
    return parse_catalogue_body(body, now=T0)


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


async def test_replace_adds_updates_and_flags_removed(eng) -> None:
    store = CatalogueStore(eng.db, eng.clock)
    ch = store.replace(cat(1, campaign(CREF), campaign(CREF_2, "Two")))
    assert (ch.added, ch.removed) == (sorted([CREF, CREF_2]), [])
    eng.clock.advance(minutes=1)
    ch = store.replace(cat(2, campaign(CREF_2, "Two renamed"), campaign(CREF_3, "Three")))
    assert ch.added == [CREF_3] and ch.removed == [CREF] and ch.updated == [CREF_2]
    rows = {c["campaign_ref"]: c for c in store.campaigns()}
    assert rows[CREF]["registered"] is False
    assert rows[CREF]["first_seen_at"] == "2026-11-17T12:00:00.000Z"  # kept, not deleted
    assert rows[CREF_2]["campaign_name"] == "Two renamed"
    assert rows[CREF_2]["last_seen_at"] == "2026-11-17T12:01:00.000Z"
    assert rows[CREF_3]["channels"] == ["Antena 1", "Pro TV"]
    assert rows[CREF_3]["ads"][0]["ad_name"] == "bx_30s"
    assert store.version() == 2
    # Back in a later snapshot: re-registered.
    ch = store.replace(cat(3, campaign(CREF), campaign(CREF_2, "Two renamed"),
                           campaign(CREF_3, "Three")))
    assert ch.reregistered == [CREF]
    assert all(c["registered"] for c in store.campaigns())


async def test_identical_resend_writes_nothing(eng) -> None:
    store = CatalogueStore(eng.db, eng.clock)
    store.replace(cat(4, campaign(CREF)))
    eng.clock.advance(minutes=5)
    ch = store.replace(cat(4, campaign(CREF), generated=T0 + timedelta(minutes=5)))
    assert ch.unchanged
    assert store.campaigns()[0]["last_seen_at"] == "2026-11-17T12:00:00.000Z"


async def test_an_empty_snapshot_flags_everything_and_keeps_rows(eng) -> None:
    store = CatalogueStore(eng.db, eng.clock)
    store.replace(cat(1, campaign(CREF), campaign(CREF_2)))
    ch = store.replace(cat(2))
    assert ch.removed == sorted([CREF, CREF_2])
    assert [c["registered"] for c in store.campaigns()] == [False, False]


async def test_a_lower_version_still_replaces_and_warns(eng, caplog) -> None:
    store = CatalogueStore(eng.db, eng.clock)
    store.replace(cat(9, campaign(CREF)))
    with caplog.at_level(logging.WARNING, logger="agent.feed.catalogue"):
        ch = store.replace(cat(3, campaign(CREF_2)))
    assert ch.removed == [CREF] and store.version() == 3
    assert any("went back" in r.message for r in caplog.records)
    assert eng.db.get_meta(META_CATALOGUE_VERSION) == "3"


async def test_mapped_campaign_removed_is_flagged_and_its_mapping_kept(eng, caplog) -> None:
    await eng.map(CREF, "google_ads", triggered=["T1"], untriggered=["U1"])
    eng.world.calls.clear()
    store = CatalogueStore(eng.db, eng.clock)
    store.replace(cat(1, campaign(CREF)))
    assert unregistered_mapped_campaigns(eng.db) == []
    with caplog.at_level(logging.WARNING, logger="agent.feed.catalogue"):
        store.replace(cat(2, campaign(CREF_2)))
    assert unregistered_mapped_campaigns(eng.db) == [CREF]
    assert any("no longer registered" in r.message for r in caplog.records)
    assert eng.mappings.binding(CREF, "google_ads") is not None
    assert eng.world.calls == []  # §10 item 7: catalogue content never changes state
    assert store.campaigns()[-1]["mapped"] is True


async def test_a_mapped_ref_never_seen_in_any_catalogue_is_not_flagged(eng) -> None:
    await eng.map(CREF, "google_ads", triggered=["T1"])
    assert unregistered_mapped_campaigns(eng.db) == []


async def test_catalogue_never_touches_windows_or_mappings(eng) -> None:
    await eng.map(CREF, "google_ads", triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    before = (eng.db.query("SELECT * FROM windows"), eng.db.query("SELECT * FROM mapping_entities"))
    CatalogueStore(eng.db, eng.clock).replace(cat(1))
    after = (eng.db.query("SELECT * FROM windows"), eng.db.query("SELECT * FROM mapping_entities"))
    assert [dict(r) for r in before[0]] == [dict(r) for r in after[0]]
    assert [dict(r) for r in before[1]] == [dict(r) for r in after[1]]
