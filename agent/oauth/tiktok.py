"""TikTok advertiser authorisation and token exchange.

The customer's own TikTok for Business developer app (its app ID and app secret, the secret
stored write-only and encrypted) authorises advertisers:

1. :func:`authorization_url`: TikTok's advertiser authorisation page with ``app_id``,
   ``state`` and the app's registered ``redirect_uri``. The browser goes there.
2. TikTok redirects back with ``auth_code`` (and ``state``); the callback captures it, or
   the operator pastes the address they landed on.
3. :func:`exchange_auth_code`: ``POST /open_api/v1.3/oauth2/access_token/`` (JSON
   ``app_id``, ``secret``, ``auth_code``) → a long-lived access token and the
   ``advertiser_ids`` it was granted. TikTok answers HTTP 200 even on errors: success is
   body ``code == 0``.

No new egress host: the exchange goes to ``business-api.tiktok.com``, already the
connector's TikTok host.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from agent.activity.calls import instrument
from agent.connectors.tiktok import TIKTOK_API_BASE
from agent.net import egress
from agent.oauth.google import OAuthError

TIKTOK_AUTH_URL = "https://business-api.tiktok.com/portal/auth"
CALLBACK_PATH = "/oauth/tiktok/callback"


@dataclass(frozen=True)
class TikTokGrant:
    access_token: str
    advertiser_ids: tuple[str, ...]
    scope: tuple[str, ...]


def authorization_url(*, app_id: str, redirect_uri: str, state: str) -> str:
    query = urlencode({"app_id": app_id, "state": state, "redirect_uri": redirect_uri})
    return f"{TIKTOK_AUTH_URL}?{query}"


async def exchange_auth_code(*, app_id: str, secret: str, auth_code: str,
                             api_base: str = TIKTOK_API_BASE,
                             transport: httpx.AsyncBaseTransport | None = None) -> TikTokGrant:
    async with egress.client("tiktok", platform="tiktok",
                             timeout=httpx.Timeout(30.0, connect=10.0),
                             transport=transport) as client:
        instrument(client, "tiktok")
        try:
            response = await client.post(
                f"{api_base.rstrip('/')}/oauth2/access_token/",
                json={"app_id": app_id, "secret": secret, "auth_code": auth_code})
        except egress.EgressRefusedError as exc:
            raise OAuthError("egress_refused", (
                f"The TikTok exchange was refused by this connector's egress allowlist "
                f"({exc.reason}).")) from exc
        except httpx.HTTPError as exc:
            raise OAuthError("unreachable", (
                f"Could not reach TikTok ({type(exc).__name__}). Check this machine's internet "
                "access, then authorise again.")) from exc
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise OAuthError("bad_response", f"TikTok returned an unreadable answer (HTTP "
                                         f"{response.status_code}). Authorise again.")
    code = body.get("code")
    if not response.is_success or code != 0:
        message = str(body.get("message") or "")
        raise OAuthError(f"tiktok_{code}", (
            f"TikTok refused the authorisation (code {code}: {message}). An authorisation "
            "code works once and expires soon; check that this slot holds the app ID and "
            "app secret of the app you authorised, then authorise again."))
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise OAuthError("no_token", "TikTok accepted the code but returned no access token. "
                                     "Authorise again.")
    ids = tuple(dict.fromkeys(str(a).strip() for a in data.get("advertiser_ids") or []
                              if str(a).strip()))
    scope = tuple(str(s) for s in data.get("scope") or [])
    return TikTokGrant(access_token=token, advertiser_ids=ids, scope=scope)


__all__ = ["CALLBACK_PATH", "TIKTOK_AUTH_URL", "TikTokGrant", "authorization_url",
           "exchange_auth_code"]
