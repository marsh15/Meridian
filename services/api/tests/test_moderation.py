"""Reports, hidden markets, the error log and /api/status."""

import asyncio
import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import admin, error_log
from app.db import SessionFactory, engine
from app.main import app
from app.outbox_cleanup import purge_published
from app.routers.markets import reset_categories_memo
from app.routers.status import reset_status_memo
from consumers import analytics
from relay.main import build_message, claim_batch
from tests.test_market_cancel import (
    _assert_books_balanced,
    _balance,
    _create_market,
    _scalar,
    _set_close,
)


@pytest.fixture(autouse=True)
def _fresh_memos():
    reset_status_memo()
    reset_categories_memo()
    yield
    reset_status_memo()
    reset_categories_memo()


@pytest.fixture
def run_admin(monkeypatch):
    """The commands, without the engine shutdown that ends a real run."""
    class Engine:
        async def dispose(self):
            pass
    monkeypatch.setattr(admin, "engine", Engine())
    return lambda *argv: admin._main(list(argv))


async def _report(client, slug, **body):
    return await client.post(f"/api/markets/{slug}/report", json={"reason": "spam", **body})


async def test_report_needs_an_account_and_a_known_reason(client, alice, user_client):
    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    client.cookies.clear()
    assert (await _report(client, slug)).status_code == 401
    assert (await _report(ca, slug, reason="boring")).status_code == 400
    assert (await _report(ca, slug, details="x" * 501)).status_code == 400
    assert (await _report(ca, "no-such-market")).status_code == 404
    assert await _scalar("SELECT COUNT(*) FROM market_reports") == 0


async def test_reports_count_once_per_person_and_can_be_dismissed(
        alice, user_client, run_admin, capsys, client):
    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    for _ in range(2):
        assert (await _report(ca, slug, details="\x1b[2Jlook")).json() == {"ok": True}
    assert (await client.get("/api/status")).json()["reportedMarkets"] == 1

    assert await run_admin("reports") == 0
    shown = capsys.readouterr().out
    assert slug in shown and "\x1b" not in shown
    await run_admin("dismiss", slug)
    assert "dismissed 1 report(s)" in capsys.readouterr().out
    await run_admin("reports")
    assert "no open reports" in capsys.readouterr().out

    # the reader is thanked for this one too, so it has to arrive
    assert (await _report(ca, slug, reason="personal", details="my address")).status_code == 200
    await run_admin("reports")
    assert "personal" in (shown := capsys.readouterr().out) and "my address" in shown
    assert await _scalar("SELECT COUNT(*) FROM market_reports") == 1
    assert (await client.get(f"/api/markets/{slug}")).status_code == 200


async def test_hiding_refunds_holders_and_leaves_every_page(
        client, alice, user_client, run_admin):
    m = await _create_market()
    slug = m["slug"]
    ca = await user_client("alice@test.io")
    before = await _balance(ca)
    r = await ca.post(f"/api/markets/{slug}/orders",
                      json={"side": "yes", "action": "buy", "dollarsCents": 5000})
    assert r.status_code == 200, r.text
    await _report(ca, slug)
    order = {"json": {"side": "yes", "action": "buy", "dollarsCents": 1000},
             "headers": {"Idempotency-Key": "sent-before"}}
    assert (await ca.post(f"/api/markets/{slug}/orders", **order)).status_code == 200

    for _ in range(2):  # safe to repeat
        assert await run_admin("hide", slug) == 0
    reset_categories_memo()

    assert await _balance(ca) == before
    await _assert_books_balanced(ca)
    assert (await client.get(f"/api/markets/{slug}")).status_code == 404
    async with asyncio.timeout(10):  # an open stream would never end
        assert (await client.get(f"/api/markets/{slug}/stream")).status_code == 404
    assert (await ca.post(f"/api/markets/{slug}/orders", **order)).status_code == 404
    assert (await _report(ca, slug)).status_code == 404
    assert (await client.get("/api/markets")).json()["markets"] == []
    assert (await client.get("/api/markets", params={"q": "cancellation"})).json()["markets"] == []
    assert (await client.get("/api/categories")).json()["categories"] == []
    uid = await _scalar("SELECT id FROM users WHERE email = 'alice@test.io'")
    assert (await client.get(f"/api/users/id/{uid}")).json()["recentTrades"] == []
    assert (await client.get("/api/status")).json()["reportedMarkets"] == 0


