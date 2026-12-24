# Meridian

[![CI](https://github.com/marsh15/Meridian/actions/workflows/ci.yml/badge.svg)](https://github.com/marsh15/Meridian/actions/workflows/ci.yml)

A prediction-market exchange: yes/no markets priced by an LMSR automated
market maker, instant fills, live prices over SSE, play money.

![Meridian demo](docs/demo.gif)

<sub>26-second demo. [Download the full-quality video with sound](https://github.com/marsh15/Meridian/raw/main/docs/demo.mp4).</sub>

| A market | Your portfolio |
|---|---|
| ![A market page: price chart, order form and your position](docs/screenshots/market.jpg) | ![Portfolio: net worth, profit and open positions](docs/screenshots/portfolio.jpg) |

## Live demo

The hosted demo at **https://meridian-8j09.onrender.com** runs on Render
(web) and Aiven (Postgres). It is healthy again: it was re-verified on
2026-12-12 after the database was repaired and migration `m0009` applied.
Sign up with an email and password to trade. Balances are play money,
orders fill instantly against the LMSR market maker, and the double-entry
ledger reconciles every fill ([deploy profile](docs/deploy.md)).

Free-tier caveats: after ~15 min idle the service sleeps, so the first
load pays a ~50 s cold start (a scheduled workflow checks the site every
half hour, see [monitoring](docs/deploy.md#monitoring), but doesn't keep it
awake), and
this profile scales the architecture down: settlement runs inline
with Redis, Kafka, and Temporal off. Rate limits fall back to per-process
counters when Redis is unavailable. The full stack runs locally with `make dev` below.

## Architecture

![System architecture](docs/architecture.svg)

The full local topology ([Excalidraw source](docs/architecture.excalidraw),
editable at [excalidraw.com](https://excalidraw.com)). One trade crosses
the whole diagram: the browser posts an order through the Next.js
rewrite, the API fills it against the LMSR market maker in a single
locked transaction, and that transaction writes the ledger legs, the
outbox row, and the tick notification together. Redis fans the tick out
to every open tab; the relay drains the outbox into Kafka, where three
consumer groups build the read models. Temporal owns the market
lifecycle (close, resolve, settle) as durable workflows, and every
process pushes telemetry to one collector. The deployed free tier runs
the same code minus Kafka, Temporal, and Redis.

## Stack

| Layer | Choice |
|---|---|
| Web | Next.js 15 (App Router) · TypeScript · TanStack Query · Zod · Lightweight Charts · Motion · bespoke CSS design system |
| Contracts | `packages/contracts`: shared Zod schemas for every API shape, consumed as a pnpm workspace package |
| API | Python · FastAPI · Pydantic v2 · SQLAlchemy 2.0 async (asyncpg) · Alembic · uv |
| Data | PostgreSQL 16: BIGINT cents + NUMERIC(24,10) shares + double-entry ledger ([ADR 0007](docs/adr/0007-double-entry-ledger.md)) |
| Workflows | Temporal (single node, own Postgres) for the durable market lifecycle: close timers, settlement, payout ([ADR 0008](docs/adr/0008-temporal-lifecycle.md)) |
| Realtime | SSE + Postgres LISTEN/NOTIFY, fanned out through Redis pub/sub ([ADR 0009](docs/adr/0009-redis-layer.md)) |
| Events | Transactional outbox → Kafka relay → candles · volume · analytics consumers ([failure model](docs/failure-model.md)) |
| Cache/limits | Redis: hot-market cache, fixed-window rate limits, SSE fan-out; rate limits fall back to per-process counters |
| Intelligence | Market briefs + move explanations: keyless retrieval (news RSS, Wikipedia) → lexical rerank → any OpenAI-compatible LLM (Ollama locally) → cited, validated structure ([ADR 0010](docs/adr/0010-intelligence-layer.md)) |
| Observability | OTel → collector → Prometheus · Tempo · Grafana (order-pipeline dashboard) + k6 load profile |
| Tests | pytest (API) · Vitest (AMM mirror vs Python fixtures) · Playwright (creator and trader signup → trade → resolve; CI and local) |

New to the code? Start with the [engineering walkthrough](docs/walkthrough.md).
Decisions are recorded in [docs/adr/](docs/adr/); the phased target
architecture (Kafka, Temporal, ledger, charts, AI layer) is in
[docs/ROADMAP.md](docs/ROADMAP.md).

## Run it

Install Docker with Compose, Node.js 22, pnpm 12.8.1, and uv with Python
3.13 before starting the local stack.

```bash
make dev
```

One command from cold start: Postgres, Kafka, Redis, Temporal, and the
observability pipeline on compose, Alembic migrations, the idempotent demo
seed, the API on `:8393`, the web app on **http://localhost:3001** (3000 was
taken on this machine), and the Temporal lifecycle worker. First run
installs workspace dependencies automatically (pnpm); Ctrl-C (or either
process dying) stops everything. `make help` lists the pieces (`db`, `api`,
`web`, `worker`, `migrate`, `seed`, `events`, `load`, `down`) for running
them alone. Dashboards come up with the stack: **Grafana** at
http://localhost:3002 (order pipeline: latency percentiles, cache hit
ratio, outbox + consumer lag) and Prometheus at http://localhost:9091;
traces are in Grafana's Explore → Tempo. The Temporal UI is opt-in:
`docker compose --profile ui up` → http://localhost:8081.

```bash
make test        # API: math, money, concurrency, idempotency, lifecycle, pagination, relay, consumers, ledger, workflows, intel
make typecheck   # web: tsc --noEmit
make test-unit   # web: Vitest, lib/amm.ts mirror against Python-engine fixtures
pnpm --filter meridian-web exec playwright install chromium
make test-e2e    # web: Playwright in Chromium (trading and settlement, AI failure states, every screen at four widths, lost connections); boots the stack on a production build
pnpm --filter meridian-web test:e2e:all   # the same in Firefox and WebKit too, against a running stack (playwright install firefox webkit)
pnpm --filter meridian-web build
```

The API test suite drops and recreates `meridian_test` on the configured
local PostgreSQL server. Use a disposable local instance and do not keep
needed data in that database.

To switch the intelligence layer on locally, run `ollama serve` and
`ollama pull qwen3:1.7b`, then run the API with
`LLM_BASE_URL=http://localhost:11434/v1` (any OpenAI-compatible
endpoint + key works too). Without it the AI brief and "Explain this
range" panels are hidden (the web app asks `GET /api/intel/status`), and
the chart's event-timeline markers work regardless.
For a local model that needs more than the default 60 seconds to answer,
set `LLM_TIMEOUT_S` to a value that fits the machine (240 at most).
`uv run python -m app.admin intel-check` (in `services/api`) tests the news,
Wikipedia and model connections.

The event backbone runs alongside: `make db` brings up Postgres + Kafka
(single-node KRaft), `make events` runs the outbox→Kafka relay and the
three consumers (candles, volume, analytics) together. The full delivery
contract (dual-write avoidance, at-least-once, effectively-once
application, DLQ policy) is [docs/failure-model.md](docs/failure-model.md).

CI (`.github/workflows/ci.yml`) runs on every push to `main` and on pull
requests: API ruff + pytest against Postgres and Kafka (including the
migrations, applied to a database with a history), web tsc + Vitest + the
production build, the Playwright specs in Chromium against the deployed
profile (`scripts/e2e-stack.sh`: Postgres only), and a Docker build of the
deploy image, booted and probed by `scripts/image-smoke.sh` (no push). A
failed run keeps its test results, screenshots, videos and traces for a week.
The `release gate` check passes only when all of these did, and Render
deploys `main` only after CI passes (`autoDeployTrigger: checksPass`).

## Performance

`load/order-path.js` (k6) drives the order path and the hot reads; run it
with `make load` against a local stack. Numbers below are from a dev
laptop with the full compose stack (Postgres, Kafka, Temporal, Redis,
collector/Prometheus/Grafana/Tempo) running alongside, so treat them as
shape, not bench.

| profile (traders + 8 readers) | order med / p95 | markets list med / p95 |
|---|---|---|
| 10 traders, Redis cache on | 86 ms / 0.86 s | 5.9 ms / 31 ms |
| 10 traders, Redis off | 557 ms / 1.79 s | 62 ms / 302 ms |
| 40 traders, Redis cache on | 430 ms / 2.78 s | 16 ms / 92 ms |

Two things the table says: the markets cache is worth ~10× on the hot read
(94% hit rate while readers hammer it, so the database's budget goes to
orders), and per-order latency under contention is queueing, not engine.
Orders on one market serialize on the market row lock by design (LMSR
correctness), and the lock→commit ("matching") percentiles on the Grafana
dashboard confirm engine time is a small slice of the p95. Zero failed
requests across runs; rate limits (30 orders/min/user) were never lifted
for these numbers.

These predate the paged market list. Query costs at 1,000 markets and
150,000 trades, tested limits and hosting constraints are in
[docs/performance.md](docs/performance.md).

## Layout

```
apps/web/          Next.js client (components ported from v0.2, design CSS kept verbatim)
packages/contracts Shared Zod API schemas (workspace package)
services/api/      FastAPI service (app/, alembic/, tests/) + relay/ + consumers/ + worker/
docker/            compose config: collector, Prometheus, Tempo, Grafana provisioning + dashboard
deploy/            single-machine container entrypoint (see Dockerfile / render.yaml / docs/deploy.md)
load/              k6 order-path profile
docs/              ADRs + ROADMAP + deploy guide + failure model + architecture.excalidraw
render.yaml        Render Blueprint (primary deployment profile)
Dockerfile         single-container production image (Next standalone + API)
```

## How the interesting parts work

- Fills: every order executes in one transaction holding row locks on
  market → user → position (`SELECT … FOR UPDATE`), so concurrent orders on
  one market serialize exactly; balances can never drift (tested).
- Money: integer cents for balances, NUMERIC(24,10) for shares/quantities,
  quantized at the DB boundary; one deliberate rounding point per fill.
- Live prices: the trade transaction fires `pg_notify('market_ticks', …)`,
  delivered by Postgres on commit. One bridge per process republishes ticks
  to Redis pub/sub, and SSE clients subscribe there
  ([ADR 0009](docs/adr/0009-redis-layer.md)), so Postgres connections no
  longer scale with open tabs and a second API instance's clients see
  every tick. Without Redis each process keeps one LISTEN connection and
  passes ticks to its clients in memory.
- Events: the same transaction appends to `outbox_events`; the relay
  publishes those rows to Kafka keyed by market_id (per-market total
  order), and consumer groups build candles, live volume, and analytics
  facts with effectively-once application. The whole failure model is
  [docs/failure-model.md](docs/failure-model.md).
- Idempotent orders: clients send an `Idempotency-Key` header; the
  `(user, key)` row is written in the trade's own transaction with a hash of
  the request and the exact response body, so a replayed or racing duplicate
  returns the original fill instead of trading again, including a retry
  that lands after the market closed (tested).
- Creators and trading: the account that opens a market resolves it, so it
  cannot also trade it (the API rejects the order and the market page shows
  "You created this market, so you can't trade it";
  [ADR 0002](docs/adr/0002-creator-resolves-markets.md) amendment).
- Market lifecycle: durable execution on Temporal
  ([ADR 0008](docs/adr/0008-temporal-lifecycle.md)). A workflow timer
  closes each market at `closes_at`, the workflow waits crash-safely for
  the creator's resolution signal, and settlement (payouts, book clearing,
  events) runs as idempotent activities sharing the same transactional
  functions as the API's inline fallback.
- Ledger: every money movement posts balanced double-entry legs in its
  own transaction ([ADR 0007](docs/adr/0007-double-entry-ledger.md)). A
  deferred constraint trigger makes the database refuse an unbalanced
  journal, `users.balance_cents` is a projection proven equal by
  `GET /api/ledger/reconcile` (any signed-in trader can run the proof),
  and the leaderboard and portfolio read from the journal. Resolution
  drains a settled market's escrow to exactly zero; truncation dust and
  unsold losing-side inventory return to the system account.
- Read models: trades and price history paginate by keyset
  (`?limit&before_id`), so live inserts can't skew a page walk.
- Redis: fixed-window rate limits (auth/orders/creates/
  resets, 429 + `Retry-After`; proxy headers only trusted behind
  `TRUST_PROXY_HEADERS`), a 2-second hot cache on the markets list (purged
  by content-changing writes so a client never sees a list that predates
  its own write), and the SSE fan-out above. Redis down or unset means the
  limiter uses per-process counters, the cache misses, and the stream falls back; the API
  stays correct without it.
- Observability: every process pushes OTLP to the collector; Grafana's
  order-pipeline dashboard watches order/matching latency percentiles,
  orders/s, cache hit ratio, rate-limit rejections, SSE streams, outbox
  lag, and per-group consumer lag; FastAPI server spans land in Tempo.
- Intelligence: market briefs with real citations. News RSS + Wikipedia
  are retrieved keylessly, reranked lexically, and summarized by an
  OpenAI-compatible LLM (Ollama's qwen3 locally; `ollama serve` +
  `LLM_BASE_URL=http://localhost:11434/v1`, or any hosted API) into
  bull/bear cases, catalysts, and per-source quality. The model cites
  fetched sources by index and the server attaches the real URLs, so
  citations can't be hallucinated
  ([ADR 0010](docs/adr/0010-intelligence-layer.md)). "Explain this range"
  grounds itself in the exchange's own trades and lifecycle events for the
  window; large trades and sharp moves land as chart markers computed
  deterministically, no model required.
- Product surface: Lightweight Charts with range switcher, volume pane,
  and lifecycle markers; a portfolio terminal with live P&L off the
  global SSE stream; ⌘K command palette and keyboard trading
  (B/S/Y/N/Esc, with an off switch in the footer); searches and
  categories live in the URL; leaderboard, trader profiles, and a categories index;
  tabular prices everywhere with Motion used only where it means
  something (tweened digits on ticks/fills, the fill toast).

## Production

Deploying: [docs/deploy.md](docs/deploy.md). When something breaks: [docs/runbook.md](docs/runbook.md). The primary profile is
Render + Aiven: one Docker web service runs Next (standalone) + the API
behind the same origin, with Postgres on Aiven's free plan; `render.yaml`
is the Blueprint, and the repo also has the image and an
SSE-through-the-proxy verification recipe that works on macOS and Linux.
Everything else is env-driven
(`services/api/.env.example` documents the knobs): `DATABASE_URL` for the
real Postgres (`postgres://` DSNs, including Aiven's, are normalized
automatically), `COOKIE_SECURE=true` behind HTTPS, `CORS_ORIGINS` only if
another origin must call the API directly (the web app is same-origin),
`REDIS_URL` to switch on cache/limits/fan-out,
`KAFKA_BOOTSTRAP_SERVERS` and `TEMPORAL_ADDRESS` for the backbone and
workflow server, and `SETTLEMENT_MODE=inline` if a deployment runs without
a lifecycle worker.

## Contributing, security, license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
Meridian is released under the [MIT license](LICENSE).

## History

v0.2 was an Express + Vite SPA; ADR 0003 records the port to FastAPI +
Next.js. Password hashes are scrypt-compatible across both, so accounts
created before the migration still log in. The old `server/` and `src/`
trees were deleted once the port was verified; they live on in git
history.
