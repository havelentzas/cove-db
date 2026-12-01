"""Publish to a self-hosted ntfy server (JSON publish API). Standard library only; the transport is injectable for tests.

The server is the one in this stack (`http://ntfy:80`, step E). Nothing here ever targets a public ntfy server by default:
with no URL configured, `configured()` is False and the notifier idles.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from cove import secrets
from cove.auth import policy as _policy


class SendError(Exception):
    """A send failed for good (after retries). The message never contains notification content."""


def _urlopen(req: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - URL comes from operator config


def token() -> str | None:
    return secrets.get("ntfy_token", required=False)


def http_actions(specs: list[dict], base: str | None, key: str | None, workspace: str, ttl: int) -> list[dict]:
    """ntfy `http` buttons for action specs. Each gets its own signed single-use token. No base URL or key: no buttons."""
    if not (base and key and specs):
        return []
    from cove.desk import actiontokens as t
    return [{"action": "http", "label": s["label"], "method": "POST", "clear": True,
             "url": f"{base.rstrip('/')}/act/{t.sign(key, workspace, s['op'], s['arg'], ttl)}"} for s in specs[:3]]


def build_body(topic: str, n: dict) -> dict:
    body = {"topic": topic, "title": n["title"], "message": n["message"], "priority": n.get("priority", 3), "tags": n.get("tags", [])}
    if n.get("click"):
        body["click"] = n["click"]
    if n.get("actions"):
        body["actions"] = n["actions"]
    return body


def publish(url: str, topic: str, n: dict, *, bearer: str | None = None, retries: int = 3, backoff: float = 2.0,
            opener=_urlopen, sleep=time.sleep) -> None:
    """POST one notification. Retries 5xx and network errors with backoff; a 4xx is final."""
    data = json.dumps(build_body(topic, n)).encode()
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    last = "unknown"
    for attempt in range(retries):
        req = urllib.request.Request(url.rstrip("/") + "/", data=data, headers=headers, method="POST")
        try:
            with opener(req, 10) as resp:
                if 200 <= getattr(resp, "status", 200) < 300:
                    return
                last = f"http {resp.status}"
        except urllib.error.HTTPError as e:
            last = f"http {e.code}"
            if 400 <= e.code < 500 and e.code != 429:
                raise SendError(last) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = type(e).__name__
        if attempt < retries - 1:
            sleep(backoff * (2 ** attempt))
    raise SendError(last)


_policy.guard(__name__, {_policy.PURE: ["http_actions", "token", "build_body", "publish"]})
