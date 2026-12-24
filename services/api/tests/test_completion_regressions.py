import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Settings
from tests.helpers import creator_post


async def test_creator_cannot_trade_own_market(client, alice):
    close = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
    created = await client.post("/api/markets", json={
        "question": "Will this creator trade their own market?",
        "category": "Tech", "closesAt": close, "initialYes": 50,
    })
    assert created.status_code == 200, created.text
    slug = created.json()["market"]["slug"]
    order = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 5000,
    })
    assert order.status_code == 403


async def test_display_names_are_case_insensitively_unique(client):
    first = await client.post("/api/auth/signup", json={
        "email": "one@example.com", "password": "secret1", "displayName": "Trader",
    })
    assert first.status_code == 200
    second = await client.post("/api/auth/signup", json={
        "email": "two@example.com", "password": "secret1", "displayName": "trader",
    })
    assert second.status_code == 409


def test_unpublished_outbox_cleanup_is_opt_in(monkeypatch):
    monkeypatch.delenv("OUTBOX_UNPUBLISHED_RETENTION_DAYS", raising=False)
    assert Settings(_env_file=None).outbox_unpublished_retention_days == 0


async def test_shared_listener_receives_trade_after_snapshot(client, alice):
    from app.fanout import tick_hub
    from app.routers.stream import _tick_stream

    close = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
    created = await creator_post("/api/markets", json={
        "question": "Will this stream receive the next trade?",
        "category": "Tech", "closesAt": close, "initialYes": 50,
    })
    assert created.status_code == 200, created.text
    slug = created.json()["market"]["slug"]
    stream = _tick_stream(slug)
    try:
        assert '"price":50' in await asyncio.wait_for(anext(stream), timeout=10)
        assert "event: ping" in await asyncio.wait_for(anext(stream), timeout=10)
        order = await client.post(f"/api/markets/{slug}/orders", json={
            "side": "yes", "action": "buy", "dollarsCents": 5000,
        })
        assert order.status_code == 200, order.text
        tick = await asyncio.wait_for(anext(stream), timeout=10)
        assert '"price":50' not in tick
        assert f'"slug":"{slug}"' in tick
    finally:
        await stream.aclose()
        await tick_hub.stop()


async def _creator_market(question: str) -> str:
    close = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
    created = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": close, "initialYes": 50,
    })
    assert created.status_code == 200, created.text
    return created.json()["market"]["slug"]


async def test_create_market_rejects_unlisted_category(client, alice):
    close = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
    r = await client.post("/api/markets", json={
        "question": "Will an unlisted category be accepted?",
        "category": "Astrology", "closesAt": close, "initialYes": 50,
    })
    assert r.status_code == 400
    assert "Category must be one of" in r.json()["error"]


async def test_slow_settlement_is_accepted_not_failed(client, alice, monkeypatch):
    """A delivered signal whose settlement outlives the confirm window is
    pending (202 + settling), not a 503: the workflow will still settle it."""
    import app.temporal_client as tc
    from app.config import settings

    slug = await _creator_market("Will a slow worker still settle this market?")

    async def slow(market, outcome):
        raise tc.SettlementPending("still finishing")

    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(tc, "request_resolution", slow)
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 202, r.text
    assert r.json()["settling"] is True
    assert r.json()["market"]["slug"] == slug


async def test_undeliverable_resolution_is_still_503(client, alice, monkeypatch):
    import app.temporal_client as tc
    from app.config import settings

    slug = await _creator_market("Will an unreachable workflow report an error?")

    async def broken(market, outcome):
        raise tc.SettlementUnavailable("could not signal")

    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(tc, "request_resolution", broken)
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 503
    assert r.json() == {"error": "Settlement unavailable. Please retry shortly."}


