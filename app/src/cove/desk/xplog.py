"""Port of Desk src/core/xpLog.ts: per-device word logs at Desk/xp-log/<deviceId>.md. Pure."""

from __future__ import annotations

import json
import math
import re

from cove.auth import policy as _policy

XP_LOG_DIR = "Desk/xp-log"
_LINE = re.compile(r"^- (\d{4}-\d{2}-\d{2}) (\{.*\})\s*$", re.ASCII)
_PATH = re.compile(r"^Desk/xp-log/[A-Za-z0-9-]+\.md$")


def is_xp_log_path(path: str) -> bool:
    return bool(_PATH.match(path))


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_xp_log(text: str) -> dict:
    """One device file. The last line for a date wins; malformed lines are skipped."""
    out: dict = {}
    for line in text.split("\n"):
        # JS: split on \r?\n, and `.` never matches \r, so strip one trailing \r like the split does
        m = _LINE.match(line[:-1] if line.endswith("\r") else line)
        if not m:
            continue
        try:
            o = json.loads(m.group(2))
        except ValueError:
            continue
        if not isinstance(o, dict) or not _num(o.get("w")):
            continue
        areas = {}
        a = o.get("a")
        if isinstance(a, dict):
            areas = {k: v for k, v in a.items() if _num(v)}
        out[m.group(1)] = {"words": max(0, o["w"]), "areas": areas, "goalHit": o.get("g") == 1}
    return out


def sum_days(sources: list[dict]) -> dict:
    """Words and areas add up across devices; the goal counts as hit if any device hit it."""
    out: dict = {}
    for src in sources:
        for d, log in src.items():
            t = out.setdefault(d, {"words": 0, "areas": {}, "goalHit": False})
            t["words"] += log["words"]
            t["goalHit"] = t["goalHit"] or log["goalHit"]
            for a, w in log["areas"].items():
                t["areas"][a] = t["areas"].get(a, 0) + w
    return out


_policy.guard(__name__, {_policy.PURE: ["is_xp_log_path", "parse_xp_log", "sum_days"]})
