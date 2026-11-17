"""Messages pages: /messages (conversations), /messages/c/{id} (a thread), /messages/waiting, /messages/senders
(linking senders to People, adding them, and adding numbers to cards), /messages/senders/{id} ("Who's this?")
and /messages/settings (collectors, ingest tokens, WhatsApp upload, agent visibility, filters).

Every read and write goes through cove.messages.service, so it's the same rules as MCP. People is reached only
through the fabric (search.query for the contact picker, identity.resolve for a typed name, identity.create and
identity.add_identifier behind the service), so every page here works with People off or unreadable: senders
show as their raw handles and the buttons that would need People aren't there.
"""

from __future__ import annotations

import re
import uuid
import zlib
from datetime import date, datetime, timedelta

import nh3
from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup, escape

from cove import brand, fabric
from cove.auth import policy, tokens
from cove.crm.service import Invalid, NotFound, LOCAL_TZ
from cove.messages import service as messages
from cove.messages.normalize import is_name_handle
from cove.web import hub
from cove.web.api_v1 import service_on

router = APIRouter(tags=["messages"], dependencies=[service_on("messages")])
PLATFORMS = ("imessage", "sms", "rcs", "whatsapp")
RUN_GAP = timedelta(minutes=10)     # messages from one sender closer than this form one group
PAGE = 80                            # messages per thread page


def _svc() -> dict:
    return brand.service("messages")


def _pages():
    from cove.web.app import pages
    return pages


def _actor(request: Request) -> str:
    from cove.web.app import actor
    return actor(request)


def _people() -> dict:
    """What People offers this user right now, so a page only shows buttons that will work."""
    write = policy.allows("messages:write")
    find = fabric.can("search.query", "people") and fabric.can("identity.describe", "people")
    return {"can_link": write and find, "can_create": write and fabric.can("identity.create", "people"),
            "can_enrich": write and fabric.can("identity.add_identifier", "people"), "people_on": find}


def _render(request: Request, name: str, status: int = 200, **ctx):
    return _pages().TemplateResponse(request, name, {"svc": _svc(), "can_write": policy.allows("messages:write"),
                                                      **_people(), **ctx}, status_code=status)


def _home_stats() -> list:
    s = messages.stats()
    return [(s["conversations"], "conversations"), (s["messages"], "messages"), (s["to_confirm"], "to confirm")]


hub.STATS["messages"] = _home_stats


def _back(value: str, default: str) -> str:
    """Only ever redirect within Messages."""
    return value if value.startswith("/messages") and "//" not in value and "\\" not in value else default


# ================================================================ presentation helpers (Jinja filters)
def _local(v) -> datetime | None:
    if not v:
        return None
    dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return dt.astimezone(LOCAL_TZ) if dt.tzinfo else dt


def reltime(v) -> str:
    """Compact, list-style: 14:05 · Yesterday · Mon · 3 Nov · 3 Nov 2024."""
    dt = _local(v)
    if not dt:
        return ""
    now = datetime.now(LOCAL_TZ)
    days = (now.date() - dt.date()).days
    if days <= 0:
        return dt.strftime("%H:%M")
    if days == 1:
        return "Yesterday"
    if days < 7:
        return dt.strftime("%a")
    return f"{dt.day} {dt:%b}" + ("" if dt.year == now.year else f" {dt.year}")


def ago(v) -> str:
    """Spoken style: today · yesterday · 3 days ago · 2 weeks ago · 4 months ago · 2 years ago."""
    dt = _local(v)
    if not dt:
        return "never"
    days = (datetime.now(LOCAL_TZ).date() - dt.date()).days
    for limit, unit, size in ((14, "day", 1), (60, "week", 7), (730, "month", 30), (10 ** 9, "year", 365)):
        if days < limit:
            n = days // size
            if unit == "day" and n <= 1:
                return "today" if n <= 0 else "yesterday"
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return ""


def clock(v) -> str:
    dt = _local(v)
    return dt.strftime("%H:%M") if dt else ""


def day_label(d: date) -> str:
    today = datetime.now(LOCAL_TZ).date()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return f"{d:%A} {d.day} {d:%B}" + ("" if d.year == today.year else f" {d.year}")


