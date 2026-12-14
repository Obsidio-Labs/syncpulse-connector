"""A loopback fake of Google's OAuth token endpoint and TikTok's token exchange.

Real sockets on 127.0.0.1 (the netguard allows only loopback), served from a thread by
``http.server``. The "consent screen" is a method: a test reads the authorisation URL the
connector built, calls :meth:`FakeOAuth.google_consent` (what Google's page would do) to get
a code, then drives the connector's callback with it.

The token endpoint behaves like Google's: a code works once, only with the same client, the
same redirect URI and the PKCE verifier whose S256 matches the challenge; the response
carries the GRANTED scopes (granular consent may drop some) and a refresh token unless told
otherwise. TikTok's exchange answers HTTP 200 with ``code != 0`` on errors.

Every request is recorded (method, path, the NAMES of the form / JSON fields) so a test can
check what was sent without the fake keeping any value.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

GOOGLE_CLIENT_ID = "1234-fake.apps.googleusercontent.com"
GOOGLE_CLIENT_SECRET = "GOCSPX-fakeclientsecret-0005"
REFRESH_TOKEN = "1//0fake-refresh-token-s3cr3t-0006"
TIKTOK_APP_ID = "7000000000000000001"
TIKTOK_APP_SECRET = "tiktok-app-secret-s3cr3t-0007"
TIKTOK_TOKEN = "ab" * 20  # 40 hex, the TikTok token shape
TIKTOK_ADVERTISERS = ("7000000000000009506", "7000000000000000999")


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(
        b"=").decode()


@dataclass
class _GoogleCode:
    client_id: str
    redirect_uri: str
    challenge: str
    scopes: tuple[str, ...]
    refresh: bool
    used: bool = False


@dataclass
class FakeOAuth:
    requests: list[dict[str, Any]] = field(default_factory=list)
    google_codes: dict[str, _GoogleCode] = field(default_factory=dict)
    tiktok_codes: dict[str, bool] = field(default_factory=dict)  # code -> used
    google_secret: str = GOOGLE_CLIENT_SECRET
    tiktok_secret: str = TIKTOK_APP_SECRET
    tiktok_advertisers: tuple[str, ...] = TIKTOK_ADVERTISERS

    def __post_init__(self) -> None:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length).decode()
                ctype = self.headers.get("content-type", "")
                path = urlsplit(self.path).path
                if "json" in ctype:
                    body = json.loads(raw or "{}")
                else:
                    body = {k: v[0] for k, v in parse_qs(raw).items()}
                fake.requests.append({"method": "POST", "path": path,
                                      "fields": sorted(body)})
                if path == "/token":
                    status, payload = fake._google_token(body)
                elif path == "/open_api/v1.3/oauth2/access_token/":
                    status, payload = 200, fake._tiktok_token(body)
                else:
                    status, payload = 404, {"error": "not_found"}
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # --- lifecycle ------------------------------------------------------------------------

    def __enter__(self) -> FakeOAuth:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # --- "consent screens" --------------------------------------------------------------

    def google_consent(self, auth_url: str, *, grant: tuple[str, ...] | None = None,
                       refresh: bool = True) -> dict[str, str]:
        """What Google's page does: returns the redirect's query (state, code, scope)."""
        q = dict(parse_qsl(urlsplit(auth_url).query))
        assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
        assert q["access_type"] == "offline" and q["prompt"] == "consent"
        scopes = tuple(q["scope"].split()) if grant is None else grant
        code = "4/0Afake" + secrets.token_urlsafe(24)
        self.google_codes[code] = _GoogleCode(q["client_id"], q["redirect_uri"],
                                              q["code_challenge"], scopes, refresh)
        return {"state": q["state"], "code": code, "scope": " ".join(scopes)}

    def tiktok_consent(self, auth_url: str) -> dict[str, str]:
        q = dict(parse_qsl(urlsplit(auth_url).query))
        code = secrets.token_hex(20)
        self.tiktok_codes[code] = False
        return {"state": q["state"], "auth_code": code, "code": code}

    # --- endpoints ----------------------------------------------------------------------

    def _google_token(self, body: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if body.get("grant_type") != "authorization_code":
            return 400, {"error": "unsupported_grant_type"}
        if body.get("client_secret") != self.google_secret:
            return 401, {"error": "invalid_client", "error_description": "Unauthorized"}
        code = self.google_codes.get(body.get("code", ""))
        if code is None or code.used:
            return 400, {"error": "invalid_grant", "error_description": "Bad Request"}
        code.used = True
        if code.client_id != body.get("client_id"):
            return 401, {"error": "invalid_client", "error_description": "Unauthorized"}
        if code.redirect_uri != body.get("redirect_uri"):
            return 400, {"error": "redirect_uri_mismatch", "error_description": "Bad Request"}
        if s256(body.get("code_verifier", "")) != code.challenge:
            return 400, {"error": "invalid_grant", "error_description": "Invalid code verifier."}
        out: dict[str, Any] = {"access_token": "ya29.fake-access-token-not-kept-0008",
                               "expires_in": 3599, "token_type": "Bearer",
                               "scope": " ".join(code.scopes)}
        if code.refresh:
            out["refresh_token"] = REFRESH_TOKEN
        return 200, out

    def _tiktok_token(self, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("app_id") != TIKTOK_APP_ID or body.get("secret") != self.tiktok_secret:
            return {"code": 40001, "message": "app_id or secret is invalid", "data": {}}
        used = self.tiktok_codes.get(body.get("auth_code", ""))
        if used is None or used:
            return {"code": 40102, "message": "Auth code is invalid or expired", "data": {}}
        self.tiktok_codes[body["auth_code"]] = True
        return {"code": 0, "message": "OK", "request_id": "r1", "data": {
            "access_token": TIKTOK_TOKEN, "advertiser_ids": list(self.tiktok_advertisers),
            "scope": [4, 5, 10]}}


__all__ = ["FakeOAuth", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "REFRESH_TOKEN",
           "TIKTOK_APP_ID", "TIKTOK_APP_SECRET", "TIKTOK_TOKEN", "TIKTOK_ADVERTISERS", "s256"]
