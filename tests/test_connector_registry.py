"""Connector registry on local auth slots (agent/connectors/registry.py).

Auth lives in the encrypted store under ``auth_slot:{id}`` (random local ids); the account
comes from the local mapping and is stripped. The cache key is ``(auth_slot_id, account_id)``
so a connector built for one account is never served for another, and a failed build is
never cached.
"""

from __future__ import annotations

import logging

import pytest

from agent.connectors.google_ads import GoogleAdsConnector
from agent.connectors.meta import MetaConnector
from agent.connectors.registry import (
    ConnectorRegistry,
    ConnectorUnavailableReason,
    auth_slot_key,
    is_valid_auth_slot_id,
    new_auth_slot_id,
    normalize_account_id,
    parse_auth_slot_key,
)
from agent.storage.encrypted_store import EncryptedStore

SLOT = "a1b2c3d4e5f6"
OTHER_SLOT = "0f0f0f0f0f0f"
ACCOUNT = "1234567890"

# Google Ads slot auth (MCC-level; NO customer_id — that comes from the mapping).
GOOGLE_AUTH = {
    "platform": "google_ads",
    "label": "Publicis MCC-A",
    "developer_token": "dev-token",
    "client_id": "client-id",
    "client_secret": "client-secret",
    "refresh_token": "refresh-token",
    "login_customer_id": "0987654321",
}

GOOGLE_FULL_CREDS = {
    "developer_token": "dev-token",
    "client_id": "client-id",
    "client_secret": "client-secret",
    "refresh_token": "refresh-token",
    "customer_id": "1234567890",
    "login_customer_id": "0987654321",
}


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> EncryptedStore:
    # One store per module: PBKDF2 at 600k iterations is ~0.5 s per open.
    return EncryptedStore(store_dir=tmp_path_factory.mktemp("store"))


@pytest.fixture(autouse=True)
def _clean(store: EncryptedStore):
    for key in store.keys():
        store.delete(key)
    yield


def _write_slot(store: EncryptedStore, slot_id: str, payload: dict) -> None:
    store.write(auth_slot_key(slot_id), payload)


# --- slot ids and keys ------------------------------------------------------------------


