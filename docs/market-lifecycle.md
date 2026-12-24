# Market lifecycle policy

How a market moves from open to a final state, what happens when nobody
resolves it, and the operator commands for markets without an active
creator. Mechanics live in `services/api/app/market_lifecycle.py`; the
durable path is [ADR 0008](adr/0008-temporal-lifecycle.md).

## States

| State | Meaning | Trading | Shown as |
|---|---|---|---|
| `open` | Before `closesAt` | Yes | price change badge, "Open" pill |
| `closed` | Past `closesAt`, awaiting the creator | No | "Closed" badge and pill, banner with the auto-cancel date |
| settling | Temporal mode only: the creator's outcome is recorded, the worker hasn't confirmed | No | "Settling…" on the creator card (HTTP 202) |
| `resolved` | Settled: winning shares paid $1, losing shares expired | No | "Resolved YES/NO" |
| `cancelled` | Voided: every open position refunded | No | "Cancelled" badge, "Cancelled · refunded" pill, banner |

The API reports `closed` as soon as `closesAt` passes, even before the
database row changes, and every order re-checks `closesAt` inside its
transaction, so no trade can land after close in either mode.

## Who moves a market

- **Close.** Temporal mode: the workflow timer. Inline mode (the Render
  profile, no worker): the lifecycle sweep in the API process, every
  `LIFECYCLE_SWEEP_INTERVAL_S` (60 s). Either way a `MarketClosed` event
  feeds SSE clients and the chart's close marker.
- **Resolve.** Only the creator, any time before cancellation (early
  resolution is allowed). Operators can resolve with `app.admin`.
- **Cancel.** The creator ("Void & refund", for an ambiguous question),
  the lifecycle sweep, or an operator.

## Abandoned markets

A market still unresolved `MARKET_ABANDON_AFTER_DAYS` (default 7, minimum
1) after it closes is cancelled automatically by the sweep, in both
settlement modes. Open and closed markets show the date as `autoCancelAt`.

## Refunds

Cancellation refunds each position its **cost basis**: what the trader
paid for the shares they still hold. Selling part of a position reduces
its cost basis in proportion, and the sale proceeds were already paid,
so realized gains or losses from earlier sells stand. The market's
escrow then settles with the system account exactly as at resolution
(LMSR subsidy or surplus), so the ledger stays balanced. Refunds post as
`ref_type = 'refund'` and the outbox records `MarketCancelled` with the
number of traders and cents refunded.

## Account reset

Reset is refused while the user holds shares in a market that is past
close but not settled. Resolution or cancellation (at most 7 days after
close) clears the position and unblocks it.

## Operator commands

House-authored sample markets have no creator who can log in, so they
are resolved here or they auto-cancel 7 days after close. Run in the API
environment (Render shell, or locally with `DATABASE_URL` set); the
database is never passed on the command line.

```bash
cd services/api
uv run python -m app.admin list-due              # past close, unresolved, with auto-cancel times
uv run python -m app.admin resolve <slug> yes|no # settle and pay winners
uv run python -m app.admin cancel <slug>         # void and refund cost basis
uv run python -m app.admin reports               # markets readers have reported
uv run python -m app.admin hide <slug>           # refund holders, then remove it from every page
uv run python -m app.admin dismiss <slug>        # close its reports and keep it
uv run python -m app.admin errors                # unhandled errors of the last 30 days
uv run python -m app.admin forget <user id>      # remove a person's email, name and sign-in
```

In Temporal mode an operator resolution or a cancellation settles the
database directly; the market's workflow stays parked waiting for a
signal and is harmless. Settlement refuses a cancelled market, so a
late signal can't pay out on it.

## Reported and hidden markets

Any signed-in reader can report a market. Each has one report per market: sending
another replaces it, and reopens it if it was dismissed. The daily run of the
"Live site" workflow fails, and so emails the owner, while a report waits. An operator either
dismisses the reports or hides the market. Hiding cancels the market first if
it hasn't resolved, so holders get their money back; the database refuses to
hide one that is still live. The API then answers 404, its page says
"Market not found", and the market leaves lists, search, categories and
profiles. Open pages follow at once; category totals and link previews are
cached and can lag by up to half a minute.

## Deploying this policy to an existing database

The first sweep runs within a minute of the release starting. Any market
already more than 7 days past close is cancelled and refunded then. On
the live demo that includes `fed-cut-nov-2026` (closed 2026-11-05); the
sample markets closing 2026-12-25 to 2026-12-31 follow 7 days after their
close. To settle one by its real outcome instead, run `app.admin
resolve` before deploying, or within the 7 days.
