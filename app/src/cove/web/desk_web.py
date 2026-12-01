"""Desk Today at /desk/today. GET shows it; the only writes are the two tick forms, which go through
`desk.actions` (an append-only action log for routines, one checkbox for a task). CSRF is checked by the auth middleware."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from cove import context
from cove.desk import actions
from cove.desk import service as desk
from cove.notes import service as notes
from cove.web.api_v1 import service_on

router = APIRouter(tags=["notes"], dependencies=[service_on("notes")])

MESSAGES = {
    "queued": "Sent to Desk. It will show up in your daily note within a minute or so.",
    "ticked": "Ticked in the note.",
    "refused": "Couldn't do that: the task moved or changed. Open the note to tick it.",
    "unknown": "That routine isn't known any more.",
    "forbidden": "You don't have permission to do that.",
}


@router.get("/desk/today")
def desk_today(request: Request, m: str = ""):
    from cove.web.app import pages
    d = desk.today()
    try:
        pending = actions.pending_routines()
    except Exception:  # noqa: BLE001 - the page works without the queued marks
        pending = {}
    resp = pages.TemplateResponse(request, "desk_today.html", {"d": d, "pending": pending, "msg": MESSAGES.get(m)})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _back(code: str) -> RedirectResponse:
    return RedirectResponse(f"/desk/today?m={code}", status_code=303)


@router.post("/desk/act/routine")
def act_routine(routine: str = Form(...), done: str = Form("1")):
    try:
        actions.routine_done(routine, done == "1", context.current().actor)
    except notes.Invalid:
        return _back("unknown")
    except PermissionError:
        return _back("forbidden")
    return _back("queued")


@router.post("/desk/act/task")
def act_task(path: str = Form(...), line: int = Form(...), raw: str = Form(...)):
    try:
        actions.tick_task(path, line, raw, context.current().actor)
    except notes.Invalid:
        return _back("refused")
    except notes.NotFound:
        return _back("refused")
    except PermissionError:
        return _back("forbidden")
    return _back("ticked")
