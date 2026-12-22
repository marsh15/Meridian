"""Public trader profiles — the shareable-content case for /u/[name].

Everything shown here is already public in the exchange (leaderboard P&L,
recent trades, open positions appear in market holder lists); the page
just assembles it per trader. House/demo traders (login-disabled accounts)
appear on the leaderboard, so their profiles resolve too. New links use stable IDs.
Legacy links resolve exact names first, then unambiguous slugs."""

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.amm import price_yes
from app.db import get_session
from app.routers.ledger import NET_MINTED_SUM, realized_pnl

router = APIRouter(prefix="/api")

USER_CASH_SUM = (
    "COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_cents "
    "                 ELSE -e.amount_cents END), 0)"
)


POSITIONS_PAGE_DEFAULT, POSITIONS_PAGE_MAX = 25, 100


def _position_price(p) -> int:
    if p["status"] == "resolved":
        return 100 if p["outcome"] == "yes" else 0
    return round(price_yes(p["q_yes"], p["q_no"]) * 100)


async def _positions_page(
    session: AsyncSession, user_id: int, limit: int, cursor: str | None
) -> tuple[list[dict], str | None]:
    """Open positions, largest cost basis first. The cursor carries the sort
    key itself (`cost-id`), so it stays valid after that position is sold."""
    sql = """
        SELECT p.id, p.side, p.shares, p.cost_cents, m.slug, m.question, m.ticker,
               m.status, m.outcome, m.q_yes, m.q_no
        FROM positions p JOIN markets m ON m.id = p.market_id
        WHERE p.user_id = :u AND p.shares > 0.004
    """
    params: dict = {"u": user_id, "lim": limit + 1}
    if cursor is not None:
        cost, _, last_id = cursor.partition("-")
        sql += (" AND (p.cost_cents, p.id) < "
                "(CAST(:cost AS bigint), CAST(:last_id AS bigint))")
        params |= {"cost": int(cost), "last_id": int(last_id)}
    sql += " ORDER BY p.cost_cents DESC, p.id DESC LIMIT :lim"
    rows = (await session.execute(text(sql), params)).mappings().all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    page = [
        {
            "slug": p["slug"], "question": p["question"], "ticker": p["ticker"],
            "side": p["side"], "shares": float(p["shares"]),
            "costCents": int(p["cost_cents"]), "priceCents": _position_price(p),
            "valueCents": round(float(p["shares"]) * _position_price(p)),
            "status": p["status"],
        }
        for p in rows
    ]
    return page, f"{rows[-1]['cost_cents']}-{rows[-1]['id']}" if has_more else None


@router.get("/users/id/{user_id}/positions")
async def profile_positions(
    user_id: int = Path(gt=0, le=2_147_483_647),
    limit: int = Query(POSITIONS_PAGE_DEFAULT, ge=1, le=POSITIONS_PAGE_MAX),
    cursor: str | None = Query(None, pattern=r"^\d{1,18}-\d{1,10}$"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    positions, next_cursor = await _positions_page(session, user_id, limit, cursor)
    return {"positions": positions, "nextCursor": next_cursor}


@router.get("/users/id/{user_id}")
async def profile_by_id(user_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    if not 0 < user_id <= 2_147_483_647:
        raise HTTPException(404, "Trader not found.")
    user = (await session.execute(
        text("SELECT id, display_name, created_at FROM users WHERE id=:id"),
        {"id": user_id},
    )).mappings().first()
    return await _profile(session, user)


@router.get("/users/{name}")
async def user_profile(name: str, session: AsyncSession = Depends(get_session)) -> dict:
    user = (await session.execute(
        text("SELECT id, display_name, created_at FROM users "
             "WHERE lower(display_name) = lower(:n)"),
        {"n": name},
    )).mappings().first()
    if user is None:
        matches = (await session.execute(
            text("SELECT id, display_name, created_at FROM users "
                 "WHERE lower(regexp_replace(display_name, '[^a-zA-Z0-9]+', '-', 'g')) "
                 "= lower(:n) LIMIT 2"),
            {"n": name},
        )).mappings().all()
        if len(matches) == 1:
            user = matches[0]
    return await _profile(session, user)


async def _profile(session: AsyncSession, u) -> dict:
    if u is None:
        raise HTTPException(404, "Trader not found.")

    money = (
        await session.execute(
            text(f"""
                SELECT {USER_CASH_SUM} AS cash_cents, {NET_MINTED_SUM} AS minted_cents,
                       (SELECT COALESCE(SUM(cost_cents), 0) FROM positions
                         WHERE user_id = :u) AS held_cents,
                       COALESCE(SUM(e.amount_cents) FILTER (WHERE e.ref_type = 'trade'), 0)
                         AS volume_cents
                FROM ledger_accounts a
                LEFT JOIN ledger_entries e ON e.account_id = a.id
                WHERE a.kind = 'user_cash' AND a.user_id = :u
                GROUP BY a.id
            """),
            {"u": u["id"]},
        )
    ).first()

    trades_count = (
        await session.execute(
            text("SELECT COUNT(*) FROM trades WHERE user_id = :u"), {"u": u["id"]}
        )
    ).scalar_one()

    recent_trades = (
        await session.execute(
            text("""
                SELECT t.side, t.action, t.shares, t.price_cents, t.amount_cents,
                       t.created_at, m.slug, m.question, m.ticker
                FROM trades t JOIN markets m ON m.id = t.market_id
                WHERE t.user_id = :u
                ORDER BY t.created_at DESC, t.id DESC LIMIT 20
            """),
            {"u": u["id"]},
        )
    ).mappings().all()

    positions, positions_next = await _positions_page(
        session, u["id"], POSITIONS_PAGE_DEFAULT, None
    )

    return {
        "user": {
            "id": u["id"],
            "displayName": u["display_name"],
            "joinedAt": u["created_at"].isoformat(),
            "cashCents": int(money.cash_cents) if money else 0,
            "realizedPnlCents": realized_pnl(
                int(money.cash_cents), int(money.minted_cents), int(money.held_cents)
            ) if money else 0,
            "volumeCents": int(money.volume_cents) if money else 0,
            "tradesCount": int(trades_count),
        },
        "recentTrades": [
            {
                "slug": t["slug"], "question": t["question"], "ticker": t["ticker"],
                "side": t["side"], "action": t["action"],
                "shares": float(round(float(t["shares"]), 2)),
                "priceCents": t["price_cents"], "amountCents": int(t["amount_cents"]),
                "at": t["created_at"].isoformat(),
            }
            for t in recent_trades
        ],
        "positions": positions,
        "positionsNextCursor": positions_next,
    }
