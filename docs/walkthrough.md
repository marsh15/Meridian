# Engineering walkthrough

A guided read of the code, in the order that makes it easiest to follow. It
says where things are and why they are that way. The decisions themselves are
in [adr/](adr/), and the promises made when something fails are in
[failure-model.md](failure-model.md).

Paths are relative to `services/api/` unless they start with `apps/` or
`packages/`.

## 1. How it starts

**Locally**, `make dev` runs `scripts/dev.sh`: compose services, migrations,
the demo seed, the API on `:8393`, the web app on `:3001` and the Temporal
worker.

**In production** one container runs two processes (`deploy/entrypoint.sh`):
uvicorn on loopback and the Next.js server on the public port. Next starts only
once the API listens, and if either process dies the container exits, so the
host restarts both.

The API's own startup is `lifespan` in `app/main.py`:

1. `schema_gate.wait_for_migration` holds the port closed until the database
   has every migration this release knows. On a host without pre-deploy hooks
   this is what keeps the old release serving during an upgrade.
2. `fanout.tick_hub` opens the one `LISTEN` connection that feeds live prices.
3. Two background loops start: `retention_loop` (hourly clean-up) and
   `lifecycle_loop` (closes and refunds markets every minute).

## 2. The most important path: one order

Browser → `apps/web/src/hooks/useOrder.ts` → `POST /api/markets/{slug}/orders`
→ `place_order` in `app/routers/markets.py`.

1. **The browser picks a key.** `apps/web/src/lib/orderKeys.ts` gives each
   unanswered order an `Idempotency-Key` and keeps it in session storage, so a
   retry after a lost answer or a reload sends the same key.
2. **Next forwards it.** The rewrite in `apps/web/next.config.ts` keeps the API
   on the same origin, so there is no CORS in the browser's path.
3. **Middleware.** `request_log.py` gives the request an id and times it.
   `http_security.py` caps the body and refuses anything but JSON, which also
   blocks cross-site form posts.
4. **One transaction** does the rest:
   - lock the market, then the user (`SELECT … FOR UPDATE`);
   - insert the idempotency key. If it already exists, return the stored answer;
   - check status, close time and balance; a sale also locks the position;
   - price the fill with `app/amm.py`;
   - update cash, position and market quantities;
   - post balanced ledger legs (`app/ledger.py`);
   - append the price, the outbox event and a `pg_notify` (`app/events.py`);
   - store the response next to the key.

   It all commits or none of it does. That is why a crash can't lose half an
   order, and why a retry can't fill twice.
5. **Everyone else sees it.** Postgres delivers the notification on commit,
   `app/fanout.py` hands it to each open stream, and
   `apps/web/src/hooks/useMarketStream.ts` patches the price in the query cache.

The lock order is always market → user → position. Every writer follows it
(`place_order`, `reset_account`, `_lock_holders`); a new one must too, or two
requests can deadlock.

## 3. Pricing

`app/amm.py` is an LMSR market maker: cost `C(q) = B·ln(e^(yes/B) + e^(no/B))`
with `B = 250`. The market row stores only the two quantities, and the price is
derived, so the two can't disagree.

- A buy knows the dollars and needs the shares: a binary search on the
  increasing cost curve. The search range doubles first, because at prices
  under a cent the obvious upper bound is too small.
- A sell knows the shares and gets the difference in cost, rounded **down** to
  a whole cent, so rounding never creates money.
- The maths uses floats; everything stored is quantized to 10 decimals
  ([ADR 0005](adr/0005-numeric-shares.md)).

`apps/web/src/lib/amm.ts` repeats the formulas for the estimate in the order
form. `scripts/gen-amm-fixtures.py` generates test cases from the Python
version, and Vitest holds the copy to them. The server's answer is the one that
counts.

## 4. Money

Every movement is a set of ledger entries whose debits equal its credits
([ADR 0007](adr/0007-double-entry-ledger.md)). Three layers enforce it:
`post_entries` refuses an unbalanced set, a deferred database trigger refuses
the commit, and `reconcile` compares every balance with its entries.

`users.balance_cents` is a cache of the ledger, updated in the same
transaction. Orders can check it cheaply, and `/api/status` alerts if it ever
differs.

Each market has an escrow account. Buys pay into it, and sells and payouts come
out. At the end it is emptied into the `system` account, which absorbs the
market maker's gain or loss.

## 5. The end of a market

All in `app/market_lifecycle.py`:

