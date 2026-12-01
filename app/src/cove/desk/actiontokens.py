"""Signed, single-use, short-lived tokens for the buttons on phone notifications (`POST /act/<token>`).

A token names one workspace, one operation (`done`, `tiny`, `snooze`) and one argument (a routine id, or minutes for
snooze). It is HMAC-SHA256 signed with the `desk_action_key` secret, expires, and can be used once: the nonce is
recorded in `desk.action_tokens_used` before the operation runs (at most once; a failed run burns the token).
No notification text or note content is in a token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets as _rand
import time

from cove import db, secrets
from cove.auth import policy as _policy

OPS = ("done", "tiny", "snooze")
MAX_TTL = 24 * 3600


class BadToken(Exception):
    """Malformed, forged or expired. The message is safe to show."""


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(key: str, body: str) -> str:
    return _b64(hmac.new(key.encode(), body.encode(), hashlib.sha256).digest())


def sign(key: str, workspace: str, op: str, arg: str, ttl: int, now: float | None = None) -> str:
    if op not in OPS:
        raise ValueError("unknown op")
    now = time.time() if now is None else now
    payload = {"w": workspace, "o": op, "a": str(arg), "e": int(now + min(max(ttl, 60), MAX_TTL)), "n": _rand.token_hex(8)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_mac(key, body)}"


def verify(key: str, token: str, now: float | None = None) -> dict:
    """The payload {w, o, a, e, n} of a genuine, unexpired token; otherwise BadToken."""
    now = time.time() if now is None else now
    try:
        body, sig = token.split(".")
        ok = hmac.compare_digest(sig, _mac(key, body))
        p = json.loads(_unb64(body)) if ok else None
    except (ValueError, TypeError):
        raise BadToken("invalid link") from None
    if not ok or not isinstance(p, dict) or p.get("o") not in OPS or not all(isinstance(p.get(k), str) for k in ("w", "a", "n")):
        raise BadToken("invalid link")
    if not isinstance(p.get("e"), int) or p["e"] < now:
        raise BadToken("this link has expired")
    return p


def consume(nonce: str, op: str) -> bool:
    """Record the nonce; False if it was used before. Call inside the workspace's context."""
    with db.conn() as c:
        row = c.execute("INSERT INTO desk.action_tokens_used (nonce, op) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING nonce",
                        (nonce, op)).fetchone()
    return row is not None


def prune(days: int = 2) -> int:
    """Forget used nonces older than `days` (tokens live at most 24 h, so they can't come back). Returns rows removed."""
    with db.conn() as c:
        return c.execute("DELETE FROM desk.action_tokens_used WHERE used_at < now() - make_interval(days => %s)", (days,)).rowcount


def key() -> str | None:
    return secrets.get("desk_action_key", required=False)


_policy.guard(__name__, {_policy.PURE: ["sign", "verify", "key"], "desk:act": ["consume", "prune"]})
