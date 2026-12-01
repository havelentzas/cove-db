"""Fitness logging for agents: meals, workouts, weigh-ins and water, written as Health log notes.

The notes are byte-identical to what the Desk plugin writes (see `fitness_render`), so the plugin dashboard reads
them. Rules this module enforces:

- Every field is required. There are no defaults. A field the user declines is passed as the string "skipped".
  `null` and missing fields are errors that list, in plain language, what to ask the user.
- Meals, workouts and weigh-ins are two-step: call with `confirm_token` null to get a preview and a token, show the
  user, and only after a yes call again with the same arguments plus the token. The token is an HMAC over the
  workspace, actor, tool and arguments, and expires after 15 minutes.
- Water and voiding are single-step (they are small and reversible).
- Writes go through `notes.write_health_log`, which only accepts paths inside `<health folder>/Log/<kind>/YYYY-MM/`.

Public functions take plain dicts and return plain dicts; the MCP tools in `cove.mcp_server` are thin wrappers.
Every public function is guarded in the table at the bottom (`notes:read` for reads, `health:log` for writes).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
from datetime import date as _date, datetime, timedelta

from cove import context, secrets as cove_secrets
from cove.crm.service import LOCAL_TZ, Invalid, NotFound
from cove.notes import fitness_render as fr
from cove.notes import service as ns

SKIPPED = "skipped"
TOKEN_TTL_S = 15 * 60
LOCATIONS = ("Home", "Campus", "Work", "Out", "Travel", "Other")
TARGETS_NOTE = "Fitness targets.md"
_DIR = {"meal": "Meals", "workout": "Workouts", "weigh-in": "Weigh-ins", "water": "Water"}
_TYPE = {"meal": "meal", "workout": "workout", "weigh-in": "weigh-in", "water": "hydration"}
_BAD = object()


def _now() -> datetime:
    """Current local time (naive, in COVE_TIMEZONE). Tests replace this."""
    return datetime.now(LOCAL_TZ).replace(tzinfo=None, second=0, microsecond=0)


def _hf() -> str:
    return ns._health_folder()


# ================================================================ field validation
class _Problems:
    def __init__(self, tool: str, noun: str, two_step: bool = True):
        self.tool, self.noun, self.two_step, self.items = tool, noun, two_step, []

    def add(self, field: str, msg: str) -> None:
        self.items.append((field, msg))

    def raise_if(self) -> None:
        if not self.items:
            return
        lines = "\n".join(f"- {f}: {m}" for f, m in self.items)
        tail = f"call {self.tool} again" + (" with confirm_token null" if self.two_step else "")
        raise Invalid(f"I can't {self.verb()} yet. Ask the user for:\n{lines}\nFix these and {tail}.")

    def verb(self) -> str:
        return f"{self.noun} this" if self.noun in ("void", "restore") else f"log this {self.noun}"


def _rule(kind, lo, hi, step, choices, maxlen, skip):
    if kind in ("int", "num"):
        r = f"{'a whole number' if kind == 'int' else 'a number'} from {lo} to {hi}"
        if lo is None and hi is None:
            r = "a number"
        elif hi is None:
            r = f"{'a whole number' if kind == 'int' else 'a number'} of {lo} or more"
        if step:
            r += f" in steps of {step}"
    elif kind == "bool":
        r = "true or false"
    elif kind == "choice":
        r = "one of: " + ", ".join(choices)
    elif kind == "date":
        r = "a date as YYYY-MM-DD, not in the future"
    elif kind == "time":
        r = "a time as HH:MM (24 hour), not in the future"
    else:
        r = "text" + (f" of at most {maxlen} characters" if maxlen else "")
        if kind == "line":
            r += ", one line"
    return r + (' or "skipped"' if skip else "")


def _get(p: _Problems, args: dict, name: str, ask: str, kind: str, *, skip: bool = False, lo=None, hi=None,
         step=None, choices=(), maxlen=None, label: str | None = None):
    """Read one required field. Returns the value, None for "skipped", or _BAD after recording a problem."""
    label = label or name
    rule = _rule(kind, lo, hi, step, choices, maxlen, skip)
    if name not in args or args[name] is None:
        hint = ' If they don\'t want to give it, pass "skipped".' if skip else ""
        p.add(label, f"ask the user {ask} ({rule}).{hint}")
        return _BAD
    v = args[name]
    if skip and isinstance(v, str) and v == SKIPPED:
        return None

    def bad():
        p.add(label, f"got {json.dumps(v, ensure_ascii=False)[:60]}, but this needs {rule}. Ask the user {ask}.")
        return _BAD

    if kind == "bool":
        return v if isinstance(v, bool) else bad()
    if kind in ("int", "num"):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return bad()
        if kind == "int" and v != int(v):
            return bad()
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return bad()
        if step and abs(v / step - round(v / step)) > 1e-6:
            return bad()
        return int(v) if kind == "int" or v == int(v) else round(float(v), 2)
    if kind == "choice":
        if isinstance(v, str):
            for c in choices:
                if v.strip().lower() == c.lower():
                    return c
        return bad()
    if kind == "date":
        if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return bad()
        try:
            _date.fromisoformat(v)
        except ValueError:
            return bad()
        return v
    if kind == "time":
        if not isinstance(v, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            return bad()
        return v
    # text / line
    if not isinstance(v, str):
        return bad()
    t = fr.js_trim(v)
    if not t or (maxlen and len(t) > maxlen) or (kind == "line" and re.search(r"[\r\n]", t)):
        return bad()
    if fr.has_task_pattern(t):
        p.add(label, "can't contain checkbox task syntax (- [ ]) or due:: markers. Ask the user to reword it.")
        return _BAD
    return t


def _only_keys(p: _Problems, args: dict, allowed, prefix: str = "") -> None:
    for k in args:
        if k not in allowed:
            p.add(f"{prefix}{k}", f"is not a field of {p.tool}. Remove it.")


def _not_future(p: _Problems, date, time) -> None:
    if date in (_BAD, None) or time in (_BAD, None):
        return
    if datetime.fromisoformat(f"{date}T{time}") > _now() + timedelta(minutes=1):
        p.add("date" if date > _now().strftime("%Y-%m-%d") else "time",
              f"{date} {time} is in the future. Ask the user when it actually happened.")


def _scrub(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


# ================================================================ meal
_MEAL_KEYS = {"eaten_date", "eaten_time", "meal", "items", "quick_total", "title", "water_ml", "hunger", "fullness",
              "hard_to_finish", "location", "pill_taken", "tags", "notes", "if_duplicate", "confirm_token"}
_ITEM_KEYS = {"name", "qty", "unit", "kcal", "protein_g", "carbs_g", "fat_g", "liquid"}


def _meal_record(args: dict, day_starts_at: str) -> tuple[dict, list[str]]:
    p = _Problems("log_meal", "meal")
    _only_keys(p, args, _MEAL_KEYS)
    d = _get(p, args, "eaten_date", "what date they ate it", "date")
    t = _get(p, args, "eaten_time", "what time they ate it", "time")
    _not_future(p, d, t)
    meal = _get(p, args, "meal", "which meal it was", "choice", choices=fr.MEAL_TYPES)

    items, quick = [], None
    raw_items, raw_q = args.get("items"), args.get("quick_total")
    if raw_items is None or not isinstance(raw_items, list):
        p.add("items", "ask the user what they ate, as a list of foods with amount, unit and calories. Use [] only "
                       "together with quick_total, when they only know a calorie total.")
    if raw_q is None:
        p.add("quick_total", 'ask the user whether they only know a calorie total. Pass "not_used" when you list foods in items.')
    if isinstance(raw_items, list) and raw_q is not None:
        if raw_q == "not_used":
            if not raw_items:
                p.add("items", "is empty. Ask the user what they ate, or for a calorie total to use quick_total.")
        elif isinstance(raw_q, dict):
            if raw_items:
                p.add("quick_total", 'and items can\'t both be used. Pass "not_used" for quick_total, or [] for items.')
            _only_keys(p, raw_q, {"kcal", "protein_g"}, "quick_total.")
            k = _get(p, raw_q, "kcal", "the total calories", "int", lo=0, hi=5000, label="quick_total.kcal")
            pr = _get(p, raw_q, "protein_g", "the total protein in grams", "num", skip=True, lo=0, hi=500,
                      label="quick_total.protein_g")
            if k is not _BAD and pr is not _BAD:
                quick = _scrub({"kcal": k, "protein_g": pr})
        else:
            p.add("quick_total", 'must be {"kcal": ..., "protein_g": ...} or "not_used".')
    if isinstance(raw_items, list):
        if len(raw_items) > 40:
            p.add("items", "has more than 40 foods. Ask the user to group them.")
        for n, it in enumerate(raw_items[:40], 1):
            lab = f"items[{n}]"
            if not isinstance(it, dict):
                p.add(lab, "must be an object with name, qty, unit, kcal, protein_g, carbs_g, fat_g, liquid.")
                continue
            _only_keys(p, it, _ITEM_KEYS, f"{lab}.")
            nm = _get(p, it, "name", "what the food was", "line", maxlen=80, label=f"{lab}.name")
            qty = _get(p, it, "qty", "how much they had", "num", lo=0.01, hi=100000, label=f"{lab}.qty")
            unit = _get(p, it, "unit", "the unit of the amount", "choice", choices=("g", "ml", "piece", "serving"),
                        label=f"{lab}.unit")
            kcal = _get(p, it, "kcal", "the calories for this food", "num", lo=0, hi=5000, label=f"{lab}.kcal")
            mac = {k: _get(p, it, k, f"the {w} in grams for this food", "num", skip=True, lo=0, hi=500, label=f"{lab}.{k}")
                   for k, w in (("protein_g", "protein"), ("carbs_g", "carbs"), ("fat_g", "fat"))}
            liq = _get(p, it, "liquid", "whether it is a drink", "bool", label=f"{lab}.liquid")
            if _BAD not in (nm, qty, unit, kcal, liq, *mac.values()):
                row = {"name": nm, "qty": qty, "unit": unit, "kcal": kcal, **{k: v for k, v in mac.items() if v is not None}}
                if liq:
                    row["liquid"] = True
                row["manual"] = True
                items.append(row)

    title = _get(p, args, "title", "a short title for the meal", "line", skip=True, maxlen=80)
    water = _get(p, args, "water_ml", "how much water they drank with it, in ml (0 if none)", "int", lo=0, hi=3000)
    hunger = _get(p, args, "hunger", "how hungry they were before", "int", skip=True, lo=1, hi=5)
    full = _get(p, args, "fullness", "how full they felt after", "int", skip=True, lo=1, hi=5)
    hard = _get(p, args, "hard_to_finish", "whether it was hard to finish", "bool")
    loc = _get(p, args, "location", "where they ate", "choice", skip=True, choices=LOCATIONS)
    pill = _get(p, args, "pill_taken", "whether they took their evening pill (dinner only)", "bool", skip=True)
    if pill not in (_BAD, None) and meal not in (_BAD, "dinner"):
        p.add("pill_taken", 'only applies to dinner. Pass "skipped" for other meals.')
    tags = _tags(p, args)
    notes = _get(p, args, "notes", "any notes about the meal", "text", skip=True, maxlen=1000)
    dup = _get(p, args, "if_duplicate", "nothing; choose refuse unless the user says to log it again", "choice",
               choices=("refuse", "log_anyway"))
    _confirm_arg(p, args)
    p.raise_if()

    day = fr.nutrition_day(f"{d}T{t}", day_starts_at)
    q_title = title if title is not None else (fr.auto_title(items) if items else fr.cap(meal))
    rec = _scrub({
        "date": day, "time": t, "eatenAt": f"{d}T{t}", "meal": meal, "title": q_title, "items": items,
        "estimated": quick is not None, "quickTotal": quick, "water_ml": water, "hunger": hunger, "fullness": full,
        "hardToFinish": hard, "location": loc, "pillTaken": pill, "tags": tags, "notes": notes, "status": "logged",
    })
    rec["_dup"] = dup
    return rec, []


def _tags(p: _Problems, args: dict) -> list[str]:
    v = args.get("tags")
    if v is None:
        p.add("tags", 'ask the user for tags (a list of words, e.g. ["quick"]). Pass "skipped" if none.')
        return []
    if v == SKIPPED:
        return []
    if not isinstance(v, list) or any(not isinstance(x, str) for x in v) or len(v) > 10:
        p.add("tags", 'must be a list of at most 10 words, or "skipped". Ask the user.')
        return []
    out = fr.parse_tags(" ".join(v))
    return out


def _confirm_arg(p: _Problems, args: dict) -> None:
    if "confirm_token" not in args:
        p.add("confirm_token", "is required: pass null for the preview, or the token from the preview to confirm.")
    elif args["confirm_token"] is not None and not isinstance(args["confirm_token"], str):
        p.add("confirm_token", "must be null or the token string from the preview.")


# ================================================================ workout
_WORKOUT_KEYS = {"date", "time", "session", "intro", "deload", "travel", "duration_min", "bodyweight_kg", "exercises",
                 "energy", "sleep_quality", "soreness", "mood", "sleep_h", "steps", "cardio_min", "cardio_type", "notes",
                 "if_duplicate", "confirm_token"}


def _workout_record(args: dict) -> tuple[dict, list[str]]:
    p = _Problems("log_workout", "workout")
    _only_keys(p, args, _WORKOUT_KEYS)
    d = _get(p, args, "date", "what date the workout was", "date")
    t = _get(p, args, "time", "what time it started", "time")
    _not_future(p, d, t)
    session = _get(p, args, "session", "the name of the session (e.g. Upper A)", "line", skip=True, maxlen=80)
    intro = _get(p, args, "intro", "whether it was an intro-week session", "bool")
    deload = _get(p, args, "deload", "whether it was a deload session", "bool")
    travel = _get(p, args, "travel", "whether they were travelling", "bool")
    dur = _get(p, args, "duration_min", "how long it took, in minutes", "int", skip=True, lo=5, hi=240)
    bw = _get(p, args, "bodyweight_kg", "their bodyweight that day, in kg", "num", skip=True, lo=30, hi=200, step=0.1)

    exercises, warnings, working = [], [], 0
    raw = args.get("exercises")
    if not isinstance(raw, list) or not raw:
        p.add("exercises", "ask the user what exercises they did, each with its sets (weight_kg, reps, rpe, warmup, note).")
    else:
        for n, ex in enumerate(raw[:40], 1):
            lab = f"exercises[{n}]"
            if not isinstance(ex, dict):
                p.add(lab, "must be an object with exercise, sets, note.")
                continue
            _only_keys(p, ex, {"exercise", "sets", "note"}, f"{lab}.")
            name = _get(p, ex, "exercise", "the exercise name", "line", maxlen=80, label=f"{lab}.exercise")
            note = _get(p, ex, "note", "any note on this exercise", "text", skip=True, maxlen=300, label=f"{lab}.note")
            sets, rs = [], ex.get("sets")
            if not isinstance(rs, list) or not rs:
                p.add(f"{lab}.sets", "ask the user for the sets of this exercise (at least one).")
                rs = []
            for m, st in enumerate(rs[:30], 1):
                sl = f"{lab}.sets[{m}]"
                if not isinstance(st, dict):
                    p.add(sl, "must be an object with weight_kg, reps, rpe, warmup, note.")
                    continue
                _only_keys(p, st, {"weight_kg", "reps", "rpe", "warmup", "note"}, f"{sl}.")
                w = _get(p, st, "weight_kg", "the weight in kg (0 for bodyweight)", "num", lo=0, hi=1000, label=f"{sl}.weight_kg")
                r = _get(p, st, "reps", "how many reps", "int", lo=1, hi=100, label=f"{sl}.reps")
                rpe = _get(p, st, "rpe", "how hard it was (RPE)", "num", skip=True, lo=5, hi=10, step=0.5, label=f"{sl}.rpe")
                wu = _get(p, st, "warmup", "whether it was a warm-up set", "bool", label=f"{sl}.warmup")
                sn = _get(p, st, "note", "any note on this set", "text", skip=True, maxlen=200, label=f"{sl}.note")
                if _BAD in (w, r, rpe, wu, sn):
                    continue
                sets.append(_scrub({"w": w, "r": r, "rpe": rpe, "warmup": wu, "note": sn}))
                if not wu:
                    working += 1
                if intro is True and rpe is not None and rpe > 7:
                    warnings.append(f"{name or 'exercise ' + str(n)}: set {m} is RPE {fr.js_num(rpe)} in an intro week "
                                    "(the plan caps intro sets at RPE 7). Check with the user.")
            if name is not _BAD and note is not _BAD and sets:
                exercises.append(_scrub({"exercise": name, "sets": sets, "note": note}))
        if len(raw) > 40:
            p.add("exercises", "has more than 40 exercises. Ask the user to split the log.")
        if not working and not any("sets" in str(i) for i in p.items):
            p.add("exercises", "has no working set. Ask the user for at least one set that is not a warm-up.")

    energy = _get(p, args, "energy", "their energy that day", "int", skip=True, lo=1, hi=5)
    sq = _get(p, args, "sleep_quality", "how well they slept", "int", skip=True, lo=1, hi=5)
    sore = _get(p, args, "soreness", "how sore they were", "int", skip=True, lo=1, hi=5)
    mood = _get(p, args, "mood", "their mood", "int", skip=True, lo=1, hi=5)
    sleep_h = _get(p, args, "sleep_h", "how many hours they slept", "num", skip=True, lo=0, hi=14, step=0.5)
    steps = _get(p, args, "steps", "their step count", "int", skip=True, lo=0, hi=100000)
    cmin = _get(p, args, "cardio_min", "minutes of cardio", "int", skip=True, lo=0, hi=300)
    ctype = _get(p, args, "cardio_type", "the kind of cardio", "line", skip=True, maxlen=80)
    notes = _get(p, args, "notes", "any notes on the session", "text", skip=True, maxlen=1000)
    dup = _get(p, args, "if_duplicate", "nothing; choose refuse unless the user says to log it again", "choice",
               choices=("refuse", "log_anyway"))
    _confirm_arg(p, args)
    p.raise_if()
    rec = _scrub({"date": d, "time": t, "session": session, "intro": intro, "deload": deload, "travel": travel,
                  "durationMin": dur, "bodyweightKg": bw, "exercises": exercises, "energy": energy, "sleepH": sleep_h,
                  "sleepQuality": sq, "soreness": sore, "mood": mood, "steps": steps, "cardioMin": cmin,
                  "cardioType": ctype, "notes": notes, "status": "logged"})
    rec["_dup"] = dup
    return rec, warnings


# ================================================================ weigh-in
_WEIGH_KEYS = {"date", "time", "weight_kg", "standard", "waist_cm", "chest_cm", "arm_cm", "thigh_cm", "body_fat_pct",
               "notes", "if_duplicate", "confirm_token"}


def _weigh_record(args: dict) -> tuple[dict, list[str]]:
    p = _Problems("log_weigh_in", "weigh-in")
    _only_keys(p, args, _WEIGH_KEYS)
    d = _get(p, args, "date", "what date they weighed in", "date")
    t = _get(p, args, "time", "what time they weighed in", "time")
    _not_future(p, d, t)
    kg = _get(p, args, "weight_kg", "their weight in kg", "num", lo=30, hi=200, step=0.1)
    std = _get(p, args, "standard", "whether it was under standard conditions (morning, fasted, after the toilet)", "bool")
    tape = {k: _get(p, args, k, f"their {w} in cm", "num", skip=True, lo=10, hi=200, step=0.5)
            for k, w in (("waist_cm", "waist"), ("chest_cm", "chest"), ("arm_cm", "arm"), ("thigh_cm", "thigh"))}
    bf = _get(p, args, "body_fat_pct", "their body fat percentage", "num", skip=True, lo=3, hi=50)
    notes = _get(p, args, "notes", "any notes", "text", skip=True, maxlen=1000)
    dup = _get(p, args, "if_duplicate", "nothing; choose refuse unless the user says to log it again", "choice",
               choices=("refuse", "log_anyway"))
    _confirm_arg(p, args)
    p.raise_if()
    rec = _scrub({"date": d, "time": t, "weightKg": kg, "standard": std, "waistCm": tape["waist_cm"],
                  "chestCm": tape["chest_cm"], "armCm": tape["arm_cm"], "thighCm": tape["thigh_cm"],
                  "bodyFatPct": bf, "notes": notes, "status": "logged"})
    rec["_dup"] = dup
    return rec, []


# ================================================================ reading the log
def _months(since: str, until: str) -> list[str]:
    y, m = int(since[:4]), int(since[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= until[:7]:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _entries(kinds, since: str, until: str) -> tuple[list[dict], dict]:
    """Logged-or-void Health log entries whose date is in [since, until]. Conflict copies are skipped and counted."""
    hf = _hf()
    out, cov = [], {"conflict_copies_skipped": 0, "unreadable_notes": 0}
    for kind in kinds:
        for month in _months(since, fr.add_days(until, 1)):
            for f in ns._live_files_under(f"{hf}/Log/{_DIR[kind]}/{month}", with_content=True):
                name = f["path"].rsplit("/", 1)[-1]
                if not name.lower().endswith(".md"):
                    continue
                if " (conflict " in name:
                    cov["conflict_copies_skipped"] += 1
                    continue
                fm = fr.parse_frontmatter(f["content"])
                date = fm.get("date")
                if fm.get("desk") != "fitness" or fm.get("type") != _TYPE[kind] or not fm.get("id") or not isinstance(date, str):
                    cov["unreadable_notes"] += 1
                    continue
                if not since <= date <= until:
                    continue
                out.append({"kind": kind, "id": str(fm["id"]), "path": f["path"], "file_id": f["id"],
                            "version": f["version"], "fm": fm, "content": f["content"],
                            "status": fm.get("status") or "logged"})
    out.sort(key=lambda e: (e["fm"]["date"], str(e["fm"].get("time") or ""), e["path"]))
    return out, cov


def _num(v, default=None):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def _summary(e: dict) -> str:
    fm, k = e["fm"], e["kind"]
    if k == "meal":
        return f"{fm.get('meal')} at {fm.get('time')} ({_num(fm.get('kcal'), 0)} kcal)"
    if k == "workout":
        return f"workout {str(fm.get('session') or 'Workout').strip('[]')} at {fm.get('time')}"
    if k == "weigh-in":
        return f"weigh-in at {fm.get('time')} ({fm.get('weight_kg')} kg)"
    return f"water {_num(fm.get('water_ml'), 0)} ml"


def _row(e: dict) -> dict:
    fm, k = e["fm"], e["kind"]
    base = {"id": e["id"], "kind": k, "date": fm.get("date"), "status": e["status"], "path": e["path"],
            "summary": _summary(e)}
    if k == "meal":
        base.update(time=fm.get("time"), meal=fm.get("meal"), title=fm.get("title"), kcal=_num(fm.get("kcal"), 0),
                    protein_g=_num(fm.get("protein_g")), carbs_g=_num(fm.get("carbs_g")), fat_g=_num(fm.get("fat_g")),
                    water_ml=_num(fm.get("water_ml"), 0), estimated=bool(fm.get("estimated")),
                    macros_complete=bool(fm.get("macros_complete")))
    elif k == "workout":
        base.update(time=fm.get("time"), session=str(fm.get("session") or "").strip("[]") or None,
                    duration_min=_num(fm.get("duration_min")), hard_sets=_num(fm.get("hard_sets")),
                    volume_kg=_num(fm.get("volume_kg")))
    elif k == "weigh-in":
        base.update(time=fm.get("time"), weight_kg=_num(fm.get("weight_kg")), standard=fm.get("standard"))
    else:
        base.update(water_ml=_num(fm.get("water_ml"), 0))
    return base


def _day_totals(meals: list[dict], water_file_ml: int) -> dict:
    t = {"kcal": 0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0, "water_ml": water_file_ml, "liquid_kcal": 0,
         "meals_with_unknown_macros": 0}
    for m in meals:
        t["kcal"] += m["kcal"] or 0
        for k in ("protein_g", "carbs_g", "fat_g"):
            t[k] += m[k] or 0
        t["water_ml"] += m["water_ml"] or 0
        if not m["macros_complete"]:
            t["meals_with_unknown_macros"] += 1
    for k in ("protein_g", "carbs_g", "fat_g"):
        t[k] = fr.round1(t[k])
    return t


# ================================================================ targets
def _read_targets() -> tuple[dict | None, str | None]:
    """(settings in the plugin's camelCase names, None) or (None, reason it is unavailable)."""
    path = f"{_hf()}/{TARGETS_NOTE}"
    f = ns._live_file(path)
    if not f:
        return None, f"No targets note at {path}. Ask the user to create it in Desk or by hand."
    fm = fr.parse_frontmatter(f["content"])
    n = lambda k: _num(fm.get(k))
    ramp_on = fm.get("ramp_enabled") is not False
    steps = fm.get("ramp_steps")
    steps = [x for x in steps if _num(x) is not None] if isinstance(steps, list) else []
    missing = []
    if n("protein_target_g") is None:
        missing.append("protein_target_g")
    if n("water_target_ml") is None:
        missing.append("water_target_ml")
    if ramp_on and steps:
        if not isinstance(fm.get("ramp_start"), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fm["ramp_start"]):
            missing.append("ramp_start")
    elif n("kcal_target") is None:
        missing.append("kcal_target")
    if missing:
        return None, f"The targets note at {path} is missing or has invalid: {', '.join(missing)}. Ask the user to fix it."
    s = {"rampEnabled": ramp_on and bool(steps), "rampStart": fm.get("ramp_start"), "rampSteps": steps,
         "kcalTarget": n("kcal_target"), "proteinTargetG": n("protein_target_g"), "proteinFirstStepG": n("protein_first_step_g"),
         "proteinFloorG": n("protein_floor_g"), "fatTargetG": n("fat_target_g"), "dinnerFatFloorG": n("dinner_fat_floor_g"),
         "waterTargetMl": n("water_target_ml"), "waterPerTrainingHourMl": n("water_per_training_hour_ml") or 0}
    dsa = fm.get("day_starts_at")
    s["dayStartsAt"] = dsa if isinstance(dsa, str) and re.fullmatch(r"\d{2}:\d{2}", dsa) else "04:00"
    if s["rampEnabled"] and s["kcalTarget"] is None:
        s["kcalTarget"] = steps[-1]
    return s, None


def _day_starts_at() -> str:
    s, _ = _read_targets()
    return s["dayStartsAt"] if s else "04:00"


def _targets_out(date: str, s: dict, training_min: float = 0) -> dict:
    t = fr.targets_for(date, s, training_min)
    return {"kcal": t["kcal"], "protein_g": t["proteinG"], "protein_floor_g": t["proteinFloorG"], "fat_g": t["fatG"],
            "carbs_g": t["carbsG"], "dinner_fat_floor_g": t["dinnerFatFloorG"], "water_ml": t["waterMl"]}


# ================================================================ confirmation tokens
def _canonical(args: dict) -> str:
    return json.dumps({k: v for k, v in args.items() if k != "confirm_token"}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False, default=str)


def _sig(tool: str, args: dict, exp: int, actor: str) -> str:
    key = hmac.new(cove_secrets.get("token_pepper").encode(), b"cove-fitness-confirm-v1", hashlib.sha256).digest()
    ws = context.current().workspace.id
    msg = f"{ws}|{actor}|{tool}|{exp}|{hashlib.sha256(_canonical(args).encode()).hexdigest()}"
    return base64.urlsafe_b64encode(hmac.new(key, msg.encode(), hashlib.sha256).digest()).decode().rstrip("=")


def _confirm_token(tool: str, args: dict, actor: str) -> str:
    exp = int(_now().replace(tzinfo=LOCAL_TZ).timestamp()) + TOKEN_TTL_S
    return f"v1.{exp}.{_sig(tool, args, exp, actor)}"


def _check_token(tool: str, args: dict, actor: str, token: str) -> None:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1" or not parts[1].isdigit():
        raise Invalid("That confirmation token isn't valid. Preview again with confirm_token null.")
    exp = int(parts[1])
    if not hmac.compare_digest(_sig(tool, args, exp, actor), parts[2]):
        raise Invalid("The arguments changed since the preview; preview again.")
    if exp < int(_now().replace(tzinfo=LOCAL_TZ).timestamp()):
        raise Invalid("This confirmation expired; preview again.")


# ================================================================ duplicates
def _minutes(a: str, b: str) -> float:
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds()) / 60


