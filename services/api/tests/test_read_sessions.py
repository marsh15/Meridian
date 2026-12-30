"""GET endpoints read outside a transaction (app/db.py ReadSessionFactory).
A write there would commit statement by statement, so none may slip in."""

import importlib
import pkgutil

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import event, text

from app import routers
from app.db import ReadSessionFactory, SessionFactory, engine, get_session
from tests.test_market_cancel import _create_market

# /api/status reads several tables as one snapshot, in its own transaction
OWN_TRANSACTION = {"/api/status"}
STREAMS = {"/api/stream", "/api/markets/{slug}/stream"}  # never end by themselves


def _gets() -> dict[str, APIRoute]:
    modules = [importlib.import_module(f"app.routers.{m.name}")
               for m in pkgutil.iter_modules(routers.__path__)]
    return {r.path: r for m in modules for r in m.router.routes
            if isinstance(r, APIRoute) and "GET" in r.methods}


def _calls(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from _calls(d)


def test_no_get_endpoint_takes_the_writing_session():
    gets = _gets()
    assert len(gets) >= 18
    assert [p for p, r in gets.items() if get_session in _calls(r.dependant)] == []


async def test_get_endpoints_only_select(client, alice):
    slug = (await _create_market())["slug"]
    order = {"side": "yes", "action": "buy", "dollarsCents": 100}
    assert (await client.post(f"/api/markets/{slug}/orders", json=order)).status_code == 200

    sent: list[str] = []

    def note(conn, cursor, statement, *_):
        sent.append(statement.strip())

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        for path in sorted(_gets().keys() - OWN_TRANSACTION - STREAMS):
            url = path.format(slug=slug, name="Alice", user_id=alice["id"])
            r = await client.get(url)
            # no brief or explanation was ever generated here
            assert r.status_code == (404 if url.endswith(("/brief", "/explain")) else 200), url
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)
    assert len(sent) > 20
    assert [s for s in sent if not s.startswith(("SELECT", "WITH"))] == []
    assert [s for s in sent if "FOR UPDATE" in s] == []


async def test_a_pooled_connection_goes_back_to_transactions(client, alice):
    """The same connections serve reads and writes, in either order."""
    for _ in range(engine.pool.size() + 1):
        async with ReadSessionFactory() as session:
            await session.execute(text("SELECT 1"))
        with pytest.raises(ZeroDivisionError):
            async with SessionFactory() as session, session.begin():
                await session.execute(text("UPDATE users SET balance_cents = 0"))
                raise ZeroDivisionError
    assert (await client.get("/api/auth/me")).json()["user"]["balanceCents"] == 100_000
