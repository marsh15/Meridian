"""Recovery of the real server process: killed in the middle of trading and
started again, and cut off from its database while it runs."""

import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
from datetime import timedelta

import httpx
from sqlalchemy import text

from app.db import engine
from tests.conftest import TEST_DSN
from tests.test_market_cancel import _create_market, _scalar, _set_close


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _server(port: int):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port),
        env={**os.environ, "DATABASE_URL": TEST_DSN, "SETTLEMENT_MODE": "inline",
             "REDIS_URL": "", "LIFECYCLE_SWEEP_INTERVAL_S": "1", "ORDERS_PER_MINUTE": "1000",
             "DB_POOL_SIZE": "5", "DB_MAX_OVERFLOW": "2", "LOG_FORMAT": "json"},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    lines: list[str] = []

    async def drain():
        while raw := await proc.stderr.readline():
            lines.append(raw.decode())

    reader = asyncio.create_task(drain())
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as probe:
            async with asyncio.timeout(60):
                while True:
                    assert proc.returncode is None, "".join(lines)
                    with contextlib.suppress(httpx.TransportError):
                        if (await probe.get("/api/health")).status_code == 200:
                            break
                    await asyncio.sleep(0.1)
        yield proc, lines
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        await reader


async def _balanced(c) -> bool:
    return (await c.get("/api/ledger/reconcile")).json()["balanced"]


async def test_killed_while_trading_and_started_again(client, alice, user_client):
    slug = (await _create_market())["slug"]
    overdue = (await _create_market())["slug"]
    cookies = (await user_client("alice@test.io")).cookies
    port = _free_port()
    order = {"side": "yes", "action": "buy", "dollarsCents": 100}
    async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", cookies=dict(cookies), timeout=20) as c:

        async def buy(n: int):
            try:
                r = await c.post(f"/api/markets/{slug}/orders", json=order,
                                 headers={"Idempotency-Key": f"order-{n}"})
                return r.status_code
            except httpx.TransportError:
                return None  # the browser never got an answer

        async with _server(port) as (proc, _):
            tasks = [asyncio.create_task(buy(n)) for n in range(40)]
            while sum(t.done() for t in tasks) < 5:
                await asyncio.sleep(0.005)
            proc.send_signal(signal.SIGKILL)
            first = await asyncio.gather(*tasks)
        assert first.count(200) >= 5 and None in first, first
        # a market fell due while the site was down
        await _set_close(overdue, timedelta(minutes=-1))

        async with _server(port) as (_, lines):
            assert (await c.get("/api/auth/me")).json()["user"]["displayName"] == "Alice"
            # every order is sent again, answered or not: each fills once
            assert [await buy(n) for n in range(40)] == [200] * 40
            assert await _scalar("SELECT COUNT(*) FROM trades") == 40
            assert (await c.get("/api/auth/me")).json()["user"]["balanceCents"] == 96_000
            assert await _balanced(c)
            async with asyncio.timeout(20):
                while await _scalar(
                        f"SELECT status FROM markets WHERE slug = '{overdue}'") != "closed":
                    await asyncio.sleep(0.2)
            status = await c.get("/api/status")
            assert status.status_code == 200, status.text
        # one format for the whole process, uvicorn's own lines included
        assert all("requestId" in json.loads(x) for x in lines), lines[:5]
        assert any(json.loads(x)["logger"] == "uvicorn.error" for x in lines)


async def test_a_release_waits_for_its_migrations(monkeypatch, caplog):
    from app import schema_gate

    known = schema_gate.known_revisions()
    seen = [None, "m0010", known[-2], known[-1]]
    monkeypatch.setattr(schema_gate, "POLL_S", 0)

    async def current():
        return seen.pop(0)

    monkeypatch.setattr(schema_gate, "_current", current)
    await schema_gate.wait_for_schema()
    assert seen == []
    assert "WAITING for migrations" in caplog.text and known[-1] in caplog.text

    seen[:] = ["m9999"]  # an older release on a newer database starts
    await schema_gate.wait_for_schema()

    async def away():
        raise ConnectionError

    monkeypatch.setattr(schema_gate, "_current", away)  # and so does one in an outage
    await asyncio.wait_for(schema_gate.wait_for_schema(), 2)


async def test_the_schema_version_is_read(client):
    from app import schema_gate

    assert await schema_gate._current() == schema_gate.known_revisions()[-1]


async def test_losing_every_database_connection(client, alice, user_client):
    slug = (await _create_market())["slug"]
    cookies = (await user_client("alice@test.io")).cookies
    port = _free_port()
    order = {"side": "yes", "action": "buy", "dollarsCents": 100}
    async with _server(port), httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", cookies=dict(cookies), timeout=20) as c:

        async def first_events(n: int) -> list[str]:
            """The snapshot, then n - 1 ticks."""
            got = []
            async with c.stream("GET", f"/api/markets/{slug}/stream") as r:
                async for line in r.aiter_lines():
                    if line.startswith("data:"):
                        got.append(line)
                        ready.set()
                        if len(got) == n:
                            return got
            return got

        ready = asyncio.Event()
        watching = asyncio.create_task(first_events(100))
        async with asyncio.timeout(20):
            await ready.wait()
            # what a database restart or failover does to a running server
            await engine.dispose()
            async with engine.connect() as conn:
                await conn.execute(text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"))
            # viewers are told to reconnect at once, not left on a dead price
            assert (await watching)[1:] in ([], ["data: {}"])  # the end, no tick
            # and nobody's next request fails
            r = await c.post(f"/api/markets/{slug}/orders", json=order)
            assert r.status_code == 200, r.text

            ready.clear()
            watching = asyncio.create_task(first_events(2))
            await ready.wait()
            assert (await c.post(f"/api/markets/{slug}/orders", json=order)).status_code == 200
            assert len(await watching) == 2
        assert await _balanced(c)
