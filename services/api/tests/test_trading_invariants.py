"""Money and shares over whole trading histories, not single orders: what
must hold after any mix of buys, sells, resets, settlements and refunds."""

import asyncio
import random
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.config import settings
from app.db import engine
from app.market_lifecycle import LifecycleError, cancel_market, settle_market
from tests.helpers import creator_post

START = settings.start_balance_cents


@pytest.fixture(autouse=True)
def _no_order_limit(monkeypatch):
    monkeypatch.setattr(settings, "orders_per_minute", 10_000)


async def _market(yes=50, question="Will every cent be accounted for?") -> tuple[int, str]:
    r = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": "2099-01-01", "initialYes": yes})
    assert r.status_code == 200, r.text
    slug = r.json()["market"]["slug"]
    return (await _rows("SELECT id FROM markets WHERE slug = :s", s=slug))[0].id, slug


async def _order(c, slug, action, amount, side="yes"):
    key = "dollarsCents" if action == "buy" else "shares"
    return await c.post(f"/api/markets/{slug}/orders",
                        json={"side": side, "action": action, key: amount})


async def _rows(query, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(query), params)).all()


ACCOUNTS = """
    SELECT a.kind, a.user_id, a.market_id,
           COALESCE(SUM(CASE e.direction WHEN 'debit' THEN e.amount_cents
                        ELSE -e.amount_cents END), 0)::bigint AS cents
    FROM ledger_accounts a LEFT JOIN ledger_entries e ON e.account_id = a.id
    GROUP BY a.id"""


async def _assert_books(opening: dict[int, tuple[Decimal, Decimal]]):
    """The journal, the balances, the open interest and the prices agree."""
    accounts = await _rows(ACCOUNTS)
    assert sum(a.cents for a in accounts) == 0
    cash = {a.user_id: a.cents for a in accounts if a.kind == "user_cash"}
    escrow = {a.market_id: a.cents for a in accounts if a.kind == "market_escrow"}
    assert {u.id: u.balance_cents for u in await _rows("SELECT id, balance_cents FROM users")
            } == cash
    assert min(cash.values()) >= 0
    trades = {(t.market_id): t.net for t in await _rows(
        "SELECT market_id, SUM(CASE action WHEN 'buy' THEN amount_cents ELSE -amount_cents END)"
        "::bigint AS net FROM trades GROUP BY 1")}
    for m in await _rows("""
        SELECT m.*, COALESCE(SUM(p.shares) FILTER (WHERE p.side = 'yes'), 0) AS yes,
               COALESCE(SUM(p.shares) FILTER (WHERE p.side = 'no'), 0) AS no,
               COALESCE(SUM(p.cost_cents), 0) AS cost
        FROM markets m LEFT JOIN positions p ON p.market_id = m.id GROUP BY m.id"""):
        if m.status == "open":
            # the AMM sold exactly the shares people hold, to ten places
            assert (m.q_yes - m.yes, m.q_no - m.no) == opening[m.id]
            # what traders paid in, less what they took out, sits in escrow
            assert escrow.get(m.id, 0) == trades.get(m.id, 0)
        else:
            assert (m.yes, m.no, m.cost, escrow.get(m.id, 0)) == (0, 0, 0, 0)


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_books_balance_after_any_trading_history(client, alice, bob, user_client, seed):
    rng = random.Random(seed)
    ids = dict([await _market(yes, f"Will history {seed} balance at {yes}?") for yes in (5, 50)])
    opening = {r.id: (r.q_yes, r.q_no) for r in await _rows("SELECT id, q_yes, q_no FROM markets")}
    traders = [await user_client(f"{n}@test.io") for n in ("alice", "bob")]
    filled = 0
    for step in range(40):
        c, slug, side = rng.choice(traders), rng.choice(list(ids.values())), rng.choice(
            ["yes", "no"])
        held = (await c.get(f"/api/markets/{slug}")).json()["market"]["yourPosition"][side]
        if held["shares"] and rng.random() < 0.5:
            part = rng.choice([1, 0.5, 1 / 3, rng.random()])
            r = await _order(c, slug, "sell", held["shares"] * part, side)
            if r.status_code == 200:
                left = r.json()["position"][side]
                assert abs(left["costCents"] - held["costCents"] * (1 - part)) <= 1
        else:
            r = await _order(c, slug, "buy", rng.randint(100, 30_000), side)
        # a refusal must be one of the two honest ones, never a 500
        assert r.status_code == 200 or r.json()["error"].startswith(
            ("Insufficient balance", "Order too small")), r.text
        filled += r.status_code == 200
        if step == 25:
            assert (await traders[0].post("/api/account/reset")).status_code == 200
        if step % 10 == 0:
            await _assert_books(opening)
    assert filled > 20
    await _assert_books(opening)

    first, second = ids
    owed = {r.user_id: int(r.shares * 100) for r in await _rows(
        "SELECT user_id, shares FROM positions WHERE market_id = :m AND side = 'no'", m=first)}
    cost = {r.user_id: r.cents for r in await _rows(
        "SELECT user_id, SUM(cost_cents)::bigint AS cents FROM positions WHERE market_id = :m "
        "GROUP BY 1", m=second)}
    before = {r.id: r.balance_cents for r in await _rows("SELECT id, balance_cents FROM users")}
    await settle_market(first, "no")
    await cancel_market(second, "test")
    after = {r.id: r.balance_cents for r in await _rows("SELECT id, balance_cents FROM users")}
    assert after == {u: b + owed.get(u, 0) + cost.get(u, 0) for u, b in before.items()}
    await _assert_books(opening)
    for c in traders:
        await c.aclose()


