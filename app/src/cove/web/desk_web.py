"""Desk Today at /desk/today. Read-only: GET only, nothing here writes or edits notes."""

from __future__ import annotations

from fastapi import APIRouter, Request

from cove.desk import service as desk
from cove.web.api_v1 import service_on

router = APIRouter(tags=["notes"], dependencies=[service_on("notes")])


@router.get("/desk/today")
def desk_today(request: Request):
    from cove.web.app import pages
    resp = pages.TemplateResponse(request, "desk_today.html", {"d": desk.today()})
    resp.headers["Cache-Control"] = "no-store"
    return resp
