"""Each market's traded volume and number of traders, kept as trades happen.

Every list, market page and order added up all of a market's trades to show
these two numbers, so the site slowed down as history grew. A trigger keeps
them, not the app: the previous release goes on trading while this is
applied by hand, and it ignores the new columns. Their names differ from
the ones its query computes, which would otherwise come back twice.

Trades are only ever added. Code that deletes or edits one has to correct
its market's totals too.
"""

from alembic import op

revision = "m0018"
down_revision = "m0017"


def upgrade() -> None:
    # The first ALTER waits for orders in flight, and everyone else waits
    # behind it: give up after a few seconds instead and run it again. (Run
    # together with m0017, that one's ALTER has already waited, without limit.)
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        ALTER TABLE markets
          ADD COLUMN IF NOT EXISTS traded_cents BIGINT NOT NULL DEFAULT 0,
          ADD COLUMN IF NOT EXISTS trader_count INTEGER NOT NULL DEFAULT 0
    """)
    # The market's row is locked before anything is counted, so two people's
    # first trades can't both miss, or both see, each other. Orders and
    # account resets already hold that lock.
    op.execute("""
        CREATE OR REPLACE FUNCTION add_trade_to_market_totals() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM 1 FROM markets WHERE id = NEW.market_id FOR NO KEY UPDATE;
          UPDATE markets SET
            traded_cents = traded_cents + NEW.amount_cents,
            trader_count = trader_count + CASE WHEN EXISTS (
              SELECT 1 FROM trades WHERE user_id = NEW.user_id
                AND market_id = NEW.market_id AND id <> NEW.id) THEN 0 ELSE 1 END
          WHERE id = NEW.market_id;
          RETURN NULL;
        END $$
    """)
    op.execute("DROP TRIGGER IF EXISTS market_totals ON trades")
    op.execute("""
        CREATE TRIGGER market_totals AFTER INSERT ON trades
          FOR EACH ROW EXECUTE FUNCTION add_trade_to_market_totals()
    """)
    op.execute("""
        UPDATE markets m SET traded_cents = t.cents, trader_count = t.traders
        FROM (SELECT market_id, SUM(amount_cents) AS cents,
                     COUNT(DISTINCT user_id) AS traders
              FROM trades GROUP BY market_id) t
        WHERE t.market_id = m.id
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS market_totals ON trades")
    op.execute("DROP FUNCTION IF EXISTS add_trade_to_market_totals()")
    op.execute("ALTER TABLE markets DROP COLUMN IF EXISTS traded_cents, "
               "DROP COLUMN IF EXISTS trader_count")
