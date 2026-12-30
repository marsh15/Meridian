# Database operations

How Meridian's Postgres is checked, backed up, migrated, trimmed and
recovered. Commands run from the repo root. Tooling:
[`scripts/db-ops.py`](../scripts/db-ops.py) (checks, backups, restore
verification) and Alembic (migrations). The deployment itself is described in
[deploy.md](deploy.md).

## Handling the connection string

The URI carries the database password. Never put it in a command line:
argv shows up in `ps` and in shell history. Read it into the environment
without echoing it:

```sh
read -rs DATABASE_URL && export DATABASE_URL   # paste the Aiven URI, then Enter
export PGSSLROOTCERT=/absolute/path/to/aiven-ca.pem
```

`backup` and `verify-restore` need `pg_dump` and `pg_restore` of the
**server's own major version**, in a current minor release
(`brew install postgresql@16`). A newer `pg_dump` writes settings that the older server
can't restore, so `db-ops.py` refuses any other version. It looks in PATH and
the usual Homebrew and Debian folders; `PG_BIN` points it elsewhere. `check`
prints `serverVersion` if you don't know it.

Aiven hostnames always connect with `verify-full` (certificate and hostname
checked) in the app, in Alembic and in `db-ops.py`; without `PGSSLROOTCERT`
they refuse to connect. `unset DATABASE_URL` when you are done.

## Read-only health check

```sh
uv run --project services/api python scripts/db-ops.py check
```

Runs in one `READ ONLY, REPEATABLE READ` transaction and prints aggregates
only (no emails, names or tokens):

| field | meaning |
|---|---|
| `revision`, `pendingMigrations` | applied Alembic revision and what head would add |
| `missingIndexes` | indexes an applied revision should have created but did not |
| `duplicateNameGroups`, `accountsM0010WouldRename` | case-insensitive display-name clashes; before `m0010` this is how many accounts the migration will rename |
| `rowsM0016WouldReject` | rows that break a rule of `m0016`, per constraint; the migration would stop at them, so fix them first |
| `houseAccounts`, `reservedEmailNotHouse` | the seed refuses to run if a regular account owns a reserved demo email |
| `sessionColumn` | `token` before `m0011`, `token_hash` after |
| `tls` | whether this connection is encrypted |
| `ledger` | the app's own reconciliation: every transaction balanced and every balance equal to its ledger account |
| `rowCounts` | per table |

With `REFERENCE_DATABASE_URL` set to a local database freshly migrated to the
same revision, it also diffs every index and constraint definition
(`schemaDiff`: `missing` / `unexpected` must both be empty). The exit status
is non-zero when an index is missing, the ledger does not reconcile, a
reserved email is owned by a regular account, a row would stop `m0016`, or the
schema differs.

## Backups

```sh
uv run --project services/api python scripts/db-ops.py backup
```

- One exported snapshot (`pg_export_snapshot`) is shared by `pg_dump` and the
  row counts, so the manifest describes exactly what is in the file even while
  the site keeps taking trades.
- `pg_dump --format=custom --schema=public --no-owner --no-privileges`.
  Session rows are left out (`--exclude-table-data=public.sessions`): they are
  credentials, and a restored database simply signs everyone out.
- Output: `backups/meridian-<UTC stamp>.dump` plus a `.json` manifest
  (revision, per-table counts, SHA-256 of the dump, schema fingerprint). The
  directory is `0700`, the files `0600`, and `backups/` is git-ignored.
- The dump still contains emails and password hashes. Keep it on an encrypted
  disk, never in a shared drive or chat, and delete old dumps once a newer one
  has been verified.

