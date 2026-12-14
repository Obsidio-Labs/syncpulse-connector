"""The Google Ads per-project access model.

Google sunset developer tokens on 2026-09-09; API access belongs to the Google Cloud project
that owns the OAuth client. The connector therefore:
- builds without a developer token and then sends NO ``developer-token`` header;
- still sends a legacy token when the slot has one;
- maps the Test-access errors (CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION on v25+,
  ACTION_NOT_PERMITTED on v24 and earlier) to "apply for Explorer access in your Cloud
  project", code CREDENTIALS_EXPIRED;
- lets the slot be saved, signed in and marked ready without a token, and lets an operator
  remove a stored legacy token.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.checklist import DEVELOPER_TOKEN_WARNING
from agent.connectors.base import ConnectorErrorCode
from agent.connectors.google_ads import (
    APPLY_FOR_EXPLORER_HINT,
    REQUIRED_AUTH_KEYS,
    REQUIRED_CREDENTIAL_KEYS,
    GoogleAdsConnector,
    developer_token_hint,
    map_google_ads_exception,
)
from agent.runtime import AUTH_READY_KEYS
from agent.ui.server import PLATFORM_AUTH_FIELDS, _cleared_fields, _merge_auth
from tests.test_connectors_google_ads import FakeGoogleAdsError

AUTH = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "GOCSPX-x",
        "refresh_token": "1//r"}


# --- construction and the client config -----------------------------------------------------


def test_no_developer_token_is_required_anywhere():
    assert "developer_token" not in REQUIRED_AUTH_KEYS
    assert "developer_token" not in REQUIRED_CREDENTIAL_KEYS
    assert "developer_token" not in AUTH_READY_KEYS["google_ads"]
    field = {f["name"]: f for f in PLATFORM_AUTH_FIELDS["google_ads"]}["developer_token"]
    assert field["required"] is False and field["secret"] is True and field["clearable"]
    assert "Explorer" in field["help"] and "sent only when filled" in field["help"]


def test_without_a_token_the_client_sends_no_developer_token_header():
    conn = GoogleAdsConnector.from_auth(AUTH)
    config = conn._client_config()
    # The library requires the key to exist; the cloud-org flag stops it being sent.
    assert config["developer_token"] == ""
    assert config["use_cloud_org_for_api_access"] is True
    built = GoogleAdsConnector.from_credentials({**AUTH, "customer_id": "1234567890"})
    assert built._client_config()["use_cloud_org_for_api_access"] is True


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_a_blank_token_counts_as_none(blank):
    conn = GoogleAdsConnector.from_auth({**AUTH, "developer_token": blank})
    assert conn._client_config()["use_cloud_org_for_api_access"] is True


def test_a_legacy_token_is_still_sent():
    conn = GoogleAdsConnector.from_auth({**AUTH, "developer_token": "LEGACY-tok"})
    config = conn._client_config()
    assert config["developer_token"] == "LEGACY-tok"
    assert "use_cloud_org_for_api_access" not in config


def _metadata_sent(config: dict) -> list[tuple[str, str]]:
    """Run the real library's metadata interceptor over one call; return the metadata."""
    interceptor_mod = pytest.importorskip(
        "google.ads.googleads.interceptors.metadata_interceptor")
    from google.ads.googleads import config as lib_config

    lib_config.validate_dict(config)  # the library accepts the dict as built
    interceptor = interceptor_mod.MetadataInterceptor(
        config["developer_token"], None, None, config.get("use_cloud_org_for_api_access"))
    details = SimpleNamespace(method="/m", timeout=None, metadata=[], credentials=None,
                              wait_for_ready=None)
    seen: list = []
    interceptor.intercept_unary_unary(
        lambda d, r: seen.append(list(d.metadata or [])), details, object())
    return seen[0]


def test_real_library_sends_no_token_header_when_blank():
    sent = _metadata_sent(GoogleAdsConnector.from_auth(AUTH)._client_config())
    assert not [k for k, _ in sent if k == "developer-token"]