def test_new_slot_ids_are_random_valid_and_distinct() -> None:
    ids = {new_auth_slot_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(is_valid_auth_slot_id(i) and len(i) == 12 for i in ids)


def test_slot_key_roundtrip_and_rejects_bad_ids() -> None:
    assert parse_auth_slot_key(auth_slot_key(SLOT)) == SLOT
    assert parse_auth_slot_key("auth_integration:55") is None  # a retired key format: never read
    assert parse_auth_slot_key("auth_slot:Not-Valid") is None
    assert parse_auth_slot_key("config:feed_api_key") is None
    for bad in ("", "UPPER", "with space", "a" * 33, "../x"):
        with pytest.raises(ValueError):
            auth_slot_key(bad)


def test_normalize_account_id_strips() -> None:
    assert normalize_account_id(" 101000000000001 ") == "101000000000001"
    assert normalize_account_id("\t123\n") == "123"
    assert normalize_account_id(None) == ""


# --- get(): pairing the mapped account with slot auth -----------------------------------


def test_get_pairs_account_and_caches(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    registry = ConnectorRegistry(store=store)
    connector = registry.get(SLOT, "google_ads", ACCOUNT)
    assert isinstance(connector, GoogleAdsConnector)
    assert connector._customer_id == ACCOUNT
    assert connector._login_customer_id == "0987654321"
    assert registry.get(SLOT, "google_ads", ACCOUNT) is connector


def test_account_id_is_stripped_before_build_and_cache(store: EncryptedStore) -> None:
    """The trailing-space account id that once broke Meta's check_account is stripped."""
    _write_slot(store, SLOT, {"platform": "meta", "label": "m", "access_token": "tok"})
    registry = ConnectorRegistry(store=store)
    connector = registry.get(SLOT, "meta", " 101000000000001 ")
    assert isinstance(connector, MetaConnector)
    assert connector._ad_account_id == "101000000000001"
    assert registry.get(SLOT, "meta", "101000000000001") is connector  # same cache key


def test_registry_defaults_to_dry_run(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    connector = ConnectorRegistry(store=store).get(SLOT, "google_ads", ACCOUNT)
    assert connector is not None and connector._dry_run is True


def test_dry_run_false_propagates(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    connector = ConnectorRegistry(store=store, dry_run=False).get(SLOT, "google_ads", ACCOUNT)
    assert connector is not None and connector._dry_run is False


def test_cache_does_not_cross_serve_accounts(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    registry = ConnectorRegistry(store=store)
    a = registry.get(SLOT, "google_ads", "1111111111")
    b = registry.get(SLOT, "google_ads", "2222222222")
    assert a is not None and b is not None and a is not b
    assert (a._customer_id, b._customer_id) == ("1111111111", "2222222222")


def test_missing_slot_returns_none_and_warns_once(
    store: EncryptedStore, caplog: pytest.LogCaptureFixture
) -> None:
    registry = ConnectorRegistry(store=store)
    with caplog.at_level(logging.WARNING, logger="agent.connectors.registry"):
        assert registry.get(OTHER_SLOT, "google_ads", ACCOUNT) is None
        assert registry.get(OTHER_SLOT, "google_ads", ACCOUNT) is None
    assert len([r for r in caplog.records if "no local auth slot" in r.message]) == 1


def test_v1_auth_integration_entries_are_never_read(store: EncryptedStore) -> None:
    store.write("auth_integration:55", GOOGLE_AUTH)
    registry = ConnectorRegistry(store=store)
    assert registry.get("55", "google_ads", ACCOUNT) is None


def test_unknown_platform_returns_none(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, {"platform": "snapchat", "label": "x", "token": "y"})
    assert ConnectorRegistry(store=store).get(SLOT, "snapchat", "acct") is None


# --- get_with_reason distinguishes the causes --------------------------------------------


def test_get_with_reason_ok(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    connector, reason = ConnectorRegistry(store=store).get_with_reason(
        SLOT, "google_ads", ACCOUNT
    )
    assert connector is not None and reason is None


def test_get_with_reason_awaiting_when_no_slot(store: EncryptedStore) -> None:
    connector, reason = ConnectorRegistry(store=store).get_with_reason(
        OTHER_SLOT, "google_ads", ACCOUNT
    )
    assert connector is None
    assert reason == ConnectorUnavailableReason.AWAITING_REGISTRATION


def test_get_with_reason_awaiting_for_invalid_slot_id(store: EncryptedStore) -> None:
    connector, reason = ConnectorRegistry(store=store).get_with_reason(
        "NOT VALID", "google_ads", ACCOUNT
    )
    assert connector is None
    assert reason == ConnectorUnavailableReason.AWAITING_REGISTRATION


def test_get_with_reason_misconfigured_on_platform_mismatch(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    connector, reason = ConnectorRegistry(store=store).get_with_reason(SLOT, "meta", "1")
    assert connector is None
    assert reason == ConnectorUnavailableReason.MISCONFIGURED


def test_get_with_reason_misconfigured_when_slot_has_no_platform(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, {k: v for k, v in GOOGLE_AUTH.items() if k != "platform"})
    _, reason = ConnectorRegistry(store=store).get_with_reason(SLOT, "google_ads", ACCOUNT)
    assert reason == ConnectorUnavailableReason.MISCONFIGURED


def test_get_with_reason_misconfigured_on_missing_binding_fields(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    for slot_id, account in ((None, ACCOUNT), (SLOT, None), (SLOT, "   "), ("", ACCOUNT)):
        assert registry.get_with_reason(slot_id, "google_ads", account)[1] == (
            ConnectorUnavailableReason.MISCONFIGURED
        )


def test_failed_build_is_misconfigured_and_not_cached(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, {"platform": "google_ads", "label": "x", "client_id": "only"})
    registry = ConnectorRegistry(store=store)
    connector, reason = registry.get_with_reason(SLOT, "google_ads", ACCOUNT)
    assert connector is None
    assert reason == ConnectorUnavailableReason.MISCONFIGURED
    assert (SLOT, ACCOUNT) not in registry._cache
    # Corrected entry: the next call builds cleanly (no poisoned state).
    _write_slot(store, SLOT, GOOGLE_AUTH)
    assert registry.get(SLOT, "google_ads", ACCOUNT) is not None


def test_invalidate_auth_slot_forces_rebuild(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, {**GOOGLE_AUTH, "login_customer_id": "1111111111"})
    registry = ConnectorRegistry(store=store)
    first = registry.get(SLOT, "google_ads", ACCOUNT)
    assert first is not None and first._login_customer_id == "1111111111"
    _write_slot(store, SLOT, {**GOOGLE_AUTH, "login_customer_id": "2222222222"})
    registry.invalidate_auth_slot(SLOT)
    second = registry.get(SLOT, "google_ads", ACCOUNT)
    assert second is not first and second._login_customer_id == "2222222222"


def test_invalidate_only_drops_that_slot(store: EncryptedStore) -> None:
    _write_slot(store, SLOT, GOOGLE_AUTH)
    _write_slot(store, OTHER_SLOT, GOOGLE_AUTH)
    registry = ConnectorRegistry(store=store)
    keep = registry.get(OTHER_SLOT, "google_ads", ACCOUNT)
    registry.get(SLOT, "google_ads", ACCOUNT)
    registry.invalidate_auth_slot(SLOT)
    assert registry.get(OTHER_SLOT, "google_ads", ACCOUNT) is keep


# --- transient builds (Test connection / validation) never touch the cache ---------------


def test_build_transient_builds_without_caching(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    c1 = registry.build_transient("google_ads", GOOGLE_FULL_CREDS)
    c2 = registry.build_transient("google_ads", GOOGLE_FULL_CREDS)
    assert isinstance(c1, GoogleAdsConnector) and c2 is not c1
    assert registry._cache == {}


def test_build_transient_incomplete_or_unknown_raises(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    with pytest.raises(ValueError):
        registry.build_transient("google_ads", {"client_id": "only"})
    with pytest.raises(ValueError):
        registry.build_transient("snapchat", {})


def test_build_transient_for_account_strips_and_skips_meta_keys(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    c = registry.build_transient_for_account("google_ads", GOOGLE_AUTH, " 1234567890 ")
    assert isinstance(c, GoogleAdsConnector)
    assert c._customer_id == "1234567890"
    assert registry._cache == {}
    with pytest.raises(ValueError):
        registry.build_transient_for_account("snapchat", {}, "x")


def test_build_transient_auth_builds_without_account_or_cache(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    auth = {k: v for k, v in GOOGLE_AUTH.items() if k not in ("platform", "label")}
    c = registry.build_transient_auth("google_ads", auth)
    assert isinstance(c, GoogleAdsConnector)
    assert c._customer_id == ""
    assert registry._cache == {}


def test_build_transient_auth_incomplete_or_unknown_raises(store: EncryptedStore) -> None:
    registry = ConnectorRegistry(store=store)
    with pytest.raises(ValueError):
        registry.build_transient_auth("meta", {})
    with pytest.raises(ValueError):
        registry.build_transient_auth("snapchat", {})
