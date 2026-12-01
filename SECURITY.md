# Security

cove-db is a personal, self-hosted system for private data: contacts, notes and agent memory. This file
describes how it is secured and how to report problems.

## Reporting a vulnerability
Please **don't open a public issue.** Use GitHub's private vulnerability reporting
(**Security → Report a vulnerability** on this repo). You'll get a reply within a week.

## What this repository contains
- Code, schemas, design and documentation only. **No secrets and no personal data:** `.env`, `secrets/`,
  `backups/`, `*.vcf`, `*.dump` and `CLAUDE.local.md` are git-ignored.
- Hostnames and other environment details belong in `.env` or `CLAUDE.local.md`, never in committed files.
  (An earlier commit contained a Tailscale tailnet hostname. It's reachable only with tailnet membership,
  so the git history was left as is.)

## Security model (current)
- **Network:** the web UI, MCP server and sign-in service listen on localhost only and are published to a
  private Tailscale tailnet. There are no inbound ports on the host. One exception, opt-in: the `push-ts`
  sidecar (its own tailnet node) publishes, through Tailscale Funnel, only the minimal Desk surface
  (`cove.web.public_app`: Today page, notification buttons, one-time phone sign-in links) and the ntfy API.
  Everything else answers 404 there; the home IP stays hidden and no router port is opened. See `docs/public.md`.
- **Sign-in:** passkeys only, through a self-hosted Pocket ID (invite-only, user verification required).
  The web UI is deny-by-default: server-side sessions (`__Host-` cookie, HMAC-stored tokens, 7-day idle and
  30-day absolute limits), CSRF tokens on every form, and an admin page with a security event log.
  See `docs/auth.md`.
- **Permissions:** workspace roles (owner, editor, viewer) and token scopes, checked in one place at the
  service layer. The MCP server requires a per-agent personal access token, lists only the tools that
  token allows, and agents can't delete anything.
- **Sync API:** `/api/notes/*` requires per-device bearer tokens. They are shown once, stored hashed, and
  revocable at `/settings/devices`.
- **Data integrity:**
  - every write goes through one service layer, with validation and an append-only audit log
  - notes are versioned, and conflicting edits are kept as copies
  - deletes are tombstones
- **Content safety:** rendered notes are sanitised with nh3. Attachments are served with a sandboxing CSP,
  and active types (HTML, SVG) are served as downloads.
- **Backups:** nightly, encrypted with age to a key kept off the server, checked by a restore drill
  every night, and copied off-site with restic. See `docs/backups.md`.
- **Supply chain:** locked dependencies, images pinned by digest, and CI that runs pip-audit, npm audit,
  gitleaks and Trivy (fixable HIGH/CRITICAL issues fail the build).
- **Workspaces:** every workspace is its own Postgres database with its own pair of roles. The app's login
  roles hold no table privileges and can only switch into a workspace role, so one workspace can't read
  another's data even through a bug, and ad-hoc SQL can't climb from read-only to read/write. API tokens
  and attachments are bound to one workspace. Identity, sessions and security events live in a separate
  control database.

## In progress
A security overhaul is underway:
- OAuth 2.1 for remote MCP connectors

Until that's complete, cove must **not** be exposed to the public internet.
