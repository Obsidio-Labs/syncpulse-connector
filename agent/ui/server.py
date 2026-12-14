"""The embedded local UI: setup, dashboard, campaigns + mapping, auth slots.

Server-rendered Jinja2 HTML with HTMX (vendored, no CDN or build step) for the 5-second
auto-refresh of the dashboard and the Live Monitor. Partials live under ``/api/ui/``.

**Access.** Loopback only by default (``OBSIDIO_UI_BIND=127.0.0.1``). An opaque in-memory
session cookie (HttpOnly, SameSite=Strict) gates every route except ``/setup``, ``/login``,
``/static`` and ``/healthz``: with no admin password set it forces ``/setup``; otherwise an
unauthenticated request goes to ``/login``. Routes that need a configured connector redirect
to ``/wizard`` until a feed key is saved.

**Secrets are write-only.** A stored auth-slot secret is never rendered back, in any
page or partial. On save, a blank secret field keeps the stored value; Test connection uses
the typed values and falls back to the stored ones for blank secret fields. The feed key is
shown masked (last 4 characters) only.

**Mapping.** A campaign page plans a binding (auth slot + account +
triggered / untriggered ids), validates every new entity on the platform, and shows the
plan: every affected entity and what applying baseline does to it now, plus a warning when a
window of the campaign is open. Nothing is written or switched until the operator confirms;
the confirmation token is single-use and expires.

**Pickers.** ``/campaigns/{ref}/pick/{platform}`` lists the slot's accounts (one
dropdown) and the account's entities with one radio group per row (Triggered /
Untriggered / Not mapped, so both roles or a duplicate can't be picked); rows that
can't be mapped are greyed with the reason; a "Paste IDs" disclosure feeds the same
plan. The lists are read-only platform calls, logged as the operator's, cached in memory
only (``AgentController.pickers``). Check and preview still validates every entity.

**Security.** See :mod:`agent.ui.security`. Every request:
Host allowlist (DNS rebinding; ``/healthz`` exempt), then for a POST the Origin check and the
CSRF token (the session's synchroniser token, or the pre-login cookie token on ``/setup`` and
``/login``), then the session gate. Every response carries the CSP (no inline script or
style), ``Referrer-Policy: same-origin``, ``no-store``, ``DENY``, ``nosniff``, and on the https
public URL HSTS (cookies are then ``Secure`` with the ``__Host-`` prefix). Logins are
throttled. The first admin password needs the one-time setup token whenever the UI is
reachable beyond loopback. The IAP user header is a display label only.

**Credentials.** Google Ads and DV360 slots sign in with Google
through the customer's own OAuth client (Web or Desktop); TikTok slots authorise
advertisers through the customer's own developer app; Meta slots are checked after the
paste (``/me``, ``/me/permissions``, ad accounts). See :mod:`agent.ui.credentials`. The
``/checklist`` page shows what is done and what is next.

**Activity log.** Every request runs with an operator context (client address,
IAP label) so the operator's actions are attributed in the persistent log: logins (failed
ones too), setup, password changes, sign-out-everywhere, auth-slot create / edit (field
names only) / delete / test, mapping plan / apply, key checks, exports and integrity checks.
``/activity`` lists the log with filters; the export (CSV or JSONL, streamed) and the
integrity check are POSTs, so they need the session and its CSRF token.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from agent import consent as consent_store
from agent import golive
from agent.activity import query as activity_query
from agent.activity.calls import call_scope
from agent.activity.recorder import KINDS, reset_operator_context, set_operator_context
from agent.checklist import DEVELOPER_TOKEN_WARNING, build_checklist, progress
from agent.connectors.validation import normalize_account_id as compare_account_id
from agent.engine.pickers import NOT_MAPPED, TRIGGERED, UNTRIGGERED, entity_rows, roles_from_form
from agent.oauth import google as google_oauth
from agent.reports import engine as report_engine
from agent.reports import export as report_export
from agent.runtime import (
    FEED_KEY_PREFIX,
    SIGN_IN_FACT_FIELDS,
    SIGN_IN_TOKEN_FIELD,
    SLOT_PLATFORMS,
    AgentController,
    KeyValidation,
    parse_id_list,
)
from agent.storage.encrypted_store import StoreError
from agent.ui import credentials
from agent.ui.auth import (
    MIN_PASSWORD_LENGTH,
    SESSION_ABSOLUTE_LIFETIME,
    SESSION_COOKIE,
    AdminPassword,
    SessionManager,
)
from agent.ui.security import (
    CONTENT_SECURITY_POLICY,
    HSTS,
    REFERRER_POLICY,
    SAFE_METHODS,
    LoginThrottle,
    RequestPolicy,
    SetupToken,
    log_setup_token,
)
from agent.ui.timefmt import to_ro

logger = logging.getLogger(__name__)

_UI_DIR = Path(__file__).parent
_TEMPLATES_DIR = _UI_DIR / "templates"
_STATIC_DIR = _UI_DIR / "static"

# Path prefixes reachable without a session (everything else redirects to /login or /setup).
_PUBLIC_PREFIXES = ("/static/", "/setup", "/login", "/healthz",
                    # The OAuth providers' redirects arrive without the SameSite=Strict
                    # session cookie; the callback only parks them (agent/ui/credentials.py).
                    "/oauth/google/callback", "/oauth/tiktok/callback")
#: The background polls: they need a session but never count as activity.
_POLL_PATHS = frozenset({"/api/ui/dashboard", "/api/ui/monitor"})
#: POSTs made before login: their CSRF token is the pre-login cookie's (double submit).
_PREAUTH_POSTS = frozenset({"/setup", "/login"})
#: The pre-login CSRF cookie and the secure-cookie prefix.
PREAUTH_COOKIE = "obsidio_ui_preauth"
_SECURE_PREFIX = "__Host-"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"


class CsrfRejectedError(Exception):
    """A POST without the right CSRF token."""

# AUTH field shapes for the /auth slot form. These hold ONLY auth, no account id (Google
# customer_id / Meta ad_account_id / DV360 and TikTok advertiser_id): the account is part of
# each campaign mapping. ``secret`` fields are write-only. ``help`` renders as muted
# helper text.
_NO_DASHES_HELP = "Enter digits only, no dashes (e.g. 1234567890, not 123-456-7890)."
_CLIENT_TYPE_FIELD = {
    "name": "client_type",
    "label": "OAuth client type",
    "required": False,
    "secret": False,
    "choices": [
        ("desktop", "Desktop app: the connector is used on this machine or through a tunnel"),
        ("web", "Web application: the connector is reached at its public address (IAP)"),
    ],
    "help": "The type you chose when you created the OAuth client in Google Cloud.",
}
_GOOGLE_REFRESH_FIELD = {
    "name": "refresh_token", "label": "OAuth refresh token", "required": False,
    "secret": True, "token": True,
    "help": "Filled by Sign in with Google (below). You can also paste a refresh token "
            "obtained elsewhere for this same OAuth client.",
}
PLATFORM_AUTH_FIELDS: dict[str, list[dict]] = {
    "google_ads": [
        {"name": "developer_token", "label": "Developer token (legacy, optional)",
         "required": False, "secret": True, "clearable": True,
         "help": "Leave blank. Google retired developer tokens on 9 September 2026: access now "
                 "comes from your Google Cloud project (apply for Explorer access there). Only "
                 "fill this if your company still uses a token from before; it is sent only "
                 "when filled."},
        _CLIENT_TYPE_FIELD,
        {"name": "client_id", "label": "OAuth client ID", "required": True, "secret": False},
        {"name": "client_secret", "label": "OAuth client secret", "required": True, "secret": True},
        _GOOGLE_REFRESH_FIELD,
        {
            "name": "login_customer_id",
            "label": "Manager (MCC) customer ID",
            "required": False,
            "secret": False,
            "help": "Optional: the manager (MCC) account this auth manages accounts through. "
                    "After signing in, choose it on the Check access page instead of typing "
                    "it. Leave blank if the accounts are accessed directly. " + _NO_DASHES_HELP,
        },
    ],
    "meta": [
        {"name": "access_token", "label": "System-user access token",
         "required": True, "secret": True},
    ],
    "dv360": [
        _CLIENT_TYPE_FIELD,
        {"name": "client_id", "label": "OAuth client ID", "required": True, "secret": False},
        {"name": "client_secret", "label": "OAuth client secret", "required": True, "secret": True},
        _GOOGLE_REFRESH_FIELD,
        {
            "name": "partner_id",
            "label": "Partner ID",
            "required": False,
            "secret": False,
            "help": "Optional: the DV360 Partner (manager-level) id. Non-secret and used by no "
                    "API call (every call scopes on the advertiser), so it can be left blank.",
        },
    ],
    "tiktok": [
        {"name": "app_id", "label": "Developer app ID", "required": False, "secret": False,
         "help": "From your own TikTok for Business developer app (My Apps)."},
        {"name": "app_secret", "label": "Developer app secret", "required": False,
         "secret": True,
         "help": "Needed to authorise advertisers here and to list their names."},
        {
            "name": "access_token",
            "label": "Access token",
            "required": False,
            "secret": True,
            "token": True,
            "help": "Filled by Authorise advertisers (below). You can also paste a long-lived "
                    "Marketing API token you obtained with your own app.",
        },
    ],
}
#: Alternatives where no single field is required: one of these groups must be complete.
_REQUIRED_ONE_OF: dict[str, list[tuple[str, ...]]] = {
    "tiktok": [("app_id", "app_secret"), ("access_token",)],
}
#: The field a sign-in's token is bound to: when it changes, the old token is dropped
#: (a refresh token or a TikTok token only works with the client or app that issued it).
_TOKEN_BOUND_TO = {"google_ads": "client_id", "dv360": "client_id", "tiktok": "app_id"}


def _field_label(platform: str, name: str) -> str:
    for f in PLATFORM_AUTH_FIELDS.get(platform, []):
        if f["name"] == name:
            return f["label"]
    return name


#: Human-readable platform names for headings and prompts.
PLATFORM_LABELS: dict[str, str] = {
    "google_ads": "Google Ads", "meta": "Meta", "dv360": "DV360", "tiktok": "TikTok",
}

#: What the mapped entity is on each platform, and its account's name.
PLATFORM_ENTITY: dict[str, dict[str, str]] = {
    "google_ads": {"entity": "campaign", "account": "Customer ID (no dashes)"},
    "meta": {"entity": "campaign", "account": "Ad account ID (without act_)"},
    "dv360": {"entity": "insertion order", "account": "Advertiser ID"},
    "tiktok": {"entity": "campaign", "account": "Advertiser ID"},
}


def _cookie_name(base: str, secure: bool) -> str:
    return _SECURE_PREFIX + base if secure else base


def _set_cookie(response: Response, base: str, value: str, *, secure: bool) -> None:
    """HttpOnly, SameSite=Strict, Path=/. On the https public URL: Secure and the
    ``__Host-`` prefix (no Domain, so no sibling host can set or read it)."""
    response.set_cookie(_cookie_name(base, secure), value, httponly=True, samesite="strict",
                        secure=secure, path="/")


def _delete_cookies(response: Response, base: str) -> None:
    response.delete_cookie(base, path="/")
    response.delete_cookie(_SECURE_PREFIX + base, path="/", secure=True, httponly=True,
                           samesite="strict")


def _field_views(platform: str, stored: dict, submitted: dict | None = None) -> list[dict]:
    """The form fields for a slot. Secret values are NEVER filled in: only whether a
    value is stored. Non-secret fields show the submitted value, else the stored one."""
    out = []
    for f in PLATFORM_AUTH_FIELDS[platform]:
        if f["secret"]:
            value = ""
        elif submitted is not None:
            value = submitted.get(f["name"], "")
        else:
            value = str(stored.get(f["name"], ""))
        if f.get("choices") and value not in {c for c, _ in f["choices"]}:
            value = f["choices"][0][0]
        out.append({**f, "value": value, "stored": bool(stored.get(f["name"]))})
    return out


def _cleared_fields(platform: str, form) -> set[str]:
    """The ``clearable`` secret fields whose "Remove the stored value" box is ticked
    (``clear_<name>``; the legacy Google Ads developer token)."""
    return {f["name"] for f in PLATFORM_AUTH_FIELDS[platform]
            if f.get("clearable") and form.get(f"clear_{f['name']}")}


def _merge_auth(platform: str, stored: dict, submitted: dict[str, str],
                cleared: set[str] = frozenset()) -> dict[str, str]:
    """A blank secret field keeps the stored value; everything else is as submitted.
    A ``clearable`` field in ``cleared`` is emptied (unless a new value was typed)."""
    values: dict[str, str] = {}
    for f in PLATFORM_AUTH_FIELDS[platform]:
        value = submitted.get(f["name"], "")
        if f["name"] in cleared and not value:
            values[f["name"]] = ""
            continue
        if f["secret"] and not value and stored.get(f["name"]):
            value = str(stored[f["name"]])
        values[f["name"]] = value
    return values


def create_app(controller: AgentController, *, session_time_source=None) -> FastAPI:
    """Build the UI FastAPI app bound to a live :class:`AgentController`.

    ``session_time_source`` is a test seam: a ``Callable[[], datetime]`` driving session
    expiry and the login throttle, so those paths are testable without real elapsed time.
    """
    settings = controller.settings
    admin = AdminPassword(settings.store_dir)
    sessions = SessionManager(
        idle_timeout=min(timedelta(hours=settings.ui_session_hours), SESSION_ABSOLUTE_LIFETIME),
        time_source=session_time_source,
    )
    policy = RequestPolicy(settings)
    throttle = LoginThrottle(now=session_time_source) if session_time_source else LoginThrottle()
    setup_token = SetupToken(settings.store_dir)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    # Render every human-facing timestamp in Romania time (Europe/Bucharest): a DISPLAY
    # transformation only; internal time handling stays UTC (see agent/ui/timefmt.py).
    templates.env.filters["ro_time"] = to_ro
    templates.env.globals["platform_labels"] = PLATFORM_LABELS
    templates.env.globals["platform_entity"] = PLATFORM_ENTITY
    templates.env.filters["fig"] = _fig
    templates.env.filters["cost"] = _fig_cost
    templates.env.filters["uplift"] = _fig_uplift
    templates.env.globals["report_roles"] = report_engine.ROLES

    app = FastAPI(title="SyncPulse Connector", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    app.state.controller = controller
    app.state.sessions = sessions
    app.state.throttle = throttle
    app.state.policy = policy

    # The one-time setup token, when the UI is reachable beyond loopback.
    if admin.is_set():
        setup_token.consume()  # a leftover from an interrupted setup is useless now
    elif settings.ui_setup_token_required:
        new_token = setup_token.ensure()
        if new_token is not None:
            log_setup_token(new_token, settings, setup_token.path)
        else:
            logger.warning("setting the first admin password needs the setup token saved in "
                           "%s (printed in the log when it was created)", setup_token.path)

    def token_required() -> bool:
        return settings.ui_setup_token_required or setup_token.exists()

    def secure(request: Request) -> bool:
        return policy.secure_request(request.headers.get("host"))

    def session_id(request: Request) -> str | None:
        override = getattr(request.state, "sid", None)
        if override:
            return override
        return request.cookies.get(_cookie_name(SESSION_COOKIE, secure(request)))

    def client_of(request: Request) -> tuple[str, str | None]:
        peer = request.client.host if request.client else None
        return (policy.client_ip(peer, request.headers),
                policy.iap_user(peer, request.headers))

    def start_session(request: Request, response: Response) -> str:
        sessions.destroy(session_id(request))  # never keep a pre-login id (fixation)
        sid = sessions.create()
        request.state.sid = sid
        _set_cookie(response, SESSION_COOKIE, sid, secure=secure(request))
        return sid

    def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        token = sessions.csrf_token(session_id(request))
        new_preauth = None
        if token is None:
            token = getattr(request.state, "preauth", None) or request.cookies.get(
                _cookie_name(PREAUTH_COOKIE, secure(request)))
            if not token or len(token) < 32:
                token = new_preauth = secrets.token_urlsafe(32)
            request.state.preauth = token
        response = templates.TemplateResponse(
            request, name, {"settings": settings, "csrf_token": token, **ctx},
            status_code=status_code)
        if new_preauth is not None:
            _set_cookie(response, PREAUTH_COOKIE, new_preauth, secure=secure(request))
        return response

    def refuse(request: Request, status_code: int, title: str, message: str) -> Response:
        if request.headers.get("hx-request") == "true":
            return Response(message, status_code=status_code, media_type="text/plain")
        return render(request, "error.html", status_code=status_code, title=title,
                      message=message)

    @app.middleware("http")
    async def security_gate(request: Request, call_next):
        path = request.url.path
        host = request.headers.get("host")
        origin_ok, origin_reason = True, ""
        if request.method not in SAFE_METHODS:
            origin_ok, origin_reason = policy.unsafe_request_origin_ok(request.headers, host)
        peer = request.client.host if request.client else None
        op_token = set_operator_context(policy.client_ip(peer, request.headers),
                                        policy.iap_user(peer, request.headers))
        try:
            return await _gate(request, call_next, path, host, origin_ok, origin_reason)
        finally:
            reset_operator_context(op_token)

    async def _gate(request: Request, call_next, path: str, host: str | None, origin_ok: bool,
                    origin_reason: str) -> Response:
        if path != "/healthz" and not policy.host_allowed(host):
            # DNS rebinding / an unexpected name: refuse before anything else runs.
            logger.warning("refused a request for host %r (not in the UI host allowlist)",
                           host)
            response: Response = Response("Invalid Host header", status_code=400,
                                          media_type="text/plain")
        elif not origin_ok:
            logger.warning("refused a cross-origin %s %s: %s", request.method, path,
                           origin_reason)
            response = refuse(request, 403, "Request refused",
                              "This request did not come from the connector's own pages, so "
                              "it was refused. Open the connector's page and try again.")
        elif any(path == p or path.startswith(p) for p in _PUBLIC_PREFIXES):
            response = await call_next(request)
        elif not admin.is_set():
            response = _redirect(request, "/setup")
        elif not sessions.validate(session_id(request), touch=path not in _POLL_PATHS):
            response = _redirect(request, "/login")
        else:
            response = await call_next(request)
        # Nothing here may be cached by the browser, framed, or run inline code.
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", REFERRER_POLICY)
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if policy.secure_request(host):
            response.headers.setdefault("Strict-Transport-Security", HSTS)
        return response

    async def csrf_protect(request: Request) -> None:
        """Every POST carries the session's synchroniser token (form field or the
        X-CSRF-Token header htmx sends); before login, the pre-login cookie's token."""
        if request.method in SAFE_METHODS:
            return
        sent = request.headers.get(CSRF_HEADER)
        if not sent and "form" in (request.headers.get("content-type") or ""):
            sent = str((await request.form()).get(CSRF_FIELD, "")) or None
        expected = [sessions.csrf_token(session_id(request))]
        if request.url.path in _PREAUTH_POSTS:
            expected.append(request.cookies.get(_cookie_name(PREAUTH_COOKIE, secure(request))))
        if not sent or not any(e and secrets.compare_digest(sent, e) for e in expected):
            raise CsrfRejectedError()

    app.router.dependencies.append(Depends(csrf_protect))

    @app.exception_handler(CsrfRejectedError)
    async def csrf_rejected(request: Request, exc: CsrfRejectedError):
        logger.warning("refused %s %s: missing or wrong CSRF token", request.method,
                       request.url.path)
        return refuse(request, 403, "Page expired",
                      "This form was out of date (or did not come from the connector's own "
                      "pages), so nothing was done. Reload the page and try again.")

    def needs_wizard() -> RedirectResponse | None:
        if not controller.runtime_ready():
            return RedirectResponse("/wizard", status_code=303)
        return None

    def throttled(request: Request, template: str, wait: float, **ctx) -> HTMLResponse:
        return render(request, template, status_code=429,
                      error=f"Too many failed attempts. Try again in {math.ceil(wait)} s.",
                      **ctx)

    def note_failure(kind: str, client: str, iap: str | None) -> None:
        throttle.failure(client, iap_user=iap)
        who = client + (f" (IAP user {iap})" if iap else "")
        logger.warning("failed %s from %s", kind, who)
        controller.audit("login_failed", f"failed {kind} from {who}", category="login",
                         result="failed", detail={"check": kind})

    # --- health (unauthenticated, for container probes) ---------------------------------

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        # Closer alive + connector.db readable; the feed state never fails it. Minimal
        # body; the details are on the authenticated /api/health.
        health = controller.runtime_health()
        if health["status"] == "setup":
            body = {"status": "setup"}
        else:
            body = {"status": "ok" if health["ok"] else "unhealthy"}
        return JSONResponse(body, status_code=200 if health["ok"] else 503)

    @app.get("/api/health")
    async def api_health() -> JSONResponse:
        health = controller.runtime_health()
        health["feed"] = controller.feed_state()
        health["version"] = settings.agent_version
        health["egress"] = controller.egress_status()
        return JSONResponse(health, status_code=200 if health["ok"] else 503)

    # --- first-run setup: admin password ------------------------------------------------

    def setup_page(request: Request, status_code: int = 200, **ctx) -> HTMLResponse:
        return render(request, "setup.html", status_code=status_code,
                      min_length=MIN_PASSWORD_LENGTH, token_required=token_required(),
                      token_path=str(setup_token.path), **ctx)

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_get(request: Request):
        if admin.is_set():
            return RedirectResponse("/login", status_code=303)
        if token_required() and (new := setup_token.ensure()) is not None:
            log_setup_token(new, settings, setup_token.path)  # the file had been removed
        return setup_page(request)

    @app.post("/setup")
    async def setup_post(request: Request):
        if admin.is_set():
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        client, iap = client_of(request)
        if token_required():
            if (wait := throttle.retry_after(client)) is not None:
                return throttled(request, "setup.html", wait, min_length=MIN_PASSWORD_LENGTH,
                                 token_required=True, token_path=str(setup_token.path))
            if (new := setup_token.ensure()) is not None:
                log_setup_token(new, settings, setup_token.path)
            if not setup_token.matches(str(form.get("setup_token", ""))):
                note_failure("setup-token check", client, iap)
                return setup_page(request, status_code=403,
                                  error="The setup token is missing or wrong. Copy it from the "
                                        "connector's log or from the file named below.")
        password = str(form.get("password", ""))
        confirm = str(form.get("confirm", ""))
        error = None
        if len(password) < MIN_PASSWORD_LENGTH:
            error = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        elif password != confirm:
            error = "Passwords do not match."
        if error:
            return setup_page(request, error=error)
        admin.set_password(password)
        setup_token.consume()
        controller.audit("admin_password_set", f"admin password set from {client}",
                         category="login", result="ok",
                         detail={"setup_token_required": token_required()})
        resp = RedirectResponse("/wizard", status_code=303)
        start_session(request, resp)
        return resp

    # --- login / logout -----------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_get(request: Request):
        if not admin.is_set():
            return RedirectResponse("/setup", status_code=303)
        if sessions.validate(session_id(request)):
            return RedirectResponse("/", status_code=303)
        return render(request, "login.html")

    @app.post("/login")
    async def login_post(request: Request):
        if not admin.is_set():
            return RedirectResponse("/setup", status_code=303)
        form = await request.form()
        password = str(form.get("password", ""))
        client, iap = client_of(request)
        if (wait := throttle.retry_after(client)) is not None:
            logger.warning("login from %s refused: throttled for %.0f s more", client, wait)
            controller.audit("login_throttled", f"login from {client} refused: throttled for "
                             f"{math.ceil(wait)} s more", category="login", result="rejected")
            return throttled(request, "login.html", wait)
        ok = await throttle.check(lambda: admin.verify(password))
        if ok is None:
            return render(request, "login.html", status_code=429,
                          error="The connector is busy checking other logins. Try again in a "
                                "few seconds.")
        if not ok:
            note_failure("admin login", client, iap)
            return render(request, "login.html", error="Incorrect password.")
        throttle.success(client)
        who = client + (f" (IAP user {iap})" if iap else "")
        logger.info("admin login from %s", who)
        controller.audit("login", f"admin login from {who}", category="login", result="ok")
        resp = RedirectResponse("/", status_code=303)
        start_session(request, resp)
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        controller.audit("logout", f"logged out from {client_of(request)[0]}",
                         category="login", result="ok")
        sessions.destroy(session_id(request))
        resp = RedirectResponse("/login", status_code=303)
        _delete_cookies(resp, SESSION_COOKIE)
        return resp

    # --- wizard: the feed key, checked against the feed ---------------------------------

    @app.get("/wizard", response_class=HTMLResponse)
    async def wizard_get(request: Request):
        if controller.runtime_ready():
            return render(request, "wizard_done.html", already=True,
                          developer_token_warning=DEVELOPER_TOKEN_WARNING)
        return render(request, "wizard_step1.html", feed_url=settings.feed_url)

    @app.post("/wizard/step1")
    async def wizard_step1(request: Request):
        if controller.runtime_ready():
            return RedirectResponse("/wizard", status_code=303)
        form = await request.form()
        api_key = str(form.get("api_key", "")).strip()
        save_anyway = form.get("save_anyway") == "1"
        check = await controller.validate_api_key(api_key)
        error = None
        offer_anyway = False
        if check.result == KeyValidation.BAD_FORMAT:
            error = (f"That doesn't look like an {FEED_KEY_PREFIX}… key. Paste the key "
                     "exactly as Obsidio gave it to you.")
        elif check.result == KeyValidation.AUTH_REJECTED:
            error = f"The feed rejected this key ({check.detail}). Nothing was saved."
        elif check.result == KeyValidation.VERSION_MISMATCH:
            error = "The feed needs a newer connector. Update the connector, then try again."
        elif check.result == KeyValidation.UNREACHABLE and not save_anyway:
            error = (f"Could not reach the feed at {settings.feed_url} to check the key "
                     f"({check.detail}). Check this machine's internet access and proxy, then "
                     "try again, or save the key unchecked.")
            offer_anyway = True
        if error:
            return render(request, "wizard_step1.html", error=error, offer_anyway=offer_anyway,
                          feed_url=settings.feed_url)
        try:
            await controller.configure_from_wizard(api_key=api_key)
        except StoreError as exc:
            return render(request, "wizard_step1.html", error=str(exc),
                          feed_url=settings.feed_url)
        return render(request, "wizard_done.html", check=check,
                      developer_token_warning=DEVELOPER_TOKEN_WARNING)

    # --- dashboard ----------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return render(request, "dashboard.html", snapshot=controller.dashboard_snapshot(),
                      login_failures=throttle.stats())

    @app.get("/api/ui/dashboard", response_class=HTMLResponse)
    async def dashboard_partial(request: Request):
        return render(request, "_dashboard.html", snapshot=controller.dashboard_snapshot(),
                      login_failures=throttle.stats())

    @app.post("/api/ui/ack-gap", response_class=HTMLResponse)
    async def ack_gap(request: Request):
        controller.acknowledge_gap()
        return render(request, "_dashboard.html", snapshot=controller.dashboard_snapshot(),
                      login_failures=throttle.stats())

    @app.post("/api/ui/repaste-key", response_class=HTMLResponse)
    async def repaste_key(request: Request):
        form = await request.form()
        key = str(form.get("api_key", "")).strip()
        try:
            check = await controller.repaste_api_key(key)
        except StoreError as exc:
            message = ("error", str(exc))
        else:
            if check.result == KeyValidation.BAD_FORMAT:
                message = ("error", f"That doesn't look like an {FEED_KEY_PREFIX}… key. The "
                                    "stored key was left unchanged.")
            elif check.result == KeyValidation.AUTH_REJECTED:
                message = ("error", f"The feed rejected this key ({check.detail}). The stored "
                                    "key was left unchanged.")
            elif check.result == KeyValidation.VERSION_MISMATCH:
                message = ("error", "This connector needs updating before any key will work.")
            elif check.result == KeyValidation.UNREACHABLE:
                message = ("warn", "Key saved, but the feed could not be reached to check it "
                                   f"({check.detail}). Reconnecting.")
            else:
                message = ("ok", "Key accepted by the feed and saved. Reconnecting.")
        return render(request, "_dashboard.html", snapshot=controller.dashboard_snapshot(),
                      repaste_message=message, login_failures=throttle.stats())

    # --- campaigns + mapping ------------------------------------------------------------

    @app.get("/campaigns", response_class=HTMLResponse)
    async def campaigns_list(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return render(request, "campaigns.html", campaigns=controller.campaigns(),
                      running=controller.runtime_running())

    def campaign_page(request: Request, ref: str, *, status_code: int = 200, **extra: Any):
        campaign = controller.campaign(ref)
        if campaign is None:
            return RedirectResponse("/campaigns", status_code=303)
        slots = {p: controller.auth_slots(p) for p in SLOT_PLATFORMS}
        return render(request, "campaign.html", status_code=status_code, campaign=campaign,
                      platforms=SLOT_PLATFORMS, slots=slots,
                      consent=controller.metric_consent(ref),
                      shares_ids_sentence=consent_store.SHARES_IDS_SENTENCE,
                      confirm_sentence=consent_store.CONFIRM_SENTENCE,
                      metric_labels=consent_store.LABELS, **extra)

    @app.get("/campaigns/{ref}", response_class=HTMLResponse)
    async def campaign_get(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return campaign_page(request, ref)

    @app.post("/campaigns/{ref}/metrics", response_class=HTMLResponse)
    async def campaign_metrics(request: Request, ref: str):
        """Store the metric-sharing ticks: an addition waits for the
        confirm page; a removal applies at once (and queues a withdrawal)."""
        if (redirect := needs_wizard()) is not None:
            return redirect
        if not controller.runtime_running() or controller.campaign(ref) is None:
            return RedirectResponse("/campaigns", status_code=303)
        form = await request.form()
        metrics = [str(m) for m in form.getlist("metric")]
        try:
            change = controller.save_metric_consent(ref, metrics)
        except consent_store.ConsentError as exc:
            return campaign_page(request, ref, status_code=400,
                                 consent_error=f"Nothing was saved: {exc}.")
        if change is None:
            return campaign_page(request, ref, consent_notice="Metric sharing unchanged.")
        if change.added:
            # Nothing new is sent before the operator confirms it.
            return RedirectResponse(f"/campaigns/{quote(ref, safe='')}/sharing",
                                    status_code=303)
        if change.withdrawal_queued:
            notice = ("Removed: " + ", ".join(change.removed) + ". They are no longer sent, "
                      "and Obsidio is being asked to delete what it received of them.")
        elif change.after:
            notice = "Removed: " + ", ".join(change.removed) + ". They are no longer sent."
        else:
            notice = "Metric sharing turned off for this campaign. Nothing had been sent."
        return campaign_page(request, ref, consent_notice=notice)

    def sharing_confirm_page(request: Request, ref: str, *, status_code: int = 200,
                             error: str | None = None):
        campaign = controller.campaign(ref)
        preview = controller.sharing_preview(ref)
        if campaign is None or preview is None:
            return RedirectResponse("/campaigns", status_code=303)
        return render(request, "sharing_confirm.html", status_code=status_code, ref=ref,
                      campaign=campaign, preview=preview, error=error,
                      shares_ids_sentence=consent_store.SHARES_IDS_SENTENCE,
                      dry_run_sentence=consent_store.DRY_RUN_SENTENCE)

    @app.get("/campaigns/{ref}/sharing", response_class=HTMLResponse)
    async def sharing_confirm_get(request: Request, ref: str):
        """The "Confirm and start sharing" page."""
        if (redirect := needs_wizard()) is not None:
            return redirect
        return sharing_confirm_page(request, ref)

    @app.post("/campaigns/{ref}/sharing/confirm", response_class=HTMLResponse)
    async def sharing_confirm_post(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        if not controller.runtime_running() or controller.campaign(ref) is None:
            return RedirectResponse("/campaigns", status_code=303)
        form = await request.form()
        expected = [str(m) for m in form.getlist("expected")]
        try:
            confirmed = controller.confirm_metric_sharing(ref, expected)
        except consent_store.ConsentError as exc:
            return sharing_confirm_page(request, ref, status_code=409,
                                        error=f"Nothing was confirmed: {exc}.")
        return campaign_page(request, ref, consent_notice=(
            "Sharing confirmed: " + ", ".join(confirmed.effective) + ". The stored figures are "
            "being sent now, and again after every metrics pull."))

    def pick_url(ref: str, platform: str, slot_id: str = "", account: str = "") -> str:
        query = urlencode({k: v for k, v in (("slot", slot_id), ("account", account)) if v})
        url = f"/campaigns/{quote(ref, safe='')}/pick/{platform}"
        return f"{url}?{query}" if query else url

    @app.get("/campaigns/{ref}/pick/{platform}", response_class=HTMLResponse)
    async def campaign_pick(request: Request, ref: str, platform: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        if platform not in SLOT_PLATFORMS or not controller.runtime_running():
            return RedirectResponse(f"/campaigns/{quote(ref, safe='')}", status_code=303)
        campaign = controller.campaign(ref)
        if campaign is None:
            return RedirectResponse("/campaigns", status_code=303)
        params = request.query_params
        slots = controller.auth_slots(platform)
        slot_ids = [x["slot_id"] for x in slots]
        binding = campaign["bindings"].get(platform)
        slot_id = str(params.get("slot") or "") or (binding["auth_slot_id"] if binding else "")
        if slot_id not in slot_ids:
            slot_id = slot_ids[0] if slot_ids else ""
        accounts = await controller.picker_accounts(slot_id) if slot_id else None

        typed = str(params.get("account_other") or "").strip()
        account = typed or str(params.get("account") or "").strip()
        if not account:
            # No account chosen (first visit, or the slot just changed): the saved account
            # of this slot, or the only usable one.
            if binding and binding["auth_slot_id"] == slot_id:
                account = binding["account_id"]
            elif accounts is not None and accounts.ok:
                usable = [a for a in accounts.items if a.selectable]
                if len(usable) == 1:
                    account = usable[0].account_id
        account = compare_account_id(platform, account) if account else ""
        entities = (await controller.picker_entities(slot_id, account)
                    if slot_id and account else None)

        saved: dict[str, str] = {}
        saved_names: dict[str, str | None] = {}
        same_account = bool(binding) and compare_account_id(
            platform, binding["account_id"]) == account
        if binding and same_account:
            saved = {e: TRIGGERED for e in binding["triggered"]}
            saved.update({e: UNTRIGGERED for e in binding["untriggered"]})
            saved_names = binding["names"]
        listed_ok = entities is not None and entities.ok
        rows = entity_rows(
            platform, entities.items if listed_ok else (), saved=saved,
            saved_names=saved_names,
            elsewhere=controller.mapped_elsewhere(ref, platform, account) if account else {},
            campaign_names={c["campaign_ref"]: c["campaign_name"]
                            for c in controller.campaigns()},
            listed_ok=listed_ok,
        )
        in_list = accounts is not None and accounts.ok and any(
            a.account_id == account for a in accounts.items)
        return render(
            request, "picker.html", campaign=campaign, platform=platform, slots=slots,
            slot_id=slot_id, accounts=accounts, account=account,
            account_typed=account if account and not in_list else "",
            entities=entities, rows=rows, binding=binding,
            account_changes=bool(binding) and bool(account) and not same_account,
            roles=(TRIGGERED, UNTRIGGERED, NOT_MAPPED),
            pickable=sum(1 for r in rows if not r.greyed),
        )

    @app.post("/campaigns/{ref}/pick/{platform}/refresh")
    async def campaign_pick_refresh(request: Request, ref: str, platform: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        form = await request.form()
        slot_id = str(form.get("slot", ""))
        account = str(form.get("account", "")).strip()
        slot = controller.resolve_auth_slot(slot_id) if slot_id else None
        if platform in SLOT_PLATFORMS and slot is not None and slot["platform"] == platform:
            controller.refresh_pickers(slot_id, platform=platform, campaign_ref=ref)
        return RedirectResponse(pick_url(ref, platform, slot_id, account), status_code=303)

    @app.post("/campaigns/{ref}/plan", response_class=HTMLResponse)
    async def campaign_plan(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        if not controller.runtime_running():
            return RedirectResponse("/campaigns", status_code=303)
        form = await request.form()
        platform = str(form.get("platform", ""))
        if platform not in SLOT_PLATFORMS:
            return RedirectResponse(f"/campaigns/{ref}", status_code=303)
        submitted = {k: str(form.get(k, "")).strip()
                     for k in ("auth_slot_id", "account_id", "triggered", "untriggered")}
        # The picker's radios (role:<id>) and the "Paste IDs" fields feed one selection; a
        # conflict between them is refused by the plan like any other.
        picked_t, picked_u = roles_from_form(form)
        triggered = list(dict.fromkeys([*picked_t, *parse_id_list(submitted["triggered"])]))
        untriggered = list(dict.fromkeys([*picked_u, *parse_id_list(submitted["untriggered"])]))
        token, plan = await controller.plan_mapping(
            ref, platform, auth_slot_id=submitted["auth_slot_id"],
            account_id=submitted["account_id"], triggered=", ".join(triggered),
            untriggered=", ".join(untriggered),
        )
        back_url = (pick_url(ref, platform, submitted["auth_slot_id"], submitted["account_id"])
                    if form.get("from_picker") else f"/campaigns/{ref}")
        return render(request, "mapping_confirm.html", plan=plan, token=token,
                      campaign=controller.campaign(ref), submitted=submitted,
                      back_url=back_url)

    @app.post("/campaigns/{ref}/delete-plan", response_class=HTMLResponse)
    async def campaign_delete_plan(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        if not controller.runtime_running():
            return RedirectResponse("/campaigns", status_code=303)
        form = await request.form()
        platform = str(form.get("platform", ""))
        if platform not in SLOT_PLATFORMS:
            return RedirectResponse(f"/campaigns/{ref}", status_code=303)
        token, plan = await controller.plan_mapping_delete(ref, platform)
        return render(request, "mapping_confirm.html", plan=plan, token=token,
                      campaign=controller.campaign(ref), submitted=None)

    @app.post("/campaigns/{ref}/apply", response_class=HTMLResponse)
    async def campaign_apply(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        if not controller.runtime_running():
            return RedirectResponse("/campaigns", status_code=303)
        form = await request.form()
        token = str(form.get("token", ""))
        plan, result = await controller.apply_mapping(token)
        if plan is not None and plan.campaign_ref != ref:
            ref = plan.campaign_ref
        return render(request, "mapping_result.html", plan=plan, result=result,
                      campaign=controller.campaign(ref))

    # --- auth slots (local, write-only secrets) -----------------------------------------

    # --- local reports (read-only) ---------------------------------------------

    def report_params(params) -> tuple[dict[str, str], str | None]:
        form = {k: str(params.get(k, "") or "").strip() for k in ("platform", "from", "to")}
        if form["platform"] and form["platform"] not in SLOT_PLATFORMS:
            return form, "Unknown platform."
        for key in ("from", "to"):
            if form[key]:
                try:
                    if len(form[key]) != 10:
                        raise ValueError
                    date.fromisoformat(form[key])
                except ValueError:
                    return form, f"'{key}' must be a date (YYYY-MM-DD)."
        if form["from"] and form["to"] and form["from"] > form["to"]:
            return form, "'from' is after 'to'."
        return form, None

    def range_text(form: dict[str, str]) -> str:
        if not form["from"] and not form["to"]:
            return "all stored days"
        return f"{form['from'] or 'first day'} to {form['to'] or 'last day'}"

    def platform_text(form: dict[str, str]) -> str:
        return PLATFORM_LABELS.get(form["platform"], form["platform"]) or "all platforms"

    @app.get("/reports", response_class=HTMLResponse)
    async def reports_list(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        items = controller.report_list()
        controller.audit("reports_viewed", "report list viewed", category="report",
                         detail={"campaigns": len(items)})
        return render(request, "reports.html", items=items,
                      running=controller.runtime_running())

    @app.get("/reports/{ref}", response_class=HTMLResponse)
    async def report_view(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        form, error = report_params(request.query_params)
        if error:
            return refuse(request, 400, "Report refused", error)
        report = controller.campaign_report(
            ref, platform=form["platform"] or None, date_from=form["from"] or None,
            date_to=form["to"] or None)
        if report is None or (report.campaign is None and not report.all_platforms):
            return RedirectResponse("/reports", status_code=303)
        controller.audit(
            "report_viewed", f"report viewed: {platform_text(form)}, {range_text(form)}",
            category="report", campaign_ref=ref, platform=form["platform"] or None,
            detail={"from": form["from"] or None, "to": form["to"] or None})
        return render(request, "report.html", report=report, form=form,
                      range_text=range_text(form))

    @app.post("/reports/{ref}/refresh", response_class=HTMLResponse)
    async def report_refresh(request: Request, ref: str):
        """Refresh now: one account's pull, at most once per 15 min per account."""
        if (redirect := needs_wizard()) is not None:
            return redirect
        form = await request.form()
        platform = str(form.get("platform", "") or "")
        account = str(form.get("account", "") or "").strip()
        if platform not in SLOT_PLATFORMS or not account:
            return refuse(request, 400, "Refresh refused", "Unknown platform or account.")
        if not controller.runtime_running():
            return refuse(request, 409, "Refresh refused", "The connector is not running.")
        ok, message = controller.refresh_account(platform, account)
        report = controller.campaign_report(ref)
        if report is None or (report.campaign is None and not report.all_platforms):
            return RedirectResponse("/reports", status_code=303)
        form_view = {"platform": "", "from": "", "to": ""}
        return render(request, "report.html", status_code=200 if ok else 429, report=report,
                      form=form_view, range_text=range_text(form_view),
                      refresh_notice=("ok" if ok else "error",
                                      f"{PLATFORM_LABELS.get(platform, platform)} account "
                                      f"{account}: {message}"))

    @app.post("/reports/{ref}/export")
    async def report_export_csv(request: Request, ref: str):
        if (redirect := needs_wizard()) is not None:
            return redirect
        form, error = report_params(await request.form())
        if error:
            return refuse(request, 400, "Export refused", error)
        report = controller.campaign_report(
            ref, platform=form["platform"] or None, date_from=form["from"] or None,
            date_to=form["to"] or None)
        if report is None or (report.campaign is None and not report.all_platforms):
            return refuse(request, 404, "Export refused",
                          "No report for this campaign (or the runtime is not running).")
        rows = report_export.report_rows(report)
        controller.audit(
            "report_exported",
            f"report exported as CSV: {len(rows)} row(s), {platform_text(form)}, "
            f"{range_text(form)}",
            category="report", result="ok", campaign_ref=ref,
            platform=form["platform"] or None,
            detail={"format": "csv", "rows": len(rows), "from": form["from"] or None,
                    "to": form["to"] or None})
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        name = (f"obsidio-report-{ref[:8]}-{form['platform'] or 'all'}-"
                f"{form['from'] or 'start'}-{form['to'] or 'end'}-{stamp}.csv")
        return StreamingResponse(report_export.to_csv(rows),
                                 media_type="text/csv; charset=utf-8", headers={
                                     "Content-Disposition": f'attachment; filename="{name}"',
                                     "X-Report-Rows": str(len(rows))})

    @app.get("/auth", response_class=HTMLResponse)
    async def auth_list(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        slots = [
            {**slot, "platform_label": PLATFORM_LABELS.get(slot["platform"], slot["platform"]),
             "has_form": slot["platform"] in PLATFORM_AUTH_FIELDS,
             "sign_in": slot["platform"] in SIGN_IN_TOKEN_FIELD}
            for slot in controller.auth_slots()
        ]
        return render(request, "auth_slots.html", slots=slots, platforms=SLOT_PLATFORMS)

    @app.post("/auth/new")
    async def auth_new(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        form = await request.form()
        platform = str(form.get("platform", ""))
        label = str(form.get("label", "")).strip()[:80]
        if platform not in SLOT_PLATFORMS:
            return RedirectResponse("/auth", status_code=303)
        slot_id = controller.create_auth_slot(platform, label)
        return RedirectResponse(f"/auth/{slot_id}", status_code=303)

    def auth_edit_page(request: Request, slot: dict, *, submitted: dict | None = None,
                       error: str | None = None, status_code: int = 200):
        platform = slot["platform"]
        stored = controller.read_auth_slot(slot["slot_id"])
        provider = credentials.provider_of(platform)
        client_type = str(stored.get("client_type") or "desktop")
        redirect_uri, redirect_error = None, None
        if provider is not None:
            try:
                redirect_uri = credentials.redirect_uri_for(
                    settings, request.headers.get("host"), provider, client_type)
            except google_oauth.OAuthError as exc:
                redirect_error = exc.message
        # The Web-client redirect URI is shown next to the client-type choice,
        # whatever is saved, so it can be registered in Google Cloud before the first save.
        web_redirect_uri, web_redirect_error = None, None
        if provider == "google":
            try:
                web_redirect_uri = credentials.redirect_uri_for(
                    settings, request.headers.get("host"), provider, "web")
            except google_oauth.OAuthError as exc:
                web_redirect_error = exc.message
        return render(
            request, "auth_edit.html", status_code=status_code,
            slot_id=slot["slot_id"], platform=platform,
            platform_label=PLATFORM_LABELS.get(platform, platform),
            label=slot["label"], fields=_field_views(platform, stored, submitted),
            configured=slot["configured"], error=error,
            in_use=controller.slot_in_use(slot["slot_id"]),
            slot=controller.resolve_auth_slot(slot["slot_id"]), provider=provider,
            client_type=client_type, redirect_uri=redirect_uri, redirect_error=redirect_error,
            web_redirect_uri=web_redirect_uri, web_redirect_error=web_redirect_error,
            public_url=settings.ui_public_url,
            scope_labels=[google_oauth.SCOPE_LABELS[x]
                          for x in google_oauth.SCOPES.get(platform, ())],
            developer_token_warning=DEVELOPER_TOKEN_WARNING,
            saved=request.query_params.get("saved") == "1",
        )

    @app.get("/auth/{slot_id}", response_class=HTMLResponse)
    async def auth_edit_get(request: Request, slot_id: str):
        slot = controller.resolve_auth_slot(slot_id)
        if slot is None or slot["platform"] not in PLATFORM_AUTH_FIELDS:
            return RedirectResponse("/auth", status_code=303)
        return auth_edit_page(request, slot)

    @app.post("/auth/{slot_id}")
    async def auth_edit_post(request: Request, slot_id: str):
        slot = controller.resolve_auth_slot(slot_id)
        if slot is None or slot["platform"] not in PLATFORM_AUTH_FIELDS:
            return RedirectResponse("/auth", status_code=303)
        platform = slot["platform"]  # server-resolved, never trusted from the form
        spec = PLATFORM_AUTH_FIELDS[platform]
        form = await request.form()
        submitted = {f["name"]: str(form.get(f["name"], "")).strip() for f in spec}
        stored = controller.read_auth_slot(slot_id)
        values = _merge_auth(platform, stored, submitted, _cleared_fields(platform, form))
        missing = [f["label"] for f in spec if f["required"] and not values.get(f["name"])]
        if missing:
            return auth_edit_page(request, slot, submitted=submitted,
                                  error="Required: " + ", ".join(missing), status_code=400)
        groups = _REQUIRED_ONE_OF.get(platform)
        if groups and not any(all(values.get(k) for k in g) for g in groups):
            wanted = " or ".join(" + ".join(_field_label(platform, k) for k in g)
                                 for g in groups)
            return auth_edit_page(request, slot, submitted=submitted,
                                  error=f"Required: {wanted}.", status_code=400)
        # The facts a sign-in left (granted scopes, when, TikTok advertiser ids)
        # stay; a token issued for another OAuth client / app goes, unless one was typed.
        facts = {k: stored[k] for k in SIGN_IN_FACT_FIELDS if k in stored}
        bound = _TOKEN_BOUND_TO.get(platform)
        token_field = SIGN_IN_TOKEN_FIELD.get(platform)
        if (bound and token_field and stored.get(bound)
                and values.get(bound) != stored.get(bound) and not submitted.get(token_field)):
            values[token_field] = ""
            facts = {}
        controller.save_auth_slot(slot_id, {**values, **facts})
        if platform == "meta":
            # Meta: check the pasted token right away (who, permissions, ad accounts).
            return RedirectResponse(f"/auth/{slot_id}/check", status_code=303)
        return RedirectResponse(f"/auth/{slot_id}?saved=1", status_code=303)

    @app.post("/auth/{slot_id}/test", response_class=HTMLResponse)
    async def auth_test(request: Request, slot_id: str):
        # AUTH-ONLY test through a FRESH, UNCACHED connector: the typed values, with blank
        # secret fields falling back to the stored ones. Nothing is saved or cached.
        slot = controller.resolve_auth_slot(slot_id)
        if slot is None or slot["platform"] not in PLATFORM_AUTH_FIELDS:
            return render(request, "_test_result.html", ok=False, detail="unknown auth slot")
        platform = slot["platform"]
        registry = controller.registry()
        if registry is None:
            return render(request, "_test_result.html", ok=False, detail="store not open")
        form = await request.form()
        spec = PLATFORM_AUTH_FIELDS[platform]
        submitted = {f["name"]: str(form.get(f["name"], "")).strip() for f in spec}
        values = _merge_auth(platform, controller.read_auth_slot(slot_id), submitted,
                             _cleared_fields(platform, form))
        auth = {k: v for k, v in values.items() if v != ""}
        missing = [f["label"] for f in spec if f["required"] and f["name"] not in auth]
        if missing:
            return render(request, "_test_result.html", ok=False,
                          detail="Missing: " + ", ".join(missing))
        try:
            connector = registry.build_transient_auth(platform, auth)
        except ValueError as exc:
            controller.audit("auth_slot_tested", f"Test connection ({platform}): could not "
                             f"build a connector: {exc}", category="auth", platform=platform,
                             result="failed", detail={"slot_id": slot_id})
            return render(request, "_test_result.html", ok=False, detail=str(exc))
        with call_scope(controller.activity, actor="operator", purpose="test connection",
                        platform=platform):
            try:
                result = await connector.auth_healthcheck()
                ok = result.ok
                detail = "auth valid" if ok else result.detail
                if not ok and result.code is not None:
                    detail = f"{result.code.value}: {result.detail}"
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"healthcheck error: {type(exc).__name__}"
        controller.audit("auth_slot_tested", f"Test connection ({platform}): "
                         + ("auth valid" if ok else f"failed: {detail}"), category="auth",
                         platform=platform, result="ok" if ok else "failed",
                         detail={"slot_id": slot_id,
                                 "fields_typed": sorted(k for k, v in submitted.items() if v)})
        return render(request, "_test_result.html", ok=ok, detail=detail, auth_only=True)

    @app.get("/auth/{slot_id}/delete", response_class=HTMLResponse)
    async def auth_delete_get(request: Request, slot_id: str):
        # GET only renders the confirmation; the POST deletes (a prefetch can't wipe a slot).
        slot = controller.resolve_auth_slot(slot_id)
        if slot is None:
            return RedirectResponse("/auth", status_code=303)
        return render(
            request, "auth_delete.html",
            slot_id=slot_id,
            platform_label=PLATFORM_LABELS.get(slot["platform"], slot["platform"]),
            label=slot["label"], in_use=controller.slot_in_use(slot_id),
        )

    @app.post("/auth/{slot_id}/delete")
    async def auth_delete_post(request: Request, slot_id: str):
        controller.delete_auth_slot(slot_id)
        return RedirectResponse("/auth", status_code=303)

    # --- credentials: sign-in flows and Check access -----------------------

    credentials.install(app, SimpleNamespace(
        controller=controller, settings=settings, render=render, session_id=session_id,
        needs_wizard=needs_wizard, auth_edit_page=auth_edit_page, field_label=_field_label,
        platform_label=lambda p: PLATFORM_LABELS.get(p, p)))

    # --- setup checklist ----------------------------------------------------

    @app.get("/checklist", response_class=HTMLResponse)
    async def checklist(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        items = build_checklist(controller)
        done, total = progress(items)
        return render(request, "checklist.html", items=items, done=done, total=total)

    # --- go-live checks (read-only, no switch) ----------------------

    @app.get("/checklist/go-live", response_class=HTMLResponse)
    async def golive_page(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return render(request, "golive.html", local=golive.local_checks(controller),
                      probes=None)

    @app.post("/checklist/go-live/platforms", response_class=HTMLResponse)
    async def golive_platforms(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        probes = await golive.platform_checks(controller)
        return render(request, "golive.html", local=golive.local_checks(controller),
                      probes=probes)

    # --- live monitor -------------------------------------------------------------------

    @app.get("/monitor", response_class=HTMLResponse)
    async def monitor_view(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return render(request, "monitor.html", events=controller.recent_window_events())

    @app.get("/api/ui/monitor", response_class=HTMLResponse)
    async def monitor_partial(request: Request):
        return render(request, "_monitor.html", events=controller.recent_window_events())

    # --- activity log ------------------------------------------------

    def activity_filter(params) -> tuple[activity_query.ActivityFilter | None, dict, str | None]:
        form = {k: str(params.get(k, "") or "").strip() for k in
                ("from", "to", "campaign", "platform", "kind")}
        form["mutating"] = "1" if str(params.get("mutating", "")) in ("1", "on", "true") else ""
        if form["platform"] and form["platform"] not in SLOT_PLATFORMS:
            form["platform"] = ""
        if form["kind"] and form["kind"] not in KINDS:
            form["kind"] = ""
        try:
            flt = activity_query.make_filter(
                day_from=form["from"] or None, day_to=form["to"] or None,
                campaign_ref=form["campaign"] or None, platform=form["platform"] or None,
                kind=form["kind"] or None, mutating_only=bool(form["mutating"]))
        except ValueError:
            return None, form, "Dates must be YYYY-MM-DD."
        return flt, form, None

    def activity_page(request: Request, *, verify=None, status_code: int = 200):
        db = controller.db
        flt, form, error = activity_filter(request.query_params)
        before = request.query_params.get("before")
        before_id = int(before) if before and before.isdigit() else None
        rows: list[dict] = []
        next_before = None
        total = 0
        head = None
        if db is not None and flt is not None:
            controller.flush_activity()
            rows, next_before = activity_query.page(db, flt, before_id=before_id)
            total = activity_query.count(db, flt)
            head = activity_query.head(db)
        names = {c["campaign_ref"]: c.get("campaign_name") for c in controller.campaigns()}
        query = {k: v for k, v in form.items() if v}
        return render(request, "activity.html", status_code=status_code, rows=rows,
                      form=form, error=error, next_before=next_before, total=total,
                      head=head, names=names, query=query, kinds=KINDS,
                      platforms=SLOT_PLATFORMS, running=db is not None, verify=verify,
                      page_size=activity_query.PAGE_SIZE)

    @app.get("/activity", response_class=HTMLResponse)
    async def activity_view(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        return activity_page(request)

    @app.post("/activity/verify", response_class=HTMLResponse)
    async def activity_verify(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        result = controller.verify_activity()
        if result is not None:
            logger.log(logging.INFO if result.ok else logging.ERROR,
                       "activity log integrity: %s", result.describe())
            controller.audit("activity_verified", result.describe(), category="config",
                             result="ok" if result.ok else "failed",
                             detail={"rows": result.rows, "first_bad_id": result.first_bad_id})
        return activity_page(request, verify=result)

    @app.post("/activity/export")
    async def activity_export(request: Request):
        if (redirect := needs_wizard()) is not None:
            return redirect
        db = controller.db
        form_data = await request.form()
        flt, form, error = activity_filter(form_data)
        fmt = str(form_data.get("format", "csv"))
        omit = str(form_data.get("omit_personal", "")) in ("1", "on", "true")
        if db is None or flt is None or fmt not in ("csv", "jsonl"):
            return refuse(request, 400, "Export refused",
                          error or "Choose CSV or JSONL; the connector runtime must be running.")
        controller.flush_activity()
        # Pinned to the rows that exist now, so the file holds exactly the rows counted.
        head = activity_query.head(db)
        flt = dataclasses.replace(flt, max_id=head["id"] if head else 0)
        rows = activity_query.count(db, flt)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        name = f"obsidio-activity-{form['from'] or 'start'}-{form['to'] or 'now'}-{stamp}.{fmt}"
        stream = (activity_query.stream_csv(db, flt, omit_personal=omit) if fmt == "csv"
                  else activity_query.stream_jsonl(db, flt, omit_personal=omit))

        async def body():
            async for chunk in stream:
                yield chunk
            controller.audit(
                "activity_exported",
                f"activity log exported as {fmt.upper()}: {rows} row(s) up to row "
                f"{flt.max_id}" + (f", {form['from'] or '…'} to {form['to'] or '…'}"
                                   if form["from"] or form["to"] else ", all dates")
                + (", IP addresses and emails omitted" if omit else ""),
                category="config", result="ok",
                detail={"format": fmt, "rows": rows, "up_to_id": flt.max_id,
                        "omit_personal": omit,
                        "filter": {k: v for k, v in form.items() if v}})


        media = "text/csv; charset=utf-8" if fmt == "csv" else "application/x-ndjson"
        return StreamingResponse(body(), media_type=media, headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Activity-Rows": str(rows),
        })

    # --- settings -----------------------------------------------------------------------

    def settings_page(request: Request, **extra):
        return _settings_with(request, render, controller, settings, sessions,
                              iap_user=client_of(request)[1], **extra)

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_get(request: Request):
        return settings_page(request)

    @app.post("/settings/password")
    async def change_password(request: Request):
        form = await request.form()
        current = str(form.get("current", ""))
        new = str(form.get("new", ""))
        confirm = str(form.get("confirm", ""))
        client, iap = client_of(request)
        if (wait := throttle.retry_after(client)) is not None:
            return settings_page(request, error="Too many failed attempts. Try again in "
                                                f"{math.ceil(wait)} s.")
        ok = await throttle.check(lambda: admin.verify(current))
        error = None
        if ok is None:
            error = "The connector is busy checking other logins. Try again in a few seconds."
        elif not ok:
            note_failure("password check (Settings)", client, iap)
            error = "Current password is incorrect."
        elif len(new) < MIN_PASSWORD_LENGTH:
            error = f"New password must be at least {MIN_PASSWORD_LENGTH} characters."
        elif new != confirm:
            error = "New passwords do not match."
        if error:
            return settings_page(request, error=error)
        admin.set_password(new)
        # A password change ends every session; this browser gets a fresh one.
        sessions.rotate_all()
        controller.audit("admin_password_changed", f"admin password changed from {client}; "
                         "every session signed out", category="login", result="ok")
        logger.info("admin password changed from %s; all UI sessions rotated", client)
        sid = sessions.create()
        request.state.sid = sid
        response = settings_page(
            request, notice="Admin password changed. Every other browser was signed out.")
        _set_cookie(response, SESSION_COOKIE, sid, secure=secure(request))
        return response

    @app.post("/settings/max-window")
    async def settings_max_window(request: Request):
        """The local maximum window length, 1-60 min, stored in connector.db; applies
        to new frames only."""
        form = await request.form()
        clear = form.get("clear") is not None
        raw = None if clear else str(form.get("minutes", ""))
        try:
            window = controller.set_max_window(raw)
        except ValueError as exc:
            return settings_page(request, window_error=str(exc), window_value=raw or "")
        if clear:
            notice = (f"Maximum window length reset: {window.minutes} min from "
                      f"{window.source_label}. Applies to new windows only.")
        else:
            notice = (f"Maximum window length saved. Active: {window.minutes} min from "
                      f"{window.source_label}. Applies to new windows only; windows already "
                      "open keep their end time.")
        return settings_page(request, window_notice=notice)

    @app.post("/settings/sign-out-everywhere")
    async def sign_out_everywhere(request: Request):
        sessions.rotate_all()
        client, _ = client_of(request)
        controller.audit("signed_out_everywhere", f"signed out everywhere from {client}",
                         category="login", result="ok")
        logger.info("all UI sessions ended (Sign out everywhere, from %s)", client)
        resp = RedirectResponse("/login", status_code=303)
        _delete_cookies(resp, SESSION_COOKIE)
        return resp

    # The in-memory log ring buffer (LogRingBuffer, attached in agent/main.py and exposed as
    # app.state.log_buffer) is kept for support; it has no page.

    return app


def _fig(value: Decimal | None, name: str) -> str:
    """A report figure rounded as the backend shows it; "—" for none (never 0)."""
    shown = report_engine.rounded(name, value)
    return "—" if shown is None else format(shown, "f")


def _fig_cost(value: Decimal | None, currency: str | None = None) -> str:
    shown = report_engine.rounded("cost", value)
    if shown is None:
        return "—"
    return f"{format(shown, ',f')} {currency or '(currency unknown)'}"


def _fig_uplift(value: Decimal | None) -> str:
    shown = report_engine.rounded("uplift", value)
    if shown is None:
        return "—"
    return f"{'+' if shown > 0 else ''}{format(shown, 'f')} %"


def _redirect(request: Request, target: str) -> Response:
    """A redirect; for an htmx request (a poll after the session ended) a full-page
    HX-Redirect instead, so the login page is not swapped into a panel."""
    if request.headers.get("hx-request") == "true":
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def _settings_with(request, render, controller, settings, sessions, **extra):
    key = controller.effective_api_key()
    masked = f"…{key[-4:]}" if key else "(unset)"
    return render(
        request, "settings.html",
        dry_run=settings.dry_run, masked_key=masked,
        agent_version=settings.agent_version,
        key_source=controller.api_key_source(),
        feed_url=settings.feed_url,
        max_window=controller.max_window(),
        runtime_running=controller.runtime_running(),
        store_dir=settings.store_dir,
        active_sessions=sessions.active_count(),
        min_length=MIN_PASSWORD_LENGTH,
        idle_hours=f"{min(settings.ui_session_hours, 12):g}",
        egress=controller.egress_status(),
        mode_since=controller.mode_since(),
        host_os=controller.host_os(),
        **extra,
    )


__all__ = ["create_app", "PLATFORM_AUTH_FIELDS", "PLATFORM_LABELS", "PLATFORM_ENTITY",
           "PREAUTH_COOKIE", "CSRF_FIELD", "CSRF_HEADER"]
