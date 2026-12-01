"""The public Desk surface (cove.web.public_app): allow-list, phone sign-in links, limits, nonce pruning."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cove.desk import actiontokens, notifier, phonelink
from cove.web import public_app, security

KEY = "k" * 40
BASE = "https://desk.example"
ROUTINE = "---\ntype: routine\nid: dishes\ntitle: Dishes\ncadence: daily\nkind: chore\ncue: \"20:30\"\n---\n"


@pytest.fixture()
def setup(database, monkeypatch):
    from conftest import Browser
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    monkeypatch.setenv("COVE_PUBLIC_LOGIN_USER", "harry")
    monkeypatch.setenv("COVE_PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("COVE_NTFY_URL", "http://ntfy:8080")
    monkeypatch.setenv("COVE_NTFY_TOPIC", "t")
    sent = []
    real = phonelink.send
    monkeypatch.setattr(phonelink, "send", lambda nxt: real(nxt, publish=lambda url, topic, n, bearer=None: sent.append(n)))
    b = Browser("harry")
    client = TestClient(public_app.app, base_url=BASE, follow_redirects=False)
    return client, b, sent


# ------------------------------------------------------------------ allow-list
@pytest.mark.parametrize("method,path", [
    ("GET", "/"), ("GET", "/mcp"), ("POST", "/mcp"), ("GET", "/api/v1/openapi.json"), ("GET", "/api/services"),
    ("GET", "/admin"), ("GET", "/account"), ("GET", "/people"), ("GET", "/notes"), ("GET", "/docs"),
    ("GET", "/openapi.json"), ("GET", "/brand/cove.css"), ("GET", "/static/htmx.min.js"), ("GET", "/auth/login"),
    ("GET", "/settings/agents"), ("DELETE", "/act/abc"), ("PUT", "/desk/today"), ("POST", "/desk/today"),
    ("GET", "/desk/act/routine"), ("GET", "/desk/today/../../admin"), ("GET", "/desk/today/%2e%2e/admin"),
    ("GET", "/desk%2ftoday"), ("GET", "/act/..%2f..%2fadmin"), ("GET", "/act/a%5cb"), ("GET", "//admin"),
    ("GET", "/act/abc/extra"), ("GET", "/desk/today/"), ("GET", "/healthz/x"), ("GET", "/act/" + "a" * 2000),
])
def test_everything_else_is_404(database, method, path):
    c = TestClient(public_app.app, base_url=BASE, follow_redirects=False)
    assert c.request(method, path).status_code == 404


def test_allowed_function():
    assert public_app.allowed("GET", "/desk/today") and public_app.allowed("POST", "/act/abc.def")
    assert not public_app.allowed("GET", "/desk/today", b"/desk%2Ftoday")
    assert not public_app.allowed("GET", "/act/a/../b") and not public_app.allowed("OPTIONS", "/login")


def test_desk_today_needs_sign_in_and_act_garbage_is_400(database, monkeypatch):
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    c = TestClient(public_app.app, base_url=BASE, follow_redirects=False)
    assert c.get("/healthz").status_code == 200
    r = c.get("/desk/today")
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]
    assert c.post("/act/garbage").status_code == 400
    monkeypatch.delenv("COVE_PUBLIC_LOGIN_USER", raising=False)
    assert c.get("/login").status_code == 503          # phone sign-in not configured: says so, no form


# ------------------------------------------------------------------ phone sign-in
def test_phone_link_signs_in_once(setup):
    client, b, sent = setup
    page = client.get("/login")
    assert page.status_code == 200 and 'action="/login/phone"' in page.text and "<a class=\"back\"" not in page.text
    r = client.post("/login/phone", data={"next": "/desk/today"}, headers={"origin": BASE})
    assert r.status_code == 200 and len(sent) == 1
    link = sent[0]["click"]
    assert link.startswith(BASE + "/login/link/") and "harry" not in link
    path = link[len(BASE):]
    assert client.get(path).status_code == 200            # opening the link alone does nothing
    r = client.post(path, headers={"origin": BASE})
    assert r.status_code == 303 and r.headers["location"] == "/desk/today"
    cookie = r.headers["set-cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    from cove.auth import sessions
    client.cookies.set(sessions.COOKIE, r.cookies.get(sessions.COOKIE) or "")
    page = client.get("/desk/today")
    assert page.status_code == 200 and "Today" in page.text and "&larr; cove" not in page.text
    fresh = TestClient(public_app.app, base_url=BASE, follow_redirects=False)
    assert fresh.post(path, headers={"origin": BASE}).status_code == 400   # single use


def test_phone_link_refuses_forged_expired_and_cross_origin(setup):
    client, b, sent = setup
    good = phonelink.sign(KEY, str(b.user["id"]), "test", "/desk/today")
    assert client.post(f"/login/link/{good}", headers={"origin": "https://evil.example"}).status_code == 403
    forged = phonelink.sign("x" * 40, str(b.user["id"]), "test", "/desk/today")
    assert client.post(f"/login/link/{forged}", headers={"origin": BASE}).status_code == 400
    old = phonelink.sign(KEY, str(b.user["id"]), "test", "/desk/today", now=0)
    assert client.post(f"/login/link/{old}", headers={"origin": BASE}).status_code == 400
    # a notification-button token is not a sign-in link
    button = actiontokens.sign(KEY, "test", "snooze", "15", 600)
    assert client.post(f"/login/link/{button}", headers={"origin": BASE}).status_code == 400
    # links go to the next path only if it's local
    r = client.post("/login/phone", data={"next": "https://evil.example/"}, headers={"origin": BASE})
    assert r.status_code == 200
    assert phonelink.verify(KEY, sent[-1]["click"].rsplit("/", 1)[1])["x"] == "/"


def test_disabled_user_cannot_use_link(setup):
    client, b, sent = setup
    good = phonelink.sign(KEY, str(b.user["id"]), "test", "/desk/today")
    with __import__("cove").db.ctl_conn() as c:
        c.execute("UPDATE control.users SET disabled_at = now() WHERE id = %s", (b.user["id"],))
    assert client.post(f"/login/link/{good}", headers={"origin": BASE}).status_code == 400


def test_sending_links_is_limited_for_everyone(setup):
    client, b, sent = setup
    codes = [client.post("/login/phone", data={}, headers={"origin": BASE}).status_code for _ in range(6)]
    assert codes[:4] == [200] * 4 and codes[4] == 429 and len(sent) == 4


# ------------------------------------------------------------------ limits and housekeeping
def test_rate_limiter_evicts_oldest_not_everyone():
    lim = security.RateLimiter(max_keys=3)
    assert lim.allow("victim", "act", 1)[0]
    assert not lim.allow("victim", "act", 1)[0]
    for i in range(2):
        lim.allow(f"other{i}", "act", 1)
    lim.allow("victim", "act", 1)          # victim is now the most recent
    lim.allow("other9", "act", 1)          # evicts other0, not the victim
    assert not lim.allow("victim", "act", 1)[0] and len(lim.hits) == 3


def test_global_act_cap(database, monkeypatch):
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    c = TestClient(public_app.app, base_url=BASE, follow_redirects=False)
    monkeypatch.setattr(security, "client_key", lambda request: request.headers.get("x-test-ip", "x"))
    codes = [c.post("/act/garbage", headers={"x-test-ip": f"10.0.{i // 250}.{i % 250}"}).status_code for i in range(62)]
    assert codes[:60] == [400] * 60 and codes[60] == 429


def test_prune_forgets_old_nonces(database):
    assert actiontokens.consume("old", "done") and actiontokens.consume("new", "done")
    with __import__("cove").db.conn() as c:
        c.execute("UPDATE desk.action_tokens_used SET used_at = now() - interval '3 days' WHERE nonce = 'old'")
    assert actiontokens.prune() == 1
    assert actiontokens.consume("old", "done") and not actiontokens.consume("new", "done")


def test_notifier_buttons_use_the_act_base(database, monkeypatch):
    from cove.fabric import services
    from cove.notes import service as notes
    monkeypatch.setattr(actiontokens, "key", lambda: KEY)
    notes.create_note("Desk/Routines/Dishes.md", ROUTINE, "web:test")
    services.update_settings("notes", {"desk_notify": "on"}, "web:test")
    sent = []
    from datetime import datetime, timezone
    notifier.run_workspace(datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc), "http://ntfy", "t", None,
                           "https://tailnet.example/desk/today", publish=lambda url, topic, n, bearer=None: sent.append(n),
                           act_base="https://public.example")
    urls = [a["url"] for n in sent for a in n.get("actions", [])]
    assert urls and all(u.startswith("https://public.example/act/") for u in urls)
    assert notifier._origin("https://x.example/desk/today") == "https://x.example" and notifier._origin("nope") is None