| function | does |
|---|---|
| `close_market` | stops trading at the close date |
| `settle_market` | pays $1 per winning share |
| `cancel_market` | refunds what each holder paid for the shares they still hold |
| `hide_market` | cancels if needed, then removes the market from every page |
| `sweep_once` | closes due markets, refunds ones abandoned for 7 days |

Each locks the market row and checks the status again, so running one twice is
harmless. That is what allows two callers: the API itself
(`SETTLEMENT_MODE=inline`, as in production) or Temporal activities
(`worker/`, the local default). Both run the same functions.

Orders check the close time inside their own transaction, so a late sweep can
delay a label but never let a trade through.

## 6. Events

The outbox row written with each trade is the source of truth for everything
downstream. `relay/main.py` publishes rows to Kafka in order, and `consumers/`
build candles, volume and analytics. Delivery is at least once. Each consumer
records the event id in the same transaction as its change, so a duplicate
changes nothing. Production runs without Kafka, and no page depends on it.

## 7. The web app

- `packages/contracts/src/index.ts` has a Zod schema for every response.
  `apps/web/src/lib/api.ts` parses with them, so a changed API fails loudly in
  one place.
- Server data lives in TanStack Query. The stream patches it, and anything a
  tick doesn't carry is refetched on a throttle.
- `apps/web/src/lib/sse.ts` shares one stream per tab, reconnects, notices a
  stream that has gone silent, and drops ticks that arrive out of order.
- `apps/web/src/auth/AuthContext.tsx` clears personal data from the cache when
  the account changes, and follows sign-in and sign-out in other tabs.

## 8. The optional AI layer

`app/intel/` fetches news and Wikipedia, ranks the results and asks a model for
JSON. The model cites sources by number and the server fills in the real links,
so it can't invent one. Limits are counted in the database, so a restart
doesn't reset the spending cap. With `LLM_BASE_URL` empty the panels are hidden.

## 9. When something fails

| what fails | what happens | code |
|---|---|---|
| the answer to an order is lost | the retry returns the first fill | `place_order`, `orderKeys.ts` |
| the process dies mid-order | Postgres rolls it back | the single transaction |
| Redis | limits count in memory, the cache misses, streams use Postgres | `app/redis.py` |
| the live-price connection | streams end, browsers reconnect and refetch | `app/fanout.py` |
| one market can't close | it is logged and counted, the others go on | `sweep_once` |
| a release starts before its migrations | it waits without serving | `app/schema_gate.py` |
| an unhandled error | one row in `app_errors`, and `/api/status` turns red | `app/error_log.py` |

`tests/test_restart.py` kills a real server while it trades.

## 10. Choices worth questioning

- **A market maker instead of an order book** ([ADR 0001](adr/0001-instant-amm-fills-over-order-book.md)).
  One visitor can trade alone. The house can lose, which is fine with play money.
- **The creator decides the result** ([ADR 0002](adr/0002-creator-resolves-markets.md)).
  Simple, and only acceptable without real stakes. A second account can get
  around the ban on trading your own market.
- **Row locks instead of a queue.** Orders on one market wait for each other,
  because each price depends on the last fill. Different markets don't.
- **SQL text instead of ORM queries.** The queries are the design here (locks,
  lateral joins, keyset pages), so they are written out.
- **Kafka and Temporal are not in production.** They show how the design grows;
  the free host runs the same functions without them.

## 11. Extending it safely

- **A new way to move money:** post it through `app/ledger.py` in the same
  transaction, take locks in the usual order, and let `reconcile` check it in
  the test.
- **A new market state:** start in `market_lifecycle.py`, then the check
  constraint from `m0016`, `views.py`, and every place in `apps/web/src` that
  compares `status`: the contract types it as plain text, so nothing will warn you.
- **A new response field:** change the route and the Zod schema together.
- **A new migration:** keep it runnable while the previous release still
  serves, and add it to the table in
  [database-operations.md](database-operations.md).
- **A new setting:** `app/config.py`, `.env.example`, and `render.yaml` if
  production needs it.

## 12. Known limits

- One API process on a free host: about 100 open tabs, and a sleep after 15 idle
  minutes ([performance.md](performance.md)).
- Email addresses aren't verified and there is no password reset.
- A display name can't be changed, and removing an account is an operator
  command (`app.admin forget`).
- Live streams are capped per process, not per visitor: one visitor could hold all
  100. A cap by address would need a trusted proxy header on every deployment.
- Fixed-window limits allow up to twice the rate across a window's edge.
