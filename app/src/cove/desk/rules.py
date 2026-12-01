"""Notification rules: pure functions from Desk's state to the notifications that should go out now.

`evaluate(state, now, prefs, sent, click)` returns notifications whose ledger keys are not yet in `sent`. It never
touches the network or the database. Bodies carry counts and the titles of routines and notes only: no task text,
nothing from Private/ or no_ai notes (dropped here as well as at the source).
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from cove.auth import policy as _policy
from cove.desk import routines as r

DEFAULTS = {
    "digest_at": "08:00", "digest_window_h": 4,       # the digest may go out from 08:00 until 12:00, then it is dropped
    "deadline_at": "09:00", "deadline_window_h": 12,  # deadline pings from 09:00 until 21:00
    "quiet_start": "22:30", "quiet_end": "07:30",
    "cap": 8,                                         # at most this many pushes per calendar day
}
TIERS = (7, 3, 1, 0)   # days before the due date; overdue gets one ping, the day after


def merged_prefs(overrides: dict | None) -> dict:
    p = dict(DEFAULTS)
    for k, v in (overrides or {}).items():
        if k in p and v not in (None, ""):
            p[k] = v
    for k in ("digest_at", "deadline_at", "quiet_start", "quiet_end"):
        p[k] = r.parse_clock(str(p[k])) or DEFAULTS[k]
    for k in ("digest_window_h", "deadline_window_h", "cap"):
        try:
            p[k] = max(1, int(p[k]))
        except (TypeError, ValueError):
            p[k] = DEFAULTS[k]
    return p


def _since(clock: str, start: str) -> int:
    """Minutes from `start` forward to `clock`, around the day."""
    return (r._mins(clock) - r._mins(start)) % 1440


def in_quiet(clock: str, prefs: dict) -> bool:
    return _since(clock, prefs["quiet_start"]) < _since(prefs["quiet_end"], prefs["quiet_start"])


def in_window(clock: str, start: str, hours: int) -> bool:
    return _since(clock, start) < hours * 60


def item_id(d: dict) -> str:
    """Short stable id of a deadline for the ledger. Hashed, so no note text lands in a key."""
    return hashlib.sha256(f"{d.get('path')}\n{d.get('line')}\n{d.get('due')}".encode()).hexdigest()[:12]


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def _tier_title(days: int) -> str:
    return {0: "Due today", 1: "Due tomorrow", -1: "Overdue"}.get(days, f"Due in {days} days")


def _short(title: str, n: int = 16) -> str:
    return title if len(title) <= n else title[: n - 1] + "…"


def _digest_actions(state: dict) -> list[dict]:
    """Button specs (the notifier signs them): finish or take the tiny step on the first routine due, or hold messages."""
    due = [x for x in state.get("routines_due", []) if x.get("id")]
    out = []
    if due:
        out = [{"op": "done", "arg": due[0]["id"], "label": f"Done: {_short(due[0]['title'])}"},
               {"op": "tiny", "arg": due[0]["id"], "label": "Tiny step"}]
    return out + [{"op": "snooze", "arg": "120", "label": "Snooze 2 h"}]


def digest(state: dict, now: datetime, prefs: dict, click: str | None) -> dict | None:
    clock = r.clock_in_zone(now)
    if not in_window(clock, prefs["digest_at"], prefs["digest_window_h"]):
        return None
    day = state["today"]
    routines = [x["title"] for x in state.get("routines_due", [])]
    soon = [d for d in state.get("deadlines", []) if not d.get("no_ai") and d["days"] <= 3]
    lines = []
    if routines:
        shown = ", ".join(routines[:5]) + (f" and {len(routines) - 5} more" if len(routines) > 5 else "")
        lines.append(f"{_n(len(routines), 'routine')} today: {shown}")
    else:
        lines.append("No routines left today.")
    if soon:
        overdue = sum(1 for d in soon if d["days"] < 0)
        lines.append(f"{_n(len(soon), 'deadline')} in the next 3 days" + (f", {overdue} overdue" if overdue else ""))
    goal = state.get("goal") or 0
    if goal:
        lines.append(f"Words: {state.get('today_words', 0)} of {goal}")
    streak = (state.get("streak") or {}).get("current")
    if streak:
        lines.append(f"Writing streak: {_n(streak, 'day')}")
    n = {"keys": [f"digest:{day}"], "rule": "digest", "title": f"Good morning: {_n(len(routines), 'routine')}, {_n(len(soon), 'deadline')} soon",
         "message": "\n".join(lines), "priority": 3, "tags": ["sunrise"], "click": click, "actions": _digest_actions(state)}
    return n


def deadlines(state: dict, now: datetime, prefs: dict, click: str | None) -> list[dict]:
    clock = r.clock_in_zone(now)
    if not in_window(clock, prefs["deadline_at"], prefs["deadline_window_h"]):
        return []
    groups: dict[int, list[dict]] = {}
    for d in state.get("deadlines", []):
        if d.get("no_ai"):
            continue
        days = d["days"]
        if days in TIERS or days == -1:
            groups.setdefault(days, []).append(d)
    out = []
    for days in sorted(groups, key=lambda x: (x < 0, x)):
        items = groups[days]
        keys = [f"due:{item_id(d)}:" + ("overdue" if days < 0 else f"T-{days}") for d in items]
        per_note: dict[str, int] = {}
        for d in items:
            per_note[d["project"]] = per_note.get(d["project"], 0) + 1
        names = [f"{p} ({c})" if c > 1 else p for p, c in per_note.items()]
        shown = "\n".join(names[:5]) + (f"\nand {len(names) - 5} more" if len(names) > 5 else "")
        out.append({"keys": keys, "rule": "deadline", "title": f"{_tier_title(days)}: {_n(len(items), 'item')}",
                    "message": shown, "priority": 4 if days <= 0 else 3, "tags": ["calendar"], "click": click,
                    "actions": [{"op": "snooze", "arg": "240", "label": "Snooze 4 h"}]})
    return out


def evaluate(state: dict, now: datetime, prefs: dict, sent: set, click: str | None = None) -> list[dict]:
    """What should be sent now. Quiet hours hold everything; keys already in `sent` are filtered out."""
    if in_quiet(r.clock_in_zone(now), prefs):
        return []
    found = [x for x in [digest(state, now, prefs, click)] if x] + deadlines(state, now, prefs, click)
    out = []
    for n in found:
        keys = [k for k in n["keys"] if k not in sent]
        if not keys:
            continue
        if n["rule"] == "deadline" and len(keys) != len(n["keys"]):   # some items already pinged: send only the new ones
            n = {**n, "message": n["message"]}
        out.append({**n, "keys": keys})
    return out


def expires_at(n: dict, now: datetime, prefs: dict) -> datetime:
    """When this notification stops being worth sending (retries stop; nothing is sent late)."""
    if n["rule"] == "digest":
        start, hours = prefs["digest_at"], prefs["digest_window_h"]
    else:
        start, hours = prefs["deadline_at"], prefs["deadline_window_h"]
    left = hours * 60 - _since(r.clock_in_zone(now), start)
    return now + timedelta(minutes=max(0, left))


_policy.guard(__name__, {_policy.PURE: ["merged_prefs", "in_quiet", "in_window", "item_id", "digest", "deadlines", "evaluate", "expires_at"]})
