"""People as the address book for Messages, through the fabric only (docs/messages.md › People).

Messages shows names from People when it can, offers to link or add unknown senders and to put a second number
on someone's card, and works fully without People: raw handles, no buttons that would need it, coverage saying
why. All data is the synthetic demo (tests/messages_demo.py)."""

import ast
import json
import re
from pathlib import Path

import jsonschema
import pytest
from fastapi.testclient import TestClient

import messages_demo
from conftest import TEST_WS, Browser
from cove import context, db, fabric
from cove.auth import policy, tokens
from cove.crm import service as svc
from cove.fabric import services
from cove.messages import service as messages

SRC = Path(__file__).resolve().parents[1] / "src" / "cove"
NO_PEOPLE_WRITE = policy.ALL - {"people:write"}
SHARED = {"Invalid", "NotFound", "LOCAL_TZ", "_audit", "_parse_dt", "_plain"}


@pytest.fixture()
def demo(database):
    ids = messages_demo.seed()
    ids["ada_ref"] = fabric.ref("people", "contact", ids["ada"]["id"])
    return ids


def _validate(capability, value):
    doc = fabric.contracts()[capability]
    jsonschema.Draft202012Validator({**doc["output"], "$defs": doc["$defs"]}).validate(value)


def _as(scopes, agent=False):
    return context.Principal(actor="web:t", workspace=TEST_WS, scopes=frozenset(scopes), agent=agent)


def _phones(contact_id) -> list[str]:
    card = svc.get_contact(contact_id)["card"]
    return [v.get("number") for v in (card.get("phones") or {}).values()]


def _contact_count() -> int:
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM crm.contacts").fetchone()["n"]


# ------------------------------------------------------------------ People off: raw handles, no People buttons
def test_with_people_off_list_and_threads_show_raw_handles_and_no_people_buttons(demo):
    services.set_enabled("people", False, "t")
    b = Browser()
    conv = demo["conversations"]
    pages = {u: b.get(u) for u in ("/messages", f"/messages/c/{conv['c-ada']}", f"/messages/c/{conv['c-group']}",
                                   f"/messages/c/{conv['c-stranger']}", "/messages/senders?state=none",
                                   f"/messages/senders/{demo['handles'][messages_demo.STRANGER]}")}
    for url, r in pages.items():
        assert r.status_code == 200, (url, r.status_code, r.text[:300])
        assert "Ada Lovelace" not in r.text and "Grace Hopper" not in r.text, url   # no names by the back door
        assert "Link or add" not in r.text and "Add to People" not in r.text, url
        assert "/messages/people-search" not in r.text, url
    assert messages_demo.ADA in pages[f"/messages/c/{conv['c-ada']}"].text             # the raw number instead
    assert messages_demo.GRACE in pages[f"/messages/c/{conv['c-group']}"].text
    assert "People" in pages["/messages"].text                                         # coverage names it
    data = messages.list_conversations()
    assert {"service": "people", "reason": "disabled"} in data["coverage"]["missing"]
    # the actions refuse plainly instead of failing halfway
    hid = demo["handles"][messages_demo.STRANGER]
    assert b.post(f"/messages/senders/{hid}", {"action": "create", "name": "Someone New"}).status_code == 422
    assert messages.contact_suggestions()["items"] == []


# ------------------------------------------------------------------ no people:write
def test_without_people_write_there_is_no_create_button_and_the_capability_says_no_permission(demo, monkeypatch):
    with context.use(_as(NO_PEOPLE_WRITE)):
        res = fabric.ask("identity.create", provider="people", name="Someone New", identifiers=["+31612340977"])
        assert not res.ok and res.reason == "no_permission"
        res = fabric.ask("identity.add_identifier", provider="people", ref=demo["ada_ref"],
                         identifier=messages_demo.ADA_2)
        assert not res.ok and res.reason == "no_permission"
        assert not fabric.can("identity.create", "people") and fabric.can("search.query", "people")
        with pytest.raises(policy.Forbidden):
            messages.create_contact_for_handle(demo["handles"][messages_demo.STRANGER], "web:t", "Someone New")
    # a signed-in member whose role can curate messages and read People, but not write People
    monkeypatch.setitem(policy.ROLE_SCOPES, "editor", NO_PEOPLE_WRITE)
    before = _contact_count()
    b = Browser("editor", role="editor")
    hid = demo["handles"][messages_demo.STRANGER]
    page = b.get(f"/messages/senders/{hid}").text
    assert "Add to People" not in page and "Someone you know" in page                  # link yes, create no
    assert "Add to cards" not in b.get("/messages/senders").text
    assert b.post(f"/messages/senders/{hid}", {"action": "create", "name": "Someone New"}).status_code == 403
    assert _contact_count() == before


