"""Website actions: routine ticks via the append-only log, task ticks edit one line, permissions, refusals."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from cove import context
from cove.auth import policy
from cove.crm.service import Invalid
from cove.desk import actions, taskedit
from cove.notes import service as notes

ME = "web:test"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
ROUTINE = "---\ntype: routine\nid: dishes\ntitle: Dishes\ncadence: daily\nkind: chore\ncue: \"20:30\"\n---\n"
ESSAY = "---\ntitle: Essay\n---\nintro\n- [ ] Draft intro \U0001F4C5 2026-11-29\n- [ ] Other \U0001F4C5 2026-12-02\n- [ ] Draft intro \U0001F4C5 2026-11-29\n"


@pytest.fixture()
def vault(database):
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE, ME)
    notes.create_note("Projects/Essay.md", ESSAY, ME)
    notes.create_note("Private/P.md", "- [ ] hidden \U0001F4C5 2026-11-29\n", ME)


# ---- pure task editing
def test_tick_only_changes_one_checkbox():
    text = "a\n- [ ] x \U0001F4C5 2026-12-01\n- [ ] y\n"
    out = taskedit.ticked(text, 1, "x \U0001F4C5 2026-12-01", "2026-12-01")
    assert out == "a\n- [x] x \U0001F4C5 2026-12-01 ✅ 2026-12-01\n- [ ] y\n"
    with pytest.raises(taskedit.TaskError):
        taskedit.assert_only_ticked(text, text.replace("- [ ] y", "- [x] y").replace("- [ ] x", "- [x] x ✅ 2026-12-01"), 1)


def test_locate_falls_back_to_unique_match_else_refuses():
    text = "- [ ] a\nmoved\n- [ ] b\n"
    assert taskedit.locate(text, 0, "b") == 2           # hint is wrong, text is unique
    with pytest.raises(taskedit.TaskError):
        taskedit.locate("- [ ] a\n- [ ] a\n", 5, "a")   # ambiguous
    with pytest.raises(taskedit.TaskError):
        taskedit.locate(text, 0, "gone")
    with pytest.raises(taskedit.TaskError):
        taskedit.ticked("- [ ] r \U0001F501 every day\n", 0, "r \U0001F501 every day", "2026-12-01")   # recurring


# ---- action log
def test_routine_action_is_appended_to_the_log(vault):
    res = actions.routine_done("dishes", True, ME, NOW)
    log = notes.get_by_path("Desk/actions/cove-2026-12.md")["content"]
    entries = actions.parse_log(log)
    assert len(entries) == 1 and entries[0]["id"] == res["id"]
    assert entries[0]["routine"] == "dishes" and entries[0]["day"] == "2026-12-01" and entries[0]["done"] is True
    actions.routine_done("dishes", False, ME, NOW)
    assert len(actions.parse_log(notes.get_by_path("Desk/actions/cove-2026-12.md")["content"])) == 2
    assert actions.pending_routines(NOW) == {"dishes": False}   # latest wins


def test_unknown_routine_refused(vault):
    with pytest.raises(Invalid):
        actions.routine_done("../etc", True, ME, NOW)
    with pytest.raises(Invalid):
        actions.routine_done("nope", True, ME, NOW)


def test_acked_actions_are_no_longer_pending(vault):
    res = actions.routine_done("dishes", True, ME, NOW)
    notes.create_note("Desk/actions/applied/dev1.md", f"- {res['id']} applied\n", ME)
    assert actions.pending_routines(NOW) == {}


def test_log_writer_only_writes_the_log_path(vault):
    for bad in ("Daily/2026-12-01.md", "Desk/actions/applied/x.md", "Desk/actions/cove-2026-12.md/../../x.md", "Projects/Essay.md"):
        with pytest.raises(Invalid):
            notes.write_desk_action(bad, "- x", ME)
    with pytest.raises(Invalid):
        notes.write_desk_action("Desk/actions/cove-2026-12.md", "- a\n- b", ME)
    with pytest.raises(Invalid):
        notes.write_desk_action("Desk/actions/cove-2026-12.md", "not a list item", ME)


# ---- task tick
def test_task_tick_edits_one_line(vault):
    before = notes.get_by_path("Projects/Essay.md")
    actions.tick_task("Projects/Essay.md", 4, "Other \U0001F4C5 2026-12-02", ME, NOW)
    after = notes.get_by_path("Projects/Essay.md")["content"]
    assert after == before["content"].replace("- [ ] Other \U0001F4C5 2026-12-02", "- [x] Other \U0001F4C5 2026-12-02 ✅ 2026-12-01")


def test_task_tick_refusals(vault):
    with pytest.raises(Invalid):   # duplicate text, wrong line: not unique
        actions.tick_task("Projects/Essay.md", 0, "Draft intro \U0001F4C5 2026-11-29", ME, NOW)
    with pytest.raises(Invalid):
        actions.tick_task("Private/P.md", 0, "hidden \U0001F4C5 2026-11-29", ME, NOW)
    with pytest.raises(Invalid):
        actions.tick_task("work/no_ai/H.md", 0, "x", ME, NOW)
    with pytest.raises(Invalid):
        actions.tick_task("Projects/Essay.md", 4, "text that is not there", ME, NOW)


def test_task_tick_keeps_a_concurrent_edit(vault):
    note = notes.get_by_path("Projects/Essay.md")
    notes.put_text(note["id"], note["path"], note["content"].replace("intro\n", "intro changed\n", 1), note["version"], ME)
    actions.tick_task("Projects/Essay.md", 4, "Other \U0001F4C5 2026-12-02", ME, NOW)
    after = notes.get_by_path("Projects/Essay.md")["content"]
    assert "intro changed" in after and "- [x] Other" in after


# ---- permissions and the web page
def test_viewer_cannot_act(vault):
    viewer = context.Principal(actor=ME, workspace=context.current().workspace, role="viewer", scopes=policy.READ_ONLY)
    with context.use(viewer):
        with pytest.raises(PermissionError):
            actions.routine_done("dishes", True, ME, NOW)
        with pytest.raises(PermissionError):
            notes.tick_task("Projects/Essay.md", 4, "x", "2026-12-01", ME)


def test_page_buttons_and_posts(vault, browser):
    page = browser.get("/desk/today")
    assert 'action="/desk/act/routine"' in page.text and 'action="/desk/act/task"' in page.text and 'name="csrf"' in page.text
    r = browser.post("/desk/act/routine", {"routine": "dishes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("m=queued")
    assert "Queued" in browser.get("/desk/today").text
    r = browser.post("/desk/act/task", {"path": "Projects/Essay.md", "line": "4", "raw": "Other \U0001F4C5 2026-12-02"}, follow_redirects=False)
    assert r.headers["location"].endswith("m=ticked")
    r = browser.post("/desk/act/task", {"path": "Projects/Essay.md", "line": "4", "raw": "Other \U0001F4C5 2026-12-02"}, follow_redirects=False)
    assert r.headers["location"].endswith("m=refused")
    assert browser.client.post("/desk/act/routine", data={"routine": "dishes"}).status_code in (400, 403)   # no CSRF token
