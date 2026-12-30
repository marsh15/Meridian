"""Regression tests for the hardening pass: AMM extremes, hostile order
inputs, idempotent replay after close, account-reset market consistency,
session expiry, proxy-header rate limiting, and cross-topic candle
ordering. Each one pins a failure mode found in review."""

import asyncio
import json
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from app.amm import cost, price_yes, proceeds_for_shares, shares_for_dollars
from app.db import SessionFactory, engine
from app.market_lifecycle import close_market, settle_market
from app.routers.stream import _market_snapshot
from app.security import session_digest
from tests.helpers import creator_post, same_minute


@pytest.fixture
def one_minute(monkeypatch):
    """Hold the limiter's clock: a test that crosses into the next minute
    would start a fresh budget."""
    monkeypatch.setattr("app.ratelimit.time", SimpleNamespace(time=lambda: 1_000_000.0))

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")


async def _create_market(client, yes=50, question="Will the hardening tests pass by October 2026?"):
    r = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": FUTURE,
        "description": "d", "resolution": "r", "initialYes": yes,
    })
    assert r.status_code == 200, r.text
    return r.json()["market"]


async def _buy(client, slug, dollars, side="yes"):
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": side, "action": "buy", "dollarsCents": int(dollars * 100),
    })
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------- AMM extremes -------------------------------


def test_price_survives_extreme_quantity_gap():
    # gap ≈ 178k shares used to raise OverflowError in math.exp and 500
    # every read that computes a price
    assert price_yes(200_000, 0) == 1.0
    assert price_yes(0, 200_000) == 0.0
    # softmax rearrangement matches the naive formula in the safe band
    for qy, qn in [(0, 0), (120, -40), (500, 500), (-250, 900)]:
        assert abs(price_yes(qy, qn) - 1.0 / (1.0 + math.exp((qn - qy) / 250.0))) < 1e-12


async def test_extreme_gap_reaches_market_reads(client, alice):
    m = await _create_market(client, question="Will extreme-gap reads stay alive for the tests?")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE markets SET q_yes = 200000, q_no = 0 WHERE slug = :s"),
            {"s": m["slug"]},
        )
    r = await client.get("/api/markets")
    assert r.status_code == 200
    row = next(x for x in r.json()["markets"] if x["slug"] == m["slug"])
    assert row["price"] == 100


def test_fill_bracket_grows_past_naive_bound_at_price_extremes():
    # a 0.5¢ YES price (below the API's 5¢ floor, reachable by trading):
    # the true $1 fill is ~199 shares, past the old dollars*120 cap — the
    # buyer used to pay $1 for a $0.60 fill and never know
    from decimal import Decimal

    qy, qn = Decimal("-1323.3"), Decimal(0)
    assert abs(price_yes(qy, qn) - 0.005) < 0.001
    shares = shares_for_dollars(qy, qn, "yes", 1.0)
    assert float(shares) > 120.0
    spent = cost(float(qy) + float(shares), float(qn)) - cost(float(qy), float(qn))
    assert abs(spent - 1.0) < 1e-6  # pays for exactly what it gets


# ----------------------------- hostile inputs -------------------------------


async def test_sell_rejects_hostile_share_values(client, alice):
    m = await _create_market(client)
    await _buy(client, m["slug"], 50)
    # NaN/Infinity travel as bare literals (json.loads accepts them;
    # httpx's json= serializer refuses them, so send raw bodies)
    for raw in [b'{"side":"yes","action":"sell","shares":NaN}',
                b'{"side":"yes","action":"sell","shares":Infinity}']:
        r = await client.post(
            f"/api/markets/{m['slug']}/orders", content=raw,
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400, (raw, r.status_code, r.text)
    for bad in [1e18, -5.0, 0.0]:
        r = await client.post(f"/api/markets/{m['slug']}/orders", json={
            "side": "yes", "action": "sell", "shares": bad,
        })
        assert r.status_code == 400, (bad, r.status_code, r.text)


async def test_dust_sell_is_rejected_not_rounded_up(client, alice):
    m = await _create_market(client, question="Will dust stay unsellable for the tests?")
    buy = await _buy(client, m["slug"], 1)
    shares = buy["position"]["yes"]["shares"]
    # slice the position so proceeds round below 1¢: sell all but a sliver,
    # then sell the sliver — the sliver's proceeds must be refused
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "sell", "shares": shares,
    })
    assert r.status_code == 200
    # a position whose entire proceeds round to under 1¢ cannot exist here
    # (buys need ≥ $1), so pin the guard with a synthetic micro-sell:
    # selling 1e-10 shares of a real position is under a tenth of a cent
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 100_00,
    })
    assert r.status_code == 200
    r = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "sell", "shares": 1e-10,
    })
    assert r.status_code == 400
    assert "less than 1" in r.json()["error"]


