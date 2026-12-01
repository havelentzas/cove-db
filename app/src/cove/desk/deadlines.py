"""Port of Desk projects.ts task and due-date reading: open tasks with 📅 / due:: dates, note `due:` fields. Pure."""

from __future__ import annotations

import re
from datetime import date

from cove.auth import policy as _policy

DONE_WORDS = ("done", "complete", "completed", "finished", "submitted", "graded")
# JS `.` skips \r, \u2028 and \u2029, so a CRLF line is not a task line in Desk; keep that.
_TASK_LINE = re.compile(r"^\s*(?:[-*+]|[0-9]+[.)])\s+\[ \]\s+([^\n\r  ]+)$")
_EMOJI_DUE = re.compile(r"\s*\U0001F4C5\s*(\d{4}-\d{2}-\d{2})", re.ASCII)
_FIELD_DUE = re.compile(r"\s*[\[(]?\bdue::\s*(\d{4}-\d{2}-\d{2})[\])]?", re.ASCII | re.IGNORECASE)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_FENCE = re.compile(r"^\s*(```|~~~)")


def parse_due(v) -> str:
    """A frontmatter date (YYYY-MM-DD, optionally followed by a time) as YYYY-MM-DD, or ''."""
    if not isinstance(v, str):
        return ""
    s = v.strip()[:10]
    if not _DATE.match(s):
        return ""
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return ""


def extract_tasks(text: str) -> list[dict]:
    """Open tasks in a note's text, each with its due date ('' when none). Skips code blocks."""
    out = []
    in_code = False
    for line, l in enumerate(text.split("\n")):
        if _FENCE.match(l):
            in_code = not in_code
        if in_code:
            continue
        m = _TASK_LINE.match(l)
        if not m:
            continue
        body = m.group(1)
        due = ""
        for rx in (_EMOJI_DUE, _FIELD_DUE):
            d = rx.search(body)
            if d:
                if not due:
                    due = parse_due(d.group(1))
                body = rx.sub("", body, count=1)
        body = body.strip()
        if body:
            out.append({"text": body, "raw": m.group(1).strip(), "due": due, "line": line})
    return out


def is_done_word(v: str) -> bool:
    return v.strip().lower().replace("-", " ").replace("_", " ") in DONE_WORDS


def sort_deadlines(items: list[dict]) -> list[dict]:
    """By due date, then title (Desk uses locale compare; this uses a case-insensitive compare)."""
    return sorted(items, key=lambda d: (d["due"], d["title"].casefold()))


_policy.guard(__name__, {_policy.PURE: ["parse_due", "extract_tasks", "is_done_word", "sort_deadlines"]})
