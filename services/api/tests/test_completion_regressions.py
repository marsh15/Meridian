import asyncio
from datetime import UTC, datetime, timedelta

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


async def test_confirm_timeout_raises_pending(client, alice, monkeypatch):
    """request_resolution itself: signal delivered, market never flips within
    the window → SettlementPending (not SettlementUnavailable)."""
    import pytest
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