async def test_replay_after_close_returns_original_fill(client, alice):
    m = await _create_market(client)
    key = "replay-after-close"
    r1 = await client.post(
        f"/api/markets/{m['slug']}/orders",
        json={"side": "yes", "action": "buy", "dollarsCents": 2_000},
        headers={"Idempotency-Key": key},
    )
    assert r1.status_code == 200

    async with engine.connect() as conn:
        mid = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": m["slug"]}
        )).scalar_one()
    assert await close_market(mid) is True

    # retries cluster at close time — the replay must still answer with
    # the stored fill, not "market closed"
    r2 = await client.post(
        f"/api/markets/{m['slug']}/orders",
        json={"side": "yes", "action": "buy", "dollarsCents": 2_000},
        headers={"Idempotency-Key": key},
    )
    assert r2.status_code == 200, r2.text
    assert r1.json() == r2.json()
    # while a genuinely new order is refused
    r3 = await client.post(f"/api/markets/{m['slug']}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 2_000,
    })
    assert r3.status_code == 400


# --------------------------- account reset sanity ---------------------------


async def _market_q(slug):
    async with engine.connect() as conn:
        row = (await conn.execute(
            text("SELECT q_yes, q_no FROM markets WHERE slug = :s"), {"s": slug}
        )).one()
    return row.q_yes, row.q_no


async def test_reset_sells_back_and_leaves_market_consistent(client, alice):
    m = await _create_market(client, yes=50)
    q0 = await _market_q(m["slug"])
    price0 = (await client.get(f"/api/markets/{m['slug']}")).json()["market"]["price"]

    await _buy(client, m["slug"], 40)
    q1 = await _market_q(m["slug"])
    assert q1[0] > q0[0]  # the buy really moved the book

    r = await client.post("/api/account/reset")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["balanceCents"] == 100_000

    # the AMM book and price are rebased exactly — no phantom inventory
    assert await _market_q(m["slug"]) == q0
    price_now = (await client.get(f"/api/markets/{m['slug']}")).json()["market"]["price"]
    assert price_now == price0

    detail = (await client.get(f"/api/markets/{m['slug']}")).json()["market"]
    assert detail["yourPosition"]["yes"]["shares"] == 0

    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] and rec["userProjectionMatches"]


async def test_reset_is_rate_limited(client, alice, fake_redis, one_minute, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "account_resets_per_hour", 2)
    for _ in range(2):
        r = await client.post("/api/account/reset")
        assert r.status_code == 200
    r = await client.post("/api/account/reset")
    assert r.status_code == 429
    assert r.headers.get("retry-after")


async def test_expired_market_reads_closed_without_worker(client, alice):
    market = await _create_market(client)
    slug = market["slug"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE markets SET closes_at = now() - interval '1 second' WHERE slug = :slug"),
            {"slug": slug},
        )

    detail = (await client.get(f"/api/markets/{slug}")).json()["market"]
    listed = (await client.get("/api/markets")).json()["markets"][0]
    assert detail["status"] == listed["status"] == (await _market_snapshot(slug))["status"] == (
        "closed"
    )


async def test_reset_prices_both_sides_sequentially(client, alice):
    market = await _create_market(client)
    slug = market["slug"]
    await _buy(client, slug, 40, side="yes")
    await _buy(client, slug, 40, side="no")
    async with engine.connect() as conn:
        market_id = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :slug"), {"slug": slug}
        )).scalar_one()
        holdings = dict((await conn.execute(
            text("SELECT side, shares FROM positions WHERE market_id = :id"), {"id": market_id}
        )).all())
    yes, no = await _market_q(slug)

    response = await client.post("/api/account/reset")
    assert response.status_code == 200, response.text

    async with engine.connect() as conn:
        sells = dict((await conn.execute(
            text("SELECT side, amount_cents FROM trades WHERE market_id = :id AND action = 'sell'"),
            {"id": market_id},
        )).all())
    assert sells == {
        "no": int(proceeds_for_shares(yes, no, "no", holdings["no"]) * 100),
        "yes": int(proceeds_for_shares(yes, no - holdings["no"], "yes", holdings["yes"]) * 100),
    }
    detail = (await client.get(f"/api/markets/{slug}")).json()["market"]
    assert detail["status"] == "open"
    await _assert_balanced(client)