# ------------------------------------------------------------------ create and link through the capabilities
def test_create_contact_from_a_sender_goes_through_identity_create(demo):
    hid = demo["handles"][messages_demo.STRANGER]
    b = Browser()
    page = b.get(f"/messages/senders/{hid}").text
    assert "Add to People" in page and messages_demo.STRANGER in page
    r = b.post(f"/messages/senders/{hid}", {"action": "create", "name": "Mary Somerville",
                                            "back": f"/messages/senders/{hid}"})
    assert r.status_code == 303 and r.headers["location"] == f"/messages/senders/{hid}"
    h = messages.get_handle(hid)
    assert h["known"] and h["label"] == "Mary Somerville" and h["resolution"] == "manual"
    contact = svc.get_contact(fabric.parse_ref(h["contact_ref"])[2])
    assert messages_demo.STRANGER in _phones(contact["id"])                                # prefilled number on the card
    with db.conn() as c:
        audit = c.execute("SELECT actor FROM meta.audit_log WHERE entity_id = %s AND action = 'create'",
                          (contact["id"],)).fetchone()
        assert audit and audit["actor"].startswith("web")                              # written by People, as you
        assert c.execute("SELECT 1 FROM meta.events WHERE type = 'people.contact.created' AND ref = %s",
                         (h["contact_ref"],)).fetchone()
    # the same number over SMS and iMessage both follow the new card; every thread now shows the name
    for conv in ("c-stranger", "c-unnamed"):
        assert "Mary Somerville" in b.get(f"/messages/c/{demo['conversations'][conv]}").text
    # creating again for a linked sender is refused, not duplicated
    assert b.post(f"/messages/senders/{hid}", {"action": "create", "name": "Again"}).status_code == 422


def test_identity_create_and_add_identifier_match_their_contracts(demo):
    res = fabric.ask("identity.create", provider="people", name="Mary Somerville",
                     identifiers=["06 1234 0977", "Mary@Example.org", "not an address"], note="Added from Messages")
    assert res.ok, res
    _validate("identity.create", res.value)
    assert res.value["identifiers"] == ["+31612340977", "mary@example.org"]
    res = fabric.ask("identity.add_identifier", provider="people", ref=demo["ada_ref"], identifier=messages_demo.ADA_2)
    assert res.ok and res.value["added"] is True
    _validate("identity.add_identifier", res.value)
    again = fabric.ask("identity.add_identifier", provider="people", ref=demo["ada_ref"], identifier=messages_demo.ADA_2)
    assert again.ok and again.value["added"] is False                                 # never duplicated
    bad = fabric.ask("identity.add_identifier", provider="people", ref=demo["ada_ref"], identifier="hello")
    assert not bad.ok and bad.reason == "error"
    d = fabric.ask("identity.describe", provider="people", refs=[demo["ada_ref"]])
    _validate("identity.describe", d.value)
    assert messages_demo.ADA_2 in d.value[0]["identifiers"]
    s = fabric.ask("activity.summary", provider="messages", refs=[demo["ada_ref"]], days=90)
    assert s.ok
    _validate("activity.summary", s.value)
    summary = s.value[demo["ada_ref"]]
    assert summary["messages"] > 20 and {ch["channel"] for ch in summary["channels"]} == {"imessage", "sms"}
    assert summary["awaiting_since"] and any(t["awaiting"] for t in summary["threads"])
    assert "Bring a bag" not in json.dumps(s.value)                                    # no message text


def test_link_with_the_people_picker_uses_search_query(demo):
    hid = demo["handles"][messages_demo.STRANGER_UK]
    b = Browser()
    frag = b.get("/messages/people-search", params={"handle": hid, "q": "Grace"}, headers={"hx-request": "true"}).text
    assert "Grace Hopper" in frag and 'name="contact"' in frag
    gref = fabric.ref("people", "contact", demo["grace"]["id"])
    assert b.post(f"/messages/senders/{hid}", {"action": "link", "contact": gref}).status_code == 303
    assert messages.get_handle(hid)["contact_ref"] == gref
    group = b.get(f"/messages/c/{demo['conversations']['c-group']}").text
    assert messages_demo.STRANGER_UK not in group                                       # resolved everywhere
    # a typed name resolves through identity.resolve, too
    hid2 = demo["handles"][messages_demo.STRANGER]
    assert b.post(f"/messages/senders/{hid2}", {"action": "link", "contact": "Alan Turing"}).status_code == 303
    assert messages.get_handle(hid2)["label"] == "Alan Turing"


