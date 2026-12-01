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

## Notifier (morning digest and deadline alerts)
`notifier` container (`python -m cove.desk.notifier`, rules in `desk/rules.py`, publishing in `desk/ntfy.py`). Once a
minute it checks each workspace; only while a rule's window is open does it build Desk's state.
- Digest from 08:00 (window 4 h, then dropped, never sent late). Deadline pings from 09:00 (window 12 h) at 7, 3, 1 and 0
  days out, plus one overdue ping. Quiet hours 22:30 to 07:30 hold everything. At most 8 pushes a day.
- Ledger `desk.sent` (migration 009): the row is written before sending, so each key goes out at most once, even across
  restarts. Statuses: sent, failed (not retried later), dropped (daily cap).
- Content is counts and routine or note titles only. Items in `no_ai` notes and `Private/` never appear.
- Settings (notes service settings): `desk_notify` (off to stop), `desk_digest_at`, `desk_deadline_at`,
  `desk_quiet_start`, `desk_quiet_end`, `desk_notify_cap`.
- Config in `.env` (never committed): `COVE_NTFY_URL` (the self-hosted ntfy, `http://ntfy:80`), `COVE_NTFY_TOPIC`,
  `COVE_DESK_URL` (link opened when a notification is tapped). The `ntfy_token` secret is the publish token (may be empty).
  The `ntfynet` network is internal: the notifier cannot reach a public ntfy server.
- In Desk set Phone push to "CoveDB sends them" so Desk sends no phone pushes of its own.
- `docker compose run --rm notifier python -m cove.desk.notifier --test` sends one labeled test notification.

## Self-hosted ntfy
`ntfy` container (pinned image, `deny-all`, signup off). The notifier publishes over the internal `ntfynet` network
(`http://ntfy:8080`, write-only user `desk-notifier`, token in the `ntfy_token` secret). The phone subscribes with a
read-only user `phone` through the public sidecar's `:8443` (Funnel, `docs/public.md`), or on the tailnet through
`tailscale serve --https=2443 http://127.0.0.1:2586`. The web app and web login are off; only the API is served.
`upstream-base-url: https://ntfy.sh` is set because iOS needs it: ntfy.sh then only gets a poll ping (a hash of the topic
and a message id); titles, bodies and links stay on this machine. Set `COVE_NTFY_PUBLIC_URL` (the URL the phone uses)
in `.env`; changing it means re-adding the server on the phone. The topic name and the phone login are in `.env` / `secrets/ntfy_phone_login.txt` (both git-ignored).
iOS: install ntfy from the App Store, Settings > Add user (server URL, user `phone`), then subscribe to the topic on that
server. Test with `docker compose run --rm notifier python -m cove.desk.notifier --test`.

## Web actions (Today page)

`/desk/today` has Done buttons for routines and Tick buttons for open tasks.

- Routine Done appends one line to `Desk/actions/cove-YYYY-MM.md` (written only by CoveDB). The Desk plugin applies it through its safe-write path and acknowledges it in `Desk/actions/applied/<deviceId>.md`. The page shows "Queued" until then. The latest entry per routine and day wins, and entries older than 48 hours are skipped.
- Task Tick edits the single task line (appends the done date) through the notes service with the note's current version. The line is found by (path, line, raw text), then by a unique exact match, otherwise refused. Private, no_ai and template notes are refused, as are repeating tasks.
- Both use the `desk:act` scope. Pages use CSRF like every other POST.

## Notification buttons (Done, Tiny step, Snooze)

The morning digest carries up to three ntfy buttons: Done and Tiny step for the first routine due, and Snooze 2 h. Deadline alerts carry Snooze 4 h. Buttons only appear when `COVE_ACT_URL` or `COVE_DESK_URL` is set (the origin of `COVE_ACT_URL`, else of `COVE_DESK_URL`, is used for the links) and `secrets/desk_action_key.txt` exists.

- Each button is a one-off link `POST /act/<token>`. The token names the workspace, the action and its argument, is signed (HMAC-SHA256, secret `desk_action_key`), expires with the notification window (at most 24 h), and is recorded in `desk.action_tokens_used` before it runs, so it works once. It holds no note text.
- The POST needs no session: the token is the credential. It runs with only `desk:act` and `notes:read`. POSTs to `/act/` are limited to 20 per minute per IP and 60 per minute in total. Used nonces older than 2 days are pruned daily.
- Opening the link in a browser (GET) needs a normal sign-in and shows a confirm page; nothing happens until you press the button.
- Done and Tiny step queue the routine tick in the action log (Tiny step is recorded with `"mode":"tiny"`; Desk counts it as done). Snooze holds all notifications for the workspace until the time passed (`desk.notifier_state`, name `snooze`).
- The buttons and the Today page work without Tailscale through the public surface (`docs/public.md`), or on the tailnet.
- `--test` adds one real "Test: snooze 15 min" button so the whole path can be tried. To rotate the key, replace the file and rebuild; old links stop working.