async def _assert_balanced(client):
    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] and rec["userProjectionMatches"]


@pytest.mark.parametrize("by_clock", [False, True])
async def test_closed_holding_blocks_entire_reset_until_settlement(client, alice, by_clock):
    first = (await _create_market(client))["slug"]
    slug = (await _create_market(client, question="Will this market settle later?"))["slug"]
    await _buy(client, first, 10)
    await _buy(client, slug, 20)
    async with engine.begin() as conn:
        mid = await conn.scalar(text("SELECT id FROM markets WHERE slug=:s"), {"s": slug})
        if by_clock:
            await conn.execute(text("UPDATE markets SET closes_at=now() WHERE id=:m"), {"m": mid})
    if not by_clock:
        await close_market(mid)
    before = (await client.get("/api/portfolio")).json()
    books = [await _market_q(s) for s in (first, slug)]
    blocked = await client.post("/api/account/reset")
    assert blocked.status_code == 409
    assert "Will this market settle later?" in blocked.json()["error"]
    assert (await client.get("/api/portfolio")).json() == before
    assert [await _market_q(s) for s in (first, slug)] == books
    detail = (await client.get(f"/api/markets/{slug}")).json()["market"]
    assert detail["status"] == "closed"
    await _assert_balanced(client)
    await settle_market(mid, "yes")
    reset = await client.post("/api/account/reset")
    assert reset.json()["user"]["balanceCents"] == 100_000
    await _assert_balanced(client)


async def test_sell_only_credits_whole_cents(client, alice):
    slug = (await _create_market(client))["slug"]
    buy = await _buy(client, slug, 1)
    url = f"/api/markets/{slug}/orders"
    order = {"side": "yes", "action": "sell"}
    # At just over 50 cents per share, these sales are worth ~0.75 and ~1.75 cents.
    dust = await client.post(url, json={**order, "shares": 0.015})
    assert dust.status_code == 400
    sold = await client.post(url, json={**order, "shares": 0.035})
    assert sold.json()["fill"]["amountCents"] == 1
    assert sold.json()["balanceCents"] == buy["balanceCents"] + 1
    await _assert_balanced(client)


async def test_reset_clears_subcent_remainder_without_credit(client, alice):
    slug = (await _create_market(client))["slug"]
    original = await _market_q(slug)
    buy = await _buy(client, slug, 1)
    sale = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "yes", "action": "sell", "shares": buy["position"]["yes"]["shares"] - 0.015,
    })
    assert sale.json()["fill"]["amountCents"] == 99
    reset = await client.post("/api/account/reset")
    assert reset.json()["user"]["balanceCents"] == 100_000
    assert await _market_q(slug) == original
    portfolio = (await client.get("/api/portfolio")).json()
    assert portfolio["realizedPnlCents"] == -1
    await _assert_balanced(client)


async def test_racing_orders_reset_and_settlement(client, alice):
    slug = (await _create_market(client))["slug"]
    await _buy(client, slug, 20)
    async with engine.connect() as conn:
        mid = await conn.scalar(text("SELECT id FROM markets WHERE slug=:s"), {"s": slug})
    url = f"/api/markets/{slug}/orders"
    async with asyncio.timeout(10):
        buy, sell, reset, *_ = await asyncio.gather(
            client.post(url, json={"side": "no", "action": "buy", "dollarsCents": 500}),
            client.post(url, json={"side": "yes", "action": "sell", "shares": 1}),
            client.post("/api/account/reset"),
            settle_market(mid, "yes"), settle_market(mid, "yes"),
        )
    for response in (buy, sell):
        if response.status_code != 200:
            assert response.status_code == 400
            assert "resolved" in response.text or "many shares" in response.text
    assert reset.status_code == 200
    async with engine.connect() as conn:
        assert await conn.scalar(text(
            "SELECT count(*) FROM positions WHERE market_id=:m AND shares>0"
        ), {"m": mid}) == 0
        assert await conn.scalar(text(
            "SELECT count(*) FROM outbox_events WHERE event_type='MarketResolved'"
        )) == 1
    await _assert_balanced(client)



# ------------------------------ sessions/auth -------------------------------


