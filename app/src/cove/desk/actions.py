"""Actions from the website, applied safely (docs/desk.md).

Routine ticks go through an append-only log, `Desk/actions/cove-YYYY-MM.md`, written only by CoveDB. Each Desk device applies
new entries through its own safe writer and records them in `Desk/actions/applied/<deviceId>.md`, so a tick lands in the daily
note exactly once and conflicts with Obsidian are impossible. Task ticks edit the one line directly (notes.tick_task).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from cove import db
from cove.auth import policy as _policy
from cove.desk import routines as r
from cove.desk import service as desk
from cove.notes import service as notes

ACTIONS_DIR = "Desk/actions"
APPLIED_DIR = f"{ACTIONS_DIR}/applied"
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


def log_path(now: datetime) -> str:
    return f"{ACTIONS_DIR}/cove-{r.day_in_zone(now)[:7]}.md"


def action_line(action_id: str, now: datetime, body: dict) -> str:
    return f"- {now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {action_id} {json.dumps(body, separators=(',', ':'))}"


def parse_log(text: str) -> list[dict]:
    """Entries of one action log in file order; damaged lines are skipped."""
    out = []
    for line in text.split("\n"):
        m = re.fullmatch(r"- (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) ([a-f0-9]{6,32}) (\{.*\})\s*", line.rstrip("\r"))
        if not m:
            continue
        try:
            body = json.loads(m.group(3))
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append({"ts": m.group(1), "id": m.group(2), **body})
    return out


def applied_ids(texts: list[str]) -> set[str]:
    """Action ids any device has acknowledged (`- <id> applied|skipped ...`)."""
    return {m.group(1) for t in texts for m in re.finditer(r"^- ([a-f0-9]{6,32}) (?:applied|skipped)\b", t, re.M)}


def routine_done(routine_id: str, done: bool, actor: str, now: datetime | None = None, mode: str | None = None) -> dict:
    """Queue a tick (or untick) of one of today's routines. Desk applies it within about a minute."""
    now = now or datetime.now(timezone.utc)
    st = desk.today(now)
    if not _ID.fullmatch(routine_id or "") or routine_id not in st["routine_ids"]:
        raise notes.Invalid("unknown routine")
    action_id = uuid.uuid4().hex[:12]
    notes.write_desk_action(log_path(now), action_line(action_id, now, {"op": "routine", "routine": routine_id, "day": st["today"], "done": bool(done), **({"mode": mode} if mode else {})}), actor)
    return {"id": action_id, "routine": routine_id, "done": bool(done)}


def tick_task(path: str, line: int, raw: str, actor: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = desk.today(now)["today"]
    notes.tick_task(path, line, raw, today, actor)
    return {"path": path, "line": line}


def snooze(minutes: int, now: datetime | None = None) -> datetime:
    """Hold all phone notifications for this workspace for 15 minutes up to 12 hours."""
    now = now or datetime.now(timezone.utc)
    until = now + timedelta(minutes=min(max(int(minutes), 15), 720))
    with db.conn() as c:
        c.execute("INSERT INTO desk.notifier_state (name, value) VALUES ('snooze', %s::jsonb) "
                  "ON CONFLICT (name) DO UPDATE SET value = excluded.value, updated_at = now()", (json.dumps({"until": until.isoformat()}),))
    return until


def snoozed_until() -> datetime | None:
    with db.conn() as c:
        row = c.execute("SELECT value FROM desk.notifier_state WHERE name = 'snooze'").fetchone()
    try:
        return datetime.fromisoformat(row["value"]["until"]) if row else None
    except (KeyError, TypeError, ValueError):
        return None


def run_token_op(op: str, arg: str, actor: str, now: datetime | None = None) -> str:
    """Do what a verified notification button asks. Returns a short past-tense sentence for the result page."""
    now = now or datetime.now(timezone.utc)
    if op in ("done", "tiny"):
        routine_done(arg, True, actor, now, mode="tiny" if op == "tiny" else None)
        return "Marked done. It will show in your daily note within a minute." if op == "done" else "Tiny step counted. It will show in your daily note within a minute."
    if op == "snooze":
        until = snooze(int(arg), now)
        return f"Snoozed until {r.clock_in_zone(until)}."
    raise notes.Invalid("unknown action")


def pending_routines(now: datetime | None = None) -> dict:
    """Routine actions queued in the last 2 days that no device has applied yet: {routine id: done}. Latest wins."""
    now = now or datetime.now(timezone.utc)
    logs = [n for n in notes.list_under(ACTIONS_DIR, 60, with_content=True) if n["path"].count("/") == 2 and "cove-" in n["path"]]
    acks = [n.get("content") or "" for n in notes.list_under(APPLIED_DIR, 60, with_content=True)]
    done = applied_ids(acks)
    cutoff = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict = {}
    for n in logs:
        for e in parse_log(n.get("content") or ""):
            if e.get("op") == "routine" and e["id"] not in done and e["ts"] >= cutoff and _ID.fullmatch(str(e.get("routine") or "")):
                out[e["routine"]] = bool(e.get("done"))
    return out


_policy.guard(__name__, {
    _policy.PURE: ["log_path", "action_line", "parse_log", "applied_ids"],
    "desk:act": ["routine_done", "tick_task", "snooze", "run_token_op"],
    "notes:read": ["pending_routines", "snoozed_until"],
})
