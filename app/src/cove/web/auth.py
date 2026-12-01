"""Sign-in, sessions, CSRF and workspace selection for the web UI, plus the Account and Admin pages.

Access is **deny by default**: `middleware` requires a valid session for every path except the few in
PUBLIC_PATHS / PUBLIC_PREFIXES (assets, health check, the sign-in flow itself). The notes sync API
(TOKEN_PREFIXES) needs a device token instead. The JSON API under API_PREFIX takes a personal access token
(`cove_pat_`, or an ingest token `cove_ing_` on INGEST_PREFIX only) or a signed-in session; it answers
401/403 with the JSON error envelope instead of redirecting. New routes are therefore protected without anyone
remembering to add a dependency; tests/test_auth.py checks every route.

Every request then runs as a `cove.context.Principal` bound to exactly one workspace: the device token's
workspace, or the session's selected workspace (else the user's first). Database access without one
fails. Signed-in users with no workspace only reach their account pages.

Every state-changing browser request must also carry the CSRF token (form field `csrf`, or header
`X-CSRF-Token`). It is derived from the session *and* the workspace, so a form rendered in one workspace
can't be submitted into another after switching. Templates add it with `{{ csrf_field() }}`.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from markupsafe import Markup, escape
from starlette.concurrency import run_in_threadpool

from cove import context
from cove.auth import oidc, policy, sessions, tokens
from cove.control import identity, workspaces

PUBLIC_PATHS = {"/healthz", "/login", "/auth/start", "/auth/callback"}
PUBLIC_PREFIXES = ("/static/", "/brand/")
TOKEN_PREFIXES = ("/api/notes/",)                       # bearer device tokens, not sessions
API_PREFIX = "/api/v1/"                                  # personal tokens or a session (docs/fabric.md)
ACTION_PREFIX = "/act/"                                  # POST here is authorized by a signed single-use token (desk/actiontokens.py); GET needs sign-in
INGEST_PREFIX = "/api/v1/messages/ingest/"              # the only place ingest tokens work
NO_WORKSPACE_OK = ("/account", "/admin", "/auth/logout")  # reachable before you have a workspace
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

router = APIRouter(tags=["core"])


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def client_ip(request: Request) -> str | None:
    """The client's IP (after uvicorn's proxy-header handling), or None if it isn't an IP address."""
    host = request.client.host if request.client else None
    try:
        return str(ipaddress.ip_address(host)) if host else None
    except ValueError:
        return None