def _find_duplicates(kind: str, rec: dict) -> list[dict]:
    es, _ = _entries([kind], rec["date"], rec["date"])
    out = []
    for e in es:
        if e["status"] != "logged":
            continue
        fm = e["fm"]
        if kind == "meal":
            same_meal = fm.get("meal") == rec["meal"] and isinstance(fm.get("eaten_at"), str)
            if not same_meal or _minutes(fm["eaten_at"], rec["eatenAt"]) > 30:
                continue
            data = fr.parse_desk_data(e["content"]) or {}
            old = {str(i.get("name", "")).lower() for i in data.get("items", [])}
            new = {i["name"].lower() for i in rec.get("items", [])}
            new_kcal = fr.meal_totals(rec)["kcal"]
            if fm.get("kcal") == new_kcal or (old and old == new):
                out.append(e)
        elif kind == "workout":
            close = _minutes(f"{fm['date']}T{fm.get('time')}", f"{rec['date']}T{rec['time']}") <= 60
            name = str(fm.get("session") or "").strip("[]").lower()
            if close or (rec.get("session") and name == rec["session"].lower()):
                out.append(e)
        elif kind == "weigh-in":
            if _minutes(f"{fm['date']}T{fm.get('time')}", f"{rec['date']}T{rec['time']}") <= 30:
                out.append(e)
    return [{"id": e["id"], "path": e["path"], "summary": _summary(e)} for e in out]


