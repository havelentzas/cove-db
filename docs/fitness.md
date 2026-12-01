# Fitness logging (MCP)

Lets an agent log meals, workouts, weigh-ins and water into the vault's Health log, in exactly the note format the
Obsidian Desk plugin writes. Code: `app/src/cove/notes/fitness.py` (guarded service), `fitness_render.py` (pure port of
the Desk renderers), MCP tools in `mcp_server.py`.

## Tools and scopes
Write tools need scope `health:log` (not granted by default, not in read-only): `log_meal`, `log_workout`,
`log_weigh_in`, `log_water`, `void_fitness_entry`. Read tools need `notes:read`: `get_fitness_day`,
`list_fitness_logs`, `get_fitness_targets`. All are hidden when the notes service is off. The general note tools
(`create_note`, `update_note`, `append_to_note`) refuse paths inside the Health log.

## Contract
- Every field is required. There are no defaults. A field the user declines is passed as the string `"skipped"`
  (`quick_total` uses `"not_used"`); tool descriptions tell the agent to ask for each field and never guess.
- Writes are two-step. Call once with `confirm_token` null: nothing is written and you get a preview, possible
  duplicates and a token. Call again with identical arguments plus the token to write. The token is an HMAC bound to
  workspace, actor, tool and arguments, valid 15 minutes.
- Missing or invalid fields give a plain-language list of the questions to ask the user.
- Duplicates are refused unless `if_duplicate` is `log_anyway` (the file then gets a ` 2` suffix). Water has no dedupe.
- `log_water` adds to the day's water note (created if absent). `void_fitness_entry` only flips `status:` (logged/void).

## Desk file-format contract
Notes must stay byte-identical to the Desk renderers. After any Desk renderer change, regenerate the fixture with
`scripts/fitness-golden.mjs` (in the obsidian-desk repo) into `app/tests/fixtures/fitness/golden.json` and keep
`fitness_render.py` in sync. `tests/test_fitness_render.py` checks parity.

## Targets note
Hand-written note `<health folder>/Fitness targets.md` (default `Areas/Health`; setting `health_folder`). Frontmatter keys:
`type: fitness-targets`, `area: health`, `desk: fitness-config`, `day_starts_at` ("04:00"), `ramp_enabled`, `ramp_start`,
`ramp_steps`, `kcal_target`, `protein_target_g`, `protein_first_step_g`, `protein_floor_g`, `fat_target_g`,
`dinner_fat_floor_g`, `water_target_ml`, `water_per_training_hour_ml`. Without it the read tools report targets as
unavailable.

## Limitations
It cannot prove a human said yes to the preview; no routine ticking; no food-library links; the RPE cap is not enforced.

## Deploy
No migration. Rebuild the app image and restart `web` and `mcp` (`docker compose up -d --no-build --no-deps web mcp`),
then create an agent token at `/settings/agents` with `notes:read` and `health:log`.
