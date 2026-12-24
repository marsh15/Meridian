"""Resource lifetimes during signup, intelligence generation and streaming."""

import asyncio

import anyio
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import engine
from app.intel import briefs, explain
from app.intel.provider import LLMError
from app.routers import stream
from app.routers.stream import _market_snapshot
from tests.helpers import creator_post


@pytest.mark.parametrize(
    "email",
    [
        "a@" + "sub." * 1000 + "io",
        "a" * 250 + "@b.co",
        "a@b..co",
        "a@b.co\n",
        "a@b.c@d.co",
        "a@b",
        "a b@test.co",
    ],
)
async def test_signup_rejects_invalid_email(client, email):
    response = await client.post("/api/auth/signup", json={"email": email, "password": "secret1"})
    assert response.status_code == 400
    assert response.json()["error"] == "A valid email is required."


async def test_signup_accepts_boundary_address(client):
    email = "a" * 249 + "@b.co"
    response = await client.post("/api/auth/signup", json={"email": email, "password": "secret1"})
    assert response.status_code == 200


async def test_concurrent_disconnects_release_snapshots(client, monkeypatch):
    execute = AsyncSession.execute
    baseline = engine.pool.checkedout()
    streams = stream.tick_hub.active_streams
    readers = asyncio.Barrier(4)

    async def disconnect(self, *args, **kwargs):
        result = await execute(self, *args, **kwargs)
        # Disconnect only once every stream holds its snapshot connection.
        if await readers.wait() == 0:
            group.cancel_scope.cancel()
        await anyio.lowlevel.checkpoint()
        return result

    async def read_stream():
        await anext(stream._tick_stream("missing"))
        pytest.fail("A disconnected stream should not send another event")

    monkeypatch.setattr(AsyncSession, "execute", disconnect)
    try:
        async with asyncio.timeout(10), anyio.create_task_group() as group:
            for _ in range(readers.parties):
                group.start_soon(read_stream)
        assert group.cancel_scope.cancel_called
        assert engine.pool.checkedout() == baseline
        assert stream.tick_hub.active_streams == streams
    finally:
        await stream.tick_hub.stop()


@pytest.mark.parametrize(
    ("module", "method", "path"),
    [
        (briefs, "POST", "brief"),
        (explain, "POST", "explain"),
    ],
)
async def test_other_requests_progress_during_retrieval(
    client,
    alice,
    monkeypatch,
    module,
    method,
    path,
):
    market = await creator_post(
        "/api/markets",
        json={
            "question": "Will the API stay responsive during generation?",
            "category": "Tech",
            "closesAt": "2099-01-01",
            "initialYes": 50,
        },
    )
    slug = market.json()["market"]["slug"]
    # an explanation needs something to have happened
    order = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 1000})
    assert order.status_code == 200, order.text
    started, resume = asyncio.Event(), asyncio.Event()
    baseline = engine.pool.checkedout()

    async def stalled_retrieval(query, **_kwargs):
        started.set()
        await resume.wait()
        raise LLMError("test upstream unavailable")

    monkeypatch.setattr(settings, "llm_base_url", "http://stub:1/v1")
    monkeypatch.setattr(module, "gather_sources", stalled_retrieval)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(client.request(method, f"/api/markets/{slug}/{path}"))
        await started.wait()
        assert engine.pool.checkedout() == baseline
        signup, snapshot, markets = await asyncio.gather(
            client.post(
                "/api/auth/signup", json={"email": "new+user@sub.test.io", "password": "secret1"}
            ),
            _market_snapshot(slug),
            client.get("/api/markets"),
        )
        assert signup.status_code == markets.status_code == 200
        assert snapshot["slug"] == slug
        resume.set()
    assert request.result().status_code == 502
    assert engine.pool.checkedout() == baseline


async def test_snapshot_timeout_releases_connection(client, monkeypatch):
    execute = AsyncSession.execute
    baseline = engine.pool.checkedout()

    async def slow_read(self, *args, **kwargs):
        await execute(self, *args, **kwargs)
        await asyncio.Event().wait()

    monkeypatch.setattr(AsyncSession, "execute", slow_read)
    monkeypatch.setattr(stream, "SNAPSHOT_TIMEOUT_S", 0.2)
    async with asyncio.timeout(3):
        with pytest.raises(TimeoutError):
            await _market_snapshot("missing")
    assert engine.pool.checkedout() == baseline


@pytest.mark.parametrize("method, path, status", [
    ("GET", "/api/no-such-route", 404), ("DELETE", "/api/markets", 405),
])
async def test_an_unknown_route_answers_in_the_api_error_shape(client, method, path, status):
    r = await client.request(method, path)
    assert r.status_code == status
    assert list(r.json()) == ["error"]