async def test_expired_session_token_is_refused(client, alice):
    token = "expired-token-for-tests"
    async with SessionFactory() as session:
        await session.execute(
            text("INSERT INTO sessions (token_hash, user_id, expires_at) "
                 "VALUES (:t, :u, now() - interval '1 minute')"),
            {"t": session_digest(token), "u": alice["id"]},
        )
        await session.commit()
    me = await client.get("/api/auth/me", headers={"Cookie": f"meridian_session={token}"})
    assert me.json()["user"] is None
    portfolio = await client.get("/api/portfolio", headers={"Cookie": f"meridian_session={token}"})
    assert portfolio.status_code == 401


async def test_reconcile_requires_auth(client, alice):

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as fresh:
        r = await fresh.get("/api/ledger/reconcile")
    assert r.status_code == 401


async def test_login_unknown_email_is_plain_401(client, alice):
    r = await client.post("/api/auth/login", json={
        "email": "nobody@test.io", "password": "wrong-password",
    })
    assert r.status_code == 401
    assert "Wrong email or password" in r.json()["error"]


# --------------------------- rate-limit spoofing ----------------------------


async def test_forwarded_header_spoofing_does_not_bypass_limits(
    client, fake_redis, one_minute, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_requests_per_minute", 2)
    # rotating X-Forwarded-For per request must not mint fresh limit keys
    # when proxy headers aren't trusted (the default)
    for i in range(3):
        r = await client.post(
            "/api/auth/login",
            json={"email": f"x{i}@test.io", "password": "wrong-password"},
            headers={"X-Forwarded-For": f"10.0.0.{i}"},
        )
        if i < 2:
            assert r.status_code == 401
        else:
            assert r.status_code == 429


async def test_proxy_headers_honored_when_trusted(client, fake_redis, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_requests_per_minute", 2)
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    for i in range(3):  # distinct trusted XFF values → distinct keys
        r = await client.post(
            "/api/auth/login",
            json={"email": f"y{i}@test.io", "password": "wrong-password"},
            headers={"X-Forwarded-For": f"10.1.0.{i}"},
        )
        assert r.status_code == 401  # never limited


async def test_untrusted_fly_header_cannot_bypass_render_limits(
    client, fake_redis, one_minute, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_requests_per_minute", 2)
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    for i in range(3):
        r = await client.post(
            "/api/auth/login", json={"email": "x@test.io", "password": "wrong-password"},
            headers={"X-Forwarded-For": "192.0.2.1", "Fly-Client-IP": f"10.0.0.{i}"},
        )
        assert r.status_code == (401 if i < 2 else 429)


# --------------------------- candle ordering guard --------------------------


async def test_late_trade_cannot_overwrite_settlement_candle(client, alice):
    from consumers import candles

    m = await _create_market(client, question="Will the candle guard pass by October 2026?")
    await _buy(client, m["slug"], 20)
    res = await creator_post(f"/api/markets/{m['slug']}/resolve", json={"outcome": "yes"})
    assert res.status_code == 200
    await same_minute(m["slug"])

    async with engine.connect() as conn:
        mid = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": m["slug"]}
        )).scalar_one()
        events = (await conn.execute(
            text("SELECT o.id, o.aggregate, o.event_type, o.payload, o.created_at, "
                 "m.id AS market_id FROM outbox_events o "
                 "LEFT JOIN markets m ON 'market:' || m.slug = o.aggregate "
                 "WHERE o.event_type IN ('TradeExecuted', 'MarketResolved') ORDER BY o.id")
        )).mappings().all()
    from relay.main import build_message

    evs = [json.loads(json.dumps(build_message(r))) for r in events]
    resolve_ev = next(e for e in evs if e["type"] == "MarketResolved")
    trade_evs = [e for e in evs if e["type"] == "TradeExecuted"]

    # deliver resolve FIRST (cross-topic reordering), then the pre-resolution
    # trades — the settlement candle must survive
    for ev in [resolve_ev, *trade_evs]:
        async with SessionFactory() as session, session.begin():
            await candles.handle(session, ev)
    async with engine.connect() as conn:
        rows = (await conn.execute(
            text("SELECT close_cents, trades FROM candles_1m WHERE market_id = :m "
                 "ORDER BY bucket_start"), {"m": mid}
        )).all()
    assert rows, "resolve should have written the settlement candle"
    assert rows[-1].close_cents == 100
    # the late trade is real volume; only its price must not win
    assert sum(r.trades for r in rows) == len(trade_evs)
