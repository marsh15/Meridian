# Deploying Meridian (Render + Aiven)

The primary deployment profile runs the whole exchange as one Docker web
service on [Render](https://render.com) with Postgres on
[Aiven](https://aiven.io)'s free plan. Inside the container, Next
(standalone) serves the edge on `$PORT` and rewrites `/api/*` to uvicorn on
loopback :8393. The live demo at https://meridian-8j09.onrender.com runs
this profile. The same image also runs anywhere a container and a Postgres
are available; the local-verification recipe below proves it.

What this profile deliberately excludes: Kafka, the relay/consumers, and
Temporal. `SETTLEMENT_MODE=inline` runs settlement in-request (identical
code path to the worker, ADR 0008), and SSE uses per-client Postgres
LISTEN, which is correct for exactly one API process. Redis is optional:
with `REDIS_URL=""` rate limits use per-process counters, the markets
cache is bypassed, and streaming uses Postgres. Scale-out notes at the end.

Free-tier trade-offs: 512 MB RAM, the service sleeps after ~15 min of idle
(the first visitor pays a ~50 s cold start), and the free plan runs no
pre-deploy hooks, so migrations are applied from your machine
(`scripts/prepare-remote-db.py`), not by Render.

## One-time setup

In order:

1. GitHub: push the repo; Render deploys from it (`render.yaml` is the
   Blueprint at the repo root).
2. Aiven: create a free PostgreSQL service (PG 16) and copy the service
   URI. It looks like
   `postgres://avnadmin:…@pg-…aivencloud.com:…/defaultdb?sslmode=require`
   (Aiven's console may show `ssl-mode=` instead; both work).
3. Prepare the database (migrations + demo seed + a LISTEN/NOTIFY
   round-trip proof: the SSE backbone, verified before anything else):

   ```bash
   uv run --project services/api python scripts/prepare-remote-db.py
   ```

   Paste the Aiven URI unchanged at the hidden prompt; the script accepts
   `postgres://` and `postgresql://`, `ssl-mode=` and `sslmode=`, and adds
   `ssl=require` when the URI has no SSL parameter.
4. Render: New → Blueprint → pick the repo; set `DATABASE_URL` as the one
   secret (the rest of the env comes from `render.yaml`:
   `SETTLEMENT_MODE=inline`, `COOKIE_SECURE=true`,
   `TRUST_PROXY_HEADERS=true`, `REDIS_URL=""`). Paste the Aiven URI
   unchanged: the app normalizes the scheme and the `sslmode` parameter.
   Fallback if a connection error mentions SSL anyway: set it explicitly as
   `postgresql+asyncpg://…?ssl=require`. Deploy.
5. Verify live:

   ```bash
   curl -s https://<app>.onrender.com/api/health        # {"ok":true}
   curl -s https://<app>.onrender.com/api/markets | head -c 200
   curl -N --max-time 10 -H 'Accept-Encoding: gzip' https://<app>.onrender.com/api/markets/<slug>/stream
   # → `event: tick` + a snapshot line arrive unbuffered, uncompressed
   # (the gzip header is what a browser sends; without it the check
   # can pass while browsers see a frozen stream)
   ```
6. Render checks `/api/health` for deployment readiness (`healthCheckPath`
   in `render.yaml`). The app and the proxy are same-origin, so
   `CORS_ORIGINS` is not needed for the browser path; set it only if
   another origin must call the API directly.

Database upgrades on later deploys: back up the database first, then re-run
step 3 before deploying code that needs the migration. Migration `m0010`
renames duplicate display names to enforce case-insensitive uniqueness;
rolling back the application or migration does not restore those names.
The demo seed is idempotent and skips an existing demo world.

The Render profile does not run the Kafka relay, so unpublished outbox
events accumulate by default. Monitor database usage. If this deployment
will never need those events for a future relay or replay, an operator may
set `OUTBOX_UNPUBLISHED_RETENTION_DAYS` to a positive number in Render to
delete unpublished events older than that many days. This deletion is
permanent; leave the setting at its default of `0` to retain them.
Neither purge touches lifecycle events (`MarketCreated`, `MarketClosed`,
`MarketResolved`): the chart markers and move explanations read them back,
and there are at most three per market.

For an application rollback, redeploy the previous image and repeat the
health and streaming checks. Migration `m0009` appends balanced system
subsidies for historically settled markets with escrow deficits. Those
journal entries are retained on an application rollback.

## Uptime monitor (optional)

Nothing in the repo pings the service, so on the free plan it sleeps after
~15 min idle. To keep it warm and get outage alerts, add an external
monitor, for example [UptimeRobot](https://uptimerobot.com) (free): an HTTP(s)
monitor on `https://<app>.onrender.com/api/health` every 5 minutes.
`/api/health` goes through the Next rewrite to the API and checks the
database, so it fails when either half or the database is down.

## Verify the image locally (any Docker host, macOS or Linux)

The same checks the live verification asks for, against compose Postgres.
The container reaches the host-published Postgres port through
`host.docker.internal`; `--add-host …:host-gateway` makes that name resolve
on Linux (Docker Desktop provides it already, and the flag is harmless
there).

```sh
docker compose up -d --wait db
docker build -t meridian-single .
DB="postgresql+asyncpg://meridian:meridian@host.docker.internal:5434/meridian"
# the entrypoint deliberately runs no migrations, so apply them explicitly
# before first boot (env flags go BEFORE the image name)
docker run --rm --add-host=host.docker.internal:host-gateway \
  --entrypoint sh -e DATABASE_URL="$DB" \
  meridian-single -c "cd /srv/api && .venv/bin/alembic upgrade head"
docker run -d --name meridian-verify --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:8400:3000 \
  -e DATABASE_URL="$DB" -e SETTLEMENT_MODE=inline -e REDIS_URL="" \
  meridian-single
curl -N localhost:8400/api/health                     # {"ok":true}
curl -N -H 'Accept-Encoding: gzip' localhost:8400/api/markets/<slug>/stream  # ticks arrive unbuffered
docker rm -f meridian-verify
```

Alternative: attach the container to the compose network and use the
service name instead (`--network <project>_default`, with
`@db:5432` in the DSN, where `<project>` is the compose project name, by
default the repo directory name).

On any host, run the migration command once per deploy before starting the
container; the entrypoint never migrates.

## Why Render and not Vercel

Vercel's functions are request-scoped: an SSE stream dies with the
function's timeout, and there is no always-on process to hold Postgres
LISTEN connections. Meridian's live prices are *push*, so the deploy
target must allow long-lived connections from a resident process. A single
always-on container host (Render, Railway, a VPS) is the right shape; the
SSE responses are marked `no-transform` so intermediate proxies don't
buffer them.

## Scaling past one machine

- A second API process: set `REDIS_URL` (e.g. Upstash) and rate limits
  and the markets cache become shared, and the SSE tick fan-out moves
  from per-client Postgres LISTEN to the Redis bridge (ADR 0009) so any
  instance's clients see every tick. Keep Postgres LISTEN as the
  origin; Redis is fan-out only.
- Event backbone: bring up the compose Kafka + relay + consumers with
  `OTLP_ENDPOINT` pointed at a collector; the outbox contract is
  unchanged.
- Durable settlement: run `python -m worker` against managed Temporal
  (Temporal Cloud or self-hosted) and flip `SETTLEMENT_MODE=temporal`.
