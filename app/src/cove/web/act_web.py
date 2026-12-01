"""Phone notification buttons: `POST /act/<token>`.

The POST needs no session: the signed, single-use, short-lived token (cove.desk.actiontokens) is the credential, and the
auth middleware lets exactly that method through. A browser GET (someone opening the link) needs a normal sign-in and only
shows a confirm page; nothing happens until the form is submitted.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from cove import context
from cove.control import workspaces
from cove.desk import actions, actiontokens
from cove.notes import service as notes

router = APIRouter(tags=["notes"])

SCOPES = frozenset({"desk:act", "notes:read"})
LABELS = {"done": "Mark this routine done", "tiny": "Count the tiny step for this routine", "snooze": "Snooze Desk notifications"}


def _page(request: Request, status: int, title: str, text: str, token: str | None = None) -> Response:
    from cove.web.app import pages
    return pages.TemplateResponse(request, "act.html", {"title": title, "text": text, "token": token}, status_code=status)


def _say(request: Request, status: int, text: str) -> Response:
    if "text/html" in request.headers.get("accept", ""):
        return _page(request, status, "Desk" if status < 400 else "Desk: not done", text)
    return JSONResponse({"ok": status < 400, "message": text}, status_code=status)


@router.get("/act/{token}")
def confirm(request: Request, token: str):
    key = actiontokens.key()
    if not key:
        return _page(request, 503, "Not set up", "Phone actions are not configured.")
    try:
        p = actiontokens.verify(key, token)
    except actiontokens.BadToken as e:
        return _page(request, 400, "Link not valid", str(e).capitalize() + ".")
    return _page(request, 200, "Confirm", LABELS[p["o"]] + "?", token)


@router.post("/act/{token}")
def act(request: Request, token: str):
    key = actiontokens.key()
    if not key:
        return _say(request, 503, "Phone actions are not configured.")
    try:
        p = actiontokens.verify(key, token)
    except actiontokens.BadToken as e:
        return _say(request, 400, str(e).capitalize() + ".")
    ws = next((w for w in workspaces.list_all() if w["slug"] == p["w"] and w["status"] == "active"), None)
    if ws is None:
        return _say(request, 400, "Invalid link.")
    principal = context.Principal(actor="ntfy:action", workspace=workspaces.as_context(ws), role="owner", scopes=SCOPES)
    with context.use(principal):
        if not actiontokens.consume(p["n"], p["o"]):
            return _say(request, 409, "This link was already used.")
        try:
            msg = actions.run_token_op(p["o"], p["a"], principal.actor)
        except (notes.Invalid, ValueError):
            return _say(request, 422, "That couldn't be done any more.")
    return _say(request, 200, msg)