def test_add_a_second_number_to_a_card_is_suggested_and_never_automatic(demo):
    b = Browser()
    items = messages.contact_suggestions()["items"]
    assert [(i["value"], i["contact_label"]) for i in items] == [(messages_demo.ADA_2, "Ada Lovelace")]
    assert messages_demo.ADA_2 not in _phones(demo["ada"]["id"])   # not added by itself
    page = b.get("/messages/senders?state=enrich").text
    assert messages_demo.ADA_2 in page and "Ada Lovelace" in page
    hid = items[0]["handle_id"]
    assert b.post("/messages/senders/enrich", {"handle": hid, "action": "add"}).status_code == 303
    assert messages_demo.ADA_2 in _phones(demo["ada"]["id"])
    assert messages.contact_suggestions()["items"] == []
    # dismissing is remembered per contact
    ext = messages.create_contact_for_handle(demo["handles"][messages_demo.STRANGER], "web:t", "Mary Somerville")
    with db.conn() as c:
        c.execute("INSERT INTO messages.handles (platform, value, contact_ref, resolution) VALUES "
                  "('imessage', '+31612340988', %s, 'manual') RETURNING id", (ext["contact_ref"],))
    assert [i["value"] for i in messages.contact_suggestions()["items"]] == ["+31612340988"]
    hid = messages.contact_suggestions()["items"][0]["handle_id"]
    assert b.post("/messages/senders/enrich", {"only": hid, "action": "dismiss"}).status_code == 303
    assert messages.contact_suggestions()["items"] == []


def test_api_and_agents_follow_the_same_rules(demo):
    with context.use(_as(policy.ALL)):
        tok = tokens.create("agent", "web:t", scopes=["messages:read", "messages:write", "people:read"],
                            kind="personal")["token"]
    from cove.web.app import app
    c = TestClient(app, base_url="https://cove.test")
    h = {"authorization": f"Bearer {tok}"}
    hid = demo["handles"][messages_demo.STRANGER]
    r = c.get(f"/api/v1/messages/handles/{hid}", headers=h)
    assert r.status_code == 200 and r.json()["known"] is False
    r = c.post(f"/api/v1/messages/handles/{hid}/contact", json={"name": "Someone New"}, headers=h)
    assert r.status_code == 403                                                        # no people:write
    assert c.get("/api/v1/messages/contact-suggestions", headers=h).json()["items"]
    # hidden conversations stay hidden from agents here too
    bank = next(v for k, v in demo["handles"].items() if k.lower() == "bank")
    messages.set_conversation_agent_visible(demo["conversations"]["c-bank"], False, "web:t")
    assert c.get(f"/api/v1/messages/handles/{bank}", headers=h).status_code == 404


def test_contact_page_panel_shows_how_you_keep_in_touch(demo):
    b = Browser()
    page = b.get(f"/contacts/{demo['ada']['id']}").text
    assert "msg-panel" in page and "Waiting on your reply" in page
    assert f"/messages/c/{demo['conversations']['c-ada']}" in page
    services.set_enabled("messages", False, "t")
    assert "msg-panel" not in b.get(f"/contacts/{demo['ada']['id']}").text


# ------------------------------------------------------------------ Messages never writes People's data
def _messages_modules():
    yield from (SRC / "messages").rglob("*.py")
    yield from (SRC / "web" / f for f in ("messages_web.py", "messages_api.py", "panels.py"))


def test_no_messages_code_writes_crm_or_imports_people_internals():
    write = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE|ALTER\s+TABLE|COPY)\s+\"?crm\b", re.I)
    for path in _messages_modules():
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not write.search(node.value), f"{path}: writes crm.* ({node.value[:80]!r})"
                assert "crm." not in node.value or "/contacts/" in node.value, \
                    f"{path}: names a People table ({node.value[:80]!r})"
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("cove.crm"):
                # shared conventions only (error types, the timezone, date parsing, the audit-log writer for
                # meta.audit_log), never People's own reads or writes
                assert {a.name for a in node.names} <= SHARED, \
                    f"{path}: imports {node.module}: {[a.name for a in node.names]}"
            if isinstance(node, ast.Import):
                assert not any(a.name.startswith("cove.crm") for a in node.names), f"{path}: imports cove.crm"
