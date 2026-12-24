# Failure model of the event backbone

This document explains what the event pipeline guarantees when processes
crash, and what it deliberately does not. The pipeline moves a trade from
the database to every read model:

```
trade transaction ──▶ outbox_events ──▶ relay ──▶ Kafka ──▶ consumers ──▶ read models
 (app/routers/markets.py)   (same tx)   (relay/)  exchange.*  (consumers/)  candles_1m,
                                                                        market_stats, trade_facts
```

The contract in one line: **no dual-write, at-least-once delivery,
effectively-once application, dead letters for poison.** Each phrase gets
a section.

## Why the outbox exists: the dual-write problem

A trade must change money in Postgres and emit an event to the outside
world. If the API wrote to Postgres and published to Kafka in the same
request, a crash between the two writes would produce one of two lies:
a trade that happened but no event says so, or an event for a trade that
rolled back. Two systems, no shared transaction. That is the dual-write
problem.

Meridian refuses it by writing only to Postgres. The trade transaction
appends a row to `outbox_events` in the same commit
(`app/events.py:record_event`), so an event and the state change it
describes are one atomic unit. The `pg_notify` fired alongside it is UI
sugar for the SSE stream; if a notification is lost, a chart lags, but
the outbox row is still there.

The consequence: **the outbox is the source of truth for events.**
Kafka is a distribution cache in front of it. Every recovery story below
works because the outbox row survives anything Kafka does.

## What the relay guarantees

The relay (`services/api/relay/main.py`) runs one cycle at a time:

1. Claim up to 200 unpublished rows: `SELECT … WHERE published_at IS NULL
   ORDER BY id FOR UPDATE SKIP LOCKED`. The row locks are held for the
   whole cycle.
2. Publish each row to its topic (`exchange.trade-events` for
   `TradeExecuted`, `exchange.market-events` for market lifecycle), keyed
   by `market_id`, `acks=all`, in outbox-id order.
3. Mark the rows `published_at = now()` and commit, releasing the locks.

Two relay instances never double-publish: `SKIP LOCKED` makes the second
one work-steal instead of block, and because the locks live until the
marks commit, two live relays can never publish the same row. But
**per-market order (below) only holds with one relay publishing**: a
second relay claiming the next batch can commit a market's later events
while the first relay is still publishing its earlier ones. Each cycle
therefore takes a Postgres advisory lock in the same transaction as the
claim; a second instance that can't get it stands by and tries again every
second. Leadership can't be lost separately from the row locks: if the
leader's connection dies, Postgres releases both, and the standby resumes
from the first unmarked row. The old leader may still have sends in flight,
so the overlap can duplicate events, but never reorder them. Duplicates come
only from a crash or a lost connection.

### The crash windows

- **Crash before publish.** The marks never happened, the rows are still
  `published_at IS NULL`, the next cycle claims them. Nothing is lost.
- **Crash after publish, before the marking commit.** The marks roll
  back. On restart the relay publishes those rows again, so Kafka holds
  two copies and consumers must dedupe. This window is the entire cost of
  the design, and it is why delivery is at-least-once rather than
  exactly-once.

That window is left open on purpose. Closing it with Kafka transactions
(transactional producer, `read_committed` consumers) would remove broker
duplicates but not consumer-side redelivery after a rebalance, so
consumers would still need idempotent apply. Meridian keeps the simpler
contract (duplicate delivery, exactly-once *application*) and spends
the complexity budget there.

### Why per-market order holds

Every message is keyed by `market_id`, so the partitioner sends all
events of one market to one partition, and a partition is an append-only
log: order in, order out. Order holds per *topic*: trade and lifecycle
events ride separate topics, so a pre-resolution trade can land after
`MarketResolved`. The candle and volume consumers still count it (it is a
real trade), but the settlement price stays final. They decide from what
their own group has applied, not from the market's current status: during a
backlog or a rebuild the market is already resolved while its trades are
still to come. Within a market, outbox-id order is execution
order, because trades serialize on the market row lock (ADR 0001) and
each trade takes its outbox id inside that serialized transaction.
Markets interleave freely; no consumer reads across markets expecting a
global order.