# ================================================================ two-step write
def _finalize(kind: str, rec: dict, taken_ids: set[str]) -> dict:
    rec = {k: v for k, v in rec.items() if not k.startswith("_")}
    time = rec["time"]
    day = rec["date"]
    for _ in range(50):
        rid = fr.new_id(kind, day, time)
        if rid not in taken_ids:
            break
    else:
        raise Invalid("Couldn't allocate a unique id; try again.")
    rec = {"id": rid, **rec, "logged": _now().strftime("%Y-%m-%dT%H:%M")}
    return rec


def _render(kind: str, rec: dict) -> str:
    try:
        return fr.render(kind, rec)
    except ValueError as e:
        raise Invalid(str(e)) from None


def _taken_names(kind: str, folder: str) -> list[str]:
    return [f["path"].rsplit("/", 1)[-1] for f in ns._live_files_under(f"{_hf()}/{folder}")]


def _plan_path(kind: str, rec: dict) -> str:
    probe = {**rec}
    folder, _ = fr.file_name_for(kind, probe, ())
    folder, file = fr.file_name_for(kind, probe, _taken_names(kind, folder))
    return f"{_hf()}/{folder}/{file}"


def _two_step(tool: str, kind: str, args: dict, actor: str, rec: dict, warnings: list[str], extra: dict) -> dict:
    dup_policy = rec["_dup"]
    dups = _find_duplicates(kind, rec)
    if dups and dup_policy == "refuse":
        d = dups[0]
        raise Invalid(f"This looks like a duplicate of {d['summary']} ({d['path']}). Ask the user; if they want both, "
                      'call again with if_duplicate "log_anyway".')
    day_ids = {e["id"] for e in _entries([kind], rec["date"], rec["date"])[0]}
    token = args.get("confirm_token")
    final = _finalize(kind, rec, day_ids)
    text = _render(kind, final)
    if token is None:
        out = {"status": "needs_confirmation", "summary": extra["summary"], "path": _plan_path(kind, final),
               "possible_duplicates": dups, "preview_markdown": text,
               "confirm_token": _confirm_token(tool, args, actor),
               "next": f"Show the user this summary. Only if they say yes, call {tool} again with exactly the same "
                       "arguments and this confirm_token."}
        out.update({k: v for k, v in extra.items() if k != "summary"})
        if warnings:
            out["warnings"] = warnings
        return out
    _check_token(tool, args, actor, token)
    for _ in range(5):
        path = _plan_path(kind, final)
        try:
            res = ns.write_health_log(path, text, actor)
            break
        except ns.PathTaken:
            continue
    else:
        raise Invalid("Couldn't find a free file name; try again.")
    f = res["file"]
    return {"status": "logged", "id": final["id"], "path": f["path"], "file_id": f["id"],
            "ref": f"cove:notes/file/{f['id']}", "version": f["version"]}


