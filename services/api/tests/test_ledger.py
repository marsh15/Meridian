"""Double-entry ledger correctness: every money movement posts balanced
entries, the database refuses unbalanced journals, users.balance_cents
tracks the user_cash account exactly, and the reconciliation endpoint
proves all of it. Leaderboard and portfolio read from the journal."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text

from app.db import SessionFactory, engine
from app.ledger import (
    KIND_MARKET_ESCROW,
    KIND_SYSTEM,
    KIND_USER_CASH,
    Entry,
    account_id,
    post_burn,
    post_entries,
    post_mint,
)
from tests.helpers import creator_post

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")


async def _create_market(client, yes=50, question="Will the ledger tests pass by October 2026?"):
    r = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": FUTURE,
        "description": "d", "resolution": "r", "initialYes": yes,
    })
    assert r.status_code == 200, r.text
    return r.json()["market"]


async def _buy(client, slug, dollars, side="yes"):
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": side, "action": "buy", "dollarsCents": dollars * 100,
    })
    assert r.status_code == 200, r.text
    return r.json()


async def _reconcile(client) -> dict:
    r = await client.get("/api/ledger/reconcile")
    assert r.status_code == 200
    return r.json()


async def _ledger_balance(kind: str, **ids) -> int:
    async with engine.connect() as conn:
        cents = (await conn.execute(
            text("SELECT COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_cents "
                 "ELSE -e.amount_cents END), 0) FROM ledger_entries e "
                 "JOIN ledger_accounts a ON a.id = e.account_id "
                 "WHERE a.kind = :k AND a.user_id IS NOT DISTINCT FROM :u "
                 "AND a.market_id IS NOT DISTINCT FROM :m"),
            {"k": kind, "u": ids.get("user_id"), "m": ids.get("market_id")},
        )).scalar_one()
    return int(cents)


async def test_signup_mints_and_reconcile_is_green(client, alice):
    rec = await _reconcile(client)
    assert rec["balanced"] is True
    assert rec["userProjectionMatches"] is True
    assert rec["totalDebitCents"] == rec["totalCreditCents"] == 100_000
    assert await _ledger_balance(KIND_USER_CASH, user_id=alice["id"]) == 100_000


async def test_buy_sell_post_balanced_escrow_entries(client, alice):
    m = await _create_market(client)
    buy = await _buy(client, m["slug"], 40)
    rec = await _reconcile(client)
    assert rec["balanced"] is True
    assert buy["balanceCents"] == 100_000 - 4_000

    async with engine.connect() as conn:
        mid = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": m["slug"]}
        )).scalar_one()
    assert await _ledger_balance(KIND_MARKET_ESCROW, market_id=mid) == 4_000
    assert await _ledger_balance(KIND_USER_CASH, user_id=alice["id"]) == 96_000

    shares = buy["position"]["yes"]["shares"]
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "sell", "shares": shares,
    })
    assert r.status_code == 200
    sold = r.json()
    escrow = await _ledger_balance(KIND_MARKET_ESCROW, market_id=mid)
    user = await _ledger_balance(KIND_USER_CASH, user_id=alice["id"])
    assert escrow == 4_000 - sold["fill"]["amountCents"]  # proceeds left escrow
    assert user == sold["balanceCents"]  # projection still equals the journal
    rec = await _reconcile(client)
    assert rec["balanced"] and rec["userProjectionMatches"]


async def test_resolution_payouts_post_and_reconcile(client, alice, bob, user_client):
    ca = await user_client("alice@test.io")
    cb = await user_client("bob@test.io")
    m = await _create_market(ca)
    await _buy(ca, m["slug"], 100, side="yes")
    await _buy(cb, m["slug"], 100, side="no")

    res = await creator_post(f"/api/markets/{m['slug']}/resolve", json={"outcome": "yes"})
    assert res.status_code == 200, res.text

    rec = await _reconcile(client)
    assert rec["balanced"] is True, rec
    assert rec["userProjectionMatches"] is True, rec

    me_a = (await ca.get("/api/auth/me")).json()["user"]
    assert await _ledger_balance(KIND_USER_CASH, user_id=me_a["id"]) == me_a["balanceCents"]

    async with engine.connect() as conn:
        mid = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": m["slug"]}
        )).scalar_one()
        payout_rows = (await conn.execute(
            text("SELECT amount_cents FROM ledger_entries WHERE ref_type = 'payout' "
                 "AND market_id = :m AND direction = 'debit'"),
            {"m": mid},
        )).scalars().all()
    assert len(payout_rows) == 1  # only the YES holder was paid
    # sub-cent truncation and unsold losing-side inventory drain to the
    # system account — a resolved market's escrow ends at exactly zero
    drain = 20_000 - sum(payout_rows)
    assert await _ledger_balance(KIND_MARKET_ESCROW, market_id=mid) == 0
    # Alice, Bob, and the separate market creator each receive a signup mint.
    assert await _ledger_balance(KIND_SYSTEM) == -300_000 + drain


async def test_database_rejects_unbalanced_journal(client, alice):
    from app.db import SessionFactory

    # app-level guard fires synchronously at the call site
    async with SessionFactory() as session, session.begin():
        with pytest.raises(ValueError, match="unbalanced"):
            await post_entries(session, "app-level", [
                Entry(KIND_SYSTEM, "debit", 100, ref_type="test"),
                Entry(KIND_USER_CASH, "credit", 99, user_id=alice["id"], ref_type="test"),
            ])

    # the deferred constraint trigger is the database-level backstop: the
    # journal refuses to commit a transaction whose legs do not sum
    async with SessionFactory() as session:
        acc = await account_id(session, kind=KIND_SYSTEM)
        ua = await account_id(session, kind=KIND_USER_CASH, user_id=alice["id"])
        await session.execute(
            text("INSERT INTO ledger_entries (transaction_id, account_id, direction, "
                 "amount_cents, ref_type) VALUES ('bad-tx', :a, 'debit', 500, 'test')"),
            {"a": acc},
        )
        await session.execute(
            text("INSERT INTO ledger_entries (transaction_id, account_id, direction, "
                 "amount_cents, ref_type) VALUES ('bad-tx', :a, 'credit', 499, 'test')"),
            {"a": ua},
        )
        with pytest.raises(Exception, match="unbalanced"):
            await session.commit()


async def test_resolution_funds_payout_above_trade_receipts(client, alice):
    market = await _create_market(client)
    await _buy(client, market["slug"], 10, side="yes")
    response = await creator_post(
        f"/api/markets/{market['slug']}/resolve", json={"outcome": "yes"},
    )
    assert response.status_code == 200, response.text
    async with engine.connect() as conn:
        market_id = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :slug"), {"slug": market["slug"]}
        )).scalar_one()
    assert await _ledger_balance(KIND_MARKET_ESCROW, market_id=market_id) == 0
    cash = await _ledger_balance(KIND_USER_CASH, user_id=alice["id"])
    assert cash > 100_000
    assert await _ledger_balance(KIND_SYSTEM) == -cash - 100_000  # creator's signup mint


async def test_reset_accounts_mint_and_burn(client, alice):
    m = await _create_market(client)
    await _buy(client, m["slug"], 30)
    r = await client.post("/api/account/reset")
    assert r.status_code == 200
    assert r.json()["user"]["balanceCents"] == 100_000
    rec = await _reconcile(client)
    assert rec["balanced"] is True
    assert rec["userProjectionMatches"] is True


async def test_leaderboard_and_portfolio_read_the_journal(client, alice, bob, user_client):
    ca = await user_client("alice@test.io")
    cb = await user_client("bob@test.io")
    m = await _create_market(ca)
    await _buy(ca, m["slug"], 50, side="yes")
    await _buy(cb, m["slug"], 25, side="no")

    board = (await client.get("/api/leaderboard")).json()["leaderboard"]
    assert len(board) == 3  # includes the separate market creator
    a = next(x for x in board if x["trader"] == "Alice")
    b = next(x for x in board if x["trader"] == "Bob")
    assert a["cashCents"] == 100_000 - 5_000
    assert a["mintedCents"] == 100_000
    assert a["realizedPnlCents"] == 0  # bought, sold nothing: spent, not lost
    assert a["volumeCents"] == 5_000
    assert b["volumeCents"] == 2_500
    assert board[0]["realizedPnlCents"] >= board[1]["realizedPnlCents"]

    p = (await ca.get("/api/portfolio")).json()
    assert p["cashCents"] == 95_000
    assert p["mintedCents"] == 100_000
    assert p["realizedPnlCents"] == 0
    assert len(p["positions"]) == 1
    pos = p["positions"][0]
    assert pos["side"] == "yes" and pos["shares"] > 0
    assert pos["status"] == "open"
    assert pos["pnlCents"] == pos["valueCents"] - pos["costCents"]
    assert p["positionsValueCents"] == pos["valueCents"]
    assert p["netWorthCents"] == p["cashCents"] + p["positionsValueCents"]

    import httpx

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as fresh:
        unauth = await fresh.get("/api/portfolio")
    assert unauth.status_code == 401


async def test_post_mint_and_burn_helpers(client, alice):
    from app.db import SessionFactory

    async with SessionFactory() as session, session.begin():
        await post_mint(session, alice["id"], 500, "test mint")
        await post_burn(session, alice["id"], 200, "test burn")
    assert await _ledger_balance(KIND_USER_CASH, user_id=alice["id"]) == 100_300
    assert await _ledger_balance(KIND_SYSTEM) == -100_300  # system absorbs the mint


async def test_realized_pnl_counts_only_what_was_sold(client, alice):
    """Everywhere it is shown: selling half realizes half, holding the rest
    realizes nothing, and realized + unrealized explains the net worth."""
    m = await _create_market(client)
    bought = await _buy(client, m["slug"], 100)
    held = bought["position"]["yes"]["shares"]
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "sell", "shares": round(held / 2, 4),
    })
    assert r.status_code == 200, r.text
    proceeds = r.json()["fill"]["amountCents"]

    p = (await client.get("/api/portfolio")).json()
    assert p["realizedPnlCents"] == pytest.approx(proceeds - 5_000, abs=1)
    unrealized = sum(x["pnlCents"] for x in p["positions"])
    assert p["netWorthCents"] == p["mintedCents"] + p["realizedPnlCents"] + unrealized

    board = (await client.get("/api/leaderboard")).json()["leaderboard"]
    profile = (await client.get(f"/api/users/id/{alice['id']}")).json()["user"]
    mine = next(e for e in board if e["id"] == alice["id"])
    assert mine["realizedPnlCents"] == profile["realizedPnlCents"] == p["realizedPnlCents"]


async def test_accounts_older_than_the_ledger_do_not_rank_by_their_balance(client, alice):
    """The seeded traders entered the ledger with a genesis entry, not a
    signup mint. Their balance is not profit."""
    async with engine.begin() as conn:
        uid = (await conn.execute(text(
            "INSERT INTO users (email, password_hash, display_name, balance_cents) "
            "VALUES ('old@test.io', '!', 'Old Timer', 90000) RETURNING id"))).scalar_one()
        account = (await conn.execute(text(
            "INSERT INTO ledger_accounts (kind, user_id) VALUES ('user_cash', :u) RETURNING id"),
            {"u": uid})).scalar_one()
        system = (await conn.execute(text(
            "SELECT id FROM ledger_accounts WHERE kind = 'system'"))).scalar_one()
        await conn.execute(text(
            "INSERT INTO ledger_entries (transaction_id, account_id, direction, amount_cents, "
            "ref_type) VALUES ('genesis', :a, 'debit', 90000, 'genesis'), "
            "('genesis', :s, 'credit', 90000, 'genesis')"), {"a": account, "s": system})
    m = await _create_market(client)
    async with engine.begin() as conn:  # the other $100 is in a position
        await conn.execute(text(
            "INSERT INTO positions (user_id, market_id, side, shares, cost_cents) "
            "SELECT :u, id, 'yes', 150, 10000 FROM markets WHERE slug = :s"),
            {"u": uid, "s": m["slug"]})

    board = (await client.get("/api/leaderboard")).json()["leaderboard"]
    old = next(e for e in board if e["trader"] == "Old Timer")
    assert old["mintedCents"] == 100_000
    assert old["realizedPnlCents"] == 0
    profile = (await client.get(f"/api/users/id/{uid}")).json()["user"]
    assert profile["realizedPnlCents"] == 0


async def test_partial_sells_keep_the_cost_of_the_rest(client, alice):
    m = await _create_market(client)
    shares = (await _buy(client, m["slug"], 100))["position"]["yes"]["shares"]
    left = shares
    for _ in range(2):  # sell half, then half of what is left
        left = round(left / 2, 4)
        r = await client.post(f"/api/markets/{m['slug']}/orders", json={
            "side": "yes", "action": "sell", "shares": left})
        assert r.status_code == 200, r.text
    assert r.json()["position"]["yes"]["costCents"] == pytest.approx(2_500, abs=2)


async def test_migration_rebuilds_wiped_cost_basis(client, alice, bob, user_client):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parents[1] / "alembic/versions/m0015_repair_cost_basis.py"
    spec = importlib.util.spec_from_file_location("m0015", path)
    m0015 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m0015)

    m = await _create_market(client)
    shares = (await _buy(client, m["slug"], 100))["position"]["yes"]["shares"]
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "sell", "shares": round(shares / 4, 4)})
    assert r.status_code == 200, r.text
    await _buy(client, m["slug"], 20)
    cb = await user_client("bob@test.io")
    await _buy(cb, m["slug"], 30, side="no")  # never sold: not touched
    await cb.aclose()

    async with engine.begin() as conn:
        await conn.execute(text("UPDATE positions SET cost_cents = 2000 WHERE side = 'yes'"))
        assert await conn.run_sync(m0015.repair) == 1
        costs = dict((await conn.execute(text("SELECT side, cost_cents FROM positions"))).all())
        assert costs == {"yes": 9_500, "no": 3_000}
        assert await conn.run_sync(m0015.repair) == 0  # safe to run twice


async def test_legs_post_in_one_statement_and_missing_accounts_are_created(client, alice, bob):
    mid = (await _create_market(client))["slug"]
    async with SessionFactory() as session:
        mid = (await session.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": mid})).scalar_one()
        legs = [
            Entry(KIND_USER_CASH, "debit", 7, user_id=bob["id"], ref_type="refund",
                  ref_market_id=mid, memo="first"),
            Entry(KIND_MARKET_ESCROW, "credit", 9, market_id=mid, ref_type="refund"),
            Entry(KIND_USER_CASH, "debit", 5, user_id=alice["id"], ref_type="refund"),
            Entry(KIND_USER_CASH, "debit", 1, user_id=bob["id"], ref_type="refund"),
            Entry(KIND_SYSTEM, "credit", 4, ref_type="refund"),
        ]
        sent = []

        def note(conn, cursor, statement, *_):
            sent.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", note)
        try:
            await post_entries(session, "new-escrow", legs)
            first, _ = len(sent), sent.clear()
            await post_entries(session, "all-known", legs)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", note)
        assert len(sent) == 1 < first  # the escrow account didn't exist at first

        for tx in ("new-escrow", "all-known"):
            rows = (await session.execute(text(
                "SELECT a.kind, a.user_id, a.market_id, e.direction, e.amount_cents, e.market_id, "
                "e.memo FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id "
                "WHERE e.transaction_id = :t ORDER BY e.id"), {"t": tx})).all()
            assert [tuple(r) for r in rows] == [
                (KIND_USER_CASH, bob["id"], None, "debit", 7, mid, "first"),
                (KIND_MARKET_ESCROW, None, mid, "credit", 9, mid, None),
                (KIND_USER_CASH, alice["id"], None, "debit", 5, None, None),
                (KIND_USER_CASH, bob["id"], None, "debit", 1, None, None),
                (KIND_SYSTEM, None, None, "credit", 4, None, None),
            ]
        await session.commit()  # the deferred balance check accepts both


async def test_two_first_trades_share_one_new_account(client, alice):
    """The second waits for the first one's account, then has to see it."""
    slug = (await _create_market(client))["slug"]
    async with SessionFactory() as one, SessionFactory() as two:
        mid = (await one.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug})).scalar_one()
        legs = [Entry(KIND_MARKET_ESCROW, "debit", 3, market_id=mid, ref_type="mint"),
                Entry(KIND_SYSTEM, "credit", 3, ref_type="mint")]
        await post_entries(one, "one", legs)
        waiting = asyncio.create_task(post_entries(two, "two", legs))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await one.commit()
        await asyncio.wait_for(waiting, timeout=5)
        await two.commit()
    assert await _ledger_balance(KIND_MARKET_ESCROW, market_id=mid) == 6


async def test_a_user_never_gets_a_second_cash_account(client, alice):
    slug = (await _create_market(client))["slug"]
    async with SessionFactory() as session, session.begin():
        mid = (await session.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug})).scalar_one()
        with pytest.raises(ValueError, match="not both"):
            await post_entries(session, "both", [
                Entry(KIND_USER_CASH, "debit", 1, user_id=alice["id"], market_id=mid,
                      ref_type="mint"),
                Entry(KIND_SYSTEM, "credit", 1, ref_type="mint"),
            ])
        assert (await session.execute(
            text("SELECT count(*) FROM ledger_accounts WHERE user_id = :u"),
            {"u": alice["id"]})).scalar_one() == 1
