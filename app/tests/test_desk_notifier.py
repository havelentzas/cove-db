"""Desk notifier: rules (pure), ledger (at most once), quiet hours, windows, cap, no_ai/Private, failures."""

from __future__ import annotations

import json
import urllib.error
from datetime import datetime, timezone

import pytest

from cove.desk import notifier, ntfy, rules
from cove.fabric import services
from cove.notes import service as notes

ME = "web:test"
AT_0830 = datetime(2026, 12, 1, 7, 30, tzinfo=timezone.utc)   # 08:30 Amsterdam
AT_1000 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)    # 10:00
AT_2300 = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)   # 23:00, quiet
AT_1400 = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)   # 14:00: digest window (08-12) closed, deadlines open
PREFS = rules.merged_prefs(None)


@pytest.fixture()
def vault(database):
    notes.create_note("Projects/Essay.md", "---\ndue: 2026-12-04\n---\n", ME)
    notes.create_note("Projects/Lab.md", "---\ndue: 2026-12-01\n---\n- [ ] Secret task text \U0001F4C5 2026-12-01\n", ME)
    notes.create_note("Private/P.md", "- [ ] private text \U0001F4C5 2026-12-01\n", ME)
    notes.create_note("work/no_ai/H.md", "- [ ] hush text \U0001F4C5 2026-12-01\n", ME)


class Fake:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, url, topic, n, bearer=None):
        if self.fail:
            raise ntfy.SendError("http 500")
        self.sent.append(n)


def run(now, fake):
    return notifier.run_workspace(now, "http://ntfy", "t", None, "https://desk.example/desk/today", publish=fake)


def test_prefs_and_windows():
    assert rules.in_quiet("23:00", PREFS) and rules.in_quiet("03:00", PREFS) and not rules.in_quiet("08:00", PREFS)
    assert rules.in_window("08:30", "08:00", 4) and not rules.in_window("12:00", "08:00", 4) and not rules.in_window("07:59", "08:00", 4)
    assert rules.merged_prefs({"digest_at": "garbage", "cap": "x"})["digest_at"] == "08:00"


def test_digest_and_deadlines_sent_once(vault):
    f = Fake()
    assert run(AT_1000, f) >= 2
    kinds = [n["rule"] for n in f.sent]
    assert kinds.count("digest") == 1 and "deadline" in kinds
    f2 = Fake()
    assert run(AT_1400, f2) == 0 and f2.sent == []   # nothing repeats


def test_content_is_titles_and_counts_only(vault):
    f = Fake()
    run(AT_1000, f)
    text = json.dumps(f.sent)
    for banned in ("Secret task text", "private text", "hush text", "H.md", "P.md"):
        assert banned not in text
    assert any(n["title"].startswith("Due today: 2 items") for n in f.sent)   # Lab note + its task; Private and no_ai excluded


def test_quiet_hours_and_closed_window(vault):
    f = Fake()
    assert run(AT_2300, f) == 0
    run(AT_1400, f)
    assert all(n["rule"] != "digest" for n in f.sent)   # digest window closed: dropped, never late


def test_failure_does_not_retry_forever(vault):
    assert run(AT_0830, Fake(fail=True)) == 0
    f = Fake()
    assert run(AT_0830, f) == 0 and f.sent == []        # ledger row exists: at most once
    with notifier.db.conn() as c:
        assert {r["status"] for r in c.execute("SELECT status FROM desk.sent")} == {"failed"}


def test_cap_and_off_switch(vault):
    services.update_settings("notes", {"desk_notify_cap": 1}, ME)
    f = Fake()
    run(AT_1000, f)
    assert len(f.sent) == 1
    with notifier.db.conn() as c:
        assert "dropped" in {r["status"] for r in c.execute("SELECT status FROM desk.sent")}
    services.update_settings("notes", {"desk_notify": "off"}, ME)
    assert run(AT_0830, Fake()) == 0


def test_ntfy_publish_retries_and_final_4xx():
    calls, seen = [], {}

    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        calls.append(1)
        seen["auth"], seen["body"] = req.get_header("Authorization"), json.loads(req.data)
        if len(calls) < 3:
            raise urllib.error.URLError("down")
        return R()

    ntfy.publish("http://ntfy", "t", {"title": "a", "message": "b", "actions": [{"action": "view", "label": "x", "url": "u"}]},
                 bearer="tok", opener=opener, sleep=lambda s: None)
    assert len(calls) == 3 and seen["auth"] == "Bearer tok" and seen["body"]["topic"] == "t" and seen["body"]["actions"]

    def forbidden(req, timeout):
        raise urllib.error.HTTPError("u", 403, "no", {}, None)
    with pytest.raises(ntfy.SendError):
        ntfy.publish("http://ntfy", "t", {"title": "a", "message": "b"}, opener=forbidden, sleep=lambda s: None)
