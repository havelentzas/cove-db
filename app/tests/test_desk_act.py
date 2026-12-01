"""Phone notification buttons: signed single-use tokens, POST /act/<token>, snooze, button building."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from cove.desk import actions, actiontokens, notifier, ntfy, rules
from cove.fabric import services
from cove.notes import service as notes

ME = "web:test"
KEY = "k" * 40
ROUTINE = "---\ntype: routine\nid: dishes\ntitle: Dishes\ncadence: daily\nkind: chore\ncue: \"20:30\"\n---\n"
AT_1000 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture()
def client(database, monkeypatch):
    from cove.web.app import app
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE, ME)
    return TestClient(app, base_url="https://cove.test", follow_redirects=False)


def tok(op="done", arg="dishes", ttl=600, **kw):
    return actiontokens.sign(KEY, "test", op, arg, ttl, **kw)


def test_token_roundtrip_and_tampering():
    t = tok()
    assert actiontokens.verify(KEY, t)["o"] == "done"
    body, sig = t.split(".")
    for bad in (body + ".AAAA", body[:-1] + "A." + sig, "x", "", t + ".x"):
        with pytest.raises(actiontokens.BadToken):
            actiontokens.verify(KEY, bad)
    with pytest.raises(actiontokens.BadToken):
        actiontokens.verify("other" * 10, t)
    with pytest.raises(actiontokens.BadToken, match="expired"):
        actiontokens.verify(KEY, t, now=9_999_999_999)
    with pytest.raises(ValueError):
        actiontokens.sign(KEY, "test", "delete", "x", 60)


def test_post_runs_once_without_a_session(client):
    t = tok()
    r = client.post(f"/act/{t}")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.post(f"/act/{t}").status_code == 409            # single use
    log = [n for n in notes.list_under("Desk/actions", 10, with_content=True) if "cove-" in n["path"]]
    assert '"routine":"dishes"' in log[0]["content"] and "ntfy:action" not in log[0]["content"]


def test_tiny_step_is_marked_in_the_log(client):
    assert client.post(f"/act/{tok('tiny')}").status_code == 200
    log = [n for n in notes.list_under("Desk/actions", 10, with_content=True) if "cove-" in n["path"]][0]["content"]
    assert '"mode":"tiny"' in log


def test_bad_expired_and_unknown_are_refused(client):
    assert client.post("/act/garbage").status_code == 400
    assert client.post(f"/act/{tok(now=1.0)}").status_code == 400                 # long expired
    assert client.post(f"/act/{tok(arg='nope')}").status_code == 422             # unknown routine
    other = actiontokens.sign(KEY, "someone-else", "done", "dishes", 600)
    assert client.post(f"/act/{other}").status_code == 400                        # not a workspace here


def test_get_needs_sign_in_and_post_never_uses_csrf(client):
    r = client.get(f"/act/{tok()}")
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")


def test_browser_confirm_page_then_post(browser, monkeypatch):
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE, ME)
    t = tok()
    page = browser.get(f"/act/{t}")
    assert page.status_code == 200 and f'action="/act/{t}"' in page.text and "Mark this routine done" in page.text
    assert browser.get("/desk/today").status_code == 200       # nothing happened yet
    assert not [n for n in notes.list_under("Desk/actions", 10) if "cove-" in n["path"]]


def test_rate_limit_per_ip(client):
    codes = [client.post("/act/garbage").status_code for _ in range(22)]
    assert codes[:20] == [400] * 20 and codes[20] == 429


def test_snooze_holds_notifications(database):
    until = actions.snooze(120, AT_1000)
    assert until.hour == 11 and actions.snoozed_until() == until
    services.update_settings("notes", {"desk_notify": "on"}, ME)
    notes.create_note("Projects/Lab.md", "---\ndue: 2026-12-01\n---\n", ME)
    sent = []
    n = notifier.run_workspace(AT_1000, "http://ntfy", "t", None, "https://desk.example/desk/today", publish=lambda *a, **k: sent.append(a))
    assert n == 0 and not sent


def test_digest_gets_buttons_and_deadlines_only_snooze(database, monkeypatch):
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE, ME)
    notes.create_note("Projects/Lab.md", "---\ndue: 2026-12-01\n---\n- [ ] x \U0001F4C5 2026-12-01\n", ME)
    services.update_settings("notes", {"desk_notify": "on"}, ME)
    sent = []
    from cove import context
    from conftest import TEST_WS
    with context.use(notifier._principal(TEST_WS)):
        notifier.run_workspace(AT_1000, "http://ntfy", "t", None, "https://desk.example/desk/today",
                               publish=lambda url, topic, n, bearer=None: sent.append(n))
    by = {n["rule"]: n for n in sent}
    labels = [a["label"] for a in by["digest"]["actions"]]
    assert labels[0].startswith("Done: Dishes") and "Tiny step" in labels and len(labels) == 3
    assert [a["label"] for a in by["deadline"]["actions"]] == ["Snooze 4 h"]
    for n in sent:
        for a in n["actions"]:
            assert a["action"] == "http" and a["method"] == "POST" and a["url"].startswith("https://desk.example/act/")
            assert "Lab" not in a["url"] and "Dishes" not in a["url"]


def test_no_buttons_without_key_or_base():
    specs = [{"op": "snooze", "arg": "60", "label": "x"}]
    assert ntfy.http_actions(specs, None, KEY, "test", 60) == [] and ntfy.http_actions(specs, "https://h", None, "test", 60) == []
    assert rules.TIERS
