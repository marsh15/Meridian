"""A release that starts before its migrations waits for them."""

import asyncio

from sqlalchemy import text

from app import main
from app import schema_gate as schema
from app.db import SessionFactory, engine


async def _set_revision(rev: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE alembic_version SET version_num = :r"), {"r": rev})


async def test_startup_and_background_jobs_wait_for_the_migration(client, monkeypatch):
    started = asyncio.Event()

    async def job():
        started.set()

    async def nothing():
        pass

    monkeypatch.setattr(schema, "RETRY_S", 0.05)
    monkeypatch.setattr(main, "lifecycle_loop", job)
    monkeypatch.setattr(main, "retention_loop", job)
    monkeypatch.setattr(main.tick_hub, "start", nothing)
    monkeypatch.setattr(main.tick_hub, "stop", nothing)
    lifespan = main.lifespan(main.app)
    try:
        await _set_revision("m0010")
        r = await client.get("/api/health")
        assert (r.status_code, r.json()) == (
            503, {"error": "unhealthy: waiting for a database migration"})
        starting = asyncio.create_task(lifespan.__aenter__())
        await asyncio.sleep(0.3)
        assert not starting.done() and not started.is_set()
    finally:
        await _set_revision(schema.HEAD)
    await asyncio.wait_for(starting, 5)
    await asyncio.wait_for(started.wait(), 5)
    await lifespan.__aexit__(None, None, None)
    assert (await client.get("/api/health")).json() == {"ok": True}


async def test_a_newer_database_is_ready_and_an_empty_one_is_not(client):
    async with SessionFactory() as session, session.begin():
        await session.execute(text("UPDATE alembic_version SET version_num = 'm9999'"))
        assert await schema.missing_migration(session) is None
        await session.execute(text("ALTER TABLE alembic_version RENAME TO gone"))
        assert await schema.missing_migration(session) == "nothing"
        await session.rollback()


async def test_an_outage_at_startup_still_lets_health_report_it(monkeypatch):
    def down():
        raise OSError("unreachable")

    monkeypatch.setattr(schema, "SessionFactory", down)
    await asyncio.wait_for(schema.wait_for_migration(give_up_on_outage=True), 2)