def filesize(n) -> str:
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def avatar_text(p: dict | None) -> str:
    """Initials for someone People named; a glyph for a raw number (#), email (@) or unknown sender."""
    from cove.web.app import _initials
    if not p:
        return "?"
    if p.get("known") or is_name_handle(p.get("value") or ""):
        return _initials(p.get("label") or "")
    v = p.get("value") or ""
    return "@" if "@" in v else "#" if v.startswith("+") or v[:1].isdigit() else _initials(p.get("label") or v)


_URL = re.compile(r"(?i)\b((?:https?://|www\.)[^\s<>\"']+[^\s<>\"'.,;:!?)\]}*])")
_WORD = re.compile(r"[\w][\w'-]*", re.U)


def _terms(q: str | None) -> re.Pattern | None:
    words = sorted({w.lower() for w in _WORD.findall(q or "") if len(w) > 1 and w.lower() not in ("or", "and")},
                   key=len, reverse=True)
    return re.compile(r"(?<!\w)(" + "|".join(map(re.escape, words)) + ")", re.I | re.U) if words else None


def _hl(text: str, terms: re.Pattern | None) -> str:
    if not terms:
        return str(escape(text))
    out, pos = [], 0
    for m in terms.finditer(text):
        out += [str(escape(text[pos:m.start()])), "<mark>", str(escape(m.group(0))), "</mark>"]
        pos = m.end()
    return "".join(out) + str(escape(text[pos:]))


def msgtext(body: str | None, q: str | None = None) -> Markup:
    """Message text, safe: escaped, web links made clickable, search words marked, then sanitised with nh3
    (only <a href> and <mark> survive). No inline script or style can come through."""
    if not body:
        return Markup("")
    terms, out, pos = _terms(q), [], 0
    for m in _URL.finditer(body):
        out.append(_hl(body[pos:m.start()], terms))
        url = m.group(1)
        href = url if url.lower().startswith("http") else "https://" + url
        out.append(f'<a href="{escape(href)}" target="_blank">{escape(url)}</a>')
        pos = m.end()
    out.append(_hl(body[pos:], terms))
    return Markup(nh3.clean("".join(out), tags={"a", "mark"}, attributes={"a": {"href", "target"}},
                            link_rel="noopener noreferrer nofollow", url_schemes={"http", "https"}))


def highlight(text: str | None, q: str | None = None) -> Markup:
    return Markup(_hl(text or "", _terms(q)))


def jumbo(body: str | None) -> bool:
    """A message that is only a few emoji: shown large, without a bubble."""
    s = (body or "").strip().replace("️", "").replace("‍", "")
    return 0 < len(s) <= 6 and not any(ch.isalnum() or ch.isspace() for ch in s) and any(ord(ch) > 0x2100 for ch in s)


TAPBACKS = {"love": "♥", "like": "👍", "dislike": "👎", "laugh": "😂", "emphasize": "‼", "question": "?"}


def tapbacks(reactions: list[dict]) -> list[dict]:
    """Reactions grouped by emoji: [{emoji, count, by: 'you, Ada', mine}]."""
    groups: dict[str, dict] = {}
    for r in reactions or []:
        e = r.get("emoji") or TAPBACKS.get(r.get("type"), r.get("type") or "?")
        g = groups.setdefault(e, {"emoji": e, "count": 0, "who": [], "mine": False})
        g["count"] += 1
        g["who"].append(r.get("by") or "someone")
        g["mine"] = g["mine"] or bool(r.get("from_me"))
    return [{**g, "by": ", ".join(g["who"])} for g in groups.values()]


def hue(key) -> int:
    """A stable 0-5 per person, so each sender in a group chat keeps one name colour."""
    return zlib.crc32(str(key or "").encode()) % 6


FILTERS = {"hue": hue, "reltime": reltime, "ago": ago, "clock": clock, "day_label": day_label, "filesize": filesize,
           "avatar_text": avatar_text, "msgtext": msgtext, "highlight": highlight, "jumbo": jumbo,
           "tapbacks": tapbacks}


