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
   Blueprint at the repo root), and only once every CI check on the commit
   has passed (`autoDeployTrigger: checksPass`). A service created by hand
   does not read the Blueprint: set Settings → Build & Deploy → Auto-Deploy
   to "After CI Checks Pass" there.
   The half-hourly site monitor reports on the newest `main` commit too, so
   a failing monitor run (the site is down, or the live release has no
   `/api/status` yet) can hold a good release back. If `release gate` is
   green, deploy it by hand: Manual Deploy → Deploy latest commit.
2. Aiven: create a free PostgreSQL service (PG 16) and copy the service
   URI. It looks like
   `postgres://avnadmin:…@pg-…aivencloud.com:…/defaultdb?sslmode=require`
   (Aiven's console may show `ssl-mode=` instead; both work).
   Download the [Aiven project CA](https://aiven.io/docs/platform/concepts/tls-ssl-certificates)
   and set `PGSSLROOTCERT` to its absolute path in the shell running the
   preparation script. Before deploying, upload the certificate as a
   [Render secret file](https://render.com/docs/configure-environment-variables)
   named `aiven-ca.pem`. Confirm the runtime can read
   `/etc/secrets/aiven-ca.pem` and that `PGSSLROOTCERT` points there.
   Repeat this for any separate workers or migration jobs.

3. Prepare the database (migrations + demo seed + a LISTEN/NOTIFY
   round-trip proof: the SSE backbone, verified before anything else):

   ```bash
   uv run --project services/api python scripts/prepare-remote-db.py
   ```

   Paste the Aiven URI unchanged at the hidden prompt (or export
   `DATABASE_URL` first; the script refuses a URI passed as an argument,
   because argv shows up in `ps` and shell history). It accepts
   `postgres://` and `postgresql://`, `ssl-mode=` and `sslmode=`, and adds
   `ssl=require` when the URI has no SSL parameter.
4. Render: New → Blueprint → pick the repo; set `DATABASE_URL` as the one
   secret (the rest of the env comes from `render.yaml`:
   `SETTLEMENT_MODE=inline`, `COOKIE_SECURE=true`,
   `TRUST_PROXY_HEADERS=true`, `REDIS_URL=""`, `CORS_ORIGINS` pinned to the
   service URL, `EXPOSE_API_DOCS=false`; change `CORS_ORIGINS` if your
   service URL differs). Paste the Aiven URI
   unchanged: the app normalizes the scheme and the `sslmode` parameter.
   For Aiven hostnames, the app enforces `verify-full` for both the ORM and
   notification listener. If verification fails, check the hostname and CA
   before deploying. See the [deployment validation record](phase-5-validation.md).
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

Database upgrades on later deploys follow
[database-operations.md](database-operations.md): check, back up and
verify the backup restores, then migrate in the order that runbook gives.
`m0010` is safe to apply while the current release runs; `m0011` changes the
session table the code reads, so it is applied the moment the matching
release goes live, and rolling the application back across it means
downgrading first (everyone signs in again). `m0010` renames duplicate
display names; downgrading does not restore them, only the backup does.
Do not re-run step 3 against a live database that serves an older release:
it migrates straight to head.
Releases from Phase 7 on cancel markets left unresolved 7 days past close,
with refunds, within a minute of starting. Settle sample markets you want
resolved first; see [market-lifecycle.md](market-lifecycle.md).
The demo seed is idempotent and skips an existing demo world.
Check that any existing house account belongs to the system before seeding.
Resolve ownership conflicts manually. The seed refuses to adopt a regular account.

Keep Uvicorn's `--no-proxy-headers` flag on every entrypoint. With proxy trust
disabled, requests through Next share its loopback rate limit. Enable
`TRUST_PROXY_HEADERS` only behind a controlled edge that sets or appends the
client address. Verify `TRUSTED_PROXY_HOPS` against the deployed chain, counting
from the right. The API accepts that chain only from its loopback proxy.

The Render profile does not run the Kafka relay, so unpublished outbox
events accumulate by default. The API logs the table's size at startup and
hourly; look for `meridian.outbox` in the Render logs
([performance.md](performance.md#outbox-growth-on-render)). If this deployment
will never need those events for a future relay or replay, an operator may
set `OUTBOX_UNPUBLISHED_RETENTION_DAYS` to a positive number in Render to
delete unpublished events older than that many days. This deletion is
permanent; leave the setting at its default of `0` to retain them.
Neither purge touches lifecycle events (`MarketCreated`, `MarketClosed`,
`MarketResolved`, `MarketCancelled`): the chart markers and move explanations read them back,
and there are at most three per market.

For an application rollback, redeploy the previous image and repeat the
health and streaming checks. Migration `m0009` appends balanced system
subsidies for historically settled markets with escrow deficits. Those
journal entries are retained on an application rollback.

## Monitoring

[`monitor.yml`](../.github/workflows/monitor.yml) checks the live site from
GitHub every half hour, and GitHub emails the repository owner when a run
fails. It needs no account or secret.

| check | fails when |
|---|---|
| `/api/health` | the site, the API or the database doesn't answer |
| `/api/status` → `ledger` | a transaction doesn't balance, or a balance differs from the ledger |
| `/api/status` → `marketClosing` | a market is 15 minutes late to close or to be refunded |
| `/api/status` → `errors` | the API crashed on a request in the last hour |
| reports (daily) | a reported market is waiting for a decision |

`/api/status` answers 503 when a check fails, so any other uptime monitor can
watch it too. `python -m app.admin errors` lists what crashed; the traceback
is in the Render log. Errors inside the visitor's browser are not collected.
GitHub can start runs late, and it pauses schedules after 60 days without a
commit. Between runs the free host still goes to sleep.

## Verify the image locally (any Docker host, macOS or Linux)

The same checks the live verification asks for, against compose Postgres.
The container reaches the host-published Postgres port through
`host.docker.internal`; `--add-host …:host-gateway` makes that name resolve
on Linux (Docker Desktop provides it already, and the flag is harmless
there).

```sh
docker compose up -d --wait db
docker build -t meridian-single .
# exported, then passed by name (`-e DATABASE_URL`): a value written into
# the docker command line is visible in `ps` and shell history
export DATABASE_URL="postgresql+asyncpg://meridian:meridian@host.docker.internal:5434/meridian"
# the entrypoint deliberately runs no migrations, so apply them explicitly
# before first boot (env flags go BEFORE the image name)
docker run --rm --add-host=host.docker.internal:host-gateway \
  --entrypoint sh -e DATABASE_URL \
  meridian-single -c "cd /srv/api && .venv/bin/alembic upgrade head"
docker run -d --name meridian-verify --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:8400:3000 \
  -e DATABASE_URL -e SETTLEMENT_MODE=inline -e REDIS_URL="" \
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

## Turning on hosted AI

AI briefs and "Explain this range" are off in this profile, and they cost
nothing while `LLM_BASE_URL` is unset. Before setting it, decide a budget:

1. Set a hard spending cap in the provider's own dashboard. The app's limits
   count calls, not money.
2. Pick `INTEL_GLOBAL_PER_DAY` (default 200) so that the worst day fits the
   budget. One generation is one model call, or two when the first answer
   comes back empty or the provider rejects JSON mode; each is limited to
   1,400 output tokens.
3. Apply migration `m0014`, then set `LLM_BASE_URL`, `LLM_API_KEY` and
   `LLM_MODEL` as Render secrets.
4. With the same settings in your shell, run `python -m app.admin intel-check`.
   It makes one short model call.

To turn it off again, clear `LLM_BASE_URL`. Trading never depends on it.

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