def test_real_library_sends_the_legacy_token_when_filled():
    sent = _metadata_sent(
        GoogleAdsConnector.from_auth({**AUTH, "developer_token": "LEGACY"})._client_config())
    assert ("developer-token", "LEGACY") in sent


# --- error hints ------------------------------------------------------------------------------


@pytest.mark.parametrize("code,family", [
    ("CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION", "authorization_error"),
    ("ACTION_NOT_PERMITTED", "authorization_error"),
    ("CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION", "access_invitation_error"),  # any family
])
def test_test_access_errors_say_apply_for_explorer(code, family):
    exc = FakeGoogleAdsError([family], grpc_code="PERMISSION_DENIED")
    exc.args = (f"errors {{ error_code {{ {family}: {code} }} }}",)
    err = map_google_ads_exception(exc, entity_id="111")
    assert err.code is ConnectorErrorCode.CREDENTIALS_EXPIRED
    assert err.message.startswith(APPLY_FOR_EXPLORER_HINT)
    assert "Apply for Explorer access in your Cloud project" in err.message
    assert "google/ads-apis/overview" in err.message
    assert code in err.message  # the raw code stays visible after the hint
    assert err.entity_id == "111"


def test_grpc_only_error_with_the_code_is_hinted_too():
    exc = FakeGoogleAdsError([], grpc_code="PERMISSION_DENIED")
    exc.args = ("ACTION_NOT_PERMITTED",)
    assert map_google_ads_exception(exc).message.startswith(APPLY_FOR_EXPLORER_HINT)


def test_legacy_token_rejections_say_remove_the_token():
    for code in ("DEVELOPER_TOKEN_INVALID", "DEVELOPER_TOKEN_PROHIBITED"):
        hint = developer_token_hint(f"authorization_error: {code}")
        assert hint and "Remove the stored value" not in hint  # wording is generic
        assert "retired on 9 September 2026" in hint and "clear the Developer token" in hint


def test_no_hint_for_unrelated_errors():
    assert developer_token_hint("USER_PERMISSION_DENIED") is None
    plain = map_google_ads_exception(FakeGoogleAdsError(["authentication_error"]))
    assert plain.message.startswith("Google Ads rejected credentials")


def test_warning_text_describes_the_new_model():
    w = DEVELOPER_TOKEN_WARNING
    assert "Google Cloud project" in w and "Explorer" in w and "Test access" in w
    assert "no developer token is needed" in w
    assert "API Center" not in w and "MCC" not in w


# --- the slot form: a stored legacy token can be removed ------------------------------------


class _Form(dict):
    def get(self, key, default=None):  # Starlette FormData-like
        return super().get(key, default)


def test_clear_box_removes_a_stored_token_and_typing_wins():
    stored = {**AUTH, "client_type": "web", "developer_token": "OLD"}
    submitted = {f["name"]: "" for f in PLATFORM_AUTH_FIELDS["google_ads"]}
    submitted.update(client_id=AUTH["client_id"], client_type="web")
    # Blank without the box: kept.
    assert _merge_auth("google_ads", stored, submitted)["developer_token"] == "OLD"
    cleared = _cleared_fields("google_ads", _Form(clear_developer_token="1"))
    assert cleared == {"developer_token"}
    assert _merge_auth("google_ads", stored, submitted, cleared)["developer_token"] == ""
    # Other secrets are untouched by the box.
    assert _merge_auth("google_ads", stored, submitted, cleared)["client_secret"] == "GOCSPX-x"
    # A newly typed value wins over the box.
    typed = {**submitted, "developer_token": "NEW"}
    assert _merge_auth("google_ads", stored, typed, cleared)["developer_token"] == "NEW"


def test_only_clearable_fields_can_be_cleared():
    form = _Form(clear_client_secret="1", clear_refresh_token="1", clear_access_token="1")
    assert _cleared_fields("google_ads", form) == set()
    assert _cleared_fields("meta", form) == set()
