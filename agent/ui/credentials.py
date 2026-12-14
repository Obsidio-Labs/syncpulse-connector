"""Credential routes: Sign in with Google, TikTok authorisation, Check access.

- ``POST /auth/{slot}/oauth/start``: a new pending sign-in (state bound to this session,
  slot and platform; PKCE for Google), then a page with the link to the provider and the
  "paste the URL you landed on" form. A page, not a redirect: the CSP's ``form-action
  'self'`` would block a form POST that redirects to another site.
- ``GET /oauth/google/callback``, ``GET /oauth/tiktok/callback``: public. The provider's
  redirect is cross-site, so the SameSite=Strict session cookie is not sent: the callback
  only parks the parameters on the pending sign-in and moves the browser to the same-site
  ``GET /oauth/finish?state=…`` (where the session is checked). The code never appears in
  another URL.
- ``POST /auth/{slot}/oauth/paste``: the fallback; the pasted address's parameters.
- ``GET /auth/{slot}/check``: who the auth is and what it reaches (Meta ``/me`` and
  ``/me/permissions``; Google Ads managers vs direct accounts; the account list).
- ``POST /auth/{slot}/google/manager``: the Google Ads manager (MCC) to use, chosen from
  the accounts the sign-in reaches.

Every step is an activity row (step, outcome, field names; never a code, verifier, secret
or token). The token exchanges are activity call rows too (path only).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from agent.activity.calls import call_scope
from agent.connectors.base import ConnectorError
from agent.engine.clock import ts
from agent.oauth import google as google_oauth
from agent.oauth import tiktok as tiktok_oauth
from agent.oauth.google import OAuthError
from agent.oauth.state import PendingAuth, Refusal, pkce_challenge

logger = logging.getLogger(__name__)

GOOGLE_PLATFORMS = ("google_ads", "dv360")
#: The callback parameters kept (anything else in the address is ignored).
_CALLBACK_PARAMS = ("state", "code", "auth_code", "scope", "error", "error_description")
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def provider_of(platform: str) -> str | None:
    if platform in GOOGLE_PLATFORMS:
        return "google"
    return "tiktok" if platform == "tiktok" else None


def callback_path(provider: str) -> str:
    return google_oauth.CALLBACK_PATH if provider == "google" else tiktok_oauth.CALLBACK_PATH


def redirect_uri_for(settings, host_header: str | None, provider: str,
                     client_type: str) -> str:
    """The redirect URI this sign-in uses. Raises :class:`OAuthError` when it can't work.

    Google Web client and TikTok with a public URL: ``OBSIDIO_UI_PUBLIC_URL``. Otherwise the
    loopback address the browser is on (so the session cookie matches), or 127.0.0.1 and the
    UI port when the browser is not on a loopback name (the paste fallback then applies).
    """
    path = callback_path(provider)
    public = settings.ui_public_url
    if provider == "google" and client_type == "web":
        if not public:
            raise OAuthError("no_public_url", (
                "A Web application OAuth client needs the connector's public address "
                "(OBSIDIO_UI_PUBLIC_URL), which is not set. For local or tunnel use, choose "
                "the Desktop app client type instead."))
        parts = urlsplit(public)
        if parts.scheme != "https" and (parts.hostname or "") not in _LOOPBACK_NAMES:
            raise OAuthError("public_url_not_https", (
                "Google accepts a Web client's redirect only over https (or on localhost). "
                f"The connector's public address is {public}."))
        return public.rstrip("/") + path
    if provider == "tiktok" and public:
        return public.rstrip("/") + path
    host = (host_header or "").strip()
    hostname = (urlsplit(f"//{host}").hostname or "") if host else ""
    if hostname in _LOOPBACK_NAMES:
        return f"http://{host}{path}"
    return f"http://127.0.0.1:{settings.ui_port}{path}"


def _params_from(source: Any) -> dict[str, str]:
    return {k: str(source.get(k) or "") for k in _CALLBACK_PARAMS if source.get(k)}


def parse_landing_url(text: str) -> dict[str, str]:
    """The callback parameters of a pasted address (or of a bare query string)."""
    text = (text or "").strip()
    if "?" in text:
        query = text.split("?", 1)[1]
    else:
        query = text
    query = query.split("#", 1)[0]
    return _params_from(dict(parse_qsl(query, keep_blank_values=False)))


def install(app: FastAPI, h: Any) -> None:
    """Register the routes. ``h`` carries the app's helpers (controller, settings, render,
    session_id, needs_wizard, field views)."""
    controller = h.controller
    settings = h.settings
    render = h.render
    states = controller.oauth_states

    def slot_or_none(slot_id: str, platforms: tuple[str, ...] | None = None) -> dict | None:
        slot = controller.resolve_auth_slot(slot_id)
        if slot is None or (platforms is not None and slot["platform"] not in platforms):
            return None
        return slot

    def result_page(request: Request, *, ok: bool, title: str, message: str,
                    slot: dict | None = None, status_code: int = 200, **extra: Any):
        return render(request, "oauth_result.html", status_code=status_code, ok=ok,
                      title=title, message=message, slot=slot, **extra)

    def refused(request: Request, refusal: str, *, where: str, provider: str | None = None):
        message = Refusal.MESSAGES.get(refusal, "This sign-in can't be used.")
        logger.warning("sign-in refused at %s: %s", where, refusal)
        controller.audit("oauth_refused", f"sign-in refused at {where}: {refusal}",
                         category="auth", result="rejected",
                         detail={"reason": refusal, "step": where, "provider": provider})
        return result_page(request, ok=False, title="Sign-in not completed", message=message,
                           status_code=400)

    # --- start ----------------------------------------------------------------------------

    @app.post("/auth/{slot_id}/oauth/start", response_class=HTMLResponse)
    async def oauth_start(request: Request, slot_id: str):
        slot = slot_or_none(slot_id, (*GOOGLE_PLATFORMS, "tiktok"))
        if slot is None:
            return RedirectResponse("/auth", status_code=303)
        platform = slot["platform"]
        provider = provider_of(platform)
        stored = controller.read_auth_slot(slot_id)
        if provider == "google":
            needed = ["client_id", "client_secret"]  # no developer token
        else:
            needed = ["app_id", "app_secret"]
        missing = [k for k in needed if not stored.get(k)]
        if missing:
            labels = ", ".join(h.field_label(platform, k) for k in missing)
            return h.auth_edit_page(request, slot, status_code=400,
                                    error=f"Save these first, then start the sign-in: {labels}.")
        client_type = str(stored.get("client_type") or "desktop")
        try:
            redirect_uri = redirect_uri_for(settings, request.headers.get("host"), provider,
                                            client_type)
        except OAuthError as exc:
            return h.auth_edit_page(request, slot, status_code=400, error=exc.message)
        pending = states.start(session_id=h.session_id(request) or "", slot_id=slot_id,
                               platform=platform, provider=provider,
                               redirect_uri=redirect_uri, pkce=provider == "google")
        if provider == "google":
            scopes = google_oauth.SCOPES[platform]
            url = google_oauth.authorization_url(
                client_id=str(stored["client_id"]), redirect_uri=redirect_uri,
                scopes=scopes, state=pending.state,
                code_challenge=pkce_challenge(pending.verifier or ""))
            scope_labels = [google_oauth.SCOPE_LABELS.get(s, s) for s in scopes]
        else:
            url = tiktok_oauth.authorization_url(app_id=str(stored["app_id"]),
                                                 redirect_uri=redirect_uri, state=pending.state)
            scope_labels = []
        controller.audit("oauth_started", f"{h.platform_label(platform)} sign-in started for "
                         f"slot {slot['label'] or slot_id}", category="auth",
                         platform=platform, result="ok",
                         detail={"slot_id": slot_id, "provider": provider,
                                 "client_type": client_type if provider == "google" else None,
                                 "redirect_uri": redirect_uri})
        return render(request, "oauth_start.html", slot=slot, platform=platform,
                      provider=provider, auth_url=url, redirect_uri=redirect_uri,
                      client_type=client_type, scope_labels=scope_labels,
                      platform_label=h.platform_label(platform))

    # --- the provider's redirect (public: no session cookie arrives with it) -------------

    async def callback(request: Request, provider: str):
        params = _params_from(request.query_params)
        state = params.pop("state", "")
        entry, refusal = states.park(state, params, provider=provider)
        if entry is None:
            return refused(request, refusal or Refusal.UNKNOWN, where="callback",
                           provider=provider)
        controller.audit("oauth_callback", f"{provider} redirected back for slot "
                         f"{entry.slot_id}" + (f" with error {params['error']}"
                                               if params.get("error") else ""),
                         category="auth", platform=entry.platform,
                         result="error" if params.get("error") else "ok",
                         detail={"slot_id": entry.slot_id, "provider": provider,
                                 "returned": sorted(params)})
        return render(request, "oauth_continue.html",
                      finish_url=f"/oauth/finish?state={quote(state, safe='')}")

    @app.get("/oauth/google/callback", response_class=HTMLResponse)
    async def google_callback(request: Request):
        return await callback(request, "google")

    @app.get("/oauth/tiktok/callback", response_class=HTMLResponse)
    async def tiktok_callback(request: Request):
        return await callback(request, "tiktok")

    # --- finishing (session-gated) -------------------------------------------------------

    @app.get("/oauth/finish", response_class=HTMLResponse)
    async def oauth_finish(request: Request):
        state = str(request.query_params.get("state") or "")
        entry, refusal = states.take(state, h.session_id(request))
        if entry is None:
            return refused(request, refusal or Refusal.UNKNOWN, where="finish")
        return await complete(request, entry, entry.parked or {})

    @app.post("/auth/{slot_id}/oauth/paste", response_class=HTMLResponse)
    async def oauth_paste(request: Request, slot_id: str):
        slot = slot_or_none(slot_id, (*GOOGLE_PLATFORMS, "tiktok"))
        if slot is None:
            return RedirectResponse("/auth", status_code=303)
        form = await request.form()
        params = parse_landing_url(str(form.get("landing_url", "")))
        state = params.pop("state", "")
        entry, refusal = states.take(state, h.session_id(request), slot_id=slot_id,
                                     params=params)
        if entry is None:
            return refused(request, refusal or Refusal.UNKNOWN, where="paste")
        controller.audit("oauth_pasted", f"sign-in address pasted for slot "
                         f"{slot['label'] or slot_id}", category="auth",
                         platform=slot["platform"], result="ok",
                         detail={"slot_id": slot_id, "returned": sorted(params)})
        return await complete(request, entry, params)

    async def complete(request: Request, entry: PendingAuth, params: dict[str, str]):
        slot = slot_or_none(entry.slot_id)
        if slot is None or slot["platform"] != entry.platform:
            return result_page(request, ok=False, title="Sign-in not completed",
                               message="The auth slot this sign-in was for no longer exists.",
                               status_code=400)
        platform = entry.platform
        label = h.platform_label(platform)

        def fail(kind: str, message: str, *, event: str = "oauth_failed", **detail: Any):
            logger.warning("%s sign-in for slot %s failed: %s", label, entry.slot_id, kind)
            controller.audit(event, f"{label} sign-in failed: {kind}", category="auth",
                             platform=platform, result="failed",
                             detail={"slot_id": entry.slot_id, "reason": kind, **detail})
            return result_page(request, ok=False, title=f"{label} sign-in not completed",
                               message=message, slot=slot, status_code=400)

        if params.get("error"):
            desc = params.get("error_description") or ""
            return fail(params["error"], (
                f"The sign-in was cancelled or refused on the {label} side "
                f"({params['error']}{': ' + desc if desc else ''}). Nothing was saved. Start "
                "it again and allow every permission asked for."), event="oauth_refused_by_user")
        stored = controller.read_auth_slot(entry.slot_id)
        endpoints = controller.oauth_endpoints
        now = ts(controller.clock.now())
        if entry.provider == "google":
            code = params.get("code")
            if not code:
                return fail("no_code", "The address has no sign-in code. Paste the full "
                                       "address of the page Google sent you to.")
            try:
                with call_scope(controller.activity, actor="operator",
                                purpose="google sign-in", platform=platform):
                    grant = await google_oauth.exchange_code(
                        platform=platform, client_id=str(stored.get("client_id") or ""),
                        client_secret=str(stored.get("client_secret") or ""), code=code,
                        verifier=entry.verifier or "", redirect_uri=entry.redirect_uri,
                        token_url=endpoints.google_token_url, transport=endpoints.transport)
            except OAuthError as exc:
                return fail(exc.kind, exc.message)
            missing = google_oauth.missing_scopes(platform, grant.scopes)
            if missing:
                shown = "; ".join(google_oauth.SCOPE_LABELS.get(s, s) for s in missing)
                return fail("scope_missing", (
                    f"Google granted the sign-in without this permission: {shown}. On Google's "
                    "consent screen every box must stay ticked. Nothing was saved: start the "
                    "sign-in again."), event="oauth_scope_missing", missing=missing)
            if not grant.refresh_token:
                return fail("no_refresh_token", (
                    "Google did not return a refresh token, so the connector could not keep "
                    "access. Remove the app's access at myaccount.google.com/permissions (for "
                    "the Google account you signed in with), then sign in again."))
            controller.update_auth_slot(
                entry.slot_id, {"refresh_token": grant.refresh_token,
                                "oauth_scopes": " ".join(sorted(grant.scopes)),
                                "oauth_signed_in_at": now},
                event="oauth_token_stored",
                summary=f"{label} sign-in stored a refresh token on slot "
                        f"{slot['label'] or entry.slot_id}")
        else:
            code = params.get("auth_code") or params.get("code")
            if not code:
                return fail("no_code", "The address has no auth_code. Paste the full address "
                                       "of the page TikTok sent you to.")
            try:
                with call_scope(controller.activity, actor="operator",
                                purpose="tiktok authorisation", platform=platform):
                    grant = await tiktok_oauth.exchange_auth_code(
                        app_id=str(stored.get("app_id") or ""),
                        secret=str(stored.get("app_secret") or ""), auth_code=code,
                        api_base=endpoints.tiktok_api_base, transport=endpoints.transport)
            except OAuthError as exc:
                return fail(exc.kind, exc.message)
            controller.update_auth_slot(
                entry.slot_id, {"access_token": grant.access_token,
                                "advertiser_ids": list(grant.advertiser_ids),
                                "oauth_signed_in_at": now},
                event="oauth_token_stored",
                summary=f"TikTok authorisation stored an access token and "
                        f"{len(grant.advertiser_ids)} advertiser id(s) on slot "
                        f"{slot['label'] or entry.slot_id}")
        health_ok, health_detail = await auth_check(entry.slot_id, platform,
                                                    purpose="sign-in check")
        controller.audit("oauth_completed", f"{label} sign-in completed; auth check: "
                         + ("valid" if health_ok else f"failed: {health_detail}"),
                         category="auth", platform=platform,
                         result="ok" if health_ok else "failed",
                         detail={"slot_id": entry.slot_id})
        return result_page(
            request, ok=True, title=f"{label} sign-in complete",
            message="The token is stored in the encrypted local store (it is never shown "
                    "again).", slot=controller.resolve_auth_slot(entry.slot_id),
            health_ok=health_ok, health_detail=health_detail)

    async def auth_check(slot_id: str, platform: str, *, purpose: str) -> tuple[bool, str]:
        connector, reason = controller.transient_auth_connector(slot_id)
        if connector is None:
            return False, reason or "could not build a connector"
        with call_scope(controller.activity, actor="operator", purpose=purpose,
                        platform=platform):
            try:
                result = await connector.auth_healthcheck()
            except Exception as exc:  # noqa: BLE001
                return False, f"healthcheck error: {type(exc).__name__}"
        if result.ok:
            return True, "auth valid"
        return False, (f"{result.code.value}: {result.detail}" if result.code is not None
                       else result.detail)

    # --- check access ----------------------------------------------------------------------

    @app.get("/auth/{slot_id}/check", response_class=HTMLResponse)
    async def auth_check_page(request: Request, slot_id: str):
        if (redirect := h.needs_wizard()) is not None:
            return redirect
        slot = slot_or_none(slot_id)
        if slot is None:
            return RedirectResponse("/auth", status_code=303)
        platform = slot["platform"]
        ctx: dict[str, Any] = {"slot": slot, "platform": platform,
                               "platform_label": h.platform_label(platform),
                               "report": None, "report_error": None, "roots": None,
                               "roots_error": None, "accounts": None}
        connector, reason = controller.transient_auth_connector(slot_id)
        ctx["health_ok"], ctx["health_detail"] = False, reason or ""
        if connector is not None:
            ctx["health_ok"], ctx["health_detail"] = await auth_check(
                slot_id, platform, purpose="check access")
            with call_scope(controller.activity, actor="operator", purpose="check access",
                            platform=platform):
                if ctx["health_ok"] and hasattr(connector, "token_report"):
                    try:
                        ctx["report"] = await connector.token_report()
                    except ConnectorError as exc:
                        ctx["report_error"] = f"{exc.code.value}: {exc.message}"
                if ctx["health_ok"] and hasattr(connector, "list_access_roots"):
                    try:
                        ctx["roots"] = await connector.list_access_roots()
                    except ConnectorError as exc:
                        ctx["roots_error"] = f"{exc.code.value}: {exc.message}"
            if ctx["health_ok"]:
                ctx["accounts"] = await controller.picker_accounts(
                    slot_id, refresh=request.query_params.get("refresh") == "1")
        report = ctx["report"]
        controller.audit(
            "auth_slot_checked", f"access checked for slot {slot['label'] or slot_id} "
            f"({platform}): " + ("auth valid" if ctx["health_ok"] else "auth failed")
            + (" (no ads_management: read only)" if report is not None
               and not report.can_switch else ""),
            category="auth", platform=platform,
            result="ok" if ctx["health_ok"] else "failed",
            detail={"slot_id": slot_id,
                    "permissions": list(report.granted) if report is not None else None,
                    "accounts": (len(ctx["accounts"].items) if ctx["accounts"] is not None
                                 and ctx["accounts"].ok else None)})
        return render(request, "auth_check.html", **ctx)

    @app.post("/auth/{slot_id}/google/manager")
    async def google_manager(request: Request, slot_id: str):
        slot = slot_or_none(slot_id, ("google_ads",))
        if slot is None:
            return RedirectResponse("/auth", status_code=303)
        form = await request.form()
        value = "".join(ch for ch in str(form.get("login_customer_id", "")) if ch not in "- ")
        if value and not value.isdigit():
            return RedirectResponse(f"/auth/{slot_id}/check", status_code=303)
        if value:
            controller.update_auth_slot(slot_id, {"login_customer_id": value},
                                        event="google_manager_set",
                                        summary=f"Google Ads manager {value} chosen for slot "
                                                f"{slot['label'] or slot_id}")
        else:
            controller.update_auth_slot(slot_id, {}, drop=("login_customer_id",),
                                        event="google_manager_set",
                                        summary=f"Google Ads slot {slot['label'] or slot_id} "
                                                "set to reach accounts directly (no manager)")
        return RedirectResponse(f"/auth/{slot_id}/check", status_code=303)


__all__ = ["install", "parse_landing_url", "provider_of", "redirect_uri_for"]
