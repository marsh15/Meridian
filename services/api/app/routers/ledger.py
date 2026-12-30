"""Ledger-backed reads: the reconciliation proof, the leaderboard, and the
authenticated portfolio. All money questions answer from the double-entry
journal (ADR 0007), never from ad-hoc arithmetic on trades."""

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_read_session
from app.deps import require_user
from app.ledger import reconcile
from app.ratelimit import aggregate_limit, reconcile_limit
from app.views import yes_price_cents

router = APIRouter(prefix="/api")

USER_CASH_SUM = (
    "COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_cents "
    "                 ELSE -e.amount_cents END), 0)"
)
# Net play money issued to the trader: mints (signup, reset top-ups) minus
# burns (reset clawbacks), so a reset leaves P&L unchanged whichever way it
# moves the balance; counting only mints would keep a loser's loss on the
# board but erase a winner's gain. Accounts older than the ledger have no
# signup mint: their opening entry is the cash they happened to hold, and the
# stake every account started with stands in for the mint.
NET_MINTED_SUM = (
    "(COALESCE(SUM(CASE WHEN e.direction = 'debit' AND e.ref_type = 'mint' "
    "                   THEN e.amount_cents "
    "                   WHEN e.direction = 'credit' AND e.ref_type = 'burn' "
    "                   THEN -e.amount_cents ELSE 0 END), 0)"
    f" + CASE WHEN BOOL_OR(e.ref_type = 'genesis') THEN {settings.start_balance_cents} ELSE 0 END)"
)


def realized_pnl(cash: int, minted: int, open_cost: int) -> int:
    """What the trader made on shares already sold or settled. Money sitting
    in open positions is spent but not lost, so its cost is added back."""
    return cash - minted + open_cost


def position_price_cents(p) -> int:
    """What one share of this position is worth now. A NO share is worth
    the other side of the book, not the YES price."""
    yes = yes_price_cents(p)
    return yes if p["side"] == "yes" else 100 - yes


@router.get("/ledger/reconcile")
async def get_reconcile(
    user: dict = Depends(reconcile_limit),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """The audit proof, for signed-in users: every transaction balanced,
    Σ debits == Σ credits, and users.balance_cents equal to the user_cash
    ledger balance. (Unauthenticated: it's three full-table aggregations —
    not something to hand an anonymous hammer, and rate-limited per user.)"""
    return await reconcile(session)


@router.get("/leaderboard", dependencies=[Depends(aggregate_limit)])
async def leaderboard(
    limit: int = 20, session: AsyncSession = Depends(get_read_session)
) -> dict:
    limit = max(1, min(limit, 100))
    # Rank first, then total volume for the winners only. Cash is
    # users.balance_cents, the projection every ledger post updates in the
    # same transaction (app/ledger.py; reconcile() proves the equality), so
    # ranking reads mints, burns and open positions, not every trade's
    # ledger entries.
    rows = (
        await session.execute(
            text("""
                WITH minted AS (
                    SELECT account_id,
                           SUM(CASE WHEN direction = 'debit' AND ref_type = 'mint' THEN amount_cents
                                    WHEN direction = 'credit' AND ref_type = 'burn'
                                    THEN -amount_cents ELSE 0 END) AS cents
                    FROM ledger_entries WHERE ref_type IN ('mint', 'burn') GROUP BY account_id
                ), genesis AS (
                    SELECT DISTINCT account_id FROM ledger_entries
                    WHERE transaction_id = 'genesis' AND direction = 'debit'
                ), held AS (
                    SELECT user_id, SUM(cost_cents) AS cents FROM positions
                    WHERE cost_cents > 0 GROUP BY user_id
                ), ranked AS (
                    SELECT u.id, u.display_name, a.id AS account_id,
                           u.balance_cents AS cash_cents,
                           COALESCE(mi.cents, 0)
                             + CASE WHEN g.account_id IS NULL THEN 0 ELSE :stake END
                             AS minted_cents,
                           COALESCE(h.cents, 0) AS held_cents
                    FROM users u
                    LEFT JOIN ledger_accounts a ON a.kind = 'user_cash' AND a.user_id = u.id
                    LEFT JOIN minted mi ON mi.account_id = a.id
                    LEFT JOIN genesis g ON g.account_id = a.id
                    LEFT JOIN held h ON h.user_id = u.id
                ), top AS (
                    SELECT *, cash_cents - minted_cents + held_cents AS realized_cents
                    FROM ranked ORDER BY realized_cents DESC, cash_cents DESC, id LIMIT :lim
                )
                SELECT top.*,
                       (SELECT COALESCE(SUM(e.amount_cents), 0) FROM ledger_entries e
                        WHERE e.account_id = top.account_id AND e.ref_type = 'trade')
                         AS volume_cents
                FROM top ORDER BY realized_cents DESC, cash_cents DESC, id
            """),
            {"lim": limit, "stake": settings.start_balance_cents},
        )
    ).mappings().all()
    return {
        "leaderboard": [
            {
                "id": r["id"],
                "trader": r["display_name"],
                "cashCents": int(r["cash_cents"]),
                "mintedCents": int(r["minted_cents"]),
                "realizedPnlCents": int(r["realized_cents"]),
                "volumeCents": int(r["volume_cents"]),
            }
            for r in rows
        ]
    }


@router.get("/portfolio")
async def portfolio(
    user: dict = Depends(require_user),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    cash = (
        await session.execute(
            text(f"""
                SELECT {USER_CASH_SUM} AS cash_cents,
                       {NET_MINTED_SUM} AS minted_cents,
                       (SELECT COALESCE(SUM(cost_cents), 0) FROM positions
                         WHERE user_id = :u) AS held_cents,
                       COALESCE(SUM(e.amount_cents) FILTER (WHERE e.ref_type = 'trade'), 0)
                         AS volume_cents
                FROM ledger_accounts a
                LEFT JOIN ledger_entries e ON e.account_id = a.id
                WHERE a.kind = 'user_cash' AND a.user_id = :u
                GROUP BY a.id
            """),
            {"u": user["id"]},
        )
    ).first()

    positions = (
        await session.execute(
            text("""
                SELECT p.side, p.shares, p.cost_cents, m.slug, m.question, m.ticker,
                       m.status, m.outcome, m.q_yes, m.q_no
                FROM positions p JOIN markets m ON m.id = p.market_id
                WHERE p.user_id = :u AND p.shares > 0.004
                ORDER BY p.cost_cents DESC
            """),
            {"u": user["id"]},
        )
    ).mappings().all()

    out = []
    for p in positions:
        price = position_price_cents(p)
        value = round(float(p["shares"]) * price)
        out.append({
            "slug": p["slug"], "question": p["question"], "ticker": p["ticker"],
            "side": p["side"], "shares": float(p["shares"]),
            "costCents": int(p["cost_cents"]), "priceCents": price,
            "valueCents": value,
            "pnlCents": value - int(p["cost_cents"]),
            "status": p["status"],
        })

    cash_cents = int(cash.cash_cents) if cash else 0
    minted = int(cash.minted_cents) if cash else 0
    return {
        "cashCents": cash_cents,
        "mintedCents": minted,
        "realizedPnlCents": realized_pnl(cash_cents, minted, int(cash.held_cents)) if cash else 0,
        "volumeCents": int(cash.volume_cents) if cash else 0,
        "positionsValueCents": sum(p["valueCents"] for p in out),
        "netWorthCents": cash_cents + sum(p["valueCents"] for p in out),
        "positions": out,
    }