async def test_an_unreachable_temporal_is_503_and_the_worker_keeps_trying(
        client, alice, monkeypatch):
    """The real SDK against a closed port: it raises a plain RuntimeError."""
    import socket

    import app.temporal_client as tc
    import worker.__main__ as worker
    from app.config import settings

    slug = await _creator_market("Will an unreachable Temporal be reported cleanly?")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = f"127.0.0.1:{s.getsockname()[1]}"
    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(settings, "temporal_address", closed)
    monkeypatch.setattr(tc, "_client", None)
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 503
    assert r.json() == {"error": "Settlement unavailable. Please retry shortly."}

    class Enough(Exception):
        pass

    waits = []

    async def no_wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise Enough  # two tries show that it retries

    monkeypatch.setattr(worker.asyncio, "sleep", no_wait)
    with pytest.raises(Enough):
        await worker.connect()


async def test_resolving_a_market_an_operator_just_hid_is_404(client, alice, monkeypatch):
    import app.temporal_client as tc
    from app import market_lifecycle
    from app.config import settings

    settle = market_lifecycle.settle_market

    async def settle_then_hide(market_id, outcome):
        out = await settle(market_id, outcome)
        await market_lifecycle.hide_market(market_id)
        return out

    monkeypatch.setattr(market_lifecycle, "settle_market", settle_then_hide)
    slug = await _creator_market("Will this be hidden while it is settling?")
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert (r.status_code, r.json()) == (404, {"error": "Market not found."})

    async def hide_then_pending(market, outcome):
        await market_lifecycle.hide_market(market["id"])
        raise tc.SettlementPending("still finishing")

    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(tc, "request_resolution", hide_then_pending)
    slug = await _creator_market("Will this be hidden while the worker is slow?")
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert (r.status_code, r.json()) == (404, {"error": "Market not found."})


async def test_confirm_timeout_raises_pending(client, alice, monkeypatch):
    """request_resolution itself: signal delivered, market never flips within
    the window → SettlementPending (not SettlementUnavailable)."""
    from sqlalchemy import text

    import app.temporal_client as tc
    from app.db import SessionFactory

    slug = await _creator_market("Will the confirm window report pending?")
    async with SessionFactory() as s:
        row = (await s.execute(
            text("SELECT id, slug, closes_at FROM markets WHERE slug = :s"), {"s": slug}
        )).mappings().one()

    class Handle:
        async def signal(self, *_a, **_k):
            return None

    class FakeClient:
        async def start_workflow(self, *_a, **_k):
            return Handle()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr(tc, "_get_client", fake_client)
    monkeypatch.setattr(tc, "CONFIRM_TIMEOUT_S", 0.3)
    with pytest.raises(tc.SettlementPending):
        await tc.request_resolution(dict(row), "yes")


async def test_outbox_purge_keeps_lifecycle_events(client, alice):
    """Retention must not delete what the chart markers read back."""
    from sqlalchemy import text

    from app.db import SessionFactory
    from app.outbox_cleanup import purge_published, purge_stale_unpublished

    slug = await _creator_market("Will the outbox keep lifecycle events?")
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 500,
    })
    assert r.status_code == 200, r.text
    agg = f"market:{slug}"

    async def kinds() -> list[str]:
        async with SessionFactory() as s:
            return sorted((await s.execute(
                text("SELECT event_type FROM outbox_events WHERE aggregate = :a"), {"a": agg}
            )).scalars())

    # published long ago (relay running)
    async with SessionFactory() as s, s.begin():
        await s.execute(text(
            "UPDATE outbox_events SET created_at = now() - interval '30 days', "
            "published_at = now() - interval '30 days' WHERE aggregate = :a"), {"a": agg})
    await purge_published(retention_days=7)
    assert await kinds() == ["MarketCreated"]

    # never published (no relay, opt-in purge)
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "no", "action": "buy", "dollarsCents": 500,
    })
    assert r.status_code == 200, r.text
    async with SessionFactory() as s, s.begin():
        await s.execute(text(
            "UPDATE outbox_events SET created_at = now() - interval '30 days', "
            "published_at = NULL WHERE aggregate = :a"), {"a": agg})
    await purge_stale_unpublished(retention_days=7)
    assert await kinds() == ["MarketCreated"]

    markers = (await client.get(f"/api/markets/{slug}/candles?range=all")).json()["markers"]
    assert any(m["kind"] == "open" for m in markers)


