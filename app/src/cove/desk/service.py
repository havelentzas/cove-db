"""Desk Today, read-only: gathers Desk's notes from the Notes service and builds the state.

Nothing here writes. It reads through the guarded notes reads (scope notes:read), so it needs no scope of its own.
Settings live in the Notes service settings: desk_day_starts_at ("04:00"), desk_word_goal (5000),
desk_routines_folder ("Desk/Routines"), desk_daily_folder ("Daily").
"""

from __future__ import annotations

from datetime import datetime, timezone

from cove.auth import policy as _policy
from cove.desk import state as st
from cove.desk import xplog
from cove.fabric import services as fab_services
from cove.notes import service as notes


def _setting(name: str, default):
    return (fab_services.settings("notes") or {}).get(name) or default


def _goal() -> int:
    try:
        return max(1, int(_setting("desk_word_goal", st.DEFAULT_WORD_GOAL)))
    except (TypeError, ValueError):
        return st.DEFAULT_WORD_GOAL


def today(now: datetime | None = None) -> dict:
    """Today's routines, deadlines, XP, level, streak and quests. `now` is for tests; default is the current time."""
    now = now or datetime.now(timezone.utc)
    routines = notes.list_under(str(_setting("desk_routines_folder", st.DEFAULT_ROUTINES_FOLDER)), 500)
    daily = notes.list_under(str(_setting("desk_daily_folder", st.DEFAULT_DAILY_FOLDER)), 5000)
    logs = [n["content"] for n in notes.list_under(xplog.XP_LOG_DIR, 100, with_content=True)
            if xplog.is_xp_log_path(n["path"]) and n.get("content")]
    return st.build_state(now, day_start=str(_setting("desk_day_starts_at", st.DEFAULT_DAY_START)), goal=_goal(),
                          routine_notes=routines, daily_notes=daily, xp_texts=logs, task_notes=notes.with_open_tasks())


_policy.guard(__name__, {"notes:read": ["today"]})
