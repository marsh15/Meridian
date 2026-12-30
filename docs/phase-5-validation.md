# Phase 5 deployment validation

Reviewed 2026-12-21 on the local working tree. Production verification is pending.
The Render blueprint describes intended settings. No Render or Aiven dashboard
values were available. No production requests, writes or load tests were made.

| Item | Local evidence and decision | Outstanding deployment evidence |
| --- | --- | --- |
| N1 Development binding | Both local listeners bound to 127.0.0.1. The Next development server and the local production test script explicitly use loopback. | Use the container entrypoint for public hosting. |
| N2 PostgreSQL | Aiven hostnames select verify-full for ORM, migrations, raw listeners and the preparation probe. Tests cover missing and alternate SSL parameters. | Install the project CA per [deploy.md](deploy.md). Verify the actual hostname, both client paths, and active TLS on Aiven before rollout. |
| N3 Live streams | A shared per-process cap covers global and market streams. A cancellation test confirms capacity is returned. Default 100, with 503 and Retry-After at capacity. | Check concurrent subscriptions, memory, reconnects and edge limits at expected demand. |
| N4 Request size | API POST bodies are capped at 65,536 bytes before parsing, including requests streamed without a length. Larger bodies return 413. | Confirm the edge and Next proxy enforce appropriate upstream limits. The API cap cannot bound earlier proxy buffering. |
| N5 Proxy identity | Uvicorn leaves peer interpretation to the app. Tests cover loopback, malformed and incomplete chains. The blueprint trusts one forwarding hop by default. | Confirm the rightmost trusted client address against Render routing records before relying on this hop count. |
| N6 Intelligence quota | Six requests per user and 60 total per fixed hour by default. Cache hits do not count. The aggregate check follows the user check, so a global rejection can consume a user slot. | Confirm model enablement, instance count, shared limiter and provider budget. Redis is off in the blueprint, so the aggregate counter is process-local and resets on restart. |
| N7 Redis logging | Connection failure logs contain only a fixed warning and exception class. Synthetic credentials are absent in captured logs. | Confirm whether Redis has ever been enabled. Review prior log access and handle any historical exposure separately. |
| N8 Account reset and AI | Browser POST requests require JSON. Form submissions are refused before handlers run. Keep credentialed CORS restricted to explicit trusted origins. | Verify the deployed CORS list and browser requests on the real origin. |
| N9 Sign-out | Form logout returns 415 without changing identity. The normal JSON logout works in Chromium across tabs. | Confirm deployed cookie flags and HTTPS. |
| N10 Leaderboard | Leaderboard and all-time charts share 60 reads per client IP per fixed minute. The ledger aggregation still scans historical entries. | Measure normal traffic latency and query plans at production cardinality. |
| N11 Market list | The sparkline uses the newest 64 prices per market in chronological order. Full history stays accessible through paging. The list still includes every market. | Track response size and market count. Introduce list pagination if the full catalogue no longer fits the intended workload. |
| N12 All-time chart | The read budget applies before the chart aggregation. Shorter windows use their existing lookbacks. | Measure the busiest market. The all-time query still processes its full history. |
| N13 Order retries | Preserve the existing exact replay contract. Three local order records averaged 1,141 bytes per row, excluding index overhead. No automatic deletion was introduced. | Measure table growth and free storage. Establish a supported retry window and handling for older keys before enabling any purge. |

## Verification

All 160 backend tests, 782 web unit tests and five Chromium tests passed.
Ruff and the web type check passed. The preparation script migrated and seeded
a disposable database and verified LISTEN/NOTIFY. With a temporary local
certificate and PGSSLROOTCERT, SQLAlchemy and direct asyncpg connections both
reported TLS active. A mismatched hostname failed certificate verification.

## Local measurements

The disposable PostgreSQL seed contained 14 markets, 57 trades, 28 ledger entries
and 729 prices. Five sequential local API reads per route all returned HTTP 200.
The leaderboard median was 18.76 ms for 1,409 bytes, the market list 35.76 ms for
12,105 bytes and one all-time chart 41.71 ms for 1,833 bytes. These are small
development samples taken alongside other tests. They do not predict hosted capacity.

## Read-only checks for the deployment owner

Use an authorized read-only connection with the project CA configured. Record
aggregate results without credentials, tokens, IP addresses or customer data.
The TLS query describes the current connection only. Verify the service's
certificate and hostname checks separately through its deployed configuration.

```sql
BEGIN READ ONLY;
SELECT version_num FROM alembic_version;
SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid();
SELECT relname, n_live_tup, pg_total_relation_size(relid) AS bytes
FROM pg_stat_user_tables
WHERE relname IN ('markets', 'price_history', 'ledger_entries', 'trades', 'idempotency_keys');
ROLLBACK;
```

Compare successive storage samples and the provider's available space. For final
sign-off record the deployed revision, date, observed settings and the outcome of
each outstanding check. Do not mark a row verified from blueprint defaults alone.
