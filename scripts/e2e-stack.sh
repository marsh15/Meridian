#!/usr/bin/env bash
# The stack the browser tests run against in CI: the deployed profile
# (inline settlement, no Redis, Kafka or Temporal) on any empty Postgres.
#   DATABASE_URL=postgresql+asyncpg://… ./scripts/e2e-stack.sh
# Ctrl-C (or either process dying) stops both.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${DATABASE_URL:?set DATABASE_URL to an empty, disposable Postgres database}"
API_PORT="${E2E_API_PORT:-8493}"
WEB_PORT="${E2E_WEB_PORT:-3101}"
export DATABASE_URL SETTLEMENT_MODE=inline REDIS_URL="" OTLP_ENDPOINT=""
# every test account signs up from one address
export AUTH_REQUESTS_PER_MINUTE=200
# baked into the build by next.config.ts, and read again at run time
export MERIDIAN_API_URL="http://127.0.0.1:$API_PORT"

pids=()
trap 'kill ${pids[@]+"${pids[@]}"} 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

(cd services/api && uv run --locked alembic upgrade head && uv run --locked python -m app.seed)
pnpm --filter meridian-web build
# profile titles cached from the last run's database, where the same ids were
# other people
rm -rf apps/web/.next/cache/fetch-cache

(cd services/api && exec uv run --locked uvicorn app.main:app --no-proxy-headers --port "$API_PORT") &
pids+=($!)
# not through pnpm, which would leave the server behind when stopped
(cd apps/web && exec node_modules/.bin/next start --hostname 127.0.0.1 --port "$WEB_PORT") &
pids+=($!)
while kill -0 "${pids[0]}" 2>/dev/null && kill -0 "${pids[1]}" 2>/dev/null; do sleep 1; done
exit 1
