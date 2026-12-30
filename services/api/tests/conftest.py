import asyncio
import os
from urllib.parse import urlsplit

# Must be set before any app import — engine + settings bind at import time.
# TEST_DATABASE_URL lets CI point the suite at its own Postgres;
# SETTLEMENT_MODE=inline keeps resolution testable without a Temporal
# worker (the workflow itself is tested in test_workflows.py).
TEST_DSN = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://meridian:meridian@localhost:5434/meridian_test",
)
os.environ["DATABASE_URL"] = TEST_DSN
os.environ.setdefault("SETTLEMENT_MODE", "inline")
# Redis off by default: existing suites place many orders per user per
# minute and must never trip a limiter. Redis-backed behavior is tested
# explicitly against fakeredis in test_redis_features.py.
os.environ.setdefault("REDIS_URL", "")

import asyncpg
import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from alembic import command


async def _create_test_db() -> None:
    # This fixture destroys meridian_test. Never silently run it against a
    # remote server, or when the configured URL names a different database.
    parsed = urlsplit(TEST_DSN)
    if parsed.path != "/meridian_test":
        raise RuntimeError("TEST_DATABASE_URL must target the disposable meridian_test database")
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("TEST_DATABASE_URL must point to a local disposable Postgres server")
    admin_dsn = TEST_DSN.replace("+asyncpg", "").rsplit("/", 1)[0] + "/postgres"
    admin = await asyncpg.connect(admin_dsn)
    try:
        await admin.execute("DROP DATABASE IF EXISTS meridian_test")
        await admin.execute("CREATE DATABASE meridian_test")
    finally:
        await admin.close()


@pytest.fixture(scope="session", autouse=True)
def _database():
    asyncio.run(_create_test_db())
    command.upgrade(Config("alembic.ini"), "head")
    yield


async def _empty_tables(conn) -> None:
    """Back to a freshly migrated database. DELETE, not TRUNCATE: these
    tables hold a handful of rows, and TRUNCATE rewrites every table and
    index file (0.7 s against 0.05 s, once per test). Children go first."""
    for table in (
        "intel_usage", "intel_artifacts", "market_reports", "app_errors",
        "sessions", "positions", "trades", "price_history", "outbox_events",
        "idempotency_keys", "candles_1m", "market_stats", "trade_facts",
        "processed_events", "ledger_entries", "ledger_accounts", "markets", "users",
    ):
        await conn.execute(text(f"DELETE FROM {table}"))
    await conn.execute(text(
        "SELECT setval(pg_get_serial_sequence(t, 'id'), 1, false) FROM unnest(ARRAY["
        "'users', 'markets', 'positions', 'trades', 'price_history', 'outbox_events', "
        "'ledger_accounts', 'ledger_entries']) AS t"
    ))


@pytest.fixture
async def client():
    from app import ratelimit
    from app.db import engine
    from app.main import app
    from app.routers.markets import reset_categories_memo

    ratelimit._local.clear()  # in-process limiter state is per-process, not per-test
    reset_categories_memo()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c

    from tests.helpers import reset_creators

    ratelimit._local.clear()
    await reset_creators()
    async with engine.begin() as conn:
        await _empty_tables(conn)


@pytest.fixture
async def fake_redis(monkeypatch):
    """Redis enabled against fakeredis — shared by redis/intel rate-limit tests."""
    import fakeredis.aioredis

    from app import redis as redis_mod
    from app.config import settings

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    # the suite runs with REDIS_URL='' — re-enable the path and hand the
    # module a fake client so it never pings or builds a real one
    monkeypatch.setattr(settings, "redis_url", "redis://fake.test:6379/0")
    monkeypatch.setattr(redis_mod, "_client", r)
    monkeypatch.setattr(redis_mod, "_retry_at", 0.0)
    yield r
    closer = getattr(r, "aclose", None) or r.close
    result = closer()
    if hasattr(result, "__await__"):
        await result


@pytest.fixture
async def alice(client):
    r = await client.post("/api/auth/signup", json={
        "email": "alice@test.io", "password": "secret1", "displayName": "Alice",
    })
    assert r.status_code == 200, r.text
    return r.json()["user"]


@pytest.fixture
async def bob(client):
    r = await client.post("/api/auth/signup", json={
        "email": "bob@test.io", "password": "secret1", "displayName": "Bob",
    })
    assert r.status_code == 200, r.text
    return r.json()["user"]


@pytest.fixture
def user_client():
    """A separate client with its own cookie jar per user — required for
    true concurrent trading as two different identities."""
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    async def make(email: str) -> AsyncClient:
        c = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        r = await c.post("/api/auth/login", json={"email": email, "password": "secret1"})
        assert r.status_code == 200, r.text
        return c

    return make
