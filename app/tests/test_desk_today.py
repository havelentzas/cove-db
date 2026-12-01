"""Desk Today page and state from a synthetic vault: 04:00 day start, read-only, Private/ and no_ai/ never read."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from cove.desk import service as desk
from cove.notes import service as notes

ME = "web:test"
# 05:00 Amsterdam on 2026-12-01 (winter, UTC+1) is just after the 04:00 day start; 02:00 is still the night before.
MORNING = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)

ROUTINE = "---\ntype: routine\nid: {id}\ntitle: {title}\nanchor: after dinner\ntiny_step: one plate\ncadence: daily\nkind: chore\ncue: \"{cue}\"\n---\n"


@pytest.fixture()
def vault(database):
    notes.create_note("Desk/Routines/Teeth.md", ROUTINE.format(id="teeth", title="Brush teeth", cue="22:00"), ME)
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE.format(id="dishes", title="Dishes", cue="20:30"), ME)
    notes.create_note("Daily/2026-12-01.md", "---\ndate: 2026-12-01\nteeth: true\n---\n", ME)
    notes.create_note("Desk/xp-log/dev1.md",
                      '- 2026-11-30 {"w":6000,"g":1,"a":{"x":1500,"y":1500,"z":1500}}\n- 2026-12-01 {"w":1200}\n', ME)
    notes.create_note("Projects/Essay.md", "---\ndue: 2026-12-03\n---\n- [ ] Draft intro \U0001F4C5 2026-11-29\n"
                      "- [ ] Far away \U0001F4C5 2027-03-01\n- [ ] No date\n", ME)
    notes.create_note("Private/Secret.md", "- [ ] hidden thing \U0001F4C5 2026-11-30\n", ME)
    notes.create_note("work/no_ai/Hush.md", "- [ ] hush thing \U0001F4C5 2026-11-30\n", ME)


def test_today_state(vault):
    d = desk.today(MORNING)
    assert d["today"] == "2026-12-01" and d["day_start"] == "04:00"
    assert [r["id"] for r in d["routines_due"]] == ["dishes"] and d["routines_done"] == ["Brush teeth"]
    assert [(x["title"], x["due"], x["label"]) for x in d["deadlines"]] == [
        ("Draft intro", "2026-11-29", "2d late"), ("Essay", "2026-12-03", "2 days")]
    assert d["today_words"] == 1200 and d["streak"]["current"] == 2 and d["xp"] > 0


def test_before_day_start_is_still_yesterday(vault):
    d = desk.today(NIGHT)
    assert d["today"] == "2026-11-30" and d["today_words"] == 6000 and d["streak"]["todayDone"]


def test_day_start_is_a_setting(vault):
    from cove.fabric import services
    services.update_settings("notes", {"desk_day_starts_at": "00:00"}, ME)
    assert desk.today(NIGHT)["today"] == "2026-12-01"


def test_no_routine_notes_falls_back_to_desk_defaults(database):
    d = desk.today(MORNING)
    assert d["routines_total"] == 6 and any("built-in" in c for c in d["coverage"])


def test_page_renders_and_is_read_only(vault, browser):
    r = browser.get("/desk/today")
    assert r.status_code == 200 and "Dishes" in r.text and "Draft intro" in r.text
    assert "viewport-fit=cover" in r.text and "safe-area-inset-bottom" in r.text
    assert "starts at 04:00" in r.text and "Private/ is not synced" in r.text
    assert "hidden thing" not in r.text and "hush thing" not in r.text
    assert r.headers["cache-control"] == "no-store"
    assert "<form" not in r.text
    for verb in ("post", "put", "patch", "delete"):
        assert getattr(browser.client, verb)("/desk/today", headers={"origin": "https://cove.test"}).status_code in (403, 405)


def test_page_hidden_when_notes_service_off(vault, browser):
    from cove.fabric import services
    services.set_enabled("notes", False, ME)
    assert browser.get("/desk/today").status_code in (404, 409, 503)
