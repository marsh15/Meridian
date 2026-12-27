#!/usr/bin/env bash
# One-command dev stack: Postgres + migrations + seed + FastAPI + Next.js.
# Ctrl-C (or either process dying) stops everything.
set -euo pipefail
cd "$(dirname "$0")/.."

# COMPOSE_PROFILES=obs also starts the dashboards and sends telemetry to them.
obs=false
case ",${COMPOSE_PROFILES:-}," in *,obs,*) obs=true ;; esac
otlp_endpoint=""
if $obs; then otlp_endpoint=http://localhost:4319; fi

echo "==> starting Postgres + Kafka + Redis + Temporal"
docker compose up -d --wait

echo "==> provisioning Kafka topics"
./scripts/provision-topics.sh

# bootstrap workspace deps on a fresh clone; `uv run` syncs the API itself
if [ ! -d node_modules ]; then
  echo "==> installing workspace dependencies (pnpm)"
  pnpm install
fi

echo "==> applying migrations"
(cd services/api && uv run alembic upgrade head)

echo "==> seeding demo world"
(cd services/api && uv run python -m app.seed)

pids=()
cleanup() {
  trap - EXIT INT TERM
  if [ ${#pids[@]} -gt 0 ]; then
    kill "${pids[@]}" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

echo "==> api  http://127.0.0.1:8393  (docs at /docs)"
(cd services/api && OTLP_ENDPOINT="$otlp_endpoint" exec uv run uvicorn app.main:app --reload --port 8393) &
pids+=($!)

# MERIDIAN_WEB=prod serves a production build (next build && next start)
# instead of `next dev`: no on-demand compilation, which is what made the
# Playwright run flaky on first requests. `make test-e2e` uses it.
if [ "${MERIDIAN_WEB:-dev}" = "prod" ]; then
  echo "==> building web (production)"
  (cd apps/web && pnpm build)
  echo "==> web  http://localhost:3001  (next start)"
  (cd apps/web && exec pnpm start --port 3001) &
else
  echo "==> web  http://localhost:3001"
  (cd apps/web && exec pnpm dev) &
fi
pids+=($!)

echo "==> worker  temporal lifecycle (auto-close timers, durable settlement)"
(cd services/api && exec uv run python -m worker) &
pids+=($!)

if $obs; then
  echo "==> dashboards  grafana http://localhost:3002 · prometheus http://localhost:9091"
else
  echo "==> dashboards  off (COMPOSE_PROFILES=obs make dev starts them)"
fi

# when either process dies, take the other with it
while kill -0 "${pids[@]}" >/dev/null 2>&1; do
  sleep 1
done
