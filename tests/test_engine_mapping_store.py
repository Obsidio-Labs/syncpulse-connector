"""Mapping store: one binding, confirmation, identity rules + edits, validation."""

from __future__ import annotations

import pytest

from tests.engine_support import CREF_A, CREF_B, GOOGLE_ACCT, Engine, err

G = "google_ads"


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    e.world.add(G, "T1", "active")  # a running campaign about to be mapped as triggered
    e.world.add(G, "T2", "paused")
    e.world.add(G, "U1", "active")
    e.world.add(G, "U2", "paused")
    yield e
    e.close()


async def plan(e, campaign=CREF_A, *, triggered=(), untriggered=(), slot="slot1",
               account=GOOGLE_ACCT, platform=G):
    return await e.mappings.plan_save(campaign, platform, auth_slot_id=slot, account_id=account,
                                      triggered=triggered, untriggered=untriggered)


# --- confirmation ---------------------------------------------------------------------------


async def test_plan_names_affected_entities_and_writes_nothing(eng) -> None:
    p = await plan(eng, triggered=["T1"], untriggered=["U2"])
    assert p.ok
    lines = p.confirmation_lines()
    assert any(line.startswith("PAUSE: google_ads 4440001111/T1") for line in lines)
    assert any(line.startswith("ENABLE: google_ads 4440001111/U2") for line in lines)
    assert eng.mappings.binding(CREF_A, G) is None
    assert eng.world.mutations == []


async def test_apply_needs_confirmation_then_applies_baseline_immediately(eng) -> None:
    p = await plan(eng, triggered=["T1"], untriggered=["U2"])
    r = await eng.mappings.apply(p, confirmed=False)
    assert not r.applied and "not confirmed" in r.reason
    assert eng.mappings.binding(CREF_A, G) is None and eng.world.mutations == []
    r = await eng.mappings.apply(p, confirmed=True)
    assert r.applied
    assert eng.world.get(G, "T1") == "paused"  # running campaign saved as triggered
    assert eng.world.get(G, "U2") == "active"
    b = eng.mappings.binding(CREF_A, G)
    assert (b.triggered, b.untriggered, b.names["T1"]) == (("T1",), ("U2",), "google_ads T1")


async def test_dry_run_saves_the_mapping_but_only_logs(tmp_path, caplog) -> None:
    e = Engine(tmp_path / "c.db", dry_run=True)
    e.world.add(G, "T1", "active")
    p = await plan(e, triggered=["T1"])
    assert "DRY RUN" in p.confirmation_lines()[-1]
    r = await e.mappings.apply(p, confirmed=True)
    assert r.applied and e.mappings.binding(CREF_A, G) is not None
    assert e.world.mutations == [] and e.world.get(G, "T1") == "active"
    assert ("pause", "T1") in e.world.ops()  # the decision path ran
    assert any("DRY RUN" in m for m in caplog.messages)
    e.close()


async def test_stale_plan_is_refused(eng) -> None:
    p1 = await plan(eng, triggered=["T1"])
    p2 = await plan(eng, triggered=["T2"])
    assert (await eng.mappings.apply(p1, confirmed=True)).applied
    r = await eng.mappings.apply(p2, confirmed=True)
    assert not r.applied and "changed since" in r.reason


# --- binding and identity rules --------------------------------------------------------------


async def test_both_roles_and_duplicates_are_refused(eng) -> None:
    p = await plan(eng, triggered=["T1", "T1"], untriggered=["U1"])
    assert any("listed twice" in e for e in p.errors)
    p = await plan(eng, triggered=["T1"], untriggered=["T1"])
    assert any("both lists" in e for e in p.errors)
    assert not (await eng.mappings.apply(p, confirmed=True)).applied