def _cookie(response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax")


def _choose_workspace(session: dict) -> tuple[dict | None, list[dict]]:
    mine = workspaces.for_user(session["id"])
    chosen = next((w for w in mine if w["id"] == session.get("workspace_id")), mine[0] if mine else None)
    return chosen, mine


async def middleware(request: Request, call_next):
    request.state.user = None
    request.state.csrf = ""
    request.state.workspace = None
    request.state.workspaces = []
    context.set_current(None)            # never inherit a principal from an earlier request
    path = request.url.path
    if is_public(path):
        return await call_next(request)

    if path.startswith(ACTION_PREFIX) and request.method == "POST":
        return await call_next(request)   # the route verifies the token and binds the workspace itself

    if path.startswith(TOKEN_PREFIXES):
        auth = request.headers.get("authorization", "")
        dev = await run_in_threadpool(tokens.verify, auth.removeprefix("Bearer ").strip(), "device") if auth else None
        if not dev:
            return JSONResponse({"detail": "missing or invalid device token"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        if "notes:sync" not in dev["effective"]:
            return JSONResponse({"detail": "this token may not sync notes"}, status_code=403)
        request.state.device = dev
        context.set_current(context.Principal(actor=f"device:{dev['name']}", workspace=dev["workspace"],
                                              user_id=dev["user_id"], role=dev["role"], scopes=dev["effective"]))
        return await call_next(request)

    api = path.startswith(API_PREFIX)
    if api and request.headers.get("authorization"):
        return await _api_token(request, call_next, path)

    token = request.cookies.get(sessions.COOKIE)
    session = await run_in_threadpool(sessions.lookup, token) if token else None
    if session is None and api:
        return api_error("unauthorized", "sign in, or send Authorization: Bearer cove_pat_…", 401,
                         {"WWW-Authenticate": "Bearer"})
    if session is None:
        htmx = bool(request.headers.get("hx-request"))
        if request.method in ("GET", "HEAD") and not htmx:
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
        resp = PlainTextResponse("sign in required", status_code=401)
        if htmx:
            resp.headers["HX-Redirect"] = "/login"
        return resp

    ws, mine = await run_in_threadpool(_choose_workspace, session)
    request.state.user = session
    request.state.workspaces = mine
    request.state.csrf = sessions.csrf_token(token, ws["id"] if ws else "")
    if request.method not in SAFE_METHODS:
        submitted = request.headers.get("x-csrf-token")
        ctype = request.headers.get("content-type", "")
        if not submitted and ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            await request.body()           # cache the body so the route can read it again
            form = await request.form()
            submitted = form.get("csrf")
            await form.close()
        if not sessions.check_csrf(token, ws["id"] if ws else "", submitted if isinstance(submitted, str) else None):
            await run_in_threadpool(identity.event, "csrf_rejected", user_id=session["id"],
                                    session_id=session["session_id"], ip=client_ip(request),
                                    user_agent=request.headers.get("user-agent"), path=path)
            if api:
                return api_error("csrf", "send the X-CSRF-Token header with session-authenticated writes", 403)
            return PlainTextResponse("This form expired. Go back, reload the page and try again.", status_code=403)

    if ws is None:
        if api:
            return api_error("no_workspace", "you're not a member of any workspace yet", 403)
        if not path.startswith(NO_WORKSPACE_OK):
            return _pages().TemplateResponse(request, "no_workspace.html", {}, status_code=403)
        return await call_next(request)
    request.state.workspace = ws
    context.set_current(context.Principal(actor=f"web:{session['username']}", workspace=workspaces.as_context(ws),
                                          user_id=session["id"], role=ws["role"],
                                          scopes=policy.effective(ws["role"], None)))
    return await call_next(request)


def api_error(code: str, message: str, status: int, headers: dict | None = None) -> JSONResponse:
    """The /api/v1 error envelope."""
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


async def _api_token(request: Request, call_next, path: str):
    """Bearer auth for /api/v1: personal tokens anywhere, ingest tokens only on the ingest routes."""
    auth = request.headers.get("authorization", "")
    raw = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    tok = await run_in_threadpool(tokens.verify, raw) if raw else None
    if not tok or tok["kind"] not in ("personal", "ingest"):
        return api_error("unauthorized", "missing or invalid token (Authorization: Bearer cove_pat_…)", 401,
                         {"WWW-Authenticate": "Bearer"})
    if tok["kind"] == "ingest" and not path.startswith(INGEST_PREFIX):
        return api_error("forbidden", "an ingest token can only send messages, not read anything", 403)
    request.state.token = tok
    context.set_current(context.Principal(actor=f"api:{tok['name']}", workspace=tok["workspace"],
                                          user_id=tok["user_id"], role=tok["role"], scopes=tok["effective"],
                                          agent=tok["kind"] == "personal"))
    return await call_next(request)


def csrf_field(ctx) -> Markup:
    request = ctx.get("request")
    value = request.state.csrf if request is not None else ""
    return Markup(f'<input type="hidden" name="csrf" value="{escape(value)}">')


def current_user(request: Request) -> dict:
    return request.state.user


def _pages():
    from cove.web.app import pages
    return pages


def _login_page(request: Request, *, error: str | None = None, status: int = 200, signed_out: bool = False):
    return _pages().TemplateResponse(request, "login.html", {
        "error": error, "signed_out": signed_out, "next": oidc.safe_next(request.query_params.get("next")),
        "configured": oidc.configured()}, status_code=status)


# ================================================================ sign in / out
@router.get("/login", response_class=HTMLResponse)
def login(request: Request, signed_out: bool = False):
    if request.cookies.get(sessions.COOKIE) and sessions.lookup(request.cookies[sessions.COOKIE]):
        return RedirectResponse(oidc.safe_next(request.query_params.get("next")), status_code=303)
    return _login_page(request, signed_out=signed_out)


@router.get("/auth/start")
def start(request: Request, next: str = "/"):
    try:
        url, state = oidc.begin(next)
    except oidc.LoginError as e:
        return _login_page(request, error=str(e), status=503)
    resp = RedirectResponse(url, status_code=303)
    _cookie(resp, oidc.LOGIN_COOKIE, state, oidc.LOGIN_TTL)
    return resp


@router.get("/auth/callback")
def callback(request: Request):
    ip, ua = client_ip(request), request.headers.get("user-agent")
    try:
        claims, next_path = oidc.finish(dict(request.query_params), request.cookies.get(oidc.LOGIN_COOKIE))
        user = identity.sign_in(claims["iss"], claims["sub"], claims, ip=ip, user_agent=ua)
    except identity.Disabled:
        return _login_page(request, error="This account has been disabled. Ask the admin of this cove.", status=403)
    except oidc.LoginError as e:
        identity.event("login_failed", ip=ip, user_agent=ua, reason=str(e))
        return _login_page(request, error=str(e), status=400)
    token = sessions.create(user, ip=ip, user_agent=ua)   # always a fresh session ID at sign-in
    resp = RedirectResponse(next_path, status_code=303)
    _cookie(resp, sessions.COOKIE, token, int(sessions.ABSOLUTE.total_seconds()))
    resp.delete_cookie(oidc.LOGIN_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return resp


@router.post("/auth/logout")
def logout(request: Request, everywhere: bool = Form(False)):
    me = current_user(request)
    if everywhere:
        sessions.revoke_all(me["id"], ip=client_ip(request))
    else:
        sessions.revoke(me["session_id"], user_id=me["id"], ip=client_ip(request))
    resp = RedirectResponse("/login?signed_out=1", status_code=303)
    resp.delete_cookie(sessions.COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return resp


# ================================================================ workspaces
@router.post("/workspace")
def switch_workspace(request: Request, workspace_id: str = Form(...)):
    me = current_user(request)
    if not any(w["id"] == workspace_id for w in request.state.workspaces):
        return PlainTextResponse("You're not a member of that workspace.", status_code=403)
    sessions.set_workspace(me["session_id"], workspace_id)
    return RedirectResponse("/", status_code=303)


# ================================================================ account
@router.get("/account", response_class=HTMLResponse)
def account(request: Request):
    me = current_user(request)
    return _pages().TemplateResponse(request, "account.html", {
        "svc": _core(), "me": me, "sessions": sessions.list_for(me["id"]),
        "events": identity.events(me["id"], limit=25), "auth_url": oidc.settings()["issuer"]})


@router.post("/account/sessions/{sid}/revoke")
def revoke_session(request: Request, sid: str):
    me = current_user(request)
    sessions.revoke(sid, user_id=me["id"], ip=client_ip(request))
    if sid == me["session_id"]:
        return RedirectResponse("/login?signed_out=1", status_code=303)
    return RedirectResponse("/account", status_code=303)


@router.post("/account/sessions/revoke-others")
def revoke_others(request: Request):
    me = current_user(request)
    sessions.revoke_all(me["id"], except_session=me["session_id"], ip=client_ip(request))
    return RedirectResponse("/account", status_code=303)


# ================================================================ admin
def _admin(request: Request) -> dict | None:
    me = current_user(request)
    return me if me and me["is_admin"] else None


@router.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    if not _admin(request):
        return PlainTextResponse("Only admins can open this page.", status_code=403)
    return _pages().TemplateResponse(request, "admin.html", {
        "svc": _core(), "me": current_user(request), "users": identity.list_users(),
        "all_workspaces": workspaces.list_all(),
        "events": identity.events(limit=100), "auth_url": oidc.settings()["issuer"]})


@router.post("/admin/users/{uid}")
def admin_user(request: Request, uid: str, action: str = Form(...)):
    me = _admin(request)
    if not me:
        return PlainTextResponse("Only admins can do this.", status_code=403)
    try:
        if action in ("disable", "enable"):
            identity.set_disabled(uid, action == "disable", by=me, ip=client_ip(request))
        elif action in ("make-admin", "remove-admin"):
            identity.set_admin(uid, action == "make-admin", by=me, ip=client_ip(request))
        elif action == "sign-out":
            sessions.revoke_all(uid, by=me["id"], ip=client_ip(request))
        else:
            return PlainTextResponse("unknown action", status_code=400)
    except PermissionError as e:
        return PlainTextResponse(str(e), status_code=400)
    return RedirectResponse("/admin", status_code=303)


def _core() -> dict:
    from cove.web.hub import CORE
    return CORE