def log_meal(args: dict, actor: str) -> dict:
    s = _read_targets()[0]
    rec, warn = _meal_record(args, s["dayStartsAt"] if s else "04:00")
    meals = [_row(e) for e in _entries(["meal"], rec["date"], rec["date"])[0] if e["status"] == "logged"]
    water_file = _water_file(rec["date"])
    tot = fr.meal_totals(rec)
    before = _day_totals(meals, water_file["ml"] if water_file else 0)
    after = {"kcal": before["kcal"] + tot["kcal"], "protein_g": fr.round1(before["protein_g"] + (tot["protein_g"] or 0)),
             "water_ml": before["water_ml"] + (rec.get("water_ml") or 0)}
    if s:
        tg = _targets_out(rec["date"], s)
        after.update(kcal_remaining=tg["kcal"] - after["kcal"], protein_remaining_g=fr.round1(tg["protein_g"] - after["protein_g"]))
    summary = f"{rec['meal']} on {rec['eatenAt'].replace('T', ' ')}: {rec['title']}, {tot['kcal']} kcal"
    return _two_step("log_meal", "meal", args, actor, rec, warn,
                     {"summary": summary, "counts_toward": rec["date"], "day_after": after})


def log_workout(args: dict, actor: str) -> dict:
    rec, warn = _workout_record(args)
    st = fr.workout_stats(rec)
    summary = (f"{rec.get('session') or 'Workout'} on {rec['date']} {rec['time']}: {len(rec['exercises'])} exercises, "
               f"{st['hardSets']} hard sets, {st['volumeKg']} kg volume")
    return _two_step("log_workout", "workout", args, actor, rec, warn, {"summary": summary})


