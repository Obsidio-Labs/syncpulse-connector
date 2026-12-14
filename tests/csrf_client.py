"""A browser-like UI test client: loopback Host, and the CSRF token on every POST.

The UI refuses a request whose Host is not allowlisted (``testserver`` is not) and a POST
without the page's CSRF token. :class:`UiClient` behaves like a browser on
``http://127.0.0.1:8181``: before each POST it loads a page, as the operator would have,
reads the ``<meta name="csrf-token">`` and sends it as the ``csrf_token`` form field. A test
that wants to send its own (or no) token passes ``csrf_token`` in ``data`` itself.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from fastapi.testclient import TestClient

UI_BASE = "http://127.0.0.1:8181"
_META = re.compile(r'<meta name="csrf-token" content="([^"]*)"')


def csrf_from(html: str) -> str | None:
    m = _META.search(html or "")
    return m.group(1) if m else None


def _fetch_token(get) -> str:
    """Load /settings (authenticated) or, through its redirects, /login or /setup."""
    r = get("/settings")
    for _ in range(3):
        if r.status_code in (301, 302, 303, 307):
            r = get(r.headers["location"])
            continue
        break
    token = csrf_from(r.text)
    if not token:
        raise AssertionError(f"no CSRF token on the page ({r.status_code}): {r.text[:200]}")
    return token


class UiClient(TestClient):
    def __init__(self, app, **kwargs: Any) -> None:
        kwargs.setdefault("base_url", UI_BASE)
        super().__init__(app, **kwargs)

    def csrf_token(self) -> str:
        return _fetch_token(lambda path: super(UiClient, self).request(
            "GET", path, follow_redirects=False))

    def request(self, method: str, url, *args: Any, **kwargs: Any):  # type: ignore[override]
        if method.upper() == "POST":
            data = dict(kwargs.get("data") or {})
            headers = {k.lower() for k in (kwargs.get("headers") or {})}
            if "csrf_token" not in data and "x-csrf-token" not in headers:
                data["csrf_token"] = self.csrf_token()
            kwargs["data"] = data
        return super().request(method, url, *args, **kwargs)


def add_csrf(client: httpx.Client, data: dict[str, Any]) -> dict[str, Any]:
    """The same for a plain httpx client (the E2E driver)."""
    if "csrf_token" in data:
        return data
    token = _fetch_token(lambda path: client.get(path, follow_redirects=False))
    return {**data, "csrf_token": token}


__all__ = ["UiClient", "UI_BASE", "csrf_from", "add_csrf"]
