"""Sign in with Google for Google Ads and DV360.

Always through the **customer's own OAuth client** (created once in their Google Cloud
project): a *Web application* client when the connector is reached through its public URL
(IAP), a *Desktop* client for local or tunnel use (loopback redirect). The flow:

1. :func:`authorization_url`: ``accounts.google.com`` with ``state``, PKCE S256,
   ``access_type=offline`` and ``prompt=consent`` (so Google returns a refresh token every
   time). The browser goes there; the connector never does.
2. :func:`exchange_code`: ``POST oauth2.googleapis.com/token`` with the code, the client
   and the PKCE verifier (the only server-side Google call here).
3. :func:`missing_scopes`: Google's granular consent lets the user untick a scope; every
   scope the platform needs must be in the *granted* list, else nothing is stored.

Errors are :class:`OAuthError` with a plain-language message. The code, verifier, secret
and tokens are never logged; the token POST is an activity call row (path only).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from agent.activity.calls import instrument
from agent.net import egress

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

ADWORDS_SCOPE = "https://www.googleapis.com/auth/adwords"
DV360_SCOPE = "https://www.googleapis.com/auth/display-video"
BID_MANAGER_SCOPE = "https://www.googleapis.com/auth/doubleclickbidmanager"

#: The scopes each platform's connector needs (control; DV360 also reads metrics).
SCOPES: dict[str, tuple[str, ...]] = {
    "google_ads": (ADWORDS_SCOPE,),
    "dv360": (DV360_SCOPE, BID_MANAGER_SCOPE),
}
#: What each scope is for, in the operator's words.
SCOPE_LABELS = {
    ADWORDS_SCOPE: "Google Ads (adwords): read and switch campaigns",
    DV360_SCOPE: "Display & Video 360 (display-video): read and switch insertion orders",
    BID_MANAGER_SCOPE: "Bid Manager (doubleclickbidmanager): DV360 reports",
}

CLIENT_TYPES = ("desktop", "web")
CALLBACK_PATH = "/oauth/google/callback"


class OAuthError(Exception):
    """A sign-in step failed. ``kind`` is a short machine name for the activity log."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class GoogleGrant:
    refresh_token: str | None
    scopes: frozenset[str]


def authorization_url(*, client_id: str, redirect_uri: str, scopes: tuple[str, ...],
                      state: str, code_challenge: str) -> str:
    query = urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    })
    return f"{GOOGLE_AUTH_URL}?{query}"


def missing_scopes(platform: str, granted: frozenset[str]) -> list[str]:
    return [s for s in SCOPES[platform] if s not in granted]


def _token_error(response: httpx.Response, redirect_uri: str) -> OAuthError:
    name, desc = "", ""
    try:
        body = response.json()
        if isinstance(body, dict):
            name = str(body.get("error") or "")
            desc = str(body.get("error_description") or "")
    except ValueError:
        pass
    shown = f"{name}: {desc}" if desc else (name or f"HTTP {response.status_code}")
    if name == "invalid_grant":
        return OAuthError("invalid_grant", (
            f"Google refused the sign-in code ({shown}). A code works once, for a few "
            "minutes, and only together with the sign-in that requested it. Start the "
            "sign-in again."))
    if name in ("invalid_client", "unauthorized_client"):
        return OAuthError(name, (
            f"Google did not accept the OAuth client ({shown}). Check that this auth slot "
            "holds the client ID and client secret of the same OAuth client, and that the "
            "client type matches (Web or Desktop)."))
    if name == "redirect_uri_mismatch":
        return OAuthError(name, (
            f"Google says the redirect URI does not match ({shown}). Add {redirect_uri} to "
            "the OAuth client's authorised redirect URIs, or switch the client type."))
    return OAuthError(name or "token_error",
                      f"Google's token endpoint answered with an error ({shown}).")


async def exchange_code(*, platform: str, client_id: str, client_secret: str, code: str,
                        verifier: str, redirect_uri: str, token_url: str = GOOGLE_TOKEN_URL,
                        transport: httpx.AsyncBaseTransport | None = None) -> GoogleGrant:
    """``POST /token`` (authorization_code grant with the PKCE verifier)."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    async with egress.client("google_oauth", platform=platform,
                             timeout=httpx.Timeout(30.0, connect=10.0),
                             transport=transport) as client:
        instrument(client, platform)
        try:
            response = await client.post(token_url, data=data,
                                         headers={"Accept": "application/json"})
        except egress.EgressRefusedError as exc:
            raise OAuthError("egress_refused", (
                f"The sign-in exchange was refused by this connector's egress allowlist "
                f"({exc.reason}).")) from exc
        except httpx.HTTPError as exc:
            raise OAuthError("unreachable", (
                f"Could not reach Google's token endpoint ({type(exc).__name__}). Check this "
                "machine's internet access, then start the sign-in again.")) from exc
    if not response.is_success:
        raise _token_error(response, redirect_uri)
    try:
        body = response.json()
    except ValueError as exc:
        raise OAuthError("bad_response", "Google's token endpoint returned an unreadable "
                                         "answer. Start the sign-in again.") from exc
    if not isinstance(body, dict):
        raise OAuthError("bad_response", "Google's token endpoint returned an unreadable "
                                         "answer. Start the sign-in again.")
    scopes = frozenset(str(body.get("scope") or "").split())
    refresh = body.get("refresh_token")
    return GoogleGrant(refresh_token=refresh if isinstance(refresh, str) and refresh else None,
                       scopes=scopes)


__all__ = ["ADWORDS_SCOPE", "BID_MANAGER_SCOPE", "CALLBACK_PATH", "CLIENT_TYPES",
           "DV360_SCOPE", "GOOGLE_AUTH_URL", "GOOGLE_TOKEN_URL", "GoogleGrant", "OAuthError",
           "SCOPES", "SCOPE_LABELS", "authorization_url", "exchange_code", "missing_scopes"]
