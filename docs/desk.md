# Desk Today (read-only)

`/desk/today` shows what the Desk Obsidian plugin shows on its Today view: routines left today, deadlines, XP, level,
streak and quests. It reads the synced vault and **never writes or edits a note**. It is a facet of the Notes service
(scope `notes:read`, hidden when Notes is off).

## Where the numbers come from
| shown | vault source |
|---|---|
| routines | definition notes in `Desk/Routines/` (`type: routine`); ticks are boolean keys in `Daily/YYYY-MM-DD.md` |
| deadlines | a note's `due:` field, and open tasks with a calendar-emoji date or `due::`; overdue plus the next 14 days |
| XP, level, streak, quests | `Desk/xp-log/<device>.md` |

`Private/` and `no_ai` folders are never read, and `Private/` is not synced, so legacy routine history and focus-session
XP are missing. The page says so.

## Settings (Notes service settings)
`desk_day_starts_at` (default `04:00`), `desk_word_goal` (5000), `desk_routines_folder` (`Desk/Routines`),
`desk_daily_folder` (`Daily`).

Desk itself rolls the day over at midnight (Europe/Amsterdam). The 04:00 start is new here, so around midnight to 04:00
this page can say "yesterday" while Desk says "today". Set `desk_day_starts_at` to `00:00` for exact Desk behavior.

## Parity with Desk
`app/src/cove/desk/{game,xplog,routines,deadlines}.py` are ports of Desk's `src/core/*.ts`. `tests/fixtures/desk/golden.json`
(549 cases) is generated from Desk's own code and `tests/test_desk_derive.py` checks the ports against it.

When Desk's game, xp-log, routine, daily or projects code changes:
1. In the Desk repo: `node scripts/desk-golden.mjs /path/to/cove-db/app/tests/fixtures/desk/golden.json`
2. In cove-db: run the tests; fix the port until they pass.

## Run it
Tests, away from the live stack: use a separate compose project and image tag (see CLAUDE.md, Common tasks).
The page is at `/desk/today` on the web service once deployed.
