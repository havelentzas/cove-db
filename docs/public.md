# Public Desk surface (phone without Tailscale)

The phone can use Desk notifications, their buttons and the Today page from the internet, with no VPN on the phone.
Everything else in cove (other pages, `/api`, MCP, Pocket ID, admin) stays tailnet-only.

## How it is built
- **`push-ts`**: a Tailscale sidecar (pinned `tailscale/tailscale` image, userspace mode, its own tailnet node). Tailscale
  Funnel makes only this node public. It terminates TLS and forwards `:443` to `desk-public` and `:8443` to `ntfy`
  (`infra/push-ts/serve.json`). The home IP is never exposed (Funnel ingress is Tailscale's relays), there is no router,
  DNS or port-forward change, and this machine's own tailnet services (web, MCP, Pocket ID) are not funneled.
- **`desk-public`**: a separate, minimal app (`cove.web.public_app`) running the same Desk code with an allow-list:
  `/desk/today` (GET), `/desk/act/routine|task` (POST, session + CSRF), `/act/<token>` (notification buttons),
  `/login`, `/login/phone`, `/login/link/<token>`, `/healthz`. Any other path or method is a 404 before sign-in is looked
  at, as are encoded slashes, dots or backslashes and `//` or `/.` in the path. No host ports, no internet access
  (only the internal `db`, `ntfynet` and `pubnet` networks). Access logs are off, because they would record button tokens.
- **ntfy** is reachable on the sidecar's `:8443`: `deny-all`, signup off, web app off (`NTFY_WEB_ROOT=disable`), web login
  off, per-visitor limits, JSON logs, and only the sidecar (and the local Docker gateway) may set `X-Forwarded-For`.

## Signing in on the phone
Pocket ID's passkeys are tied to the tailnet hostname, so the public surface uses a one-time link instead:
`/login` → "Send me a sign-in link" pushes a notification to the ntfy topic (which only the phone's ntfy login can read).
Tapping it opens a confirm page; pressing **Sign in** creates a normal cove session (`__Host-` cookie, Secure, HttpOnly,
SameSite=Lax, 7-day idle and 30-day absolute limits). The link is HMAC-signed with a key derived from `desk_action_key`
(button tokens and sign-in links can't stand in for each other), names the user and workspace, expires after 10 minutes
and works once (nonce in `desk.action_tokens_used`, op `login`). Opening it does nothing by itself, so link previews
can't use it up. Sending is limited to 4 links per 10 minutes for everyone together; each request and failure is
recorded in the security event log. Only the user named in `COVE_PUBLIC_LOGIN_USER` can sign in this way.

## Limits
- `X-Forwarded-For` is only trusted from the real proxy: `desk-public` trusts `172.31.77.10` (the sidecar); `web`
  trusts `COVE_WEB_TRUSTED_PROXIES` (set it to the Docker gateway that `tailscale serve` connects through; the default
  `127.0.0.1` trusts nobody on Docker). The rate limiter keys on that address.
- `/act/` is limited to 20 POSTs per minute per client and 60 per minute for everyone together.
- The limiter drops the least recently seen clients when it holds 50,000 keys (never everyone at once).
- Used button nonces older than 2 days are pruned daily by the notifier.

## Settings (git-ignored `docker-compose.override.yml` or `.env`)
| setting | service | value |
|---|---|---|
| `COVE_PUBLIC_BASE_URL` | desk-public | `https://<public host>` (empty turns phone sign-in off) |
| `COVE_PUBLIC_LOGIN_USER` | desk-public | the cove username allowed to sign in by phone link |
| `COVE_ACT_URL` | notifier | `https://<public host>` (origin of notification buttons) |
| `COVE_DESK_URL` | notifier | `https://<public host>/desk/today` (opened on tap) |
| `NTFY_BASE_URL` / `COVE_NTFY_PUBLIC_URL` | ntfy | `https://<public host>:8443` |
| `NTFY_PROXY_TRUSTED_HOSTS` / `COVE_NTFY_TRUSTED_PROXIES` | ntfy | `172.31.77.10,<docker gateway>` |
| `FORWARDED_ALLOW_IPS` / `COVE_WEB_TRUSTED_PROXIES` | web | the Docker gateway used by `tailscale serve` |
| `COVE_PUBLIC_TS_HOSTNAME` | push-ts | tailnet name of the sidecar (default `cove-desk`) |

## Joining the sidecar to the tailnet (once)
Either put a Tailscale auth key in `secrets/push_ts_authkey.txt` (mode 600) and `docker compose up -d push-ts`, or
start it without one and open the login URL from `docker compose logs push-ts`. Funnel must be allowed for the node
in the tailnet policy (`nodeAttrs` with `funnel`; the default policy allows it for members). Optionally disable key
expiry for the node in the admin console so it never needs signing in again. State lives in the `push_ts_state` volume.

## Changing the ntfy server URL
The iOS instant-push hash depends on the ntfy base URL, so after changing it the phone must add the server again:
ntfy app → Settings → Users: add the new server URL with user `phone`; then + → topic name, "Use another server" →
the new URL. Remove the old subscription.

## Rollback
`docker compose stop push-ts desk-public` (public access is gone at once), delete `docker-compose.override.yml` (or
unset the settings above), then `docker compose up -d web notifier ntfy`. The tailnet endpoints keep working
throughout. To remove the node, delete it in the Tailscale admin console and `docker volume rm cove_push_ts_state`.