### Unknown event types

`relay.main.topic_for` returns no topic for a type it does not know.
Such rows are quarantined to `exchange.dlq` and marked published; left
unpublished they would sit at the head of the id-ordered claim forever,
and 200 of them would wedge every batch behind them. Adding an event
type therefore means teaching the relay its topic, a deliberate
coupling so new events cannot silently vanish into a default topic.

## What consumers guarantee

Each read model has its own consumer group
(`meridian-candles`, `meridian-volume`, `meridian-analytics`), so one
slow model never slows another. A consumer applies an event and commits
its offset afterwards, so a crash between apply and commit replays the
event. Combined with the relay's crash window, every handler must
tolerate the same event arriving twice.

They do, in the same transaction:

```sql
INSERT INTO processed_events (consumer_group, outbox_id)
VALUES (:group, :id) ON CONFLICT DO NOTHING;
```

If the insert returns a row, the group has not seen the event, and the
handler applies the read-model change in that same transaction. If it
returns none, the handler skips. Apply and marker commit together or not
at all, so a duplicate can never half-apply; application is
effectively-once. `trade_facts` is also protected by its primary key
(the outbox id; a replayed insert is a no-op by construction) but
inserts the marker anyway, keeping group semantics uniform.

### Rebuilding a read model

Because the outbox is the source of truth, a rebuild is three statements:
truncate the read model and its `processed_events` rows, then either
reset the group's offsets or create a fresh group. Replay from the
beginning re-derives everything; `processed_events` was truncated, so
every event re-applies. `exchange.*` topics carry infinite retention
(`scripts/provision-topics.sh`) to make this possible. Shrink it only
after accepting that rebuilds then start from the outbox, not the log.

## When handlers fail: the DLQ policy

A handler that raises (bad payload, schema drift, a bug) retries once
inside the consumer. Database outages are not handler failures: connection
errors, shutdowns, deadlocks and exhausted resources re-raise without
committing the offset, and the supervisor restarts the pump with backoff
until Postgres answers. Anything else that raises twice is poison: the
consumer publishes the raw
message to `exchange.dlq` with headers (`original-topic`,
`consumer-group`, `error`), commits the offset, and moves on. A poison
message must never wedge a partition behind it forever. If the DLQ
publish itself fails (Kafka down), the offset is **not** committed: the
pump re-raises, its supervisor restarts it with backoff, and the message
is redelivered. An event is applied or dead-lettered, never silently
dropped. Each group's pump is supervised independently, so one group
crashing never stops the other two.

The DLQ is diagnostics-first. To inspect it:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic exchange.dlq \
  --from-beginning --timeout-ms 5000
