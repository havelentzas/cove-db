"""Port of Desk routines.ts, routineDefs.ts and daily.ts: routine definitions, cadence, forgiving streaks, daily-note
facts, merged states and "what is left today". Pure. Dicts use Desk's own key names (tinyStep, cueEvent, pastCue) so
the shapes match the golden fixture. States are {routine id: {date: 'done'|'tiny'|'skipped'}}."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from cove.auth import policy as _policy
from cove.desk.game import add_days, week_start

DAILY_TZ = "Europe/Amsterdam"
KINDS = ("chore", "hygiene", "errand", "exercise")
DOWS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
RESERVED_KEYS = frozenset({"type", "date", "area", "tags", "tag", "title", "aliases", "wake", "bed", "routines_left",
                           "status", "cssclasses", "migrated", "migrated_from"})
_TRUE = {"true", "yes", "y", "x", "done", "1", "on", "checked", "✓", "✔"}
_FALSE = {"false", "no", "n", "", "not done", "0", "off", "-", "unchecked"}
_CLOCK = re.compile(r"^(\d{1,2}):(\d{2})$", re.ASCII)

DEFAULT_ROUTINES = [
    {"id": "teeth", "title": "Brush teeth", "anchor": "before bed", "tinyStep": "pick up the toothbrush", "cadence": "daily", "kind": "hygiene", "cue": "22:00", "active": True},
    {"id": "dishes", "title": "Dishes", "anchor": "after dinner", "tinyStep": "put one plate in the sink", "cadence": "daily", "kind": "chore", "cue": "20:30", "active": True},
    {"id": "laundry", "title": "Laundry", "anchor": "Saturday morning", "tinyStep": "put the clothes in the machine", "cadence": "weekly:sat", "kind": "chore", "cue": "10:00", "active": True},
    {"id": "cleaning", "title": "Clean the apartment", "anchor": "after coffee on Sunday", "tinyStep": "clear one surface", "cadence": "weekly:sun", "kind": "chore", "cue": "11:00", "active": True},
    {"id": "groceries", "title": "Groceries", "anchor": "after work on Thursday", "tinyStep": "write three things on the list", "cadence": "weekly:thu", "kind": "errand", "cue": "17:30", "active": True},
    {"id": "exercise", "title": "Exercise", "anchor": "after lunch", "tinyStep": "put on the shoes", "cadence": "3/week", "kind": "exercise", "cue": "13:30", "active": True},
]


# ---------------------------------------------------------------- cadence
def slugify(s: str) -> str:
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", s.lower()))[:40]


def parse_cadence(s: str) -> dict:
    c = s.strip().lower()
    if c == "weekdays":
        return {"type": "weekdays"}
    m = re.match(r"^weekly(?::([a-z]{3}))?$", c)
    if m:
        return {"type": "weekly", "dow": DOWS.index(m.group(1)) if m.group(1) in DOWS else None}
    m = re.match(r"^every:(\d{1,3})d$", c, re.ASCII)
    if m:
        return {"type": "every", "days": max(1, int(m.group(1)))}
    m = re.match(r"^(\d)/week$", c, re.ASCII)
    if m and 1 <= int(m.group(1)) <= 7:
        return {"type": "perweek", "n": int(m.group(1))}
    return {"type": "daily"}


def dow_of(day: str) -> int:
    """0 = Sunday, like JS getUTCDay."""
    return (date.fromisoformat(day).weekday() + 1) % 7


def periods(cadence: str, today: str, count: int) -> list[dict]:
    c = parse_cadence(cadence)
    out: list[dict] = []
    if c["type"] in ("daily", "weekdays"):
        d = today
        while len(out) < count:
            if c["type"] == "daily" or 1 <= dow_of(d) <= 5:
                out.append({"start": d, "end": d, "needed": 1})
            d = add_days(d, -1)
    elif c["type"] == "every":
        for i in range(count):
            out.append({"start": add_days(today, -(i + 1) * c["days"] + 1), "end": add_days(today, -i * c["days"]), "needed": 1})
    else:
        needed = c["n"] if c["type"] == "perweek" else 1
        s = week_start(today)
        for _ in range(count):
            out.append({"start": s, "end": add_days(s, 6), "needed": needed})
            s = add_days(s, -7)
    return out


def count_in(done: set, p: dict) -> int:
    return sum(1 for d in done if p["start"] <= d <= p["end"])


def is_met(done: set, p: dict) -> bool:
    return count_in(done, p) >= p["needed"]


def is_open(p: dict, today: str) -> bool:
    return p["end"] >= today


def due_today(cadence: str, done: set, today: str) -> bool:
    c = parse_cadence(cadence)
    dow = dow_of(today)
    t = c["type"]
    if t == "daily":
        return True
    if t == "weekdays":
        return 1 <= dow <= 5
    if t == "weekly":
        return True if c["dow"] is None else c["dow"] == dow
    if t == "every":
        lo = add_days(today, -(c["days"] - 1))
        return not (today in done or any(lo <= d <= today for d in done))
    ws = week_start(today)
    return count_in(done, {"start": ws, "end": add_days(ws, 6), "needed": c["n"]}) < c["n"]


def done_in_last_7(done: set, today: str) -> int:
    return sum(1 for i in range(7) if add_days(today, -i) in done)


def forgiving_streak(cadence: str, done: set, today: str, lookback: int = 120) -> dict:
    """One missed period is forgiven, two in a row reset. The running period is never a miss."""
    current = miss = missed_run = 0
    leading = True
    for p in periods(cadence, today, lookback):
        if is_met(done, p):
            leading = False
            current += 1
            miss = 0
            continue
        if is_open(p, today):
            continue
        miss += 1
        if leading:
            missed_run = miss
        if miss >= 2:
            break
    return {"current": current, "missedRun": missed_run}


def back_on_it(tiny_step: str, missed_run: int, ever_done: bool) -> str | None:
    step = f" Smallest version: {tiny_step}." if tiny_step else ""
    if not ever_done:
        return f"Ready when you are. Start small: {tiny_step}." if tiny_step else None
    if missed_run >= 2:
        return f"Back on it whenever you like.{step}"
    return None


def done_days(states: dict | None) -> set:
    return {d for d, v in (states or {}).items() if v in ("done", "tiny")}


def next_due(cadence: str, done: set, today: str) -> str:
    c = parse_cadence(cadence)
    last = max(done) if done else None
    t = c["type"]
    if t == "daily":
        return add_days(today, 1) if today in done else today
    if t == "weekdays":
        d = add_days(today, 1) if today in done else today
        while dow_of(d) in (0, 6):
            d = add_days(d, 1)
        return d
    if t == "weekly":
        if c["dow"] is None:
            return (add_days(last, 7) if add_days(last, 7) > today else today) if last else today
        d = add_days(today, 1) if today in done else today
        while dow_of(d) != c["dow"]:
            d = add_days(d, 1)
        return d
    if t == "every":
        if not last:
            return today
        n = add_days(last, c["days"])
        return n if n > today else today
    return add_days(today, max(1, 7 // c["n"])) if today in done else today


def routine_view(def_: dict, states: dict | None, today: str) -> dict:
    done = done_days(states)
    st = forgiving_streak(def_["cadence"], done, today)
    return {"def": def_, "doneToday": today in done, "state": (states or {}).get(today), "last7": done_in_last_7(done, today),
            "streak": st["current"], "missedRun": st["missedRun"], "due": due_today(def_["cadence"], done, today),
            "line": None if today in done else back_on_it(def_["tinyStep"], st["missedRun"], len(done) > 0)}


# ---------------------------------------------------------------- definitions
def _str(v) -> str:
    if isinstance(v, bool):
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else repr(v)
    return ""


def def_from_frontmatter(fm: dict | None, basename: str) -> dict | None:
    if not fm or _str(fm.get("type")).lower() != "routine":
        return None
    title = _str(fm.get("title")) or basename
    rid = slugify(_str(fm.get("id")) or title)
    if not rid:
        return None
    kind = _str(fm.get("kind")).lower()
    cue = _str(fm.get("cue"))
    tiny = fm.get("tiny_step")
    ev = fm.get("cue_event")
    d = {"id": rid, "title": title, "anchor": _str(fm.get("anchor")),
         "tinyStep": _str(tiny if tiny is not None else fm.get("tinyStep")),
         "cadence": _str(fm.get("cadence")) or "daily", "kind": kind if kind in KINDS else "chore",
         "active": fm.get("active") is not False and _str(fm.get("active")).lower() != "false"}
    if _CLOCK.match(cue):
        d["cue"] = cue
    ev = _str(ev if ev is not None else fm.get("cueEvent"))
    if ev:
        d["cueEvent"] = ev
    if _str(fm.get("mode")) == "tiny":
        d["mode"] = "tiny"
    return d


def merge_defs(from_notes: list[dict], seeded: bool) -> list[dict]:
    if not seeded and not from_notes:
        return [dict(d) for d in DEFAULT_ROUTINES]
    seen: set = set()
    out = []
    for d in from_notes:
        if d["id"] in seen:
            continue
        seen.add(d["id"])
        out.append(d)
    return [d for d in out if d["active"]]


# ---------------------------------------------------------------- daily notes
def parse_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return True if v == 1 else False if v == 0 else None
    if not isinstance(v, str):
        return None
    s = v.strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return None if s == "" else False
    return None


def parse_clock(v) -> str | None:
    if not isinstance(v, str):
        return None
    m = _CLOCK.match(v.strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def route_keys(ids: list[str]) -> list[str]:
    seen: set = set()
    out = []
    for i in ids:
        if not re.match(r"^[a-z0-9][a-z0-9-]*$", i) or i in RESERVED_KEYS or i in seen:
            continue
        seen.add(i)
        out.append(i)
    return out


def valid_day(d: str) -> bool:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d, re.ASCII):
        return False
    try:
        return date.fromisoformat(d).isoformat() == d
    except ValueError:
        return False


def daily_date(fm: dict | None, basename: str) -> str | None:
    raw = (fm or {}).get("date")
    s = raw.strip() if isinstance(raw, str) else ""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:$|[T ])", s, re.ASCII)
    if m and valid_day(m.group(1)):
        return m.group(1)
    b = re.match(r"^(\d{4}-\d{2}-\d{2})$", basename, re.ASCII)
    return b.group(1) if b and valid_day(b.group(1)) else None


def facts_from_frontmatter(fm: dict | None, basename: str, keys: list[str]) -> dict | None:
    d = daily_date(fm, basename)
    if not d:
        return None
    fm = fm or {}
    lower: dict = {}
    for k, v in fm.items():
        lower.setdefault(k.lower(), v)
    flags = {}
    for k in keys:
        b = parse_bool(fm[k] if k in fm else lower.get(k))
        if b is not None:
            flags[k] = b
    return {"date": d, "flags": flags, "wake": parse_clock(lower.get("wake")), "bed": parse_clock(lower.get("bed"))}


def merge_states(facts: list[dict], legacy: dict, today: str) -> dict:
    """Note true = done; note false = not done (a legacy 'done' is dropped, tiny/skipped stand); missing key = legacy.
    Notes dated after today are ignored. Two notes for one date: a true in either wins."""
    out = {i: dict(days) for i, days in legacy.items()}
    by_date: dict = {}
    for f in facts:
        by_date.setdefault(f["date"], []).append(f)
    for d, lst in by_date.items():
        if d > today:
            continue
        merged: dict = {}
        for f in lst:
            for k, v in f["flags"].items():
                merged[k] = merged.get(k, False) or v
        for i, v in merged.items():
            m = out.setdefault(i, {})
            if v:
                m[d] = "done"
            elif m.get(d) == "done":
                del m[d]
    return out


# ---------------------------------------------------------------- time
def _zone() -> ZoneInfo:
    return ZoneInfo(DAILY_TZ)


def day_in_zone(now: datetime) -> str:
    return now.astimezone(_zone()).date().isoformat()


def clock_in_zone(now: datetime) -> str:
    return now.astimezone(_zone()).strftime("%H:%M")


def _mins(c: str) -> int:
    return int(c[:2]) * 60 + int(c[3:5])


def logical_day(now: datetime, day_start: str = "00:00") -> str:
    """The Desk day `now` belongs to when the day starts at `day_start` local time (04:00 means 03:30 is still yesterday)."""
    s = _mins(parse_clock(day_start) or "00:00")
    return (now.astimezone(_zone()) - timedelta(minutes=s)).date().isoformat()


def remaining_today(date_: str, now: datetime, defs: list[dict], states: dict, day_start: str = "00:00") -> list[dict]:
    """Routines due on `date_` and not done (tiny counts as started; skipped is left alone). With day_start 00:00 this
    is exactly Desk's remainingToday; a later start shifts 'today' and measures cues from the start of the day."""
    s = _mins(parse_clock(day_start) or "00:00")
    is_today = logical_day(now, day_start) == date_
    local = clock_in_zone(now)
    since = (_mins(local) - s) % 1440
    out = []
    for d in defs:
        if not d["active"]:
            continue
        st = states.get(d["id"])
        done = done_days(st)
        if date_ in done or (st or {}).get(date_) == "skipped":
            continue
        if not due_today(d["cadence"], done, date_):
            continue
        cue = d.get("cue")
        padded = (parse_clock(cue) or cue) if cue else None
        r = {"id": d["id"], "title": d["title"], "anchor": d["anchor"], "tinyStep": d["tinyStep"],
             "pastCue": bool(is_today and padded and (_mins(padded) - s) % 1440 <= since)}
        if padded:
            r["cue"] = padded
        out.append(r)
    out.sort(key=lambda r: (not r["pastCue"], (r.get("cue") or "99:99") if s == 0 else f"{(_mins(r['cue']) - s) % 1440:04d}" if r.get("cue") else "9999"))
    return out


_policy.guard(__name__, {_policy.PURE: [
    "slugify", "parse_cadence", "dow_of", "periods", "count_in", "is_met", "is_open", "due_today", "done_in_last_7",
    "forgiving_streak", "back_on_it", "done_days", "next_due", "routine_view", "def_from_frontmatter", "merge_defs",
    "parse_bool", "parse_clock", "route_keys", "valid_day", "daily_date", "facts_from_frontmatter", "merge_states",
    "day_in_zone", "clock_in_zone", "logical_day", "remaining_today"]})
