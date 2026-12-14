"""Executor: pause gate per platform, read-then-act, fail-soft, retries, DRY_RUN."""

from __future__ import annotations

import logging

import httpx
import pytest

from agent.connectors.dv360 import DV360Connector
from agent.engine import state
from agent.engine.clock import parse_ts
from tests.engine_support import CREF_A, DV360_ACCT, Engine, err

GOOGLE, META = "google_ads", "meta"


@pytest.fixture
async def eng(tmp_path):
    e = Engine(tmp_path / "connector.db")
    yield e
    e.close()


async def _two_platforms(e: Engine) -> None:
    await e.map(CREF_A, GOOGLE, triggered=["GT"], untriggered=["GU"])
    await e.map(CREF_A, META, triggered=["MT"], untriggered=["MU"])
    e.world.calls.clear()


# --- pause gate per platform -----------------------------------------------------------------


async def test_open_enables_triggered_then_pauses_untriggered_per_platform(eng) -> None:
    await _two_platforms(eng)
    await eng.open(1)
    g = [op for p, e_, op in eng.world.calls if p == GOOGLE]
    m = [op for p, e_, op in eng.world.calls if p == META]
    assert g == ["enable", "pause"] and m == ["enable", "pause"]
    assert eng.world.ops() .count(("enable", "GT")) == 1
    assert {k[2]: v for k, v in eng.world.status.items()} == {
        "GT": "active", "GU": "paused", "MT": "active", "MU": "paused"}


async def test_failed_triggered_enable_keeps_that_platforms_untriggered_running(eng) -> None:
    """The gate is per platform. Google's failure holds back only Google."""
    await _two_platforms(eng)
    eng.world.fail_always(GOOGLE, "GT", "enable", err("CREDENTIALS_EXPIRED"))
    await eng.open(1)
    assert eng.world.get(GOOGLE, "GU") == "active"  # left running
    assert eng.world.get(META, "MU") == "paused"  # Meta unaffected
    assert eng.world.get(META, "MT") == "active"
    assert ("pause", "GU") not in eng.world.ops()
    row = eng.entity(GOOGLE, "GT")
    assert (row["last_result"], row["last_error_code"]) == ("failed", "CREDENTIALS_EXPIRED")
    assert row["next_retry_at"] is None  # Not a retryable code in-window


async def test_platform_with_no_triggered_entities_pauses_on_open(eng) -> None:
    await eng.map(CREF_A, GOOGLE, untriggered=["GU"])
    await eng.open(1)
    assert eng.world.get(GOOGLE, "GU") == "paused"


