"""Picker row logic and cache: role / validation / switch-now states, form parsing, TTL."""

from __future__ import annotations

from datetime import UTC, datetime

from agent.connectors.base import EntityInfo, EntityStatus, Listing
from agent.engine.pickers import (
    NOT_MAPPED,
    TRIGGERED,
    UNTRIGGERED,
    PickerCache,
    entity_rows,
    roles_from_form,
    unmappable_reason,
)

CREF_X = "8a1f3c5e-7b9d-4e2f-a6c8-0d2e4f6a8b1c"
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _info(entity_id, status, raw=None, name=None):
    return EntityInfo(entity_id, name or f"n{entity_id}", status, raw or status.value.upper())


def _row(rows, entity_id):
    return next(r for r in rows if r.entity_id == entity_id)


def test_active_and_paused_rows_offer_every_role():
    rows = entity_rows("meta", [_info("1", EntityStatus.ACTIVE), _info("2", EntityStatus.PAUSED)],
                       saved={})
    for r in rows:
        assert r.allowed == {TRIGGERED, UNTRIGGERED, NOT_MAPPED}
        assert r.current == NOT_MAPPED and not r.greyed and r.reason is None
    assert _row(rows, "1").is_active and _row(rows, "2").is_paused


def test_unmappable_rows_are_greyed_with_a_reason():
    rows = entity_rows("dv360", [_info("d", EntityStatus.DRAFT, "ENTITY_STATUS_DRAFT"),
                                 _info("a", EntityStatus.ARCHIVED, "ENTITY_STATUS_ARCHIVED"),
                                 _info("o", EntityStatus.OTHER, "WEIRD")], saved={})
    for r in rows:
        assert r.greyed and r.allowed == {NOT_MAPPED} and r.current == NOT_MAPPED
    assert "refuses to enable a draft" in _row(rows, "d").reason
    assert "can't be mapped" in _row(rows, "d").reason
    assert "archived" in _row(rows, "a").reason
    assert "WEIRD" in _row(rows, "o").reason
    assert unmappable_reason("meta", EntityStatus.DRAFT, "DRAFT") == "draft: can't be mapped"
    assert unmappable_reason("meta", EntityStatus.PAUSED, "PAUSED") is None


def test_other_role_in_another_campaign_is_not_offered_same_role_is():
    rows = entity_rows(
        "meta", [_info("1", EntityStatus.PAUSED), _info("2", EntityStatus.PAUSED)], saved={},
        elsewhere={"1": [(CREF_X, UNTRIGGERED)], "2": [(CREF_X, TRIGGERED)]},
        campaign_names={CREF_X: "Campaign X"},
    )
    one, two = _row(rows, "1"), _row(rows, "2")
    assert one.allowed == {UNTRIGGERED, NOT_MAPPED}
    assert one.elsewhere == ["untriggered in Campaign X"]
    assert two.allowed == {TRIGGERED, NOT_MAPPED}
    assert two.elsewhere == ["triggered in Campaign X"]


def test_saved_roles_are_preselected_and_missing_ones_are_flagged():
    rows = entity_rows("meta", [_info("1", EntityStatus.PAUSED)],
                       saved={"1": TRIGGERED, "9": UNTRIGGERED}, saved_names={"9": "Gone"})
    assert _row(rows, "1").current == TRIGGERED and _row(rows, "1").saved_role == TRIGGERED
    gone = _row(rows, "9")
    assert gone.current == UNTRIGGERED and not gone.listed and gone.name == "Gone"
    assert "no longer lists it" in gone.reason
    # When the list failed, the saved entity isn't called "no longer listed".
    rows = entity_rows("meta", [], saved={"9": UNTRIGGERED}, listed_ok=False)
    assert _row(rows, "9").reason is None


def test_a_saved_entity_keeps_its_role_even_when_now_unmappable():
    rows = entity_rows("dv360", [_info("d", EntityStatus.DRAFT)], saved={"d": UNTRIGGERED})
    r = _row(rows, "d")
    assert r.current == UNTRIGGERED and UNTRIGGERED in r.allowed and r.reason


def test_selected_role_outside_allowed_falls_back_to_not_mapped():
    rows = entity_rows("meta", [_info("1", EntityStatus.DRAFT)], saved={},
                       selected={"1": TRIGGERED})
    assert _row(rows, "1").current == NOT_MAPPED


def test_rows_sort_pickable_first_then_by_name():
    rows = entity_rows("meta", [_info("3", EntityStatus.ARCHIVED, name="aaa"),
                                _info("2", EntityStatus.PAUSED, name="Zed"),
                                _info("1", EntityStatus.ACTIVE, name="alpha")], saved={})
    assert [r.entity_id for r in rows] == ["1", "2", "3"]


def test_search_text_holds_id_name_and_status():
    (row,) = entity_rows("meta", [_info("120299990000000658", EntityStatus.PAUSED,
                                        name="SYNC TEST T")], saved={})
    assert "sync test t" in row.search_text() and "120299990000000658" in row.search_text()


class _Form(dict):
    def keys(self):
        return list(super().keys())


def test_roles_from_form_reads_only_role_fields():
    form = _Form({"role:1": TRIGGERED, "role:2": UNTRIGGERED, "role:3": NOT_MAPPED,
                  "role:": TRIGGERED, "triggered": "4", "role:5": "bogus"})
    assert roles_from_form(form) == (["1"], ["2"])


def test_cache_ttl_drop_slot_and_isolation():
    clock = [0.0]
    cache = PickerCache(ttl_s=300, monotonic=lambda: clock[0])
    cache.put("s1", "", Listing(("a",)), NOW)
    cache.put("s1", "acct", Listing(("e",)), NOW)
    cache.put("s2", "acct", Listing(("other",)), NOW)
    assert cache.get("s1", "acct").listing.items == ("e",)
    assert cache.get("s2", "acct").listing.items == ("other",)  # keyed by (slot, account)
    clock[0] = 299
    assert cache.get("s1") is not None
    clock[0] = 301
    assert cache.get("s1") is None  # expired
    assert cache.drop_slot("s2") == 1 and cache.get("s2", "acct") is None
    assert len(cache) == 1  # only s1/acct remains (it expires on its next read)
