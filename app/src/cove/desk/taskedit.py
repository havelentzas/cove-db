"""Ticking one open task in a note's text. Pure. A port of Desk's tickTaskLine and assertOnlyTicked (safeWriter.ts).

Only one line may change, only by `[ ]` becoming `[x]` and a done date appended, Tasks-plugin style. The line is found by
(line number, exact text); if the note moved on, it falls back to a unique exact match of the text, else refuses.
"""

from __future__ import annotations

import re

from cove.auth import policy as _policy

OPEN_TASK = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)\[ \](\s+)(.+?)(\s*)$")


class TaskError(ValueError):
    """The tick was refused. The message is safe to show and never contains note text."""


def locate(text: str, line: int, raw: str) -> int:
    """0-based index of the open task whose text is `raw`: the hinted line if it matches, else the only exact match."""
    lines = text.split("\n")
    want = raw.strip()

    def holds(i: int) -> bool:
        m = OPEN_TASK.match(lines[i].rstrip("\r")) if 0 <= i < len(lines) else None
        return bool(m) and m.group(3).strip() == want

    if holds(line):
        return line
    hits = [i for i in range(len(lines)) if holds(i)]
    if len(hits) == 1:
        return hits[0]
    raise TaskError("That task moved or changed, and it can't be found uniquely. Open the note to tick it." if not hits
                    else "That task text appears more than once. Open the note to tick it.")


def tick_task_line(text: str, index: int, raw: str, date: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise TaskError("bad date")
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(eol)
    m = OPEN_TASK.match(lines[index]) if 0 <= index < len(lines) else None
    if not m:
        raise TaskError("That task has changed or is already done.")
    if m.group(3).strip() != raw.strip():
        raise TaskError("That task has changed since it was shown. Nothing was written.")
    if "\U0001F501" in m.group(3):
        raise TaskError("Recurring task: tick it in the note so the next one is made.")
    lines[index] = f"{m.group(1)}[x]{m.group(2)}{m.group(3)} ✅ {date}{m.group(4)}"
    return eol.join(lines)


def assert_only_ticked(before: str, after: str, index: int) -> str:
    """Guard: only line `index` differs, only by [ ] -> [x] and an appended done date."""
    eol = "\r\n" if "\r\n" in before else "\n"
    a, b = before.split(eol), after.split(eol)
    if len(a) != len(b) or any(a[i] != b[i] for i in range(len(a)) if i != index):
        raise TaskError("Refused a write that would change more than one checkbox.")
    was, now = a[index], b[index]
    i = was.find("[ ]")
    if i < 0:
        raise TaskError("Refused a write that would change more than one checkbox.")
    expect = was[:i] + "[x]" + was[i + 3:].rstrip()
    if not re.fullmatch(re.escape(expect) + r" ✅ \d{4}-\d{2}-\d{2}\s*", now):
        raise TaskError("Refused a write that would change more than one checkbox.")
    return after


def ticked(text: str, line: int, raw: str, date: str) -> str:
    """The note text with the task ticked, or TaskError."""
    i = locate(text, line, raw)
    return assert_only_ticked(text, tick_task_line(text, i, raw, date), i)


_policy.guard(__name__, {_policy.PURE: ["locate", "tick_task_line", "assert_only_ticked", "ticked"]})