Take one before every migration and before any manual data fix. Aiven's
[backup policy](https://aiven.io/docs/products/postgresql/concepts/pg-backups)
lists 2 days of retention on the smallest paid plan and doesn't name the free
one: look under Backups in the Aiven console, and don't count on it. Those are restored through Aiven, not with this tool.

### Verifying a backup restores

A backup is only trusted after it has been restored:

```sh
export RESTORE_DATABASE_URL=postgresql://meridian:meridian@127.0.0.1:5434/meridian_restore_check
uv run --project services/api python scripts/db-ops.py verify-restore backups/meridian-<stamp>.dump
```

The target must be a `localhost` database whose name starts with
`meridian_restore`; it is dropped and recreated. The one above is the
development server of `docker-compose.yml`, with its public password. Its
major version must be the live server's. If `pg_restore` reports an
`unrecognized parameter`, the local server is an older minor release: update
it (`docker compose pull db`, then `make db`). The command checks the
dump's SHA-256 against the manifest, restores with `pg_restore
--exit-on-error`, then requires the same revision, identical row counts
(sessions: zero), an identical schema fingerprint and a balanced ledger.
Drop the scratch database afterwards. The result is noted in the manifest, and

```sh
uv run --project services/api python scripts/db-ops.py backups
```

lists every backup with its age and state, and fails unless one from the last
7 days is intact and has been restored successfully.

## Retention

Business records (users, markets, trades, positions, price history, ledger,
candles, stats) are never deleted. Everything else that only grows has a
policy, enforced by one hourly loop inside the API process
([`app/retention.py`](../services/api/app/retention.py)), so it works on
Render where no worker runs. Deletes are batched (`RETENTION_BATCH`, default
1,000 rows per statement, `FOR UPDATE SKIP LOCKED`) and cut off by the
database clock. Migration `m0012` indexes each purge's predicate.

| table | kept for | setting (default) | why that is safe |
|---|---|---|---|
| `sessions` | until `expires_at` (30 days after sign-in) | `SESSION_MAX_AGE` | an expired session is rejected anyway |
| `intel_artifacts` | 30 days | `INTEL_ARTIFACT_RETENTION_DAYS` (30) | only rows younger than `INTEL_CACHE_HOURS` (12 h) are ever read; the purge never cuts into that window |
| `intel_usage` | 2 days | fixed | AI limits look back one day at most |
| `idempotency_keys` | 7 days | `IDEMPOTENCY_RETENTION_HOURS` (168, minimum 24) | the web client reuses the key of an unanswered order for ten minutes at most; a key older than the window is treated as a new order |
| `app_errors` | 30 days | fixed | only the last hour raises an alarm; the rest is history for `app.admin errors` |
| `outbox_events` (published) | 7 days | `OUTBOX_RETENTION_DAYS` | the relay is done with them; lifecycle events are kept forever ([deploy.md](deploy.md)) |
| `outbox_events` (never published) | kept | `OUTBOX_UNPUBLISHED_RETENTION_DAYS` (0 = off) | deletion is permanent; enable only if no relay will ever need them. The API logs the table's size hourly ([performance.md](performance.md#outbox-growth-on-render)) |

A failure in one policy is logged (`meridian.retention`) and the others still
run. API clients that send their own `Idempotency-Key` must not retry an order
after the idempotency window.

## Rolling out migrations to production

`m0015` corrects data, not structure. Until roadmap phase 10, selling part
of a position reset the cost of the remaining shares to zero, which
overstated P&L and would have made a cancelled market refund nothing. The
migration replays each affected position's trades and stores the right cost.
Apply it **before** the new release starts: the lifecycle sweep can cancel
an overdue market within a minute, and refunds are paid from that number.
Refunds already paid are not changed.

`m0016` adds database checks: market status and outcome must agree, and cash,
shares and cost can't be negative. It holds no lock while it reads the
tables. If a stored row already breaks a rule, the migration stops and names
the constraint; fix that row and run it again. Older code runs
unchanged against it. Apply it after `m0015`, which repairs costs.

`m0017` adds reports, hidden markets and the error log. Older code ignores
it, but the new release can't list markets without it.

`m0018` stores each market's volume and number of traders, kept by a trigger
on `trades`. It holds a lock on `markets` while it adds up existing trades
(0.15 s for 200,000). Applied on its own, it gives up after 5 s if an order is
in the way: run it again. Older code keeps working against it, apart from one failed request per
process: its cached plan for `SELECT m.*` has to be prepared again, as after any
new column on `markets`. After deleting, editing or bulk
loading trades by hand, correct the totals:

```sql
BEGIN;
LOCK TABLE markets IN EXCLUSIVE MODE; -- orders wait, pages still load
UPDATE markets m SET traded_cents = COALESCE(t.cents, 0), trader_count = COALESCE(t.traders, 0)
FROM markets x LEFT JOIN (SELECT market_id, SUM(amount_cents) AS cents,
  COUNT(DISTINCT user_id) AS traders FROM trades GROUP BY 1) t ON t.market_id = x.id
WHERE x.id = m.id;
COMMIT;
```

The lock comes first: without it, an order finishing during the update would
have its trade counted by the trigger and then overwritten.

Live is expected to be at `m0009`. Confirm with `check` first. The pending
revisions differ in what they demand of the running code:

| revision | change | compatible with the code already live? |
|---|---|---|
| `m0010` | unique `lower(display_name)`; renames clashes to `name 2`, `name 3`… (oldest account keeps its name) | yes: that code already expects it |
| `m0011` | renames `sessions.token` → `token_hash` and hashes existing tokens in place, so current cookies stay valid | **no**: old code reads `token`, new code reads `token_hash` |
| `m0012` | retention indexes only | yes |
| `m0013`–`m0017` | read indexes, AI usage, cost repair, state checks, moderation | yes |
| `m0018` | stored market totals | yes |

Order:

1. **Prerequisites for the new release** (Phase 5): the Aiven CA is uploaded as
   the Render secret file `aiven-ca.pem` and `PGSSLROOTCERT` is set. Without
   it the new release cannot reach the database, fails its health check, and
   Render keeps the old one running.
2. **Check and back up:** `check`, then `backup`, then `verify-restore`. Keep
   the `check` output for comparison.
3. **`m0010` ahead of the release** (safe with the live code):
   ```sh
   (cd services/api && uv run alembic upgrade m0010)
   uv run --project services/api python scripts/db-ops.py check   # duplicateNameGroups: 0
   uv run --project services/api python scripts/db-ops.py profiles https://<app>.onrender.com
   ```
   `profiles` fetches every leaderboard trader's public profile (read-only
   HTTP) and fails if any does not resolve.
4. **Release, then migrate while it waits.** First check in Render that
   `DB_POOL_SIZE=5` and `DB_MAX_OVERFLOW=2` are set: a service that isn't
   managed by the Blueprint doesn't read them from `render.yaml`. This first
   time they don't bind the release being replaced: it always allows itself 15
   connections and one for live prices, so with the new one's 8 the two could
   ask for more than Aiven's 20. Pick a quiet hour, or restart the old service
   just before merging so that it holds few.

   Merge, and watch the deploy. The release being replaced has no
   `/api/status`, so the half-hourly monitor fails on `main` until the new one
   is live, and Render may wait for it. If `release gate` is green and no
   deploy starts, use Manual Deploy → Deploy latest commit. The new container starts, logs `waiting for migrations`
   and doesn't serve, so Render keeps the old release running. Now run
   ```sh
   (cd services/api && uv run alembic upgrade m0017 && uv run alembic upgrade head)
   ```
   Two steps, so that `m0018` starts without a lock from the ones before it and
   its 5 s limit applies.
   Within seconds the new release sees the schema, starts serving and takes
   over. Only then does its lifecycle sweep run, so `m0015` is always in place
   before a refund is paid. In between, for about a minute, signed-in requests
   to the old release fail (it looks for `sessions.token`); anonymous pages
   keep working. If a migration fails, the new release keeps waiting, but the
   ones before it are applied: past `m0011` nobody can sign in to the old
   release until you fix the cause and run it again. That is why step 2 must
   show an empty `rowsM0016WouldReject`. Render gives up on a deploy that isn't healthy after 15 minutes;
   then start it again with Manual Deploy.
5. **Verify:** `check` (revision is head, nothing pending or missing, ledger
   balanced), `profiles`, and the site from the outside, reading only and then
   with two test accounts:
   ```sh
   uv run --project services/api python scripts/verify-live.py https://<app>.onrender.com
   uv run --project services/api python scripts/verify-live.py https://<app>.onrender.com --trade
   ```
   It prints how to remove the test accounts' names and their market. By hand:
   a browser that was signed in before the release still is.

The whole sequence, with a rollback and a second release, was rehearsed on
2026-12-23 against a local copy of the old release at `m0009`: sessions,
balances and trades survived, a wiped cost was repaired, `fed-cut-nov-2026`
was refunded, and the old release worked again after the downgrade.

## Recovery and rollback

**Application only, schema unchanged** (for example a bad frontend change):
redeploy the previous release in Render (Deploys → previous deploy →
Rollback, or revert the commit), then repeat the health and streaming checks.

**Application across `m0011`:** the previous release cannot run on
`token_hash`. Roll the database back first, then the code:

The site answers 503 or fails from the downgrade until the old release runs.

1. `backup`, then `verify-restore`. The downgrade drops the tables and columns
   added since: market reports, which markets are hidden, the error log, AI
   usage counts, and the checks from `m0016`.
2. The previous release doesn't know about hidden markets and would show them
   again. Blank them first, with `psql` and the connection in `PG*` variables
   (never the URI as an argument); the backup keeps the original text:
   ```sql
   UPDATE markets SET question = 'This market was removed', description = '',
          resolution_rules = '' WHERE hidden_at IS NOT NULL;
   ```
3. ```sh
   (cd services/api && uv run alembic downgrade m0010)
   ```
4. Roll the release back in Render.

The previous release also lets a creator resolve a market that was already
cancelled. The books stay balanced, but the market then shows a result.

Downgrading `m0011` also deletes every session (a hash cannot be turned back
into a token): everyone signs in again. Users, trades, balances and the ledger
are not touched.

**`m0010`:** `downgrade m0009` only drops the unique index; renamed accounts
keep their new names. Restoring the original names requires the pre-migration
backup (below) or a targeted update from it.

**Data loss or corruption:** stop writes first (suspend the Render service),
then either restore Aiven's own backup through the Aiven console (fork or
point-in-time restore, if your plan offers it), or restore a `db-ops.py` dump:

1. `verify-restore` the chosen dump locally.
2. Create a fresh database (or Aiven service) and restore into it with the
   same command `verify-restore` uses:
   `pg_restore --no-owner --no-privileges --exit-on-error --clean --if-exists --dbname=<db> <dump>`,
   with the connection in `PG*` variables and a passfile, as `db-ops.py` sets them.
3. Point `DATABASE_URL` in Render at it, deploy the release that matches the
   dump's `revision` (or migrate forward to the release's revision), resume.
4. Everyone signs in again (sessions are not in the dump). Trades after the
   dump's timestamp are lost; the manifest's `createdAt` says from when.

Run `check` against the recovered database before reopening it.
