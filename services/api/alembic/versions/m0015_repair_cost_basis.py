"""Rebuild the cost basis that partial sells had wiped.

Selling part of a position ran `cost_cents * :ratio` with the ratio bound as
an integer, so 0.5 became 0 and the shares that were kept lost their cost.
That overstated P&L, and a cancelled market would have refunded nothing.

The trade journal has every fill (resets included), so replay it: buys add
their price, sells keep the unsold fraction of the cost, as the order path
does. Only live positions with a sell behind them can be wrong. A position
whose replayed share count doesn't match what is stored is left alone.
"""

from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby

import sqlalchemy as sa

from alembic import op

revision = "m0015"
down_revision = "m0014"
branch_labels = None
depends_on = None

TOLERANCE = Decimal("0.02")  # seeded trades store shares rounded to cents


def repair(conn) -> int:
    rows = conn.execute(sa.text("""
        SELECT p.id, p.shares AS held, p.cost_cents, t.action, t.shares, t.amount_cents
        FROM positions p
        JOIN markets m ON m.id = p.market_id AND m.status IN ('open', 'closed')
        JOIN trades t ON t.user_id = p.user_id AND t.market_id = p.market_id AND t.side = p.side
        WHERE p.shares > 0 AND EXISTS (
            SELECT 1 FROM trades s WHERE s.user_id = p.user_id AND s.market_id = p.market_id
              AND s.side = p.side AND s.action = 'sell')
        ORDER BY p.id, t.created_at, t.id
    """)).mappings().all()
    repaired = 0
    for position_id, group in groupby(rows, key=lambda r: r["id"]):
        fills = list(group)
        shares, cost = Decimal(0), 0
        for f in fills:
            amount = Decimal(f["shares"])
            if f["action"] == "buy":
                shares, cost = shares + amount, cost + int(f["amount_cents"])
            elif shares > 0:
                kept = max(shares - amount, Decimal(0))
                cost = int((cost * kept / shares).quantize(Decimal(1), ROUND_HALF_UP))
                shares = kept
        if abs(shares - Decimal(fills[0]["held"])) > TOLERANCE:
            continue
        if cost != int(fills[0]["cost_cents"]):
            conn.execute(sa.text("UPDATE positions SET cost_cents = :c WHERE id = :id"),
                         {"c": cost, "id": position_id})
            repaired += 1
    return repaired


def upgrade() -> None:
    repair(op.get_bind())


def downgrade() -> None:
    pass  # the wrong numbers aren't worth restoring
