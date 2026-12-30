"""Markets can't be traded by their creator, so tests that need a market
create (and resolve) it through a dedicated creator account instead of the
trading user's client."""

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

_clients: dict[str, AsyncClient] = {}
CREATOR_EMAIL = "market-creator@test.io"


async def _creator() -> AsyncClient:
    c = _clients.get(CREATOR_EMAIL)
    if c is None:
        from app.main import app

        c = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        r = await c.post("/api/auth/signup", json={
            "email": CREATOR_EMAIL, "password": "secret1", "displayName": "Market Creator",
        })
        assert r.status_code == 200, r.text
        _clients[CREATOR_EMAIL] = c
    return c


async def creator_post(url: str, **kwargs):
    """POST as the market-creator account (creates/resolves markets)."""
    return await (await _creator()).post(url, **kwargs)


async def reset_creators() -> None:
    for c in _clients.values():
        await c.aclose()
    _clients.clear()


async def same_minute(slug: str) -> None:
    """Move a market's events into one clock minute. Candles are per minute,
    and events posted either side of a tick would land in two of them."""
    from app.db import engine

    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE outbox_events SET created_at = date_trunc('minute', now()) "
                 "WHERE aggregate = :a"), {"a": f"market:{slug}"})