def _layout(msgs: list[dict]) -> list[dict]:
    """Days → runs (consecutive messages from one sender, less than RUN_GAP apart) → messages."""
    days: list[dict] = []
    for m in msgs:
        at = _local(m["sent_at"])
        m["at"] = at
        key = ("system" if m["kind"] == "system" else "me" if m["is_from_me"]
               else (m["sender"] or {}).get("handle_id") or "?")
        if not days or days[-1]["day"] != at.date():
            days.append({"day": at.date(), "runs": []})
        runs = days[-1]["runs"]
        if runs and runs[-1]["key"] == key and key != "system" and at - runs[-1]["messages"][-1]["at"] <= RUN_GAP:
            runs[-1]["messages"].append(m)
        else:
            runs.append({"key": key, "from_me": m["is_from_me"], "system": key == "system", "sender": m["sender"],
                         "messages": [m]})
    return days


# ================================================================ conversations
@router.get("/messages", response_class=HTMLResponse)
def conversations(request: Request, q: str = "", person: str = "", platform: str = "", since: str = "",
                  unresolved: bool = False, archived: bool = False, cursor: str = ""):
    try:
        convs = messages.list_conversations(person or None, q or None, platform or None, since or None, archived,
                                            unresolved, cursor or None, 50)
    except Invalid as e:
        convs, error = {"items": [], "next_cursor": None, "coverage": fabric.coverage()}, str(e)
    else:
        error = None
    hits = messages.search_messages(q, limit=20) if q.strip() else None
    return _render(request, "messages_list.html", convs=convs, hits=hits, q=q, person=person, platform=platform,
                   since=since, unresolved=unresolved, archived=archived, error=error, stats=messages.stats(),
                   platforms=PLATFORMS)


def _thread_ctx(t: dict, q: str = "", focus: str = "") -> dict:
    by_id = {m["id"]: m for m in t["messages"]}
    return {"t": t, "C": t["conversation"], "days": _layout(t["messages"]), "by_id": by_id, "q": q, "focus": focus,
            "first": t["messages"][0] if t["messages"] else None, "last": t["messages"][-1] if t["messages"] else None}


@router.get("/messages/c/{conversation_id}", response_class=HTMLResponse)
def thread(request: Request, conversation_id: str, around: str = "", date: str = "", q: str = "",
           older_than: str = "", newer_than: str = ""):
    pivot = around or (date if date else None)
    try:
        if older_than or newer_than:
            t = messages.get_conversation(conversation_id, None, None, PAGE, PAGE, older_than or None, newer_than or None)
        else:
            t = messages.get_conversation(conversation_id, None, pivot, PAGE if not pivot else 40, 40 if pivot else 0)
    except NotFound:
        return HTMLResponse("Conversation not found", status_code=404)
    focus = around if around and any(m["id"] == around for m in t["messages"]) else ""
    try:            # the conversation list beside the thread (desktop); the thread works without it
        side = messages.list_conversations(None, None, None, None, False, False, None, 60)["items"]
    except Exception:  # noqa: BLE001
        side = []
    return _render(request, "messages_thread.html", date=date, side=side,
                   start_at_end=not (pivot or older_than or newer_than), **_thread_ctx(t, q, focus))


@router.get("/messages/c/{conversation_id}/page", response_class=HTMLResponse)
def thread_page(request: Request, conversation_id: str, older_than: str = "", newer_than: str = "", q: str = ""):
    """One more page of a thread for "Load earlier"/"Load later" (HTMX). Without HTMX: the full page there."""
    if request.headers.get("hx-request") != "true":
        anchor = older_than or newer_than
        return RedirectResponse(f"/messages/c/{conversation_id}?{'older_than' if older_than else 'newer_than'}={anchor}",
                                status_code=303)
    try:
        t = messages.get_conversation(conversation_id, None, None, PAGE, PAGE, older_than or None, newer_than or None)
    except NotFound:
        return HTMLResponse("", status_code=404)
    ctx = _thread_ctx(t, q)
    # stitching: an earlier page ends on the day the shown messages start with, so that day's separator moves up;
    # a later page starting on the last shown day doesn't repeat it
    anchor_day = None
    edge = older_than or newer_than
    shown = messages.get_conversation(conversation_id, None, edge, 0, 1)["messages"]
    if shown:
        anchor_day = _local(shown[0]["sent_at"]).date()
    return _render(request, "_thread_page.html", direction="older" if older_than else "newer",
                   anchor_day=anchor_day, **ctx)