async def test_a_live_market_cannot_be_hidden_directly():
    slug = (await _create_market())["slug"]
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE markets SET hidden_at = now() WHERE slug = :s"), {"s": slug})


async def test_status_names_what_is_failing(client, alice):
    from datetime import timedelta

    ok = await client.get("/api/status")
    assert ok.status_code == 200 and ok.json()["ok"] is True

    slug = (await _create_market())["slug"]
    await _set_close(slug, timedelta(hours=-1))  # nothing swept it
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE users SET balance_cents = balance_cents + 1 WHERE email = 'alice@test.io'"))
    assert (await client.get("/api/status")).status_code == 200  # shared for a minute
    reset_status_memo()
    bad = await client.get("/api/status")
    assert bad.status_code == 503
    assert bad.json()["checks"] == {
        "ledger": "failing", "marketClosing": "failing", "errors": "ok", "responses": "ok",
        "speed": "ok", "databaseRoom": "ok", "ai": "ok"}


async def test_unhandled_errors_are_recorded_without_request_data(
        client, monkeypatch, run_admin, capsys):
    from httpx import ASGITransport, AsyncClient

    from app.routers import markets

    async def boom(*_a, **_k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(markets, "load_market", boom)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/api/markets/private-slug?token=abc")
    assert r.status_code == 500 and "secret" not in r.text
    await run_admin("errors")
    shown = capsys.readouterr().out
    assert "GET /api/markets/{slug}\tRuntimeError" in shown
    assert "private-slug" not in shown and "secret" not in shown
    assert (await client.get("/api/status")).json()["checks"]["errors"] == "failing"


async def test_forget_removes_the_person_and_keeps_the_books(
        client, alice, user_client, run_admin):
    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    r = await ca.post(f"/api/markets/{slug}/orders",
                      json={"side": "yes", "action": "buy", "dollarsCents": 5000})
    assert r.status_code == 200, r.text
    assert await run_admin("forget", str(alice["id"])) == 0

    assert (await ca.get("/api/auth/me")).json()["user"] is None
    login = await client.post("/api/auth/login",
                              json={"email": "alice@test.io", "password": "secret1"})
    assert login.status_code == 401
    trades = (await client.get(f"/api/markets/{slug}/trades")).json()["trades"]
    assert trades[0]["trader"] == f"Deleted trader {alice['id']}"
    assert await _scalar(
        "SELECT COUNT(*) FROM outbox_events WHERE payload::text LIKE '%Alice%'") == 0
    assert (await client.get("/api/status")).json()["checks"]["ledger"] == "ok"


async def test_forget_reaches_other_peoples_stored_answers_and_nobody_elses_history(
        client, alice, bob, user_client, run_admin):
    ca, cb = await user_client("alice@test.io"), await user_client("bob@test.io")
    r = await ca.post("/api/markets", json={
        "question": "Will the creator be forgotten everywhere?", "category": "Tech",
        "closesAt": "2090-01-01", "initialYes": 50})
    slug = r.json()["market"]["slug"]
    order = {"json": {"side": "yes", "action": "buy", "dollarsCents": 1000},
             "headers": {"Idempotency-Key": "k1"}}
    first = await cb.post(f"/api/markets/{slug}/orders", **order)
    assert first.json()["market"]["creatorName"] == "Alice"
    # two people have been called Alice, and the replacement name is taken
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE outbox_events SET payload = "
                                "jsonb_set(payload, '{trader}', '\"Alice\"') "
                                "WHERE event_type = 'TradeExecuted'"))
        await conn.execute(text("UPDATE users SET display_name = :n WHERE id = :b"),
                           {"n": f"Deleted trader {alice['id']}", "b": bob["id"]})
    assert await run_admin("forget", str(alice["id"])) == 0

    again = (await cb.post(f"/api/markets/{slug}/orders", **order)).json()
    assert again["fill"] == first.json()["fill"]
    assert again["market"]["creatorName"].startswith(f"Deleted trader {alice['id']}-")
    # Bob's trade, whatever the event called him
    assert await _scalar("SELECT payload->>'trader' FROM outbox_events "
                         "WHERE event_type = 'TradeExecuted'") == "Alice"