def log_weigh_in(args: dict, actor: str) -> dict:
    rec, warn = _weigh_record(args)
    summary = f"weigh-in on {rec['date']} {rec['time']}: {fr.js_num(rec['weightKg'])} kg"
    return _two_step("log_weigh_in", "weigh-in", args, actor, rec, warn, {"summary": summary})


# ================================================================ water and void (single step)
def _water_path(day: str) -> str:
    return f"{_hf()}/Log/Water/{day[:7]}/{day} Water.md"


def _water_file(day: str) -> dict | None:
    f = ns._live_file(_water_path(day))
    if not f:
        return None
    fm = fr.parse_frontmatter(f["content"])
    return {**f, "fm": fm, "ml": int(_num(fm.get("water_ml"), 0))}


def log_water(args: dict, actor: str) -> dict:
    """Add water to a nutrition day's Water note, creating it on the first entry."""
    p = _Problems("log_water", "water", two_step=False)
    _only_keys(p, args, {"date", "time", "amount_ml", "if_duplicate"})
    d = _get(p, args, "date", "what date they drank it", "date")
    t = _get(p, args, "time", "what time they drank it", "time")
    _not_future(p, d, t)
    ml = _get(p, args, "amount_ml", "how much water, in ml", "int", lo=1, hi=3000)
    _get(p, args, "if_duplicate", "nothing; choose refuse unless the user says to log it again", "choice",
         choices=("refuse", "log_anyway"))
    p.raise_if()
    day = fr.nutrition_day(f"{d}T{t}", _day_starts_at())
    for attempt in range(2):
        cur = _water_file(day)
        if cur is None:
            rec = {"id": fr.new_id("water", day), "date": day, "waterMl": ml}
            try:
                res = ns.write_health_log(_water_path(day), _render("water", rec), actor)
            except ns.PathTaken:
                continue
            f = res["file"]
            return {"status": "logged", "day": day, "added_ml": ml, "total_ml": ml, "path": f["path"],
                    "file_id": f["id"], "ref": f"cove:notes/file/{f['id']}", "version": f["version"]}
        fm = cur["fm"]
        if fm.get("desk") != "fitness" or fm.get("type") != "hydration":
            raise Invalid(f"{cur['path']} is not a Desk water note; I won't change it.")
        if fm.get("status") == "void":
            raise Invalid(f"The water entry for {day} is voided. Restore it with void_fitness_entry first.")
        total = cur["ml"] + ml
        new = fr.set_frontmatter_line(cur["content"], "water_ml", str(total))
        if new is None:
            raise Invalid(f"{cur['path']} has no water_ml line; I won't change it.")
        res = ns.write_health_log(cur["path"], new, actor, base_version=cur["version"], replace=True)
        f = res["file"]
        return {"status": "logged", "day": day, "added_ml": ml, "total_ml": total, "path": f["path"],
                "file_id": f["id"], "ref": f"cove:notes/file/{f['id']}", "version": f["version"]}
    raise Invalid("Couldn't update the water note; try again.")


