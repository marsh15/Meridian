import asyncio
from types import SimpleNamespace

import pytest
import redis.asyncio
from fastapi import HTTPException
from sqlalchemy import text

from app import ratelimit
from app import redis as cache
from app.config import Settings, settings
from app.db import engine
from app.routers.stream import LimitedStream
from tests.helpers import creator_post


@pytest.mark.parametrize("query", ["", "?ssl=require", "?ssl-mode=require", "?sslmode=require"])
def test_managed_postgres_verifies_hostname(query):
    config = Settings(database_url=f"postgres://pg.example.aivencloud.com/db{query}")
    assert config.database_url.endswith("?ssl=verify-full")
    assert config.asyncpg_dsn.endswith("?sslmode=verify-full")


async def test_stream_reservation_released_on_cancel(client, monkeypatch):
    monkeypatch.setattr(settings, "max_sse_streams", 1)
    started = asyncio.Event()

    async def wait():
        started.set()
        await asyncio.Event().wait()
        yield b""

    async def send(message):
        pass

    async def receive():
        await asyncio.Event().wait()

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    first = asyncio.create_task(LimitedStream(wait())(scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await client.get("/api/stream")).status_code == 503
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    assert LimitedStream.active == 0


async def test_post_limit_counts_chunks(client, monkeypatch):
    monkeypatch.setattr(settings, "max_request_bytes", 16)

    async def parts():
        yield b" " * 10
        yield b" " * 7

    for body in (parts(), b" " * 17):
        response = await client.post(
            "/api/auth/signup", content=body, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 413
        assert response.headers["cache-control"] == "no-store"


async def test_global_intel_budget_across_users(client, monkeypatch):
    monkeypatch.setattr(settings, "intel_global_per_hour", 1)
    await ratelimit.charge_intel({"id": 1})
    with pytest.raises(HTTPException) as exc:
        await ratelimit.charge_intel({"id": 2})
    assert exc.value.status_code == 429


async def test_redis_failure_omits_connection_details(caplog, monkeypatch):
    # Alembic configures logging during test setup and disables existing loggers.
    monkeypatch.setattr(cache.log, "disabled", False)
    monkeypatch.setattr(cache.log, "handlers", [caplog.handler])

    def offline(*args, **kwargs):
        raise OSError("synthetic-private-value")

    monkeypatch.setattr(redis.asyncio, "from_url", offline)
    monkeypatch.setattr(settings, "redis_url", "redis://:synthetic-private-value@localhost")
    for key, value in (("_retry_at", 0), ("_last_warn", -100), ("_client", None)):
        monkeypatch.setattr(cache, key, value)
    assert await cache.get_redis() is None
    assert "Redis unavailable" in caplog.text
    assert "synthetic-private-value" not in caplog.text


@pytest.mark.parametrize("path", ["/api/auth/logout", "/api/account/reset"])
async def test_forms_do_not_change_account(client, alice, path):
    assert (await client.post(path, data={"confirm": "yes"})).status_code == 415
    assert (await client.get("/api/auth/me")).json()["user"] == alice


async def test_sparklines_and_aggregate_budget(client, monkeypatch):
    market = (
        await creator_post(
            "/api/markets",
            json={
                "question": "Will the newest prices be shown in order?",
                "category": "Tech",
                "closesAt": "2099-01-01",
                "initialYes": 50,
            },
        )
    ).json()["market"]
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO price_history (market_id, price_cents)
            SELECT id, n FROM markets CROSS JOIN generate_series(1,80) n ORDER BY n
        """)
        )
    card = (await client.get("/api/markets")).json()["markets"][0]
    assert card["history"] == list(range(49, 81))  # the newest 32
    monkeypatch.setattr(settings, "aggregate_reads_per_minute", 1)
    # hold the clock: crossing a minute boundary would start a fresh budget
    monkeypatch.setattr("app.ratelimit.time", SimpleNamespace(time=lambda: 1_000_000.0))
    assert (await client.get("/api/leaderboard")).status_code == 200
    url = f"/api/markets/{market['slug']}/candles"
    assert (await client.get(url + "?range=all")).status_code == 429
    assert (await client.get(url + "?range=1d")).status_code == 200