@router.post("/messages/c/{conversation_id}/agents")
def agents_toggle(request: Request, conversation_id: str, visible: bool = Form(...), back: str = Form("")):
    messages.set_conversation_agent_visible(conversation_id, visible, _actor(request))
    return RedirectResponse(_back(back, f"/messages/c/{conversation_id}"), status_code=303)


@router.post("/messages/c/{conversation_id}/archive")
def archive(request: Request, conversation_id: str, archived: bool = Form(True)):
    messages.archive_conversation(conversation_id, _actor(request), archived)
    return RedirectResponse(f"/messages/c/{conversation_id}", status_code=303)


@router.get("/messages/waiting", response_class=HTMLResponse)
def waiting(request: Request, days: int = 14):
    return _render(request, "messages_waiting.html", res=messages.awaiting_reply(days, 100), days=days)


# ================================================================ senders and People
def _people_search(q: str, limit: int = 8) -> tuple[list[dict], object | None]:
    """Contacts matching q, from People's search.query capability (as you). ([{ref, title, excerpt}], result)."""
    q = (q or "").strip()
    if len(q) < 1:
        return [], None
    res = fabric.ask("search.query", provider="people", q=q, limit=limit * 2)
    if not res.ok:
        return [], res
    out = [h for h in res.value or [] if (fabric.parse_ref(h["ref"]) or ("", ""))[1] == "contact"]
    return out[:limit], res


def _contact_ref(value: str) -> str:
    """A contact id/ref as is; a typed name becomes the one contact People knows by exactly that name."""
    if not value or fabric.parse_ref(value):
        return value
    try:
        return str(uuid.UUID(value))
    except ValueError:
        pass
    res = fabric.ask("identity.resolve", provider="people", identifiers=["name:" + value])
    if not res.ok:
        raise Invalid(f"can't look people up right now (People is {res.reason.replace('_', ' ')})")
    exact = {m["ref"] for m in res.value or [] if m["method"] == "name" and m["label"].lower() == value.lower()}
    if len(exact) != 1:
        raise Invalid(f"pick someone from the list ({'nobody' if not exact else 'several people'} is called {value!r})")
    return exact.pop()


@router.get("/messages/senders", response_class=HTMLResponse)
def senders(request: Request, state: str = "suggested", q: str = ""):
    if state == "enrich":
        res = messages.contact_suggestions(300)
    else:
        res = messages.list_handles(state or None, q or None, 300)
    return _render(request, "messages_senders.html", res=res, state=state, q=q, counts=messages.stats())


@router.post("/messages/senders/rematch")
def rematch(request: Request, rebuild: bool = Form(False)):
    messages.resolve_handles(_actor(request), rebuild)
    return RedirectResponse("/messages/senders?state=suggested", status_code=303)


@router.post("/messages/senders/enrich")
async def enrich(request: Request):
    """Bulk review of "add this number/email to their card": add or wave away the ticked ones (or `only` one)."""
    form = await request.form()
    action = str(form.get("action") or "add")
    only = str(form.get("only") or "")
    ids = [only] if only else [str(v) for v in form.getlist("handle")]
    who = _actor(request)
    for hid in ids:
        if action == "dismiss":
            messages.dismiss_contact_suggestion(hid, who)
        else:
            messages.add_handle_to_contact(hid, who)
    return RedirectResponse("/messages/senders?state=enrich", status_code=303)


@router.get("/messages/people-search", response_class=HTMLResponse)
def people_search(request: Request, handle: str, q: str = "", back: str = ""):
    """The contact picker's results (HTMX fragment): each one is a "Link" button for this sender."""
    hits, res = _people_search(q)
    return _render(request, "_people_picker.html", hits=hits, res=res, q=q, handle_id=handle,
                   back=_back(back, f"/messages/senders/{handle}"))