async def test_reset_preserves_realized_pnl_of_a_winner(client, alice):
    """A reset that claws back winnings (a burn) must not erase them from
    realized P&L, just as a top-up (a mint) keeps a loss on the board."""
    win = await _creator_market("Will the reset keep a winner's P&L?")
    lose = await _creator_market("Will the reset keep a loser's P&L?")
    for slug, side, cents in ((win, "yes", 20_000), (lose, "yes", 5_000)):
        r = await client.post(f"/api/markets/{slug}/orders", json={
            "side": side, "action": "buy", "dollarsCents": cents,
        })
        assert r.status_code == 200, r.text
    for slug, outcome in ((win, "yes"), (lose, "no")):
        r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": outcome})
        assert r.status_code == 200, r.text

    before = (await client.get("/api/portfolio")).json()
    assert before["cashCents"] > 100_000  # net winner, so the reset burns
    assert before["realizedPnlCents"] == before["cashCents"] - 100_000

    assert (await client.post("/api/account/reset")).status_code == 200
    after = (await client.get("/api/portfolio")).json()
    assert after["cashCents"] == 100_000
    assert after["realizedPnlCents"] == before["realizedPnlCents"]

    board = (await client.get("/api/leaderboard")).json()["leaderboard"]
    mine = next(e for e in board if e["trader"] == "Alice")
    assert mine["realizedPnlCents"] == before["realizedPnlCents"]
    profile = (await client.get("/api/users/Alice")).json()["user"]
    assert profile["realizedPnlCents"] == before["realizedPnlCents"]

    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] is True


async def test_trade_and_history_pages_follow_time_order(client, alice):
    """ids and timestamps disagree for backdated rows; paging must still
    return every row exactly once, in time order."""
    from sqlalchemy import text

    from app.db import SessionFactory

    slug = await _creator_market("Will keyset pages follow time order?")
    hours = [1, 5, 3, 9, 2, 7]  # inserted in this id order
    async with SessionFactory() as s, s.begin():
        mid = (await s.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug})).scalar_one()
        for h in hours:
            at = datetime.now(UTC) - timedelta(hours=h)
            await s.execute(text(
                "INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, "
                "amount_cents, created_at) VALUES (:m, :u, 'yes', 'buy', 1, 50, 50, :at)"),
                {"m": mid, "u": alice["id"], "at": at})
            await s.execute(text(
                "INSERT INTO price_history (market_id, price_cents, created_at) "
                "VALUES (:m, :p, :at)"), {"m": mid, "p": 40 + h, "at": at})

    seen, before = [], None
    while True:
        url = f"/api/markets/{slug}/trades?limit=2"
        page = (await client.get(url + (f"&before_id={before}" if before else ""))).json()
        seen += page["trades"]
        before = page["nextBeforeId"]
        if before is None:
            break
    assert len(seen) == len(hours)
    assert len({t["id"] for t in seen}) == len(hours)
    stamps = [t["at"] for t in seen]
    assert stamps == sorted(stamps, reverse=True)

    points, before = [], None
    while True:
        url = f"/api/markets/{slug}/history?limit=2"
        page = (await client.get(url + (f"&before_id={before}" if before else ""))).json()
        points = page["history"] + points
        before = page["nextBeforeId"]
        if before is None:
            break
    assert len(points) == len(hours) + 1  # plus the opening price
    at = [p["at"] for p in points]
    assert at == sorted(at)


async def test_resolve_that_lost_the_race_is_rejected(client, alice, monkeypatch):
    """The workflow settles the first outcome it received. A request for the
    other outcome must not come back 200 as if it had won."""
    import app.temporal_client as tc
    from app.config import settings
    from app.market_lifecycle import settle_market

    slug = await _creator_market("Will a losing resolve be reported honestly?")

    async def first_call_was_no(market, outcome):
        await settle_market(market["id"], "no")

    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(tc, "request_resolution", first_call_was_no)
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "Market is already resolved."

    m = (await client.get(f"/api/markets/{slug}")).json()["market"]
    assert m["status"] == "resolved" and m["outcome"] == "no"
