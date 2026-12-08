#!/bin/sh
# Both processes, one machine — if either dies the container exits and the
# platform restarts it (never serve a half-broken app).
set -u

cd /srv/api
# Fly passes the release command as the container's arguments.
if [ "${RELEASE_COMMAND:-0}" = "1" ]; then
  exec "$@"
fi

.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8393 &
API_PID=$!
WEB_PID=""

# installed before the readiness wait: as PID 1 the shell ignores TERM
# without a handler, so a stop during the wait would hang until SIGKILL
trap 'kill $API_PID $WEB_PID 2>/dev/null; exit 0' TERM INT

# Next only binds the public port once the API is listening. The platform
# routes traffic as soon as that port opens, so starting Next first turned
# every cold start into a window of plain-text 500s (rewrite → ECONNREFUSED);
# held this way, a waking request waits instead of failing. Readiness is a
# LISTEN socket on 8393 (0x20C9, state 0A) in /proc/net/tcp — no probe
# process to spawn on a 0.1-CPU box, and no DB dependency (a DB outage still
# surfaces as /api/health's JSON 500, not a container that never starts).
while ! awk '$2 ~ /:20C9$/ && $4 == "0A" { up = 1 } END { exit !up }' /proc/net/tcp; do
  if ! kill -0 "$API_PID" 2>/dev/null; then
    echo "meridian: api exited before listening — shutting down" >&2
    exit 1
  fi
  sleep 1
done

cd /srv/web/apps/web
# platforms inject PORT (Render defaults it to 10000); same-machine loopback.
# A real export, not a command-scoped assignment — the echo below (and any
# future use) must not trip set -u on hosts that inject nothing (Fly, docker)
PORT="${PORT:-3000}"
export PORT
HOSTNAME=0.0.0.0 node server.js &
WEB_PID=$!

echo "meridian: api(pid $API_PID) on :8393, web(pid $WEB_PID) on :$PORT"

# portable wait -n: first process to exit takes the container with it
while kill -0 "$API_PID" 2>/dev/null && kill -0 "$WEB_PID" 2>/dev/null; do
  sleep 1
done
echo "meridian: a process exited — shutting down" >&2
kill "$API_PID" "$WEB_PID" 2>/dev/null
exit 1
