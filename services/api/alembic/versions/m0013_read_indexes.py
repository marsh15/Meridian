"""Indexes for the hot reads (docs/performance.md).

- trades / price_history feeds: the full (created_at, id) keyset, plus the
  columns the volume, trader-count, sparkline and candle queries need, so
  those run as index-only scans. They replace the two-column baseline
  indexes, which are strict prefixes.
- trades by size: the chart's "large trade" markers read the top ten
  instead of scanning the table.
- markets (created_at, id): the paged market list.
- outbox lifecycle rows by aggregate: chart markers and move explanations
  looked these up with a sequential scan of the whole outbox, which is
  never drained on a deploy without a relay.
- minted play money: the leaderboard's P&L baseline without reading every
  trade's ledger entries.

Index-only: no data changes, and the previous release runs unchanged
against it. Plain CREATE INDEX (brief write lock), as in m0012.
"""

from alembic import op

revision = "m0013"
down_revision = "m0012"

INDEXES = (
    ("ix_trades_market_feed",
     "trades (market_id, created_at, id) INCLUDE (amount_cents, user_id)"),
    ("ix_trades_market_amount", "trades (market_id, amount_cents DESC)"),
    ("ix_price_history_market_feed",
     "price_history (market_id, created_at, id) INCLUDE (price_cents)"),
    ("ix_markets_created", "markets (created_at, id)"),
    ("ix_outbox_events_lifecycle",
     "outbox_events (aggregate, created_at) WHERE event_type IN "
     "('MarketCreated', 'MarketClosed', 'MarketResolved', 'MarketCancelled')"),
    ("ix_ledger_entries_minted",
     "ledger_entries (account_id) INCLUDE (direction, ref_type, amount_cents) "
     "WHERE ref_type IN ('mint', 'burn')"),
)


def upgrade() -> None:
    for name, target in INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
    op.execute("DROP INDEX IF EXISTS idx_trades_market")
    op.execute("DROP INDEX IF EXISTS idx_history_market")


def downgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS idx_trades_market ON trades (market_id, created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_history_market "
               "ON price_history (market_id, created_at)")
    for name, _ in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