async def test_forget_reaches_the_facts_after_their_events_are_purged(
        client, alice, bob, user_client, run_admin):
    slug = (await _create_market())["slug"]
    for who in ("alice", "bob"):
        c = await user_client(f"{who}@test.io")
        r = await c.post(f"/api/markets/{slug}/orders",
                         json={"side": "yes", "action": "buy", "dollarsCents": 1000})
        assert r.status_code == 200, r.text
    async with SessionFactory() as session, session.begin():
        for row in await claim_batch(session):
            await analytics.handle(session, json.loads(json.dumps(build_message(row))))
        await session.execute(
            text("UPDATE outbox_events SET published_at = now() - interval '8 days'"))
    await purge_published()
    assert await _scalar("SELECT COUNT(*) FROM outbox_events "
                         "WHERE event_type = 'TradeExecuted'") == 0
    assert await run_admin("forget", str(alice["id"])) == 0
    assert await _scalar("SELECT string_agg(trader, ',' ORDER BY occurred_at) FROM trade_facts") \
        == f"Deleted trader {alice['id']},Bob"


async def test_a_reset_that_waited_for_forget_does_not_write_the_old_name(
        client, alice, user_client, monkeypatch):
    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    await ca.post(f"/api/markets/{slug}/orders",
                  json={"side": "yes", "action": "buy", "dollarsCents": 1000})
    async with engine.connect() as conn:  # the operator's command, not yet committed
        await conn.execute(text("UPDATE users SET display_name = 'Deleted trader' WHERE id = :u"),
                           {"u": alice["id"]})
        reset = asyncio.create_task(ca.post("/api/account/reset"))
        async with asyncio.timeout(10):
            while not await _scalar("SELECT COUNT(*) FROM pg_stat_activity "
                                    "WHERE wait_event_type = 'Lock' "
                                    "AND datname = current_database()"):
                await asyncio.sleep(0.02)
        await conn.commit()
    assert (await reset).status_code == 200
    assert await _scalar("SELECT payload->>'trader' FROM outbox_events "
                         "WHERE payload->>'action' = 'sell'") == "Deleted trader"


async def test_browser_reports_cannot_crowd_a_real_crash_off_the_list(run_admin, capsys):
    await error_log.save("GET /api/portfolio", "KeyError")
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO app_errors (route, error) "
                                "SELECT 'browser home', 'E' || n FROM generate_series(1, 60) n"))
    assert await run_admin("errors") == 0
    lines = capsys.readouterr().out.splitlines()
    assert "GET /api/portfolio" in lines[0]
    assert len(lines) == 51


async def test_hiding_tells_open_pages(client, monkeypatch):
    from app import market_lifecycle

    ticks = []

    async def notify(_tx, tick, *_a):
        ticks.append(tick)

    monkeypatch.setattr(market_lifecycle, "notify_tick", notify)
    slug = (await _create_market())["slug"]
    market_id = await _scalar("SELECT id FROM markets WHERE slug = :s", s=slug)
    await market_lifecycle.settle_market(market_id, "yes")  # no cancellation to announce it
    await market_lifecycle.hide_market(market_id)
    assert [(t["slug"], t["price"], t["hidden"]) for t in ticks] == [(slug, 100, True)]


async def test_a_report_cannot_slip_in_behind_a_hide(client, alice, user_client):
    from app.market_lifecycle import cancel_market

    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    await cancel_market(await _scalar("SELECT id FROM markets WHERE slug = :s", s=slug), "operator")
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE markets SET hidden_at = now() WHERE slug = :s"),
                           {"s": slug})
        report = asyncio.create_task(_report(ca, slug))
        await asyncio.sleep(0.5)
        assert not report.done()  # it waits for the hide to commit
    assert (await report).status_code == 404
    assert await _scalar("SELECT COUNT(*) FROM market_reports") == 0