```

To recover, fix the handler, then re-emit from the source of truth rather
than the DLQ:

```sql
UPDATE outbox_events SET published_at = NULL WHERE id = <id>;
```

The relay republishes, every group re-applies with its dedupe intact, and
groups that processed the event fine the first time are untouched. The
DLQ keeps 7 days of retention; anything worth keeping should be recovered
through the outbox, not parked in a queue.

## Failure scenarios at a glance

| Crash or fault | Immediate effect | Who heals it |
|---|---|---|
| API dies mid-trade | Transaction rolls back; no outbox row, no notify | Nobody needed (nothing happened) |
| Relay dies before publish | Rows stay unpublished | Relay restart claims them |
| Relay dies after publish, before marks | Kafka holds a duplicate | Consumer `processed_events` dedupe |
| Two relays running | One publishes, the other stands by | Nobody needed; the standby takes over |
| Postgres down while consuming | Pumps back off, offsets stay uncommitted, nothing is dead-lettered | Postgres restart; events redeliver |
| Consumer dies after apply, before offset commit | Event redelivered | Consumer `processed_events` dedupe |
| Handler raises twice | Message dead-lettered, offset advances | Operator: fix, replay from outbox |
| New event type, relay not taught | Event goes to the dead-letter topic, error logged | Operator: extend `topic_for`, then replay from outbox |
| Kafka down | Relay cycle fails, rows stay unpublished | Kafka restart; relay drains backlog |
| Worker dies mid-settlement | Activity retry or workflow continues after restart | Temporal (durable execution) |
| Temporal down | Resolve endpoint returns 503; close timers pause | Temporal restart; timers resume where they left off |
| Worker slow or down after the resolve signal | Resolve endpoint returns 202 `settling`; the UI polls | Worker (re)starts and settles from the durable signal |
| Unbalanced ledger post attempted | `post_entries` raises, transaction aborts | Nobody needed; the DB trigger also guards commit |
| Redis down / unset (ADR 0009) | Rate limits use per-process counters, markets list goes to Postgres, SSE falls back to the process's shared LISTEN. A failed command skips Redis for 5 s | Nobody needed; every use degrades safely |
| Redis dies mid-SSE-stream | That stream ends | Browser EventSource reconnects onto the Postgres fallback |
| API dies behind the Next proxy | The proxy keeps browsers' streams open, but silent | The page reconnects after 40 s without a `ping`, then refetches |
| Ticks missed (Redis refused them, a LISTEN connection dropped, or a client fell 1,000 ticks behind) | Affected streams are ended | Clients reconnect and refetch what they show |
| Redis blip at API boot | Redis-backed features off | 5s retry cooldown re-enables without a restart |
| Cache purge lost (Redis down at write time) | List may be ≤2s stale | TTL; bounded by construction |
| LLM unset / down (ADR 0010) | Briefs/explanations 503 cleanly; chart event timeline unaffected | Operator: set LLM_BASE_URL (or start Ollama) |
| Retrieval fails (news/wiki unreachable) | Brief generates from market data with zero sources | Retry on next generate; note visible in the brief |
| Model returns garbage JSON | 502, not retried. Only an empty answer, or a model that rejects JSON mode, gets one plain-completion retry | The reader tries again; a stored brief stays in place |

Settlement durability (ADR 0008): market lifecycle runs as a Temporal
workflow, so the close timer and the wait-for-resolution are durable
state, not in-process tasks, and worker and server restarts resume
exactly where the workflow left off. Activities are idempotent
(`close_market` is a no-op on a non-open market; `settle_market`
re-checks status under the market row lock), so temporal retries and
replays cannot double-pay. The outbox rows these transactions write feed
this pipeline unchanged.

## The Redis layer fails open (ADR 0009)

Rate limits, the markets-list cache, and the SSE fan-out treat Redis as an
optimization. The cache is never authoritative: content-changing writes
purge it post-commit, live prices reach clients over SSE regardless, and
the TTL bounds any staleness to two seconds. Ticks originate as
`pg_notify` inside the trade transaction and are only *republished* to
Redis, in commit order. When ticks may have been lost, streams are ended
rather than left silently stale, and each tick carries the market's sequence
number so the browser drops any older than the last it saw. The in-process
LISTEN path remains the always-correct fallback. The observability pipeline follows the same philosophy:
`OTLP_ENDPOINT` unset disables it entirely, and exporter failures drop
batches (2s timeouts) rather than block the app. Telemetry must never
become a dependency either.

## The intelligence layer cites or says nothing (ADR 0010)

Briefs and explanations are optional by construction: no LLM configured
means a clean 503, retrieval failures mean fewer sources, and a malformed
model answer means a 502, never a partially-trusted artifact. The one
hard invariant: the model only cites fetched sources by index, and the
server attaches the real URLs, so a citation cannot link somewhere the
retriever never went. Generated artifacts are cached rows; the last good
one survives outages until superseded.

## Operating notes

- `make events` runs the relay and all three consumers; `make db` brings
  up Kafka; `make kafka-topics` (re)provisions topics; `make kafka-dump`
  peeks at recent messages.
- Outbox lag, the pipeline's health metric, is one query:
  `SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL;`.
- Consumer lag:
  `docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh
  --bootstrap-server localhost:9092 --describe --all-groups`.
- `processed_events` grows one row per group per event. Compaction is
  future work: once a replay tool exists, rows below every group's
  consumed watermark can be deleted.
