"""Fitness logging tools: validation, two-step confirmation, exact notes, reads. Synthetic data only."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

import pytest

from conftest import TEST_WS
from cove import context, db
from cove.auth import policy
from cove.crm.service import Invalid, NotFound
from cove.notes import fitness, fitness_render as fr, service as notes

NOW = datetime(2026, 3, 14, 20, 15)
HF = "Areas/Health"
ME = "mcp:test-agent"


@pytest.fixture()
def fit(database, monkeypatch):
    monkeypatch.setattr(fitness, "_now", lambda: NOW)
    return fitness


def meal(**kw):
    a = dict(eaten_date="2026-03-10", eaten_time="12:30", meal="lunch",
             items=[dict(name="Rice", qty=150, unit="g", kcal=195, protein_g=4, carbs_g=42, fat_g=0.4, liquid=False)],
             quick_total="not_used", title="skipped", water_ml=250, hunger=3, fullness=4, hard_to_finish=False,
             location="Home", pill_taken="skipped", tags="skipped", notes="skipped", if_duplicate="refuse",
             confirm_token=None)
    a.update(kw)
    return a


def workout(**kw):
    a = dict(date="2026-03-11", time="17:45", session="Upper A", intro=False, deload=False, travel=False,
             duration_min=65, bodyweight_kg=70.4, energy=4, sleep_quality=3, soreness=2, mood=4, sleep_h=7.5,
             steps=8500, cardio_min=20, cardio_type="Easy bike", notes="skipped", if_duplicate="refuse",
             confirm_token=None,
             exercises=[dict(exercise="Bench Press", note="skipped", sets=[
                 dict(weight_kg=20, reps=10, rpe="skipped", warmup=True, note="skipped"),
                 dict(weight_kg=60, reps=8, rpe=8, warmup=False, note="skipped")])])
    a.update(kw)
    return a


def weigh(**kw):
    a = dict(date="2026-03-12", time="07:05", weight_kg=70.5, standard=True, waist_cm="skipped", chest_cm="skipped",
             arm_cm="skipped", thigh_cm="skipped", body_fat_pct="skipped", notes="skipped", if_duplicate="refuse",
             confirm_token=None)
    a.update(kw)
    return a


def confirm(fn, args, actor=ME):
    pre = fn(args, actor)
    assert pre["status"] == "needs_confirmation"
    return fn({**args, "confirm_token": pre["confirm_token"]}, actor)


def file_count():
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM notes.files").fetchone()["n"], \
            c.execute("SELECT count(*) AS n FROM meta.audit_log").fetchone()["n"]


def body(path):
    return notes._live_file(path)["content"]


TARGETS = """---
type: fitness-targets
area: health
desk: fitness-config
day_starts_at: "04:00"
ramp_enabled: false
kcal_target: 2000
protein_target_g: 100
water_target_ml: 2500
fat_target_g:
---
Targets for tests.
"""


# ------------------------------------------------------------------ 1. every field is required
def test_missing_and_null_fields_list_what_to_ask(fit):
    a = meal()
    del a["hunger"]
    a["location"] = None
    a["water_ml"] = None
    with pytest.raises(Invalid) as e:
        fit.log_meal(a, ME)
    t = str(e.value)
    assert t.startswith("I can't log this meal yet. Ask the user for:")
    assert "- hunger: ask the user how hungry" in t and "- location: ask the user where they ate" in t
    assert 'pass "skipped"' in t and "- water_ml:" in t and "confirm_token null" in t


def test_skipped_is_not_accepted_where_a_value_is_needed(fit):
    with pytest.raises(Invalid) as e:
        fit.log_weigh_in(weigh(weight_kg="skipped", standard="skipped"), ME)
    assert "- weight_kg:" in str(e.value) and "- standard:" in str(e.value)


@pytest.mark.parametrize("patch,field", [
    (dict(eaten_date="2026-03-15"), "date"), (dict(eaten_time="25:00"), "eaten_time"),
    (dict(meal="brunch"), "meal"), (dict(hunger=6), "hunger"), (dict(water_ml=3001), "water_ml"),
    (dict(pill_taken=True), "pill_taken"), (dict(title="- [ ] buy milk"), "title"), (dict(unknown_field=1), "unknown_field"),
    (dict(location="Moon"), "location"), (dict(notes="x" * 1001), "notes"),
])
def test_invalid_meal_values_are_named(fit, patch, field):
    with pytest.raises(Invalid) as e:
        fit.log_meal(meal(**patch), ME)
    assert f"- {field}:" in str(e.value)


def test_meal_items_and_quick_total_rules(fit):
    with pytest.raises(Invalid) as e:
        fit.log_meal(meal(items=[]), ME)           # nothing eaten and no quick total
    assert "- items:" in str(e.value)
    with pytest.raises(Invalid) as e:
        fit.log_meal(meal(quick_total=dict(kcal=500, protein_g="skipped")), ME)   # both
    assert "- quick_total:" in str(e.value)
    bad = meal()
    bad["items"][0]["kcal"] = 99999
    del bad["items"][0]["liquid"]
    with pytest.raises(Invalid) as e:
        fit.log_meal(bad, ME)
    assert "items[1].kcal" in str(e.value) and "items[1].liquid" in str(e.value)
    pre = fit.log_meal(meal(items=[], quick_total=dict(kcal=600, protein_g="skipped"), title="Canteen lunch"), ME)
    assert "estimated: true" in pre["preview_markdown"]


def test_pill_taken_only_for_dinner(fit):
    pre = fit.log_meal(meal(meal="dinner", pill_taken=True), ME)
    assert "pill_taken: true" in pre["preview_markdown"]


def test_future_times_are_refused(fit):
    with pytest.raises(Invalid) as e:
        fit.log_weigh_in(weigh(date="2026-03-14", time="21:30"), ME)
    assert "future" in str(e.value)


def test_workout_needs_a_working_set_and_checks_intro_rpe(fit):
    a = workout()
    a["exercises"][0]["sets"] = [dict(weight_kg=20, reps=10, rpe="skipped", warmup=True, note="skipped")]
    with pytest.raises(Invalid) as e:
        fit.log_workout(a, ME)
    assert "no working set" in str(e.value)
    pre = fit.log_workout(workout(intro=True), ME)
    assert pre["warnings"] and "intro" in pre["warnings"][0]


# ------------------------------------------------------------------ 2-4. preview, token, write
def test_preview_writes_nothing(fit):
    before = file_count()
    pre = fit.log_meal(meal(), ME)
    assert file_count() == before
    assert pre["path"] == f"{HF}/Log/Meals/2026-03/2026-03-10 1230 Lunch.md"
    assert pre["counts_toward"] == "2026-03-10" and pre["day_after"]["kcal"] == 195
    assert pre["confirm_token"].startswith("v1.") and "Rice" in pre["preview_markdown"]
    assert pre["possible_duplicates"] == [] and "confirm_token" in pre["next"]


def test_token_must_match_args_actor_and_time(fit, monkeypatch):
    a = meal()
    tok = fit.log_meal(a, ME)["confirm_token"]
    with pytest.raises(Invalid, match="arguments changed"):
        fit.log_meal({**meal(water_ml=300), "confirm_token": tok}, ME)
    with pytest.raises(Invalid, match="arguments changed"):
        fit.log_meal({**a, "confirm_token": tok}, "mcp:someone-else")
    with pytest.raises(Invalid, match="arguments changed"):
        fit.log_workout({**workout(), "confirm_token": tok}, ME)
    with pytest.raises(Invalid, match="isn't valid"):
        fit.log_meal({**a, "confirm_token": "garbage"}, ME)
    monkeypatch.setattr(fit, "_now", lambda: NOW + timedelta(minutes=16))
    with pytest.raises(Invalid, match="expired"):
        fit.log_meal({**a, "confirm_token": tok}, ME)
    # another workspace gets another signature
    other = context.Workspace(id="7e570000-0000-4000-8000-0000000000ff", slug="x", name="X", db_name="cove_test",
                              role_name="test_ws")
    with context.use(context.Principal(actor="web:x", workspace=other, scopes=policy.ALL)):
        assert fit._sig("log_meal", a, 1, ME) != fit._sig.__wrapped__("log_meal", a, 1, ME) if hasattr(fit._sig, "__wrapped__") else True
    sig_here = fit._sig("log_meal", a, 1, ME)
    with context.use(context.Principal(actor="web:x", workspace=other, scopes=policy.ALL)):
        assert fit._sig("log_meal", a, 1, ME) != sig_here


def test_confirmed_meal_is_exactly_the_desk_note(fit):
    res = confirm(fit.log_meal, meal())
    assert res["status"] == "logged" and res["version"] == 1
    assert res["path"] == f"{HF}/Log/Meals/2026-03/2026-03-10 1230 Lunch.md"
    assert res["ref"] == f"cove:notes/file/{res['file_id']}"
    rec = {"id": res["id"], "date": "2026-03-10", "time": "12:30", "eatenAt": "2026-03-10T12:30", "meal": "lunch",
           "title": "Rice", "items": [{"name": "Rice", "qty": 150, "unit": "g", "kcal": 195, "protein_g": 4,
                                       "carbs_g": 42, "fat_g": 0.4, "manual": True}],
           "estimated": False, "tags": [], "status": "logged", "logged": "2026-03-14T20:15", "hunger": 3, "fullness": 4,
           "location": "Home", "water_ml": 250, "hardToFinish": False}
    assert body(res["path"]) == fr.render("meal", rec)
    with db.conn() as c:
        assert c.execute("SELECT actor FROM meta.audit_log ORDER BY id DESC LIMIT 1").fetchone()["actor"] == ME


def test_confirmed_workout_and_weigh_in(fit):
    w = confirm(fit.log_workout, workout())
    assert w["path"] == f"{HF}/Log/Workouts/2026-03/2026-03-11 1745 Upper A.md"
    txt = body(w["path"])
    assert "desk: fitness" in txt and "hard_sets: 1" in txt and "volume_kg: 480" in txt
    g = confirm(fit.log_weigh_in, weigh())
    assert g["path"] == f"{HF}/Log/Weigh-ins/2026-03/2026-03-12 0705 Weigh-in.md"
    assert "weight_kg: 70.5" in body(g["path"])


def test_late_night_meal_is_filed_by_calendar_date_but_counts_to_the_day_before(fit):
    res = confirm(fit.log_meal, meal(eaten_date="2026-03-11", eaten_time="03:30", meal="snack"))
    assert "/2026-03/2026-03-11 0330 Snack.md" in res["path"]
    assert "date: 2026-03-10" in body(res["path"]) and "eaten_at: 2026-03-11T03:30" in body(res["path"])
    assert [m["id"] for m in fit.day("2026-03-10")["meals"]] == [res["id"]]
    assert fit.day("2026-03-11")["meals"] == []


# ------------------------------------------------------------------ 5-6. names and duplicates
def test_duplicates_are_refused_unless_log_anyway(fit):
    first = confirm(fit.log_meal, meal())
    with pytest.raises(Invalid, match="looks like a duplicate of .*log_anyway"):
        fit.log_meal(meal(eaten_time="12:45"), ME)
    second = confirm(fit.log_meal, meal(if_duplicate="log_anyway"))
    assert second["path"].endswith("2026-03-10 1230 Lunch 2.md") and second["id"] != first["id"]
    pre = fit.log_meal(meal(if_duplicate="log_anyway"), ME)
    assert len(pre["possible_duplicates"]) == 2


def test_different_meal_is_not_a_duplicate(fit):
    confirm(fit.log_meal, meal())
    fit.log_meal(meal(meal="dinner", eaten_time="19:00", items=[dict(name="Soup", qty=1, unit="serving", kcal=300,
                                                                       protein_g="skipped", carbs_g="skipped",
                                                                       fat_g="skipped", liquid=False)]), ME)


def test_workout_and_weigh_in_duplicates(fit):
    confirm(fit.log_workout, workout())
    with pytest.raises(Invalid, match="duplicate"):
        fit.log_workout(workout(time="18:30", session="Other"), ME)
    confirm(fit.log_weigh_in, weigh())
    with pytest.raises(Invalid, match="duplicate"):
        fit.log_weigh_in(weigh(time="07:20"), ME)


# ------------------------------------------------------------------ 7. water
def test_water_creates_then_adds_changing_only_one_line(fit):
    w1 = fit.log_water(dict(date="2026-03-12", time="09:00", amount_ml=500, if_duplicate="refuse"), ME)
    assert w1["total_ml"] == 500 and w1["path"] == f"{HF}/Log/Water/2026-03/2026-03-12 Water.md"
    before = body(w1["path"])
    assert before == fr.render("water", {"id": "water-20260312", "date": "2026-03-12", "waterMl": 500})
    w2 = fit.log_water(dict(date="2026-03-12", time="15:00", amount_ml=250, if_duplicate="refuse"), ME)
    assert w2["total_ml"] == 750 and w2["version"] == 2
    after = body(w1["path"])
    diff = [(x, y) for x, y in zip(before.splitlines(), after.splitlines()) if x != y]
    assert diff == [("water_ml: 500", "water_ml: 750")]
    with pytest.raises(Invalid):
        fit.log_water(dict(date="2026-03-12", time="15:00", amount_ml=0, if_duplicate="refuse"), ME)


def test_water_after_midnight_goes_to_the_previous_nutrition_day(fit):
    r = fit.log_water(dict(date="2026-03-12", time="02:00", amount_ml=300, if_duplicate="refuse"), ME)
    assert r["day"] == "2026-03-11" and "2026-03-11 Water.md" in r["path"]


# ------------------------------------------------------------------ 8. void and restore
def test_void_and_restore_change_only_the_status_line(fit):
    res = confirm(fit.log_meal, meal())
    before = body(res["path"])
    v = fit.void_entry(res["id"], True, ME)
    assert v["status"] == "voided"
    after = body(res["path"])
    assert [(x, y) for x, y in zip(before.splitlines(), after.splitlines()) if x != y] == [("status: logged", "status: void")]
    assert fit.void_entry(res["id"], True, ME)["status"] == "unchanged"
    assert fit.void_entry(res["id"], False, ME)["status"] == "restored" and body(res["path"]) == before
    with pytest.raises(NotFound):
        fit.void_entry("meal-20990101-0000-zzzz", True, ME)
    with pytest.raises(Invalid):
        fit.void_entry("not an id", True, ME)


def test_void_refuses_notes_that_are_not_desk_entries(fit):
    notes.create_note(f"{HF}/Log/Meals/2026-03/Handwritten.md", "---\nid: meal-20260301-1200-aaaa\nstatus: logged\n---\nhi\n", "web:t")
    with pytest.raises(Invalid, match="not a Desk fitness entry"):
        fit.void_entry("meal-20260301-1200-aaaa", True, ME)


# ------------------------------------------------------------------ 9. write_health_log guard rails
def test_write_health_log_only_writes_inside_the_log(fit):
    ok = f"{HF}/Log/Meals/2026-03/x.md"
    for bad in (f"{HF}/Notes/x.md", f"{HF}/Log/Other/2026-03/x.md", f"{HF}/Log/Meals/x.md", "Inbox/x.md",
                f"{HF}/Log/Meals/2026-03/../../x.md"):
        with pytest.raises(Invalid):
            notes.write_health_log(bad, "---\ndesk: fitness\n---\n", ME)
    with pytest.raises(Invalid, match="task"):
        notes.write_health_log(ok, "---\ndesk: fitness\n---\n- [ ] do it\n", ME)
    notes.write_health_log(ok, "---\ndesk: fitness\n---\nfine\n", ME)
    with pytest.raises(notes.PathTaken):
        notes.write_health_log(ok, "---\ndesk: fitness\n---\nagain\n", ME)


def test_health_log_needs_its_own_scope(fit):
    only_notes = context.Principal(actor=ME, workspace=TEST_WS, scopes=frozenset({"notes:read", "notes:write"}))
    with context.use(only_notes):
        with pytest.raises(policy.Forbidden):
            fit.log_water(dict(date="2026-03-12", time="09:00", amount_ml=500, if_duplicate="refuse"), ME)
        with pytest.raises(policy.Forbidden):
            notes.write_health_log(f"{HF}/Log/Water/2026-03/x.md", "x", ME)
    log_only = context.Principal(actor=ME, workspace=TEST_WS, scopes=frozenset({"health:log"}))
    with context.use(log_only):
        assert confirm(fit.log_weigh_in, weigh())["status"] == "logged"   # internal reads are private
        with pytest.raises(policy.Forbidden):
            fit.day("2026-03-12")


# ------------------------------------------------------------------ 10. reads
def test_day_totals_void_conflict_and_missing_targets(fit):
    m1 = confirm(fit.log_meal, meal())
    m2 = confirm(fit.log_meal, meal(eaten_time="19:00", meal="dinner", items=[dict(
        name="Pasta", qty=1, unit="serving", kcal=700, protein_g=25, carbs_g=100, fat_g=20, liquid=False)], water_ml=0))
    fit.log_water(dict(date="2026-03-10", time="10:00", amount_ml=1000, if_duplicate="refuse"), ME)
    fit.void_entry(m2["id"], True, ME)
    notes.create_note(m1["path"].replace(".md", " (conflict 2026-03-11 web).md"), body(m1["path"]), "web:t")
    d = fit.day("2026-03-10")
    assert d["totals"]["kcal"] == 195 and d["totals"]["water_ml"] == 1250
    assert [m["status"] for m in d["meals"]] == ["logged", "void"]
    assert d["coverage"]["conflict_copies_skipped"] == 1 and d["coverage"]["voided_entries"] == 1
    assert d["targets"]["available"] is False and "No targets note" in d["targets"]["reason"]
    assert fit.targets("2026-03-10")["available"] is False


def test_targets_note_gives_targets_and_remaining(fit):
    notes.create_note(f"{HF}/Fitness targets.md", TARGETS, "web:t")
    confirm(fit.log_meal, meal())
    t = fit.targets("2026-03-10")
    assert t["available"] and t["targets"] == {"kcal": 2000, "protein_g": 100, "protein_floor_g": None, "fat_g": 65,
                                               "carbs_g": 254, "dinner_fat_floor_g": None, "water_ml": 2500}
    d = fit.day("2026-03-10")
    assert d["remaining"]["kcal"] == 1805 and d["remaining"]["protein_g"] == 96 and d["remaining"]["water_ml"] == 2250
    notes.put_text(notes.get_by_path(f"{HF}/Fitness targets.md")["id"], f"{HF}/Fitness targets.md",
                   TARGETS.replace("protein_target_g: 100\n", ""), 1, "web:t")
    assert "protein_target_g" in fit.targets("2026-03-10")["reason"]


def test_list_logs_filters_and_orders(fit):
    a = confirm(fit.log_meal, meal())
    b = confirm(fit.log_weigh_in, weigh())
    fit.void_entry(b["id"], True, ME)
    rows = fit.list_logs("all", "2026-03-08", "2026-03-14", False, 50)["entries"]
    assert [r["id"] for r in rows] == [a["id"]]
    rows = fit.list_logs("all", "2026-03-08", "2026-03-14", True, 50)["entries"]
    assert [r["id"] for r in rows] == [b["id"], a["id"]]            # newest first
    assert fit.list_logs("meal", None, None, False, 5)["count"] == 1  # default window is the last 7 days
    with pytest.raises(Invalid):
        fit.list_logs("snacks", None, None, False, 5)


# ------------------------------------------------------------------ 11. health folder setting
def test_health_folder_can_be_changed_in_settings(fit):
    from cove.fabric import services
    services.update_settings("notes", {"health_folder": "Custom/Body"}, "web:t")
    r = confirm(fit.log_weigh_in, weigh())
    assert r["path"].startswith("Custom/Body/Log/Weigh-ins/2026-03/")
    assert notes._in_health_log("Custom/Body/Log/Meals/x.md") and not notes._in_health_log(f"{HF}/Log/Meals/x.md")


# ------------------------------------------------------------------ 12. MCP integration
from test_policy import _pat, _rpc, mcp_client  # noqa: E402,F401

FIT_TOOLS = {"log_meal", "log_workout", "log_weigh_in", "log_water", "void_fitness_entry",
             "get_fitness_day", "list_fitness_logs", "get_fitness_targets"}


def _tools(c, tok):
    return {t["name"]: t for t in _rpc(c, "tools/list", token=tok).json()["result"]["tools"]}


def _call(c, tok, name, args):
    return _rpc(c, "tools/call", {"name": name, "arguments": args}, token=tok).json()["result"]


def test_mcp_tools_are_scoped(mcp_client, fit):
    ro = _pat(["notes:read"])
    names = set(_tools(mcp_client, ro))
    assert {"get_fitness_day", "list_fitness_logs", "get_fitness_targets"} <= names
    assert not names & {"log_meal", "log_workout", "log_weigh_in", "log_water", "void_fitness_entry"}
    r = _call(mcp_client, ro, "log_meal", meal())
    assert r["isError"] and "isn't allowed" in r["content"][0]["text"]
    assert not _call(mcp_client, ro, "get_fitness_day", {"date": "2026-03-10"}).get("isError")


def test_mcp_every_write_field_is_required_in_the_schema(mcp_client, fit):
    tools = _tools(mcp_client, _pat(["health:log"]))
    assert FIT_TOOLS - {"get_fitness_day", "list_fitness_logs", "get_fitness_targets"} <= set(tools)
    for name, expect in {"log_meal": meal(), "log_workout": workout(), "log_weigh_in": weigh()}.items():
        schema = tools[name]["inputSchema"]
        assert set(schema["required"]) == set(expect), name
        assert "skipped" in tools[name]["description"] and "never guess" in tools[name]["description"].lower()


def test_mcp_two_step_meal_and_audit_actor(mcp_client, fit):
    tok = _pat(["notes:read", "health:log"])
    pre = _call(mcp_client, tok, "log_meal", meal())
    assert not pre.get("isError"), pre
    import json
    data = pre.get("structuredContent") or json.loads(pre["content"][0]["text"])
    assert data["status"] == "needs_confirmation"
    done = _call(mcp_client, tok, "log_meal", meal(confirm_token=data["confirm_token"]))
    d2 = done.get("structuredContent") or json.loads(done["content"][0]["text"])
    assert d2["status"] == "logged"
    with db.conn() as c:
        assert c.execute("SELECT actor FROM meta.audit_log ORDER BY id DESC LIMIT 1").fetchone()["actor"] == ME


def test_mcp_missing_field_is_a_plain_error(mcp_client, fit):
    tok = _pat(["health:log"])
    a = meal()
    del a["hunger"]
    r = _call(mcp_client, tok, "log_meal", a)
    assert r["isError"]


def test_mcp_tools_hidden_when_notes_service_is_off(mcp_client, fit):
    from cove.fabric import services
    tok = _pat(["notes:read", "health:log"])
    assert FIT_TOOLS <= set(_tools(mcp_client, tok))
    services.set_enabled("notes", False, "t")
    assert not FIT_TOOLS & set(_tools(mcp_client, tok))


def test_general_note_tools_refuse_the_health_log(mcp_client, fit):
    tok = _pat(["notes:read", "notes:write"])
    p = f"{HF}/Log/Meals/2026-03/Sneaky.md"
    r = _call(mcp_client, tok, "create_note", {"path": p, "content": "hello"})
    assert r["isError"] and "health" in r["content"][0]["text"].lower()
    res = confirm(fit.log_weigh_in, weigh())
    notes_ref = res["ref"]
    r = _call(mcp_client, tok, "append_to_note", {"note": res["path"], "text": "extra"})
    assert r["isError"] and "health" in r["content"][0]["text"].lower()
    r = _call(mcp_client, tok, "create_note", {"path": "Inbox/ok.md", "content": "fine"})
    assert not r.get("isError"), r