async def test_buying_in_and_out_never_makes_money(client, alice):
    """Rounding must always favour the exchange, or it is a cent machine."""
    _, slug = await _market(37)
    for cents in (100, 101, 133, 199, 257, 1001):
        for side in ("yes", "no"):
            shares = (await _order(client, slug, "buy", cents, side)).json()["fill"]["shares"]
            held = (await client.get(f"/api/markets/{slug}")).json()["market"]["yourPosition"]
            assert abs(held[side]["shares"] - shares) < 0.01
            # in three slices, the way an attacker would hunt for a rounding gain
            back = 0
            for slice_ in (held[side]["shares"] / 3, held[side]["shares"] / 3, None):
                if slice_ is None:
                    now = (await client.get(f"/api/markets/{slug}")).json()["market"]
                    slice_ = now["yourPosition"][side]["shares"]
                r = await _order(client, slug, "sell", slice_, side)
                assert r.status_code == 200, r.text
                back += r.json()["fill"]["amountCents"]
            assert cents - 3 <= back <= cents


async def test_the_last_cent_can_be_spent_and_not_one_more(client, alice):
    _, slug = await _market()
    assert (await _order(client, slug, "buy", START + 1)).json()["error"] == "Insufficient balance."
    r = await _order(client, slug, "buy", START)
    assert r.status_code == 200 and r.json()["balanceCents"] == 0
    assert (await _order(client, slug, "buy", 100)).status_code == 400


async def test_two_orders_racing_for_the_same_cash_fill_once(client, alice):
    slugs = [(await _market(question=f"Will racing market {i} fill?"))[1] for i in range(3)]
    rs = await asyncio.gather(*(_order(client, s, "buy", START * 6 // 10) for s in slugs))
    assert sorted(r.status_code for r in rs) == [200, 400, 400]
    assert (await client.get("/api/auth/me")).json()["user"]["balanceCents"] == START * 4 // 10


async def test_two_sells_racing_for_the_same_shares_fill_once(client, alice):
    _, slug = await _market()
    await _order(client, slug, "buy", 5_000)
    held = (await client.get(f"/api/markets/{slug}")).json()["market"]["yourPosition"]["yes"]
    rs = await asyncio.gather(*(_order(client, slug, "sell", held["shares"]) for _ in range(3)))
    assert sorted(r.status_code for r in rs) == [200, 400, 400]
    assert (await client.get("/api/auth/me")).json()["user"]["balanceCents"] <= START


async def test_settling_cancelling_and_trading_at_once_ends_one_way(client, alice, bob,
                                                                     user_client):
    a, b = await user_client("alice@test.io"), await user_client("bob@test.io")
    ends = set()
    for i in range(4):
        mid, slug = await _market(question=f"Will ending {i} be a clean one?")
        assert (await _order(a, slug, "buy", 5_000)).status_code == 200
        race = [_order(a, slug, "buy", 500), _order(b, slug, "buy", 500, "no"),
                settle_market(mid, "yes"), cancel_market(mid, "race"), settle_market(mid, "no")]
        order = [*range(5)]
        random.Random(i).shuffle(order)
        async with asyncio.timeout(20):
            results = await asyncio.gather(*(race[j] for j in order), return_exceptions=True)
        done = dict(zip(order, results, strict=True))
        assert all(done[j].status_code in (200, 400) for j in (0, 1)), done
        # one of the three wins; the other two are told so
        lost = [done[j] for j in (2, 3, 4) if isinstance(done[j], Exception)]
        assert len(lost) == 2 and all(isinstance(e, LifecycleError) for e in lost), done
        ends.add((await _rows("SELECT status FROM markets WHERE id = :m", m=mid))[0].status)
    assert ends <= {"resolved", "cancelled"}
    await _assert_books({})
    await a.aclose()
    await b.aclose()


async def test_one_trader_ordering_on_two_markets_at_once_never_deadlocks(
        client, alice, user_client):
    ca = await user_client("alice@test.io")
    slugs = [(await _market())[1] for _ in range(2)]
    for n in range(10):
        answers = await asyncio.gather(*(
            ca.post(f"/api/markets/{slug}/orders",
                    json={"side": "yes", "action": "buy", "dollarsCents": 100},
                    headers={"Idempotency-Key": f"{slug}-{n}"}) for slug in slugs))
        assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]


async def test_more_settlements_at_once_than_connections(client, monkeypatch):
    """Each request must give its connection back before settling, or a full
    pool of them waits for itself."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app import db, deps, market_lifecycle
    from tests.conftest import TEST_DSN

    slugs = [(await _market())[1] for _ in range(6)]
    small = create_async_engine(TEST_DSN, pool_size=2, max_overflow=0, pool_timeout=5)
    factory = async_sessionmaker(small, expire_on_commit=False)
    for module in (db, market_lifecycle):
        monkeypatch.setattr(module, "SessionFactory", factory)
    monkeypatch.setattr(deps, "ReadSessionFactory", factory)
    try:
        answers = await asyncio.gather(*(
            creator_post(f"/api/markets/{slug}/{'cancel' if i % 2 else 'resolve'}",
                         json={"outcome": "yes"}) for i, slug in enumerate(slugs)))
    finally:
        await small.dispose()
    assert [r.status_code for r in answers] == [200] * 6, [r.text for r in answers]
