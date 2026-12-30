"""Payout batching preserves journal attribution and transactional behavior."""

import asyncio

from sqlalchemy import text

from app.db import SessionFactory
from app.ledger import post_payouts
from app.market_lifecycle import _pay_and_clear_book
from tests.test_lifecycle import _create_market, _market_id


async def test_batch_order_precision_filtering_and_rollback(client, alice, bob):
    market = await _create_market(client)
    mid = await _market_id(market["slug"])
    big = 2**53 + 1
    async with SessionFactory() as session:
        await session.execute(text(
            "INSERT INTO positions (user_id, market_id, side, shares, cost_cents) "
            "VALUES (:uid, :mid, 'yes', 2, 50)"
        ), {"uid": alice["id"], "mid": mid})
        await session.commit()
        before = (await session.execute(text(
            "SELECT balance_cents FROM users WHERE id = :id"), {"id": alice["id"]}
        )).scalar_one()
        bob_before = (await session.execute(text(
            "SELECT balance_cents FROM users WHERE id = :id"), {"id": bob["id"]}
        )).scalar_one()
        await _pay_and_clear_book(
            session, mid, [(alice["id"], big), (bob["id"], 0),
                           (alice["id"], 7), (bob["id"], -3)],
            ref_type="refund", memo="batch test",
        )
        rows = (await session.execute(text(
            "SELECT a.user_id, e.direction, e.amount_cents, e.ref_type, e.market_id, "
            "e.memo, e.transaction_id FROM ledger_entries e "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE e.ref_type = 'refund' ORDER BY e.id"
        ))).all()
        assert [(r.user_id, r.direction, r.amount_cents) for r in rows] == [
            (alice["id"], "debit", big), (alice["id"], "debit", 7),
            (None, "credit", big + 7),
        ]
        assert all(r.ref_type == "refund" and r.market_id == mid and r.memo == "batch test"
                   and r.transaction_id == rows[0].transaction_id for r in rows)
        balance = (await session.execute(text(
            "SELECT balance_cents FROM users WHERE id = :id"), {"id": alice["id"]}
        )).scalar_one()
        assert balance == before + big + 7
        # an amount the journal skips must not move the balance either
        assert (await session.execute(text(
            "SELECT balance_cents FROM users WHERE id = :id"), {"id": bob["id"]}
        )).scalar_one() == bob_before
        assert (await session.execute(text(
            "SELECT shares, cost_cents FROM positions WHERE user_id = :uid AND market_id = :mid"
        ), {"uid": alice["id"], "mid": mid})).one() == (0, 0)
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await session.rollback()
        assert (await session.execute(text(
            "SELECT balance_cents FROM users WHERE id = :id"), {"id": alice["id"]}
        )).scalar_one() == before
        assert (await session.execute(text(
            "SELECT count(*) FROM ledger_entries WHERE ref_type = 'refund'"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT shares, cost_cents FROM positions WHERE user_id = :uid AND market_id = :mid"
        ), {"uid": alice["id"], "mid": mid})).one() == (2, 50)
        await post_payouts(session, mid, [(alice["id"], 0), (bob["id"], -3)])
        assert (await session.execute(text(
            "SELECT count(*) FROM ledger_entries WHERE ref_type = 'payout'"
        ))).scalar_one() == 0


async def test_account_creation_conflict_becomes_visible(client, alice):
    market = await _create_market(client)
    mid = await _market_id(market["slug"])
    async with SessionFactory() as owner, SessionFactory() as payer:
        uid = (await owner.execute(text(
            "INSERT INTO users (email, password_hash, display_name) "
            "VALUES ('batch-race@test.io', '!', 'Batch race') RETURNING id"
        ))).scalar_one()
        await owner.commit()
        await owner.execute(text(
            "INSERT INTO ledger_accounts (kind, user_id) VALUES ('user_cash', :uid)"
        ), {"uid": uid})
        pid = (await payer.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        task = asyncio.create_task(post_payouts(payer, mid, [(uid, 17)]))
        try:
            async def wait_for_lock():
                async with SessionFactory() as observer:
                    while True:
                        waiting = (await observer.execute(text(
                            "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                        ), {"pid": pid})).scalar_one()
                        if waiting:
                            return
                        await asyncio.sleep(0.01)
            await asyncio.wait_for(wait_for_lock(), timeout=5)
            await owner.commit()
            await asyncio.wait_for(task, timeout=5)
            await payer.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            assert (await payer.execute(text(
                "SELECT count(*) FROM ledger_entries e JOIN ledger_accounts a "
                "ON a.id = e.account_id WHERE a.user_id = :uid AND e.amount_cents = 17"
            ), {"uid": uid})).scalar_one() == 1
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await payer.rollback()