def void_entry(entry_id: str, void: bool, actor: str) -> dict:
    """Mark a logged entry void (excluded from totals) or restore it. Only the status line changes."""
    p = _Problems("void_fitness_entry", "void" if void is True else "restore", two_step=False)
    if not isinstance(entry_id, str) or not re.fullmatch(r"[a-z]+-\d{8}(-\d{4}-[0-9a-z]{4})?", entry_id or ""):
        p.add("entry_id", "ask the user which entry (the id from get_fitness_day or list_fitness_logs, "
                          "e.g. meal-20260310-1230-ab12).")
    if not isinstance(void, bool):
        p.add("void", "ask the user whether to void it (true) or restore it (false).")
    p.raise_if()
    hits = [h for h in ns._live_by_entry_id(f"{_hf()}/Log", entry_id) if " (conflict " not in h["path"]]
    if not hits:
        raise NotFound(f"no Health log entry with id {entry_id}")
    h = hits[0]
    fm = fr.parse_frontmatter(h["content"])
    if fm.get("desk") != "fitness" or not ns._in_health_log(h["path"]):
        raise Invalid(f"{h['path']} is not a Desk fitness entry; I won't change it.")
    want = "void" if void else "logged"
    if (fm.get("status") or "logged") == want:
        return {"status": "unchanged", "id": entry_id, "path": h["path"], "entry_status": want}
    new = fr.set_frontmatter_line(h["content"], "status", want)
    if new is None:
        raise Invalid(f"{h['path']} has no status line; I won't change it.")
    res = ns.write_health_log(h["path"], new, actor, base_version=h["version"], replace=True)
    return {"status": "voided" if void else "restored", "id": entry_id, "path": res["file"]["path"],
            "entry_status": want, "version": res["file"]["version"]}


