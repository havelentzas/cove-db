"""The Desk notifier (`python -m cove.desk.notifier`): morning digest and deadline alerts through ntfy.

Own container (docker-compose `notifier`). Once a minute, for each active workspace, it acts as the workspace owner
(`notifier:desk`), and only when a rule's time window is open does it build Desk's state and evaluate `rules`.

Guarantees: a ledger row (`desk.sent`) is written BEFORE sending, so a notification goes out at most once even
across crashes and restarts; a notification is never sent after its window closed or during quiet hours; at most
`cap` pushes per calendar day. Content is titles and counts only. With no COVE_NTFY_URL / COVE_NTFY_TOPIC it idles.
Settings (notes service settings, all optional): desk_notify (default on), desk_digest_at, desk_deadline_at,
desk_quiet_start, desk_quiet_end, desk_notify_cap.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cove import context, db
from cove.auth import policy as _policy
from cove.desk import actions, actiontokens, ntfy, rules, service
from cove.desk import routines as r
from cove.fabric import services as fab_services

log = logging.getLogger("cove.desk.notifier")
INTERVAL = float(os.environ.get("COVE_NOTIFIER_INTERVAL", "60"))


def _principal(ws: context.Workspace) -> context.Principal:
    return context.Principal(actor="notifier:desk", workspace=ws, role="owner", scopes=_policy.ALL)


def prefs_from_settings() -> dict:
    s = fab_services.settings("notes") or {}
    return rules.merged_prefs({"digest_at": s.get("desk_digest_at"), "deadline_at": s.get("desk_deadline_at"),
                               "quiet_start": s.get("desk_quiet_start"), "quiet_end": s.get("desk_quiet_end"),
                               "cap": s.get("desk_notify_cap")})


def enabled() -> bool:
    return str((fab_services.settings("notes") or {}).get("desk_notify", "on")).lower() not in ("off", "false", "0", "no")


def sent_keys() -> set[str]:
    with db.conn() as c:
        return {row["key"] for row in c.execute("SELECT key FROM desk.sent")}


def sent_today(day_start_utc: datetime) -> int:
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM desk.sent WHERE status = 'sent' AND sent_at >= %s", (day_start_utc,)).fetchone()["n"]


def _midnight_utc(now: datetime) -> datetime:
    local = now.astimezone(r._zone())
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _claim(n: dict) -> list[str]:
    """Write ledger rows (pending) for the keys; returns the keys this call actually claimed."""
    h = hashlib.sha256((n["title"] + "\n" + n["message"]).encode()).hexdigest()
    claimed = []
    with db.conn() as c:
        for k in n["keys"]:
            row = c.execute("INSERT INTO desk.sent (key, rule, payload_hash) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING key",
                            (k, n["rule"], h)).fetchone()
            if row:
                claimed.append(k)
    return claimed


def _finish(keys: list[str], status: str, attempts: int, detail: str | None = None) -> None:
    with db.conn() as c:
        c.execute("UPDATE desk.sent SET status = %s, attempts = %s, detail = %s, sent_at = now() WHERE key = ANY(%s)",
                  (status, attempts, detail, keys))


def _heartbeat(info: dict) -> None:
    import json
    with db.conn() as c:
        c.execute("INSERT INTO desk.notifier_state (name, value) VALUES ('heartbeat', %s::jsonb) "
                  "ON CONFLICT (name) DO UPDATE SET value = excluded.value, updated_at = now()", (json.dumps(info),))


def _origin(url: str | None) -> str | None:
    p = urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}" if p.scheme in ("http", "https") and p.netloc else None


def run_workspace(now: datetime, url: str, topic: str, bearer: str | None, click: str | None, publish=ntfy.publish,
                  act_base: str | None = None) -> int:
    """One round for the current workspace; returns how many notifications were sent."""
    if not enabled():
        return 0
    prefs = prefs_from_settings()
    clock = r.clock_in_zone(now)
    quiet = rules.in_quiet(clock, prefs)
    open_window = rules.in_window(clock, prefs["digest_at"], prefs["digest_window_h"]) or \
        rules.in_window(clock, prefs["deadline_at"], prefs["deadline_window_h"])
    _heartbeat({"at": now.isoformat(), "quiet": quiet, "window_open": open_window})
    if quiet or not open_window:
        return 0
    held = actions.snoozed_until()
    if held and now < held:
        return 0
    sent = sent_keys()
    state = service.today(now)
    base = _origin(act_base) or _origin(click)   # COVE_ACT_URL, else the origin of COVE_DESK_URL
    akey = actiontokens.key()
    slug = context.require().workspace.slug
    count = 0
    budget = prefs["cap"] - sent_today(_midnight_utc(now))
    for n in rules.evaluate(state, now, prefs, sent, click):
        keys = _claim(n)
        if not keys:
            continue
        if budget <= 0:
            _finish(keys, "dropped", 0, "daily cap")
            continue
        ttl = int((rules.expires_at(n, now, prefs) - now).total_seconds())
        n = {**n, "keys": keys, "actions": ntfy.http_actions(n.get("actions") or [], base, akey, slug, ttl)}
        try:
            publish(url, topic, n, bearer=bearer)
            _finish(keys, "sent", 1)
            budget -= 1
            count += 1
        except ntfy.SendError as e:
            _finish(keys, "failed", 3, str(e)[:80])
            log.warning("notifier: send failed (%s) for rule %s", e, n["rule"])
    return count


def send_test(url: str, topic: str, bearer: str | None, publish=ntfy.publish, click: str | None = None,
              actions: list[dict] | None = None) -> None:
    n = {"title": "Desk test notification", "message": "This is a test from the Desk notifier. Nothing to do.",
         "priority": 2, "tags": ["white_check_mark"]}
    if click:
        n["click"] = click
    if actions:
        n["actions"] = actions
    publish(url, topic, n, bearer=bearer)


def _test_buttons(click: str | None, act_base: str | None) -> list[dict]:
    """One real button for the test notification (snooze 15 minutes, the shortest), so the whole path can be tried."""
    base, key, wss = _origin(act_base) or _origin(click), actiontokens.key(), _workspaces()
    if not (base and key and wss):
        return []
    return ntfy.http_actions([{"label": "Test: snooze 15 min", "op": "snooze", "arg": "15"}], base, key, wss[0].slug, 3600)


def _workspaces() -> list[context.Workspace]:
    from cove.control import workspaces
    return [workspaces.as_context(w) for w in workspaces.list_all() if w["status"] == "active"]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test", action="store_true", help="send one clearly labeled test notification and exit")
    args = ap.parse_args()
    url, topic = os.environ.get("COVE_NTFY_URL", ""), os.environ.get("COVE_NTFY_TOPIC", "")
    click = os.environ.get("COVE_DESK_URL") or None
    act_base = os.environ.get("COVE_ACT_URL") or None
    pruned_on = None
    while True:
        if not (url and topic):
            log.info("notifier: COVE_NTFY_URL / COVE_NTFY_TOPIC not set, idling")
        elif args.test:
            send_test(url, topic, ntfy.token(), click=click, actions=_test_buttons(click, act_base))
            log.info("notifier: test notification sent")
            return
        else:
            now = datetime.now(timezone.utc)
            for ws in _workspaces():
                try:
                    with context.use(_principal(ws)):
                        run_workspace(now, url, topic, ntfy.token(), click, act_base=act_base)
                        if pruned_on != now.date():
                            actiontokens.prune()
                except Exception as e:  # noqa: BLE001 - one broken workspace must not stop the others
                    log.warning("notifier: workspace %s failed: %s", ws.slug, type(e).__name__)
            pruned_on = now.date()
        if args.once or args.test:
            db.close()
            return
        time.sleep(INTERVAL)


_policy.guard(__name__, {"notes:read": ["prefs_from_settings", "enabled", "sent_keys", "sent_today", "run_workspace"], _policy.PURE: ["send_test", "main", "_origin", "_test_buttons"]})

if __name__ == "__main__":
    main()
