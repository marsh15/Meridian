"""What a pooled connection costs, and that a dead one is never handed out."""

import asyncpg
from sqlalchemy import text

from app.db import engine
from tests.conftest import TEST_DSN


async def test_the_next_request_after_every_connection_died_works(client):
    """At once, before this process can have noticed: checking whether the
    socket looks closed is not enough."""
    admin = await asyncpg.connect(TEST_DSN.replace("+asyncpg", ""))
    try:
        for _ in range(5):
            assert (await client.get("/api/health")).status_code == 200
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()")
            assert (await client.get("/api/health")).status_code == 200
    finally:
        await admin.close()


async def test_a_checkout_pings_once(client, monkeypatch):
    sent = []
    execute = asyncpg.Connection.execute

    async def spy(self, query, *args, **kwargs):
        sent.append(query)
        return await execute(self, query, *args, **kwargs)

    # an empty pool, so that the second checkout reuses the first's connection:
    # a new one isn't pinged
    await engine.dispose()
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    monkeypatch.setattr(asyncpg.Connection, "execute", spy)
    async with engine.connect():
        pass
    assert sent == ["SELECT 1"]
