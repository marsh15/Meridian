"""markets.traded_cents and trader_count (m0018) always equal what adding up
the trades gives."""

import asyncio

from sqlalchemy import text

from app.db import SessionFactory, engine
from tests.test_market_cancel import _create_market

WRONG = """
    SELECT m.slug, m.traded_cents, m.trader_count FROM markets m
    LEFT JOIN trades t ON t.market_id = m.id GROUP BY m.id
    HAVING (m.traded_cents, m.trader_count)
        <> (COALESCE(SUM(t.amount_cents), 0), COUNT(DISTINCT t.user_id))"""
TRADE = text("INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, "
             "amount_cents) VALUES (:m, :u, 'yes', 'buy', 1, 50, 50)")


async def _wrong():
    async with engine.connect() as conn:
        return (await conn.execute(text(WRONG))).all()


async def test_totals_follow_buys_sells_and_resets(client, alice, bob, user_client):
    slugs = [(await _create_market())["slug"] for _ in range(2)]
    a, b = await user_client("alice@test.io"), await user_client("bob@test.io")
    for who, slug, side, cents in ((a, 0, "yes", 2_000), (b, 0, "no", 3_000),
                                   (a, 0, "no", 1_000), (a, 1, "yes", 5_000)):
        r = await who.post(f"/api/markets/{slugs[slug]}/orders", json={
            "side": side, "action": "buy", "dollarsCents": cents})
        assert r.status_code == 200, r.text
    r = await b.post(f"/api/markets/{slugs[0]}/orders",
                     json={"side": "no", "action": "sell", "shares": 5})
    assert r.status_code == 200, r.text
    sold = r.json()["fill"]["amountCents"]
    # the order's own answer already counts it
    assert (r.json()["market"]["volumeCents"], r.json()["market"]["traders"]) == (6_000 + sold, 2)
    assert (await a.post("/api/account/reset")).status_code == 200
    assert await _wrong() == []


async def test_first_trades_at_the_same_moment_count_each_trader_once(client, alice, bob):
    """Even from code that doesn't lock the market first."""
    slug = (await _create_market())["slug"]
    async with engine.connect() as conn:
        mid = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug})).scalar_one()

    async def trade(user_id: int):
        async with SessionFactory() as session, session.begin():
            await session.execute(TRADE, {"m": mid, "u": user_id})
            await asyncio.sleep(0.05)

    await asyncio.gather(*(trade(u["id"]) for u in (alice, bob) * 4))
    assert await _wrong() == []
