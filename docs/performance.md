# Performance and capacity

What was measured for Phase 8 (2026-12-22), what limits each part, and what
was not tested.

## Read costs

Dataset: 1,000 markets, 5,000 traders, 150,000 trades (50,000 of them in one
market), 310,000 ledger entries, 151,000 outbox rows; 141 MB in Postgres 17.
Same data, previous release against this one, no Redis (as on Render).

| Read | Before | After | Response size |
|---|---|---|---|
| `GET /api/markets` | 6,000 ms | 70 ms | 1,619 kB → 30 kB |
| `GET /api/leaderboard` | 1,540 ms | 70 ms | unchanged |
| Candles, `range=all`, 50,000-trade market | 480 ms | 430 ms | unchanged |
| Candles, `range=1w`, same market | 130 ms | 80 ms | unchanged |
| Market page, same market | 73 ms | 68 ms | unchanged |

These are the fastest of a few sequential requests on an 8 GB laptop that was
swapping under other work (load average above 40). **Read them as ratios, not
as latencies to expect.** The `range=all` row is the least certain: its runs
varied by several times. The query timings below are steadier, because they
exclude the HTTP and process scheduling noise.

| Query (best of 3–5 runs) | Before | After |
|---|---|---|
| Market list, volumes and sparklines | 239 ms (all 1,000) | 7 ms (page of 60) |
| Leaderboard ranking | 547 ms | 18 ms |
| Daily bars, 50,000 prices | 79 ms | 34 ms |
| "Large trade" chart markers | 459 ms (one run) | 0.05 ms |
| Lifecycle chart markers, 151,000 outbox rows | 597 ms | 0.05 ms |

What changed:

- The market list is paged (60 by default, 100 at most) by
  `(created_at, id)`. Search and category filters run on the server once
  there is more than one page. Cards no longer carry the description and
  rules, and have 32 sparkline points instead of 64.
- `GET /api/categories` answers what one page can't: totals per category and
  each one's three biggest markets. It is recomputed at most every 10 s per
  process.
- The leaderboard ranks on `users.balance_cents`, which every ledger post
  updates in the same transaction, and sums trade volume only for the traders
  it returns. A test compares it with the full journal sum.
- Trader profiles page open positions (25 at a time). `GET /api/portfolio` is
  not paged: net worth and live P&L need every position, and it only ever
  reads the caller's own.
- Migration `m0013` adds the indexes.

## Writes

Orders on one market queue on its row lock by design, because each LMSR fill
depends on the previous one. Different markets don't block each other. The
order response also reads the market's volume and trader count. With the
covering index that scan made no measurable difference between a 150-trade and
a 50,000-trade market, and moving it outside the lock did not help, so it was
left alone.

## Live streams

- 100 concurrent streams (the `MAX_SSE_STREAMS` default) beside a mixed load
  of 20 traders and 4 readers: all 100 accepted, 30 ticks delivered to every
  one (3,000 total), no sequence gaps, no failed requests. The last client saw
  a tick a median 21 ms after the first, 168 ms at worst.
- An open tab uses one stream, or two on a market page. The default therefore
  serves about 50–100 simultaneous visitors per process. Past it, clients get
  503 and retry with backoff, and the page says prices are reconnecting.
- The API process was killed with a browser open on the Next front end. Next
  keeps the browser's connection open when that happens, so the page could not
  tell. The server now sends `ping` events, and the page reconnects after 40 s
  of silence and refetches. In a browser test it caught up with a price that
  changed while the API was down.
- Redis was killed and restarted under live traffic. Orders and lists kept
  working, streams reconnected through Postgres in about a second, and Redis
  was used again after it returned.

## Hosting limits (Render free + Aiven free)

These come from the configuration and the providers' plans. **The live
deployment was not load-tested.**

- One API process shares 512 MB with the Next server. The database pool is 15
  connections, plus one for live prices. The Aiven plan's own connection limit
  must stay above that.
- The service sleeps after about 15 idle minutes; the next visitor waits about
  50 s. The lifecycle sweep and retention don't run while it sleeps and catch
  up on wake.
- Rate limits are per process and reset on restart: 30 orders a minute per
  user, 60 aggregate reads (leaderboard, `range=all`) a minute per IP.
- A trade costs about 1 kB across all tables and indexes, so 1 GB of storage
  holds roughly a million trades. Check the plan's actual allowance.

## Outbox growth on Render

There is no relay on Render, so every trade leaves one unpublished outbox row
(about 200 bytes stored in the test data, about 290 for a real order). It no
longer slows any page, but it does use storage.

- The API logs a line when it starts and every hour, and it becomes a
  `WARNING` at `OUTBOX_WARN_ROWS` (100,000, roughly 30 MB):

      WARNING [meridian.outbox] outbox rows=151000 unpublished=151000 oldest_unpublished_h=4800.5 size_mb=29.4 database_mb=145.0

- On demand, with `DATABASE_URL` set: `python -m app.admin outbox`.
- To stop the growth, set `OUTBOX_UNPUBLISHED_RETENTION_DAYS`. It deletes
  those trade events permanently, so it stays off until someone decides no
  relay will need them ([deploy.md](deploy.md)). Market lifecycle events are
  always kept: chart markers and AI explanations read them.

## Running it again

    make load                      # k6: orders and hot reads
    cd services/api && uv run python ../../load/sse_streams.py --streams 100

Both target local stacks; the stream script refuses any other host. Raise
`AUTH_REQUESTS_PER_MINUTE` and `AGGREGATE_READS_PER_MINUTE` on the API under
test, because all k6 users share one IP.

## Not tested

- Sustained load longer than 30 seconds, or absolute latency on an idle
  machine.
- The live Render and Aiven services.
- More than one API process sharing Redis.
