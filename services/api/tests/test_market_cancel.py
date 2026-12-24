"""Cancellation (Phase 7.7/7.8): abandoned or ambiguous markets are voided
and every open position is refunded its cost basis. The ledger stays
balanced, the book is cleared, trading and resolution are refused after,
and the lifecycle sweep closes due markets and cancels abandoned ones."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.config import settings
from app.db import engine
from app.market_lifecycle import LifecycleError, cancel_market, settle_market, sweep_once
from tests.helpers import creator_post

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")


async def _create_market() -> dict:
    r = await creator_post("/api/markets", json={
        "question": "Will the cancellation tests pass by October 2026?",
        "category": "Tech", "closesAt": FUTURE,
        "description": "d", "resolution": "r", "initialYes": 50,
    })
    assert r.status_code == 200, r.text
    return r.json()["market"]


async def _scalar(sql: str, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def _market_id(slug: str) -> int:
    return await _scalar("SELECT id FROM markets WHERE slug = :s", s=slug)


async def _set_close(slug: str, delta: timedelta) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE markets SET closes_at = :t WHERE slug = :s"),
            {"t": datetime.now(UTC) + delta, "s": slug},
        )


async def _balance(client) -> int:
    return (await client.get("/api/auth/me")).json()["user"]["balanceCents"]


async def _assert_books_balanced(client) -> None:
    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] is True
    assert rec["userProjectionMatches"] is True


async def test_cancel_refunds_cost_basis_and_clears_escrow(client, alice, bob, user_client):
    m = await _create_market()
    slug = m["slug"]
    ca, cb = await user_client("alice@test.io"), await user_client("bob@test.io")

    r = await ca.post(f"/api/markets/{slug}/orders",
                      json={"side": "yes", "action": "buy", "dollarsCents": 5_000})
    assert r.status_code == 200, r.text
    shares = r.json()["position"]["yes"]["shares"]
    r = await cb.post(f"/api/markets/{slug}/orders",
                      json={"side": "no", "action": "buy", "dollarsCents": 3_000})
    assert r.status_code == 200, r.text
    # a partial sell keeps its proceeds; only the cost still at risk is refunded
    r = await ca.post(f"/api/markets/{slug}/orders",
                      json={"side": "yes", "action": "sell", "shares": round(shares / 2, 4)})
    assert r.status_code == 200, r.text
    alice_cost = r.json()["position"]["yes"]["costCents"]
    assert alice_cost == 2_500  # half sold, half the cost stays at risk
    alice_before, bob_before = await _balance(ca), await _balance(cb)

    out = await cancel_market(await _market_id(slug), "creator")
    assert out["market"]["status"] == "cancelled"
    assert out["market"]["outcome"] is None
    assert out["market"]["autoCancelAt"] is None

    assert await _balance(ca) == alice_before + alice_cost
    assert await _balance(cb) == bob_before + 3_000
    assert await _scalar(
        "SELECT COALESCE(SUM(shares), 0) + COALESCE(SUM(cost_cents), 0) FROM positions "
        "WHERE market_id = :m", m=await _market_id(slug)) == 0
    # escrow drained: refunds plus the residual settle against the system account
    assert await _scalar(
        "SELECT COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_cents "
        "ELSE -e.amount_cents END), 0) FROM ledger_entries e "
        "JOIN ledger_accounts a ON a.id = e.account_id "
        "WHERE a.kind = 'market_escrow' AND a.market_id = :m", m=await _market_id(slug)) == 0
    assert await _scalar(
        "SELECT COUNT(*) FROM outbox_events WHERE event_type = 'MarketCancelled'") == 1
    await _assert_books_balanced(client)

    # replay is a no-op: nobody is refunded twice
    again = await cancel_market(await _market_id(slug), "operator")
    assert again["market"]["status"] == "cancelled"
    assert await _balance(cb) == bob_before + 3_000

    # no trading, no resolution afterwards
    r = await cb.post(f"/api/markets/{slug}/orders",
                      json={"side": "no", "action": "buy", "dollarsCents": 100})
    assert r.status_code == 400 and "cancelled" in r.json()["error"]
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 400 and "cancelled" in r.json()["error"]
    try:
        await settle_market(await _market_id(slug), "yes")
        reason = None
    except LifecycleError as err:
        reason = err.reason
    assert reason == "cancelled"

    detail = (await client.get(f"/api/markets/{slug}")).json()
    assert detail["market"]["status"] == "cancelled"
    candles = (await client.get(f"/api/markets/{slug}/candles?range=all")).json()
    assert any(mk["kind"] == "cancelled" for mk in candles["markers"])
    await ca.aclose()
    await cb.aclose()


async def test_resolved_market_cannot_be_cancelled(client, alice):
    m = await _create_market()
    mid = await _market_id(m["slug"])
    await settle_market(mid, "no")
    try:
        await cancel_market(mid, "operator")
        reason = None
    except LifecycleError as err:
        reason = err.reason
    assert reason == "already_resolved"
    r = await creator_post(f"/api/markets/{m['slug']}/cancel")
    assert r.status_code == 400


async def test_only_creator_can_cancel_via_api(client, alice):
    m = await _create_market()
    r = await client.post(f"/api/markets/{m['slug']}/cancel")
    assert r.status_code == 403
    r = await creator_post(f"/api/markets/{m['slug']}/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["market"]["status"] == "cancelled"


async def test_sweep_closes_due_and_cancels_abandoned(client, alice, monkeypatch):
    monkeypatch.setattr(settings, "settlement_mode", "inline")
    live, due, abandoned = await _create_market(), await _create_market(), await _create_market()
    assert live["autoCancelAt"] is not None
    await _set_close(due["slug"], -timedelta(hours=1))
    await _set_close(abandoned["slug"],
                     -timedelta(days=settings.market_abandon_after_days, hours=1))

    done = await sweep_once()
    assert done == {"closed": 1, "cancelled": 1}
    status = "SELECT status FROM markets WHERE slug = :s"
    assert await _scalar(status, s=live["slug"]) == "open"
    assert await _scalar(status, s=due["slug"]) == "closed"
    assert await _scalar(status, s=abandoned["slug"]) == "cancelled"
    assert await _scalar(
        "SELECT COUNT(*) FROM outbox_events WHERE event_type = 'MarketClosed'") == 1

    # a second pass finds nothing left to do
    assert await sweep_once() == {"closed": 0, "cancelled": 0}
    await _assert_books_balanced(client)


async def test_sweep_leaves_closing_to_temporal(client, alice, monkeypatch):
    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    due = await _create_market()
    await _set_close(due["slug"], -timedelta(hours=1))
    assert await sweep_once() == {"closed": 0, "cancelled": 0}
    assert await _scalar("SELECT status FROM markets WHERE slug = :s", s=due["slug"]) == "open"


async def test_reset_blocked_while_holding_unresolved_closed_market(client, alice, user_client):
    m = await _create_market()
    ca = await user_client("alice@test.io")
    r = await ca.post(f"/api/markets/{m['slug']}/orders",
                      json={"side": "yes", "action": "buy", "dollarsCents": 1_000})
    assert r.status_code == 200, r.text
    await _set_close(m["slug"], -timedelta(hours=1))

    r = await ca.post("/api/account/reset")
    assert r.status_code == 409
    assert "settle" in r.json()["error"]

    # once the market is cancelled the position is gone and reset works
    await cancel_market(await _market_id(m["slug"]), "abandoned")
    r = await ca.post("/api/account/reset")
    assert r.status_code == 200, r.text
    await ca.aclose()
