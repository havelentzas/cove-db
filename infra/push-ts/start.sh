#!/bin/sh
# push-ts entrypoint (docs/public.md). Joins the tailnet once, then runs containerboot, which applies serve.json (Funnel).
# - With an auth key in /run/secrets/push_ts_authkey: containerboot uses it.
# - Without one, while the node isn't signed in yet: waits, with no time limit, for the login URL printed in the logs
#   to be opened (containerboot alone gives up after a minute and the URL changes on every restart).
set -eu
if [ -s /run/secrets/push_ts_authkey ]; then
  TS_AUTHKEY="$(cat /run/secrets/push_ts_authkey)"
  export TS_AUTHKEY
else
  sock=/tmp/login.sock
  tailscaled --tun=userspace-networking --statedir="$TS_STATE_DIR" --socket="$sock" >/tmp/login.log 2>&1 &
  pid=$!
  until tailscale --socket="$sock" status --json >/tmp/status.json 2>/dev/null || grep -q BackendState /tmp/status.json; do sleep 1; done
  if ! grep -q '"BackendState": "Running"' /tmp/status.json; then
    echo "push-ts: not signed in yet; open the login URL below (it stays valid until used)"
    until tailscale --socket="$sock" up --hostname="$TS_HOSTNAME" --accept-dns=false --timeout=0s; do sleep 2; done
  fi
  kill "$pid"
  wait "$pid" || true
fi
exec /usr/local/bin/containerboot