# ================================================================ reads
def _check_date(v, name="date") -> str:
    p = _Problems("this tool", "read")
    d = _get(p, {name: v}, name, "which date", "date")
    if d is _BAD:
        raise Invalid(f"{p.items[0][0]}: {p.items[0][1]}")
    return d


def day(date: str) -> dict:
    """Everything logged for one nutrition day, with totals, targets and what is left."""
    d = _check_date(date)
    s, why = _read_targets()
    es, cov = _entries(["meal", "workout", "weigh-in", "water"], d, d)
    rows = [_row(e) for e in es]
    by = lambda k: [r for r in rows if r["kind"] == k]
    live = lambda k: [r for r in by(k) if r["status"] == "logged"]
    water_rows = live("water")
    totals = _day_totals(live("meal"), sum(r["water_ml"] for r in water_rows))
    training = sum(r["duration_min"] or 0 for r in live("workout"))
    out = {"date": d, "totals": totals, "meals": by("meal"), "workouts": by("workout"), "weigh_ins": by("weigh-in"),
           "water_ml": totals["water_ml"], "water_note_ml": sum(r["water_ml"] for r in water_rows),
           "coverage": {**cov, "meals_logged": len(live("meal")), "workouts_logged": len(live("workout")),
                        "weigh_ins_logged": len(live("weigh-in")), "water_logged": bool(water_rows),
                        "voided_entries": len([r for r in rows if r["status"] != "logged"]),
                        "note": "Void entries are listed but not counted. Anything not logged is not in the totals."}}
    if s:
        tg = _targets_out(d, s, training)
        out["targets"] = tg
        out["remaining"] = {"kcal": tg["kcal"] - totals["kcal"], "protein_g": fr.round1(tg["protein_g"] - totals["protein_g"]),
                            "carbs_g": fr.round1(tg["carbs_g"] - totals["carbs_g"]),
                            "fat_g": fr.round1(tg["fat_g"] - totals["fat_g"]), "water_ml": tg["water_ml"] - totals["water_ml"]}
    else:
        out["targets"] = {"available": False, "reason": why}
        out["remaining"] = None
    return out


