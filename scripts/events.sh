#!/usr/bin/env bash
# Event backbone: relay (outbox→Kafka) + the three consumers, together.
# Assumes infra is up (any `make db` / `make dev`); Ctrl-C or either process
# dying stops both.
set -euo pipefail
cd "$(dirname "$0")/.."

# telemetry goes to the collector only when COMPOSE_PROFILES=obs started it
otlp_endpoint=""
case ",${COMPOSE_PROFILES:-}," in *,obs,*) otlp_endpoint=http://localhost:4319 ;; esac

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

echo "==> relay   outbox → exchange.trade-events / exchange.market-events"
(cd services/api && OTLP_ENDPOINT="$otlp_endpoint" exec uv run python -m relay) &
pids+=($!)

echo "==> consumers  candles · volume · analytics  (group per read model)"
(cd services/api && OTLP_ENDPOINT="$otlp_endpoint" exec uv run python -m consumers) &
pids+=($!)

while kill -0 "${pids[@]}" >/dev/null 2>&1; do
  sleep 1
done