@router.get("/messages/senders/{handle_id}", response_class=HTMLResponse)
def sender(request: Request, handle_id: str, q: str = "", back: str = ""):
    """Who's this? One sender, their recent messages, and the ways to tie them to People."""
    try:
        h = messages.get_handle(handle_id)
    except NotFound:
        return HTMLResponse("Sender not found", status_code=404)
    hits, res = _people_search(q)
    return _render(request, "messages_sender.html", h=h, q=q, hits=hits, res=res,
                   back=_back(back, f"/messages/senders/{handle_id}"))


@router.post("/messages/senders/{handle_id}")
def sender_action(request: Request, handle_id: str, action: str = Form(...), contact: str = Form(""),
                  state: str = Form("suggested"), name: str = Form(""), back: str = Form("")):
    who = _actor(request)
    contact = _contact_ref(contact.strip()) if action == "link" else contact
    if action == "link" and contact:
        messages.link_handle(handle_id, contact, who)
    elif action == "create":
        messages.create_contact_for_handle(handle_id, who, name)
    elif action == "dismiss" and contact:
        messages.dismiss_suggestion(handle_id, contact, who)
    elif action == "unlink":
        messages.unlink_handle(handle_id, who)
    elif action in ("me", "not-me"):
        messages.set_my_handle(handle_id, action == "me", who)
    elif action == "add-to-card":
        messages.add_handle_to_contact(handle_id, who)
    elif action == "not-on-card":
        messages.dismiss_contact_suggestion(handle_id, who)
    else:
        raise Invalid("unknown action")
    return RedirectResponse(_back(back, f"/messages/senders?state={state}"), status_code=303)


# ================================================================ settings
def _settings_page(request: Request, status: int = 200, **extra):
    hidden = messages.list_conversations(include_archived=True, limit=200)
    return _render(request, "messages_settings.html", status=status, sources=messages.list_sources(),
                   tokens=[t for t in tokens.list_all("ingest")], settings=messages.settings(),
                   hidden=[c for c in hidden["items"] if not c["agent_visible"]],
                   recent=[c for c in hidden["items"] if c["agent_visible"]][:30],
                   owner=request.state.workspace and request.state.workspace["role"] == "owner",
                   can_ingest=policy.allows("messages:ingest"), **extra)


@router.get("/messages/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return _settings_page(request)


@router.post("/messages/settings", response_class=HTMLResponse)
def save_settings(request: Request, otp_filter: bool = Form(False), default_region: str = Form(""),
                  whatsapp_name: str = Form("")):
    from cove.fabric import services
    try:
        messages.update_settings(_actor(request), otp_filter=otp_filter, default_region=default_region)
        services.update_settings("messages", {"whatsapp_name": whatsapp_name.strip() or None}, _actor(request))
    except (Invalid, policy.Forbidden) as e:
        return _settings_page(request, 422, error=str(e))
    return RedirectResponse("/messages/settings", status_code=303)


@router.post("/messages/settings/tokens", response_class=HTMLResponse)
def create_token(request: Request, name: str = Form(...)):
    try:
        new = tokens.create(name, _actor(request), kind="ingest")
    except (Invalid, policy.Forbidden) as e:
        return _settings_page(request, 422, error=str(e))
    return _settings_page(request, new_token=new)


@router.post("/messages/settings/tokens/{token_id}/revoke")
def revoke_token(request: Request, token_id: int):
    tokens.revoke(token_id, _actor(request))
    return RedirectResponse("/messages/settings", status_code=303)


@router.post("/messages/import/whatsapp", response_class=HTMLResponse)
async def import_whatsapp(request: Request, file: UploadFile, my_name: str = Form(""), title: str = Form("")):
    from starlette.concurrency import run_in_threadpool
    from cove.messages.importers import whatsapp
    data = await file.read()
    try:
        result = await run_in_threadpool(whatsapp.import_export, file.filename or "chat.txt", data, _actor(request),
                                         my_name.strip() or None, title.strip() or None)
    except (Invalid, policy.Forbidden) as e:
        return _settings_page(request, 422, error=f"Couldn't import that file: {e}")
    return _settings_page(request, imported=result)