async def test_other_role_in_another_campaign_is_refused_same_role_allowed(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"])
    p = await plan(eng, CREF_B, untriggered=["T1"])
    assert any("both roles" in e for e in p.errors)
    p = await plan(eng, CREF_B, triggered=["T1"])
    assert p.ok


async def test_one_binding_per_platform_per_campaign(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"])
    await eng.map(CREF_A, G, triggered=["T2"], slot="slot2")  # replaces, not a second one
    rows = eng.db.query("SELECT auth_slot_id FROM mapping_bindings WHERE campaign_ref = ?",
                        (CREF_A,))
    assert [r["auth_slot_id"] for r in rows] == ["slot2"]


async def test_account_change_is_remove_plus_add(eng) -> None:
    other = "1112223333"
    eng.world.add(G, "X1", "active", account=other)
    await eng.map(CREF_A, G, triggered=["T2"], untriggered=["U1"])
    p = await plan(eng, triggered=["X1"], account=other)
    assert {(c.entity_id, c.change) for c in p.changes} == {
        ("T2", "remove"), ("U1", "remove"), ("X1", "add")}
    assert (await eng.mappings.apply(p, confirmed=True)).applied
    assert eng.world.get(G, "X1", account=other) == "paused"
    assert eng.mappings.binding(CREF_A, G).account_id == other


async def test_dashed_google_account_is_stored_bare(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T2"], account="444-000-1111")
    assert eng.mappings.binding(CREF_A, G).account_id == GOOGLE_ACCT


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize("setup,outcome", [
    (lambda w: None, "not_found"),
    (lambda w: w.add(G, "N1", "draft"), "not_switchable"),
    (lambda w: w.add(G, "N1", "archived"), "not_switchable"),
    (lambda w: w.add(G, "N1", "active", owner="9999999999"), "wrong_account"),
    (lambda w: (w.add(G, "N1", "active"),
                w.fail(G, "N1", "get_state", err("CREDENTIALS_EXPIRED"))), "error"),
])
async def test_validation_refuses_bad_entities(eng, setup, outcome) -> None:
    setup(eng.world)
    p = await plan(eng, triggered=["N1"])
    assert not p.ok and any(outcome in e for e in p.errors)
    assert not (await eng.mappings.apply(p, confirmed=True)).applied
    assert eng.mappings.binding(CREF_A, G) is None


async def test_only_additions_are_validated_unless_the_slot_changes(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"])
    eng.world.calls.clear()
    await plan(eng, triggered=["T1", "T2"])
    assert eng.world.ops("get_state") == [("get_state", "T2")]
    eng.world.calls.clear()
    await plan(eng, triggered=["T1"], slot="slot9")
    assert eng.world.ops("get_state") == [("get_state", "T1")]


async def test_unusable_auth_slot_is_an_error(eng) -> None:
    eng.connectors.missing_slots.add("nope")
    p = await plan(eng, triggered=["T1"], slot="nope")
    assert any("can't be used" in e for e in p.errors)


# --- edits during an open window -----------------------------------------------------


async def test_addition_mid_window_takes_effect_from_the_next_window(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T2"])
    await eng.open(1, minutes=10)
    p = await plan(eng, triggered=["T2", "T1"])
    assert p.warning and "open" in p.warning
    [add] = [c for c in p.changes if c.change == "add"]
    assert "next window" in add.note
    await eng.mappings.apply(p, confirmed=True)
    assert eng.world.get(G, "T1") == "paused"  # baseline now, not windowed
    eng.clock.advance(minutes=10)
    await eng.tick()
    await eng.open(2, window=2, minutes=10)
    assert eng.world.get(G, "T1") == "active"


async def test_removed_triggered_entity_returns_to_baseline_immediately(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1", "T2"])
    await eng.open(1, minutes=10)
    assert eng.world.get(G, "T1") == "active"
    p = await plan(eng, triggered=["T2"])
    [rm] = p.changes
    assert (rm.entity_id, rm.action) == ("T1", "pause") and "leaves the open window" in rm.note
    await eng.mappings.apply(p, confirmed=True)
    assert eng.world.get(G, "T1") == "paused"
    assert eng.world.get(G, "T2") == "active"  # still windowed
    left = {r["entity_id"] for r in eng.db.query("SELECT entity_id FROM window_entities")}
    assert left == {"T2"}
    assert eng.entity(G, "T1") is None  # no longer managed once restored


async def test_removed_untriggered_entity_is_reenabled_immediately(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T2"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    assert eng.world.get(G, "U1") == "paused"
    await eng.mappings.apply(await plan(eng, triggered=["T2"]), confirmed=True)
    assert eng.world.get(G, "U1") == "active"


async def test_removal_restore_retries_until_it_succeeds(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1", "T2"])
    await eng.open(1, minutes=10)
    eng.world.fail(G, "T1", "pause", err("CREDENTIALS_EXPIRED"), err("PLATFORM_ERROR"))
    await eng.mappings.apply(await plan(eng, triggered=["T2"]), confirmed=True)
    assert eng.world.get(G, "T1") == "active" and eng.entity(G, "T1") is not None
    eng.clock.advance(seconds=10)
    await eng.tick()
    eng.clock.advance(seconds=20)
    await eng.tick()
    assert eng.world.get(G, "T1") == "paused" and eng.entity(G, "T1") is None


async def test_removed_entity_still_held_by_another_campaigns_open_window(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T1"])
    await eng.map(CREF_B, G, triggered=["T1", "T2"])
    await eng.open(1, campaign=CREF_B, minutes=10)
    p = await plan(eng, CREF_B, triggered=["T2"])
    [rm] = p.changes
    assert rm.action == "pause"  # A has no open window: nothing holds it
    await eng.open(2, window=2, campaign=CREF_A, minutes=10)
    p = await plan(eng, CREF_B, triggered=["T2"])
    [rm] = p.changes
    assert rm.action == "none" and CREF_A in rm.note
    await eng.mappings.apply(p, confirmed=True)
    assert eng.world.get(G, "T1") == "active"  # A's window holds it


async def test_role_change_mid_window_is_remove_plus_add(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T2"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    p = await plan(eng, triggered=["T2", "U1"])
    assert {(c.entity_id, c.role, c.change) for c in p.changes} == {
        ("U1", "untriggered", "remove"), ("U1", "triggered", "add")}
    await eng.mappings.apply(p, confirmed=True)
    assert eng.world.get(G, "U1") == "paused"  # baseline of its new role
    assert eng.entity(G, "U1")["role"] == "triggered"


async def test_delete_binding_restores_everything(eng) -> None:
    await eng.map(CREF_A, G, triggered=["T2"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    p = await eng.mappings.plan_delete(CREF_A, G)
    assert {c.entity_id for c in p.changes} == {"T2", "U1"}
    assert (await eng.mappings.apply(p, confirmed=True)).applied
    assert eng.world.get(G, "T2") == "paused" and eng.world.get(G, "U1") == "active"
    assert eng.mappings.binding(CREF_A, G) is None
    eng.clock.advance(minutes=10)
    eng.world.calls.clear()
    await eng.tick()
    assert eng.world.calls == []  # nothing left to restore at the window end
