"""Panels one service shows on another service's page, built only from fabric capabilities.

The Messages panel on a contact's page is the reference example of a non-critical integration:
- it asks Messages through the fabric (never its tables), as the signed-in user;
- if Messages is missing, turned off, not readable by this user, failing or slow, the panel simply isn't
  there, and the rest of the page is exactly what People shows on its own;
- each call has a short timeout, so a slow Messages can't slow the contact page down by more than that.
"""

from __future__ import annotations

from cove import fabric

TIMEOUT = 1.5   # seconds per call: the panel is a nicety
DAYS = 90       # the window for "how often"


def messages_for_contact(contact_id: str) -> dict | None:
    """Last messaged (each way), how often and where you write, whether someone's waiting on you, and the threads
    with them; None = no panel. `activity.last_contact` decides whether there's a panel at all;
    `activity.summary` fills it in, and if only that part fails the panel says so (`partial`)."""
    ref = fabric.ref("people", "contact", contact_id)
    last = fabric.ask("activity.last_contact", provider="messages", refs=[ref], timeout=TIMEOUT)
    if not last.ok:
        return None
    summary = fabric.ask("activity.summary", provider="messages", refs=[ref], days=DAYS, timeout=TIMEOUT)
    s = (summary.value or {}).get(ref) if summary.ok else None
    return {"ref": ref, "last": (last.value or {}).get(ref), "summary": s, "days": DAYS,
            "threads": s["threads"] if s else [], "partial": not summary.ok}
