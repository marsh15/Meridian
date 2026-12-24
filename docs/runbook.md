# Runbook

What to do when something is wrong with the live site. Each alert says where
to start. Commands named `app.admin` run in `services/api` as
`uv run python -m app.admin <command>`, against the database in
`DATABASE_URL` ([how to set it safely](database-operations.md#handling-the-connection-string)).

## Where an alert comes from

| you see | meaning | go to |
|---|---|---|
| GitHub email "Live site: up", step *The site answers* | visitors can't reach it | [The site is down](#the-site-is-down) |
| the same email, step *The exchange is doing its job* | the run prints `/api/status`; find the check that says `failing` | the table below |
| GitHub email "Live site: reports" | a market was reported, or pages broke for visitors | `app.admin reports`, `app.admin errors` |
| a visitor sends an `X-Request-ID` | one request | [Follow one request](#follow-one-request) |

| check in `/api/status` | fails when | what to do |
|---|---|---|
| `ledger` | a transaction doesn't balance, or a balance differs from the ledger | [The books don't balance](#the-books-dont-balance) |
| `marketClosing` | a market is 15 minutes late to close or to be refunded | [A market is stuck](#a-market-is-stuck) |
| `errors` | a request crashed or a background job failed in the last hour | `app.admin errors` names the route or job; then [follow it in the log](#follow-one-request) |
| `responses` | at least 5 requests and 2% of the last hour's were answered 5xx | the `last hour:` log line names the routes. Usually the database: check its console |
| `speed` | 95% of the last hour's requests took up to 3 s or more (50 requests at least) | the same line names the slowest routes. See [performance.md](performance.md) |
| `databaseRoom` | storage or connections are 80% used | [The database is filling up](#the-database-is-filling-up) |
| `ai` | 80% of the day's AI calls are used, or most calls this hour failed or came back unusable | [AI trouble](#ai-trouble) |

A check that depends on the last hour clears by itself an hour after the
cause is gone. `responses` and `speed` live in memory, so a restart clears
them too.

## The site is down

1. Open the site yourself and wait a minute: a sleeping free host needs that
   long to wake.
2. **Render → the service → Events.** A failed deploy leaves the old release
   running. A crash shows as a restart: the container stops as soon as either
   half of it dies, and Render starts it again. Nothing is lost by that: see
   [What a restart does](#what-a-restart-does).
3. **Render → Logs**, search `"level": "ERROR"`.
   - `database unreachable`: open the Aiven console. A free service that was
     powered off for inactivity is started again there. The site reconnects
     without a restart.
   - `certificate verify failed`: the CA file or `PGSSLROOTCERT` is wrong
     ([deploy.md](deploy.md#one-time-setup)).
   - `waiting for migrations`: the new release is up but the database is
     older. Apply the pending migrations; it starts serving by itself.
   - `column … does not exist`: code and schema don't match. Apply the
     pending migrations, or roll the release back
     ([order](database-operations.md#recovery-and-rollback)).
   - `too many clients` or `remaining connection slots`: something else uses
     the database too. `app.admin room` shows how many connections are open.
4. The last deploy caused it: Render → Deploys → previous deploy → Rollback.
   Read [Recovery and rollback](database-operations.md#recovery-and-rollback)
   first when that deploy included a migration.

## What a restart does

Restarting the service is always safe, also in the middle of trading.

- An order is one database transaction: it happened completely or not at all.
  The web app sends an unanswered order again with the same key, which can't
  fill twice.
- Everyone stays signed in; sessions are in the database.
- Markets that fell due while the site was down close within a minute.
- Open pages reconnect and refetch.
- Lost: per-process rate-limit counters and the last hour's `responses` and
  `speed` figures. AI limits survive.

`tests/test_restart.py` kills a real server during trading and cuts its
database connections, and `scripts/image-smoke.sh` crashes the deploy image
and restarts its database, on every pull request.

## The books don't balance

Stop trading first: suspend the service in Render. Every further trade makes
the cause harder to find.

1. `uv run --project services/api python scripts/db-ops.py backup`, so the
   evidence is kept.
2. `uv run --project services/api python scripts/db-ops.py check` works while
   the service is suspended. When the books don't balance its `ledger` part has:
   `unbalancedTransactions` names transactions; `projectionMismatches` names
   accounts whose balance differs from their ledger entries.
3. The ledger is the record and the balance is derived from it. The database
   refuses unbalanced transactions, so a mismatch means a balance was changed
   by something other than the app: look for a manual `UPDATE` first.
4. Correct the balance to the ledger's figure in one transaction, run `check`
   again, then resume the service.

## A market is stuck

1. `app.admin list-due` shows markets past their close; `app.admin errors`
   shows `job: close or refund market <id>` when the sweep tried and failed.
2. The log has the traceback under `meridian.lifecycle`.
3. The sweep tries again every minute, so a fixed cause clears by itself. To
   act now: `app.admin resolve <slug> yes|no`, or `app.admin cancel <slug>` to
   refund. Both are safe to repeat, and pay everyone or no one.

## The database is filling up

`app.admin room` shows storage and connections against their limits, and
`app.admin outbox` the table most likely to have grown.

- **Storage.** Without a relay the event outbox keeps every trade, about
  30 MB per 100,000. `OUTBOX_UNPUBLISHED_RETENTION_DAYS` deletes old ones,
  permanently ([deploy.md](deploy.md)). Aiven makes a full database read-only.
- **Connections.** One release holds up to `DB_POOL_SIZE + DB_MAX_OVERFLOW + 1`,
  and a deploy briefly runs two. `render.yaml` sets both to fit Aiven's 20;
  a service that isn't managed by the Blueprint needs them set by hand. More than that comes from elsewhere: an open
  `psql`, a local server pointed at production.

## AI trouble

AI is optional: trading never waits for it. `app.admin room` shows the calls
used, `app.admin intel-check` tries each provider once, and the log line
`model call:` has the tokens of each call. To switch it off, empty
`LLM_BASE_URL` in Render; the panels disappear. `INTEL_GLOBAL_PER_DAY` is the
spending limit. Set a limit at the provider as well.

## Follow one request

Every response carries `X-Request-ID`, and every log line written for that
request has the same `requestId`. Search for it in Render → Logs. Render keeps
7 days on the free plan. One line per request, `meridian.request`, has the
route, status and time taken, never the address.

## A password or key leaked

- **Database:** reset the password in the Aiven console, then update
  `DATABASE_URL` in Render.
- **AI key:** revoke it at the provider, then update `LLM_API_KEY`.
- **Sessions:** `DELETE FROM sessions;` signs everyone out. Tokens are stored
  hashed, so a copy of the database can't be used to sign in, but password
  hashes and emails are in it: tell the people affected.

## Backups

The free database plan is not known to keep restorable backups, so make your
own, weekly and before every migration:

```sh
export RESTORE_DATABASE_URL=postgresql://meridian:meridian@127.0.0.1:5434/meridian_restore_check
uv run --project services/api python scripts/db-ops.py backup
uv run --project services/api python scripts/db-ops.py verify-restore backups/<name>.dump
uv run --project services/api python scripts/db-ops.py backups   # covered or not?
```

`RESTORE_DATABASE_URL` is a scratch database on your own computer; it is
dropped and recreated. The client tools must be the server's own version
([setup](database-operations.md#handling-the-connection-string)). `backups` counts only backups of a remote database.

Restoring one is [described here](database-operations.md#recovery-and-rollback).
