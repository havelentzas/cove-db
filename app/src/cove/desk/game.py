"""Port of Desk src/core/game.ts: XP, levels, streaks and quests. Pure. A day log is {words, areas, goalHit}."""

from __future__ import annotations

from datetime import date, timedelta

from cove.auth import policy as _policy

XP_PER_WORD = 1
GOAL_BONUS = 250
AREAS_BONUS = 100
WEEK_BONUS = 500
LEVEL_STEP = 500
STREAK_MIN = 250
AREA_MIN = 50
AREAS_QUEST = 3
WEEK_ACTIVE_DAYS = 5


def add_days(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def week_start(day: str) -> str:
    """Monday of the ISO week holding `day`."""
    return add_days(day, -date.fromisoformat(day).weekday())


def _areas_met(log: dict) -> int:
    return sum(1 for w in log["areas"].values() if w >= AREA_MIN)


def day_xp(log: dict) -> int:
    return (log["words"] * XP_PER_WORD + (GOAL_BONUS if log["goalHit"] else 0)
            + (AREAS_BONUS if _areas_met(log) >= AREAS_QUEST else 0))


def week_active_days(days: dict, any_day: str) -> int:
    start = week_start(any_day)
    return sum(1 for i in range(7) if days.get(add_days(start, i), {}).get("words", 0) >= STREAK_MIN)


def total_xp(days: dict) -> int:
    xp = 0
    weeks = set()
    for d, log in days.items():
        xp += day_xp(log)
        weeks.add(week_start(d))
    for w in weeks:
        if week_active_days(days, w) >= WEEK_ACTIVE_DAYS:
            xp += WEEK_BONUS
    return xp


def xp_for_level(level: int) -> int:
    return LEVEL_STEP * level * (level - 1) // 2


def level_for(xp: int) -> dict:
    level = 1
    while xp_for_level(level + 1) <= xp:
        level += 1
    base = xp_for_level(level)
    return {"level": level, "into": xp - base, "span": xp_for_level(level + 1) - base}


def streak_for(days: dict, today: str) -> dict:
    def ok(d: str) -> bool:
        return days.get(d, {}).get("words", 0) >= STREAK_MIN

    today_done = ok(today)
    current = 0
    d = today if today_done else add_days(today, -1)
    while ok(d):
        current += 1
        d = add_days(d, -1)
    longest = run = 0
    prev = ""
    for day in sorted(days):
        if not ok(day):
            run = 0
            prev = day
            continue
        run = run + 1 if prev and add_days(prev, 1) == day and run > 0 else 1
        longest = max(longest, run)
        prev = day
    return {"current": current, "longest": max(longest, current), "todayDone": today_done}


def quests_for(days: dict, today: str, goal: int) -> list[dict]:
    t = days.get(today) or {"words": 0, "areas": {}, "goalHit": False}
    start = week_start(today)
    week_words = sum(days.get(add_days(start, i), {}).get("words", 0) for i in range(7))
    active = week_active_days(days, today)

    def q(qid, label, progress, target, xp, period, done=None):
        return {"id": qid, "label": label, "progress": min(progress, target), "target": target,
                "done": progress >= target if done is None else done, "xp": xp, "period": period}

    return [
        q("goal", f"Write {goal:,} words", t["words"], max(1, goal), GOAL_BONUS, "day", t["goalHit"]),
        q("areas", f"Write in {AREAS_QUEST} areas", _areas_met(t), AREAS_QUEST, AREAS_BONUS, "day"),
        q("streak", f"Keep the streak: {STREAK_MIN} words", t["words"], STREAK_MIN, 0, "day"),
        q("week", f"Write on {WEEK_ACTIVE_DAYS} days this week", active, WEEK_ACTIVE_DAYS, WEEK_BONUS, "week"),
        q("weekWords", "Write 20,000 words this week", week_words, 20000, 0, "week"),
    ]


_policy.guard(__name__, {_policy.PURE: ["add_days", "week_start", "day_xp", "week_active_days", "total_xp",
                                         "xp_for_level", "level_for", "streak_for", "quests_for"]})