def list_logs(kind: str, since: str | None, until: str | None, include_void: bool, limit: int) -> dict:
    """Summaries of logged entries, newest first. Defaults to the last 7 days."""
    kinds = {"meal": ["meal"], "workout": ["workout"], "weigh-in": ["weigh-in"], "water": ["water"],
             "all": ["meal", "workout", "weigh-in", "water"]}
    if kind not in kinds:
        raise Invalid('kind must be one of: meal, workout, weigh-in, water, all. Ask the user which.')
    today = _now().strftime("%Y-%m-%d")
    u = _check_date(until, "until") if until is not None else today
    sn = _check_date(since, "since") if since is not None else fr.add_days(u, -6)
    if sn > u:
        raise Invalid("since is after until.")
    if fr.days_between(sn, u) > 366:
        raise Invalid("The window is over a year; ask for a shorter range.")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise Invalid("limit must be a whole number from 1 to 200.")
    es, cov = _entries(kinds[kind], sn, u)
    rows = [_row(e) for e in reversed(es) if include_void or e["status"] == "logged"]
    return {"since": sn, "until": u, "count": len(rows), "truncated": len(rows) > limit, "entries": rows[:limit],
            "coverage": cov}


def targets(date: str) -> dict:
    """The day's targets from the vault note, or why they are unavailable."""
    d = _check_date(date)
    s, why = _read_targets()
    if not s:
        return {"available": False, "reason": why}
    return {"available": True, "date": d, "day_starts_at": s["dayStartsAt"], "targets": _targets_out(d, s)}


# ================================================================ authorization
from cove.auth import policy as _policy  # noqa: E402

_policy.guard(__name__, {
    "notes:read": ["day", "list_logs", "targets"],
    "health:log": ["log_meal", "log_workout", "log_weigh_in", "log_water", "void_entry"],
})