async def test_one_entity_failing_does_not_stop_the_others(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1", "T2", "T3"], untriggered=["U1"])
    eng.world.fail_always(GOOGLE, "T2", "enable", RuntimeError("socket reset"))
    records = await eng.open(1) and await eng.tick()
    assert eng.world.get(GOOGLE, "T1") == "active" and eng.world.get(GOOGLE, "T3") == "active"
    assert eng.world.get(GOOGLE, "U1") == "active"  # gate: T2 failed
    row = eng.entity(GOOGLE, "T2")
    assert row["last_error_code"] == "PLATFORM_ERROR"
    assert "RuntimeError: socket reset" in row["last_error_message"]
    assert records == []  # nothing else due yet (T2 is in backoff)


async def test_missing_connector_is_recorded_not_raised(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"], untriggered=["U1"])
    eng.connectors.missing_slots.add("slot1")
    await eng.open(1)  # must not raise
    row = eng.entity(GOOGLE, "T1")
    assert row["last_error_code"] == "AWAITING_REGISTRATION"
    assert eng.world.get(GOOGLE, "U1") == "active"


async def test_read_then_act_already_enabled_is_skipped_without_mutation(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"])
    eng.world.status[(GOOGLE, "4440001111", "T1")] = "active"  # operator turned it on
    eng.world.mutations.clear()
    records = await eng.executor.run_due()
    assert records == []  # No drift re-assert outside edges
    await eng.open(1)
    assert eng.world.mutations == []
    assert eng.entity(GOOGLE, "T1")["last_result"] == "skipped"


# --- retries -------------------------------------------------------------------------


def test_backoff_schedule_is_10s_doubling_capped_at_5min() -> None:
    assert [state.retry_delay(n).total_seconds() for n in range(1, 9)] == [
        10, 20, 40, 80, 160, 300, 300, 300]


async def test_in_window_enable_retries_with_backoff_then_gate_passes(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"], untriggered=["U1"])
    eng.world.fail(GOOGLE, "T1", "enable", *[err("RATE_LIMITED")] * 3)
    await eng.open(1, minutes=30)
    row = eng.entity(GOOGLE, "T1")
    assert row["attempts"] == 1 and row["next_retry_at"] == "2026-11-17T12:00:10.000Z"
    assert eng.world.get(GOOGLE, "U1") == "active"
    expected = [10, 20, 40]
    for delay in expected:
        nxt = eng.closer.next_wake_at()
        assert (nxt - eng.clock.now()).total_seconds() == delay
        eng.clock.set(nxt)
        await eng.tick()
    assert eng.world.get(GOOGLE, "T1") == "active"
    assert eng.world.get(GOOGLE, "U1") == "paused"  # paused once every enable succeeded
    assert eng.world.ops("enable").count(("enable", "T1")) == 4


async def test_in_window_enable_retry_delay_caps_at_5_minutes(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"])
    eng.world.fail_always(GOOGLE, "T1", "enable", err("PLATFORM_ERROR"))
    await eng.open(1, minutes=60)
    gaps = []
    while True:
        row = eng.entity(GOOGLE, "T1")
        if row["next_retry_at"] is None:
            break
        nxt = parse_ts(row["next_retry_at"])
        if nxt >= parse_ts(eng.window()["ends_at"]):
            break
        gaps.append((nxt - eng.clock.now()).total_seconds())
        eng.clock.set(nxt)
        await eng.tick()
    assert gaps[:6] == [10, 20, 40, 80, 160, 300] and max(gaps) == 300


async def test_in_window_retries_stop_at_window_end(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"], untriggered=["U1"])
    eng.world.fail_always(GOOGLE, "T1", "enable", err("RATE_LIMITED"))
    await eng.open(1, minutes=1)
    eng.clock.advance(minutes=1)
    await eng.tick()
    enables = len(eng.world.ops("enable"))
    eng.clock.advance(hours=1)
    await eng.tick()
    assert len([o for o in eng.world.ops("enable") if o[1] == "T1"]) <= enables
    assert eng.entity(GOOGLE, "T1")["desired"] == "paused"
    assert eng.world.get(GOOGLE, "T1") == "paused"


async def test_restore_retries_every_code_indefinitely_until_success(eng) -> None:
    await eng.map(CREF_A, GOOGLE, triggered=["T1"], untriggered=["U1"])
    await eng.open(1, minutes=10)
    eng.world.fail(GOOGLE, "U1", "enable", *[err("CREDENTIALS_EXPIRED")] * 25)
    eng.clock.advance(minutes=10)
    await eng.tick()
    gaps = []
    for _ in range(25):
        row = eng.entity(GOOGLE, "U1")
        assert row["next_retry_at"] is not None  # never given up
        nxt = parse_ts(row["next_retry_at"])
        gaps.append((nxt - eng.clock.now()).total_seconds())
        eng.clock.set(nxt)
        await eng.tick()
    assert max(gaps) == 300  # at least every 5 min
    assert eng.world.get(GOOGLE, "U1") == "active"
    assert eng.entity(GOOGLE, "U1")["next_retry_at"] is None



async def test_missing_connector_in_window_enable_not_retried_restore_retried_and_alerted(
    eng,
) -> None:
    """A deleted/unregistered slot during a window. The in-window enable is not retried
    (like CREDENTIALS_EXPIRED); at window end the restore retries indefinitely, and after
    RESTORE_ALERT_ATTEMPTS failures it is surfaced for the UI; success clears the alert."""
    await eng.map(CREF_A, GOOGLE, triggered=["T1"], untriggered=["U1"])
    eng.connectors.missing_slots.add("slot1")
    await eng.open(1, minutes=10)
    t1 = eng.entity(GOOGLE, "T1")
    assert t1["last_error_code"] == "AWAITING_REGISTRATION"
    assert t1["next_retry_at"] is None  # enable: not retried
    assert state.failing_restores(eng.db) == []  # an in-window failure is not a restore
    eng.clock.advance(minutes=10)
    await eng.tick()  # restore attempt 1 (T1 pause; U1 was never paused, re-asserted)
    for _ in range(state.RESTORE_ALERT_ATTEMPTS - 1):
        eng.clock.set(parse_ts(eng.entity(GOOGLE, "T1")["next_retry_at"]))
        await eng.tick()
    alerts = state.failing_restores(eng.db)
    assert {(a["entity_id"], a["desired"], a["last_error_code"]) for a in alerts} == {
        ("T1", "paused", "AWAITING_REGISTRATION"), ("U1", "enabled", "AWAITING_REGISTRATION")}
    assert all(a["attempts"] >= state.RESTORE_ALERT_ATTEMPTS for a in alerts)
    assert all(a["next_retry_at"] is not None for a in alerts)  # still retrying
    eng.connectors.missing_slots.clear()  # operator re-registers the slot
    eng.clock.set(max(parse_ts(a["next_retry_at"]) for a in alerts))
    await eng.tick()
    assert state.failing_restores(eng.db) == []
    assert eng.world.get(GOOGLE, "T1") == "paused" and eng.world.get(GOOGLE, "U1") == "active"

# --- DRY_RUN (§8.9) ------------------------------------------------------------------------


async def test_dry_run_full_decision_path_zero_mutations(tmp_path, caplog) -> None:
    e = Engine(tmp_path / "c.db", dry_run=True)
    e.world.add(GOOGLE, "GT", "paused")
    e.world.add(GOOGLE, "GU", "active")
    e.world.add(META, "MT", "paused")
    await e.map(CREF_A, GOOGLE, triggered=["GT"], untriggered=["GU"])
    await e.map(CREF_A, META, triggered=["MT"])
    with caplog.at_level(logging.WARNING, logger="agent.engine.executor"):
        await e.open(1, minutes=10)
        e.clock.advance(minutes=10)
        await e.tick()
    assert e.world.mutations == []
    ops = e.world.ops()
    assert ("enable", "GT") in ops and ("pause", "GU") in ops  # gate passed on dry_run
    assert ("pause", "GT") in ops and ("enable", "MT") in ops
    assert e.entity(GOOGLE, "GU")["last_result"] in ("dry_run", "skipped")
    assert any("DRY RUN active" in m for m in caplog.messages)
    e.close()


async def test_dry_run_with_a_real_dv360_connector_makes_no_patch(tmp_path) -> None:
    """End to end through the real DV360 connector over httpx.MockTransport: reads happen,
    no PATCH is ever sent."""
    requests: list[httpx.Request] = []
    status = {"T": "ENTITY_STATUS_PAUSED", "U": "ENTITY_STATUS_ACTIVE"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.x"})
        io = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"insertionOrderId": io, "entityStatus": status[io],
                                         "advertiserId": DV360_ACCT, "displayName": io})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    real = DV360Connector(refresh_token="r", client_id="c", client_secret="s",
                          advertiser_id=DV360_ACCT, dry_run=True, client=client)

    class Source:
        def get_with_reason(self, slot, platform, account):
            return real, None

    e = Engine(tmp_path / "c.db", dry_run=True)
    e.connectors = Source()
    e.executor._connectors = e.connectors
    e.mappings._connectors = e.connectors
    await e.map(CREF_A, "dv360", triggered=["T"], untriggered=["U"], seed=False)
    await e.open(1, minutes=10)
    e.clock.advance(minutes=10)
    await e.tick()
    methods = {r.method for r in requests if r.url.host == "displayvideo.googleapis.com"}
    assert methods == {"GET"}
    assert [r for r in requests if r.method == "PATCH"] == []
    await client.aclose()
    e.close()


async def test_window_open_while_a_call_is_in_flight_gets_its_own_attempt(eng) -> None:
    """A non-retryable failure that started before a second window opened does not mark the
    second window's row failed: that window still makes its own attempt."""
    from agent.engine.intake import Decision
    from tests.engine_support import CREF_B

    await eng.map(CREF_A, GOOGLE, triggered=["T1"])
    await eng.map(CREF_B, GOOGLE, triggered=["T1"])

    async def open_b_mid_call():
        eng.world.hooks.pop((GOOGLE, "T1", "enable"))
        eng.intake._hand_off = None
        eng.clock.advance(seconds=1)
        r = await eng.open(2, window=2, campaign=CREF_B)
        assert r.decision is Decision.OPENED
        raise err("CREDENTIALS_EXPIRED")

    eng.world.hooks[(GOOGLE, "T1", "enable")] = open_b_mid_call
    records = await eng.open(1) and None
    # Window 1's attempt failed (non-retryable, not retried); window 2's pending row made its
    # own attempt in the next round of the same pass, which succeeded and latched both.
    assert eng.world.ops("enable") == [("enable", "T1"), ("enable", "T1")]
    rows = {r["window_id"][-1]: r["result"] for r in eng.db.query(
        "SELECT window_id, result FROM window_entities")}
    assert rows == {"1": "ok", "2": "ok"}
    assert eng.world.get(GOOGLE, "T1") == "active"
    assert eng.entity(GOOGLE, "T1")["next_retry_at"] is None
    assert records is None
