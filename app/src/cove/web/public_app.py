"""The public Desk surface (`uvicorn cove.web.public_app:app`, compose service `desk-public`).

This is what the internet can reach (through the Tailscale Funnel sidecar `push-ts`, docs/public.md). It serves only:

- `/desk/today` and its two tick forms (`/desk/act/routine`, `/desk/act/task`): need a session, CSRF as everywhere
- `/act/<token>`: the notification buttons (POST: the signed single-use token is the credential; GET: sign-in + confirm)
- `/login`, `/login/phone`, `/login/link/<token>`: sign-in with a one-time link pushed to the phone (cove.desk.phonelink)
- `/healthz`

Every other path, and any method not listed, answers a bare 404 before sign-in is even looked at, so the rest of cove
(other pages, `/api`, `/admin`, `/account`, OpenAPI, static files) does not exist here. The routes are the same code as in
the full app (`desk_web`, `act_web`), with the same security middleware (size limits, rate limits, headers), the same
same-origin check and the same session/CSRF middleware.
"""

from __future__ import annotations

import re
from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cove import context
from cove.auth import oidc, sessions
from cove.control import identity
from cove.desk import ntfy, phonelink
from cove.web import act_web, auth, desk_web, security
from cove.web.app import pages, same_origin_posts

TOKEN = r"[A-Za-z0-9_\-]{1,1200}(?:\.[A-Za-z0-9_\-]{1,200})?"
ALLOW: list[tuple[re.Pattern, frozenset[str]]] = [
    (re.compile(r"/healthz"), frozenset({"GET", "HEAD"})),
    (re.compile(r"/login"), frozenset({"GET", "HEAD"})),
    (re.compile(r"/login/phone"), frozenset({"POST"})),
    (re.compile(r"/login/link/" + TOKEN), frozenset({"GET", "HEAD", "POST"})),
    (re.compile(r"/desk/today"), frozenset({"GET", "HEAD"})),
    (re.compile(r"/desk/act/(?:routine|task)"), frozenset({"POST"})),
    (re.compile(r"/act/" + TOKEN), frozenset({"GET", "HEAD", "POST"})),
]
LOGIN_PATHS = re.compile(r"/login(?:/phone|/link/" + TOKEN + r")?")   # reachable without a session
BAD_RAW = re.compile(rb"%2f|%5c|%2e|%00|\\", re.I)                      # encoded slashes, dots, backslashes
SEND_LIMIT, SEND_WINDOW = 4, 600.0                                       # sign-in pushes, for everyone together


def allowed(method: str, path: str, raw_path: bytes = b"") -> bool:
    if BAD_RAW.search(raw_path or path.encode()) or "//" in path or "/." in path:
        return False
    return any(rx.fullmatch(path) and method in methods for rx, methods in ALLOW)


app = FastAPI(title="cove desk", docs_url=None, redoc_url=None, openapi_url=None)


async def allowlist(request: Request, call_next):
    request.state.public_surface = True
    if not allowed(request.method, request.url.path, request.scope.get("raw_path") or b""):
        return PlainTextResponse("not found", status_code=404)
    return await call_next(request)


async def sign_in(request: Request, call_next):
    """The normal session/CSRF middleware, except for the sign-in pages, which work without a session."""
    if LOGIN_PATHS.fullmatch(request.url.path):
        request.state.user = None
        request.state.csrf = ""
        request.state.workspace = None
        request.state.workspaces = []
        context.set_current(None)
        return await call_next(request)
    return await auth.middleware(request, call_next)


# Last added runs first: security (size, rate limits, headers) → allow-list → same-origin → sign-in + CSRF → route.
app.middleware("http")(sign_in)
app.middleware("http")(same_origin_posts)
app.middleware("http")(allowlist)
app.middleware("http")(security.middleware)


def _page(request: Request, title: str, text: str, *, status: int = 200, action: str | None = None,
          button: str | None = None, next_path: str | None = None, fine: str | None = None):
    return pages.TemplateResponse(request, "public_login.html", {
        "title": title, "text": text, "action": action, "button": button, "next": next_path, "fine": fine},
        status_code=status)


def _signed_in(request: Request) -> bool:
    token = request.cookies.get(sessions.COOKIE)
    return bool(token and sessions.lookup(token))


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login(request: Request, next: str = "/desk/today"):
    target = oidc.safe_next(next)
    if target == "/":
        target = "/desk/today"
    if _signed_in(request):
        return RedirectResponse(target, status_code=303)
    if not phonelink.configured():
        return _page(request, "Sign in", "Phone sign-in isn't set up on this server.", status=503)
    return _page(request, "Sign in to Desk", "We'll send a sign-in link to the ntfy app on your phone. "
                 "Open it on this device within 10 minutes.", action="/login/phone",
                 button="Send me a sign-in link", next_path=target,
                 fine="Only the phone signed in to your ntfy server receives it.")


@app.post("/login/phone")
def send_link(request: Request, next: str = Form("/desk/today")):
    target = oidc.safe_next(next)
    ok, retry = security.limiter.allow("*", "phone_link", SEND_LIMIT, SEND_WINDOW)
    if not ok:
        return _page(request, "Please wait", f"Too many sign-in links were asked for. Try again in {retry // 60 + 1} minutes.",
                     status=429)
    try:
        sent = phonelink.send(target)
    except ntfy.SendError:
        sent = False
    identity.event("phone_link_requested", ip=auth.client_ip(request), user_agent=request.headers.get("user-agent"),
                   sent=sent)
    if not sent:
        return _page(request, "Couldn't send", "The sign-in link couldn't be sent right now. Try again later.", status=503)
    return _page(request, "Check your phone", "A sign-in link is on its way to the ntfy app. Tap it, then press Sign in.",
                 fine="It works once and only for 10 minutes.")


@app.get("/login/link/{token}")
def confirm_link(request: Request, token: str):
    """Opening the link does nothing by itself (link previews and prefetching can't use it up)."""
    from cove.desk import actiontokens
    try:
        phonelink.verify(actiontokens.key() or "", token)
    except phonelink.BadLink as e:
        return _page(request, "Link not valid", str(e).capitalize() + ".", status=400, action="/login", button="Start again")
    return _page(request, "Sign in on this device?", "This signs this browser in to Desk.", action=f"/login/link/{token}",
                 button="Sign in")


@app.post("/login/link/{token}")
async def use_link(request: Request, token: str):
    ip, ua = auth.client_ip(request), request.headers.get("user-agent")
    try:
        user, target = await run_in_threadpool(phonelink.redeem, token)
    except phonelink.BadLink as e:
        await run_in_threadpool(lambda: identity.event("login_failed", ip=ip, user_agent=ua, reason="phone link: " + str(e)))
        return _page(request, "Link not valid", str(e).capitalize() + ".", status=400, action="/login", button="Start again")
    session = await run_in_threadpool(lambda: sessions.create(user, ip=ip, user_agent=ua))
    target = oidc.safe_next(target)
    resp = RedirectResponse("/desk/today" if target == "/" else target, status_code=303)
    auth._cookie(resp, sessions.COOKIE, session, int(sessions.ABSOLUTE.total_seconds()))
    return resp


app.include_router(desk_web.router)
app.include_router(act_web.router)
