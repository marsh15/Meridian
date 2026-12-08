"""Record the system subsidy for previously settled markets with escrow deficits."""

from alembic import op

revision = "m0009"
down_revision = "m0008"


def upgrade() -> None:
    op.execute("""
        WITH deficits AS (
            SELECT a.id AS account_id, a.market_id,
                   SUM(CASE WHEN e.direction = 'credit' THEN e.amount_cents
                            ELSE -e.amount_cents END) AS amount
            FROM ledger_accounts a
            JOIN markets m ON m.id = a.market_id
            JOIN ledger_entries e ON e.account_id = a.id
            WHERE a.kind = 'market_escrow' AND m.status = 'resolved'
            GROUP BY a.id
            HAVING SUM(CASE WHEN e.direction = 'credit' THEN e.amount_cents
                            ELSE -e.amount_cents END) > 0
        )
        INSERT INTO ledger_entries
            (transaction_id, account_id, direction, amount_cents, ref_type, market_id, memo)
        SELECT 'm0009-escrow-' || d.market_id, leg.account_id, leg.direction,
               d.amount, 'mint', leg.market_id, 'Historical LMSR settlement subsidy'
        FROM deficits d
        CROSS JOIN (
            SELECT id FROM ledger_accounts WHERE kind = 'system'
                AND user_id IS NULL AND market_id IS NULL
        ) system
        CROSS JOIN LATERAL (
            VALUES (d.account_id, 'debit', d.market_id), (system.id, 'credit', NULL)
        ) leg(account_id, direction, market_id)
    """)


def downgrade() -> None:
    # Preserve posted journal entries when rolling back application code.
    pass
