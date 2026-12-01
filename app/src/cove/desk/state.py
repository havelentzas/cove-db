"""Desk's Today state from vault notes: routines due, deadlines, XP, level, streak, quests. Pure.

Everything here calls the ported Desk functions (routines, game, xplog, deadlines), so the numbers match Desk.
The one deliberate difference is the configurable day start (default 04:00): Desk's day starts at midnight.
"""

from __future__ import annotations

from datetime import date, datetime

from cove.auth import policy as _policy
from cove.desk import deadlines as dl
from cove.desk import game, routines as r, xplog

DEFAULT_DAY_START = "04:00"
DEFAULT_WORD_GOAL = 5000
DEFAULT_ROUTINES_FOLDER = "Desk/Routines"
DEFAULT_DAILY_FOLDER = "Daily"
DEADLINE_WINDOW_DAYS = 14   # overdue items always show; later ones show when due within this many days


def _basename(path: str) -> str:
    n = path.rsplit("/", 1)[-1]
    return n[:-3] if n.lower().endswith(".md") else n


def days_until(due: str, today: str) -> int:
    return (date.fromisoformat(due) - date.fromisoformat(today)).days


def due_label(days: int) -> str:
    if days < 0:
        return f"{-days}d late"
    if days == 0:
        return "Today"
    if days == 1:
        return "Tomorrow"
    return f"{days} days"


def build_deadlines(task_notes: list[dict], today: str, window: int = DEADLINE_WINDOW_DAYS) -> list[dict]:
    """Overdue and upcoming deadlines from notes' `due:` fields and open tasks with a 📅 / due:: date."""
    out = []
    for n in task_notes:
        fm = n.get("frontmatter") or {}
        title = n.get("title") or _basename(n["path"])
        flag = fm.get("no_ai")
        no_ai = flag is True or (isinstance(flag, str) and flag.strip().lower() in ("true", "yes", "1"))
        due = dl.parse_due(fm.get("due"))
        status = fm.get("status")
        if due and not (isinstance(status, str) and dl.is_done_word(status)):
            out.append({"title": title, "project": title, "due": due, "path": n["path"], "line": -1, "no_ai": no_ai})
        for t in dl.extract_tasks(n.get("content") or ""):
            if t["due"]:
                out.append({"title": t["text"], "project": title, "due": t["due"], "path": n["path"], "line": t["line"], "raw": t["raw"], "no_ai": no_ai})
    shown = []
    for d in dl.sort_deadlines(out):
        days = days_until(d["due"], today)
        if days <= window:
            shown.append({**d, "days": days, "label": due_label(days)})
    return shown


def build_state(now: datetime, *, day_start: str = DEFAULT_DAY_START, goal: int = DEFAULT_WORD_GOAL,
                routine_notes: list[dict], daily_notes: list[dict], xp_texts: list[str], task_notes: list[dict]) -> dict:
    """The whole Today page as plain data. `now` is an aware datetime; the Desk day is `logical_day(now, day_start)`."""
    day_start = r.parse_clock(day_start) or DEFAULT_DAY_START
    today = r.logical_day(now, day_start)

    defs_from_notes = [d for n in routine_notes if (d := r.def_from_frontmatter(n.get("frontmatter"), _basename(n["path"])))]
    defs = r.merge_defs(defs_from_notes, False)
    keys = r.route_keys([d["id"] for d in defs])
    facts = [f for n in daily_notes if (f := r.facts_from_frontmatter(n.get("frontmatter"), _basename(n["path"]), keys))]
    states = r.merge_states(facts, {}, today)

    due = r.remaining_today(today, now, defs, states, day_start)
    done_today = [d["title"] for d in defs if today in r.done_days(states.get(d["id"]))]

    days = xplog.sum_days([xplog.parse_xp_log(t) for t in xp_texts])
    xp = game.total_xp(days)
    notes = []
    if not defs_from_notes:
        notes.append("No routine notes found under the routines folder, so Desk's built-in routines are shown.")
    notes.append("Private/ is not synced to cove, so routine history kept there and focus-session XP are not included.")
    if not xp_texts:
        notes.append("No XP logs found yet (Desk/xp-log), so XP, level and streak start from zero.")
    return {
        "today": today, "day_start": day_start, "goal": goal,
        "routine_ids": [d["id"] for d in defs], "routines_due": due, "routines_done": done_today, "routines_total": len(defs),
        "deadlines": build_deadlines(task_notes, today),
        "xp": xp, "level": game.level_for(xp), "streak": game.streak_for(days, today),
        "quests": game.quests_for(days, today, goal), "today_words": days.get(today, {}).get("words", 0),
        "coverage": notes,
    }


_policy.guard(__name__, {_policy.PURE: ["days_until", "due_label", "build_deadlines", "build_state"]})
