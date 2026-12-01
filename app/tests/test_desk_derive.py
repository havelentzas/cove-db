"""Parity of cove.desk with the Desk plugin's own code, via fixtures generated from it.

golden.json comes from scripts/desk-golden.mjs in the obsidian-desk repo (real TypeScript, made-up data). Regenerate it
whenever Desk's game, xp-log, routine, daily or task-reading code changes.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cove.desk import deadlines as dl, game, routines as r, xplog

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "desk" / "golden.json").read_text(encoding="utf-8"))
UNDEF = {"__undefined": True}


def _run(c):
    i = c["input"]
    fn = c["fn"]
    if fn == "game":
        d, t, g = i["days"], i["today"], i["goal"]
        xp = game.total_xp(d)
        return {"totalXp": xp, "level": game.level_for(xp), "streak": game.streak_for(d, t), "quests": game.quests_for(d, t, g),
                "weekActive": game.week_active_days(d, t), "weekStart": game.week_start(t),
                "dayXp": {k: game.day_xp(v) for k, v in d.items()}}
    if fn == "level":
        return game.level_for(i["xp"])
    if fn == "week":
        return {"weekStart": game.week_start(i["day"]), "plus3": game.add_days(i["day"], 3), "minus40": game.add_days(i["day"], -40)}
    if fn == "xplog":
        return xplog.parse_xp_log(i["text"])
    if fn == "xplog_sum":
        return xplog.sum_days([xplog.parse_xp_log(t) for t in i["texts"]])
    if fn == "xplog_path":
        return xplog.is_xp_log_path(i["path"])
    if fn == "cadence":
        return r.parse_cadence(i["cadence"])
    if fn == "routine":
        done, today, cad = set(i["done"]), i["today"], i["cadence"]
        st = r.forgiving_streak(cad, done, today)
        return {"due": r.due_today(cad, done, today), "last7": r.done_in_last_7(done, today), "streak": st,
                "nextDue": r.next_due(cad, done, today), "back": r.back_on_it("tiny", st["missedRun"], len(done) > 0)}
    if fn == "periods":
        return r.periods(i["cadence"], i["today"], i["count"])
    if fn == "routine_view":
        d = {"id": "x", "title": "X", "anchor": "a", "tinyStep": "tiny", "cadence": i["cadence"], "kind": "chore", "active": True}
        v = r.routine_view(d, i["states"], i["today"])
        return {k: v[k] for k in ("doneToday", "state", "last7", "streak", "missedRun", "due", "line")}
    if fn == "def":
        return r.def_from_frontmatter(i["fm"], i["basename"])
    if fn == "merge_defs":
        return r.merge_defs(i["fromNotes"], i["seeded"])
    if fn == "default_routines":
        return r.DEFAULT_ROUTINES
    if fn == "slugify":
        return r.slugify(i["s"])
    if fn == "parse_bool":
        v = None if i["v"] == UNDEF else i["v"]
        return r.parse_bool(v)
    if fn == "parse_clock":
        return r.parse_clock(i["v"])
    if fn == "facts":
        return r.facts_from_frontmatter(i["fm"], i["basename"], i["keys"])
    if fn == "routine_keys":
        return r.route_keys(i["ids"])
    if fn == "merge_states":
        return r.merge_states(i["facts"], i["legacy"], i["today"])
    if fn == "remaining":
        now = datetime.fromisoformat(i["now"].replace("Z", "+00:00"))
        return r.remaining_today(i["date"], now, i["defs"], i["states"])
    if fn == "remaining_ds":
        now = datetime.fromisoformat(i["now"].replace("Z", "+00:00"))
        return r.remaining_today(i["date"], now, i["defs"], i["states"], i["dayStart"])
    if fn == "logical_day":
        now = datetime.fromisoformat(i["now"].replace("Z", "+00:00"))
        return r.logical_day(now, i["dayStart"] if r.parse_clock(i["dayStart"]) else "04:00")
    if fn == "clock_in_zone":
        now = datetime.fromisoformat(i["now"].replace("Z", "+00:00"))
        return {"day": r.day_in_zone(now), "clock": r.clock_in_zone(now)}
    if fn == "tasks":
        return dl.extract_tasks(i["text"])
    if fn == "parse_due":
        return dl.parse_due(i["v"])
    raise AssertionError(fn)


@pytest.mark.parametrize("case", GOLDEN, ids=[f"{c['fn']}:{c['case']}" for c in GOLDEN])
def test_golden_parity(case):
    assert _run(case) == case["output"]


def test_golden_covers_every_function():
    assert {c["fn"] for c in GOLDEN} >= {"game", "level", "xplog", "xplog_sum", "routine", "def", "merge_states", "remaining", "remaining_ds", "logical_day", "tasks"}


# ---- behavior Desk does not have: the configurable day start (default 04:00)
def _utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def test_logical_day_shifts_with_day_start():
    assert r.logical_day(_utc("2026-12-01T01:30:00Z"), "04:00") == "2026-11-30"   # 02:30 Amsterdam
    assert r.logical_day(_utc("2026-12-01T03:00:00Z"), "04:00") == "2026-12-01"   # 04:00 Amsterdam
    assert r.logical_day(_utc("2026-12-01T01:30:00Z"), "00:00") == "2026-12-01"
    assert r.logical_day(_utc("2026-12-01T01:30:00Z"), "garbage") == "2026-12-01"
    assert r.logical_day(_utc("2026-07-01T01:30:00Z"), "04:00") == "2026-06-30"   # 03:30 summer time is still the night
    assert r.logical_day(_utc("2026-07-01T02:30:00Z"), "04:00") == "2026-07-01"   # 04:30


def test_remaining_cues_count_from_day_start():
    defs = [{"id": "a", "title": "A", "anchor": "", "tinyStep": "", "cadence": "daily", "kind": "chore", "cue": "22:00", "active": True},
            {"id": "b", "title": "B", "anchor": "", "tinyStep": "", "cadence": "daily", "kind": "chore", "cue": "02:00", "active": True},
            {"id": "c", "title": "C", "anchor": "", "tinyStep": "", "cadence": "daily", "kind": "chore", "cue": "06:00", "active": True}]
    now = _utc("2026-12-02T00:00:00Z")   # 01:00 Amsterdam on Dec 2: still the Dec 1 day
    out = r.remaining_today("2026-12-01", now, defs, {}, "04:00")
    assert [(x["id"], x["pastCue"]) for x in out] == [("c", True), ("a", True), ("b", False)]   # 02:00 ends the day
    assert [x["id"] for x in r.remaining_today("2026-12-02", now, defs, {}, "04:00")][0] in "abc"   # a different day: nothing past
    assert not any(x["pastCue"] for x in r.remaining_today("2026-12-02", now, defs, {}, "04:00"))
