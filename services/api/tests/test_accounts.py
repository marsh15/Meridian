"""Sessions, resets and database connections: what one request must not
leave behind for the next."""

import asyncio

import pytest
from sqlalchemy import text

from app import market_lifecycle, ratelimit
from app.config import settings
from app.db import engine
from tests.helpers import creator_post

COOKIE = settings.session_cookie


async def _scalar(query):
    async with engine.connect() as conn:
        return await conn.scalar(text(query))


async def test_signing_out_ends_only_this_device(client, alice, user_client):
    phone, laptop = await user_client("ALICE@test.io"), await user_client("alice@test.io")
    stolen = phone.cookies[COOKIE]
    assert (await phone.post("/api/auth/logout")).status_code == 200
    phone.cookies.set(COOKIE, stolen)
    assert (await phone.get("/api/auth/me")).json() == {"user": None}
    assert (await phone.post("/api/account/reset")).status_code == 401
    assert (await laptop.get("/api/auth/me")).json()["user"]["id"] == alice["id"]
    await phone.aclose()
    await laptop.aclose()


async def test_the_session_cookie_is_out_of_reach_of_scripts_and_other_sites(
        client, alice, monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", True)
    r = await client.post("/api/auth/login", json={"email": alice["email"], "password": "secret1"})
    flags = {p.strip().lower() for p in r.headers["set-cookie"].split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax", "path=/"} <= flags
    assert "token" not in r.text


async def test_a_failed_login_leaves_the_current_session_alone(client, alice):
    r = await client.post("/api/auth/login", json={"email": alice["email"], "password": "wrong"})
    assert r.status_code == 401 and "set-cookie" not in r.headers
    assert (await client.get("/api/auth/me")).json()["user"]["id"] == alice["id"]


async def test_a_double_submitted_signup_makes_one_account_with_one_grant(client):
    body = {"email": "twice@test.io", "password": "secret1", "displayName": "Twice"}
    rs = await asyncio.gather(*(client.post("/api/auth/signup", json=body) for _ in range(4)))
    assert sorted(r.status_code for r in rs) == [200, 409, 409, 409]
    assert await _scalar("SELECT count(*) FROM users") == 1
    assert await _scalar("SELECT count(*) FROM ledger_entries WHERE memo = 'signup bonus'") == 2


async def test_resets_sent_together_grant_the_money_once(client, alice):
    r = await creator_post("/api/markets", json={
        "question": "Will a reset only count once?", "category": "Tech",
        "closesAt": "2099-01-01", "initialYes": 50})
    slug = r.json()["market"]["slug"]
    for side in ("yes", "no"):
        r = await client.post(f"/api/markets/{slug}/orders", json={
            "side": side, "action": "buy", "dollarsCents": 40_000})
        assert r.status_code == 200, r.text
    rs = await asyncio.gather(*(client.post("/api/account/reset") for _ in range(3)))
    assert [r.status_code for r in rs] == [200] * 3
    assert {r.json()["user"]["balanceCents"] for r in rs} == {settings.start_balance_cents}
    assert await _scalar("SELECT count(*) FROM trades WHERE action = 'sell'") == 2
    assert await _scalar("SELECT count(DISTINCT transaction_id) FROM ledger_entries "
                         "WHERE memo = 'account reset'") <= 1
    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] and rec["userProjectionMatches"]


async def test_resetting_an_untouched_account_changes_nothing(client, alice):
    entries = await _scalar("SELECT count(*) FROM ledger_entries")
    assert (await client.post("/api/account/reset")).status_code == 200
    assert await _scalar("SELECT count(*) FROM ledger_entries") == entries


async def test_refused_and_abandoned_requests_give_their_connection_back(client, alice):
    r = await creator_post("/api/markets", json={
        "question": "Will every connection come home?", "category": "Tech",
        "closesAt": "2099-01-01", "initialYes": 50})
    slug = r.json()["market"]["slug"]
    order = {"side": "yes", "action": "buy", "dollarsCents": 100}
    refused = [
        ("POST", f"/api/markets/{slug}/orders", {**order, "dollarsCents": 10**9}, 400),
        ("POST", f"/api/markets/{slug}/orders", {**order, "action": "sell", "shares": 1}, 400),
        ("POST", "/api/markets/missing/orders", order, 404),
        ("POST", f"/api/markets/{slug}/resolve", {"outcome": "yes"}, 403),
        ("POST", f"/api/markets/{slug}/cancel", {}, 403),
        ("POST", "/api/auth/login", {"email": "x@test.io", "password": "nope"}, 401),
        ("POST", "/api/auth/signup", {"email": alice["email"], "password": "secret1"}, 409),
        ("GET", "/api/markets/missing", None, 404),
        ("GET", "/api/users/id/999", None, 404),
        ("GET", "/api/users/id/abc", None, 404),
        ("GET", "/api/users/id/99999999999", None, 404),
    ]
    size = engine.pool.size() + engine.pool._max_overflow
    # more refusals than the pool has connections: a leak would hang here
    async with asyncio.timeout(30):
        for method, url, body, status in refused:
            rs = await asyncio.gather(*(client.request(method, url, json=body)
                                        for _ in range(size // len(refused) + 2)))
            assert {r.status_code for r in rs} == {status}, (url, rs[0].text)
            assert engine.pool.checkedout() == 0, url

        # orders whose browser went away while they waited for the market
        async with engine.begin() as conn:
            await conn.execute(text("SELECT id FROM markets FOR UPDATE"))
            waiting = [asyncio.create_task(client.post(f"/api/markets/{slug}/orders", json=order))
                       for _ in range(5)]
            while engine.pool.checkedout() < 6:
                await asyncio.sleep(0.01)
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            # SQLAlchemy shields the close from the cancellation, so it can
            # finish just after the request. A leak would never get there.
            while engine.pool.checkedout() > 1:
                await asyncio.sleep(0.01)
    assert engine.pool.checkedout() == 0
    assert await _scalar("SELECT count(*) FROM trades") == 0
    ratelimit._local.clear()
    r = await client.post(f"/api/markets/{slug}/orders", json=order)
    assert r.status_code == 200, r.text


async def test_lifecycle_loop_recovers_when_the_database_comes_back(client, monkeypatch):
    # `client` cleans up: the failures below are recorded in app_errors
    calls = 0
    recovered = asyncio.Event()

    async def sweep():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ConnectionError("database is away")
        recovered.set()
        return {"closed": 0, "cancelled": 0}

    real_sleep = asyncio.sleep
    monkeypatch.setattr(market_lifecycle, "sweep_once", sweep)
    monkeypatch.setattr(market_lifecycle.asyncio, "sleep", lambda _s: real_sleep(0))
    loop = asyncio.create_task(market_lifecycle.lifecycle_loop())
    async with asyncio.timeout(5):
        await recovered.wait()
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
