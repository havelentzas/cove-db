"""Sign in on the phone with a one-time link pushed through ntfy (the public Desk surface, `cove.web.public_app`).

The phone already receives Desk notifications from the self-hosted ntfy (deny-all, password-protected topic). Asking for
a sign-in link sends one notification to that topic; tapping it opens a confirm page, and pressing the button creates a
normal server-side session (`cove.auth.sessions`) for the one configured user. So signing in needs the phone's ntfy login,
just as the notification buttons already do; nobody else ever sees the link.

A link names the user and their workspace, is HMAC-SHA256 signed with a key derived from `desk_action_key` (so it can't be
used as a button token and the other way round), expires after 10 minutes and can be used once (nonce recorded in
`desk.action_tokens_used`, op `login`). Sending is limited globally, so a stranger pressing the button can at worst cause a
few pushes, which tell the owner that someone tried.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets as _rand
import time

from cove import db
from cove.auth import policy as _policy
from cove.desk import actiontokens, ntfy

TTL = 600


class BadLink(Exception):
    """Malformed, forged, expired or for a user who can't sign in. The message is safe to show."""


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key(base: str) -> bytes:
    return hmac.new(base.encode(), b"cove phone sign-in link v1", hashlib.sha256).digest()


def _mac(base: str, body: str) -> str:
    return _b64(hmac.new(_key(base), body.encode(), hashlib.sha256).digest())


def sign(base_key: str, user_id: str, workspace: str, next_path: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    payload = {"u": str(user_id), "w": workspace, "x": next_path, "e": int(now + TTL), "n": _rand.token_hex(12)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_mac(base_key, body)}"


def verify(base_key: str, token: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    try:
        body, sig = token.split(".")
        ok = hmac.compare_digest(sig, _mac(base_key, body))
        p = json.loads(_unb64(body)) if ok else None
    except (ValueError, TypeError):
        raise BadLink("this sign-in link isn't valid") from None
    if not ok or not isinstance(p, dict) or not all(isinstance(p.get(k), str) for k in ("u", "w", "x", "n")):
        raise BadLink("this sign-in link isn't valid")
    if not isinstance(p.get("e"), int) or p["e"] < now:
        raise BadLink("this sign-in link has expired; ask for a new one")
    return p


def settings() -> dict:
    """Who may sign in this way and where links go. Empty values mean phone sign-in is off."""
    return {"user": os.environ.get("COVE_PUBLIC_LOGIN_USER", "").strip(),
            "base": (os.environ.get("COVE_PUBLIC_BASE_URL") or "").rstrip("/"),
            "ntfy_url": os.environ.get("COVE_NTFY_URL", ""), "topic": os.environ.get("COVE_NTFY_TOPIC", "")}


def configured() -> bool:
    s = settings()
    return bool(s["user"] and s["base"].startswith("https://") and s["ntfy_url"] and s["topic"] and actiontokens.key())


def owner() -> tuple[dict, dict] | None:
    """(user, workspace row) for the configured user: enabled, with an active workspace; else None."""
    from cove.control import workspaces
    name = settings()["user"]
    if not name:
        return None
    with db.ctl_conn() as c:
        u = c.execute("SELECT id, username, email, display_name, is_admin, disabled_at FROM control.users "
                      "WHERE username = %s", (name,)).fetchone()
    if not u or u["disabled_at"]:
        return None
    ws = next((w for w in workspaces.for_user(u["id"]) if w["status"] == "active"), None)
    return (dict(u), ws) if ws else None


def send(next_path: str, publish=ntfy.publish) -> bool:
    """Push a sign-in link to the configured topic. False if phone sign-in isn't set up."""
    if not configured():
        return False
    who = owner()
    if who is None:
        return False
    user, ws = who
    s = settings()
    link = f"{s['base']}/login/link/{sign(actiontokens.key(), str(user['id']), ws['slug'], next_path)}"
    publish(s["ntfy_url"], s["topic"], {"title": "Sign in to Desk", "priority": 4, "tags": ["key"], "click": link,
                                         "message": "Tap to sign in on this phone (valid 10 minutes, once). "
                                                    "Didn't ask for this? Ignore it."}, bearer=ntfy.token())
    return True


def redeem(token: str) -> tuple[dict, str]:
    """Check and burn a link. Returns (user, next path); BadLink otherwise."""
    from cove import context
    from cove.control import workspaces
    key = actiontokens.key()
    if not key:
        raise BadLink("phone sign-in is not set up")
    p = verify(key, token)
    who = owner()
    if who is None or str(who[0]["id"]) != p["u"] or who[1]["slug"] != p["w"]:
        raise BadLink("this sign-in link isn't valid")
    user, ws = who
    principal = context.Principal(actor="phone:sign-in", workspace=workspaces.as_context(ws), role="owner",
                                  scopes=frozenset({"desk:act"}))
    with context.use(principal):
        if not actiontokens.consume(p["n"], "login"):
            raise BadLink("this sign-in link was already used; ask for a new one")
    return user, p["x"]


_policy.guard(__name__, {_policy.PURE: ["sign", "verify", "settings", "configured", "owner", "send", "redeem"]})
