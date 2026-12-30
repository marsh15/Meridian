"""Retention policies (app/retention.py): old rows go, everything a request
could still read stays, and business records are never touched."""

from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from app import retention
from app.config import Settings, settings
from app.db import engine
from tests.helpers import creator_post


async def _market_id(question: str) -> int:
    r = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": "2099-01-01", "initialYes": 50,
    })
    slug = r.json()["market"]["slug"]
    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT id FROM markets WHERE slug=:s"), {"s": slug})


async def _count(sql: str, **params) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(text(sql), params)


async def test_intel_artifacts_past_retention_are_purged(client, alice, monkeypatch):
    market = await _market_id("Do stale AI briefs get cleaned up eventually?")
    async with engine.begin() as conn:
        for age in (timedelta(hours=1), timedelta(days=29), timedelta(days=31),
                    timedelta(days=90)):
            await conn.execute(text(
                "INSERT INTO intel_artifacts "
                "(market_id, kind, range_key, payload, model, created_at) "
                "VALUES (:m, 'brief', NULL, '{}'::jsonb, 'test', now() - CAST(:age AS interval))"
            ), {"m": market, "age": age})

    assert await retention.purge_intel_artifacts() == 2
    assert await _count("SELECT count(*) FROM intel_artifacts") == 2
    # the fresh one is still served as the cached brief
    r = await client.get(f"/api/markets/{await _slug(market)}/brief")
    assert r.status_code == 200


async def _slug(market_id: int) -> str:
    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT slug FROM markets WHERE id=:i"), {"i": market_id})


async def test_intel_retention_never_cuts_into_the_cache_window(monkeypatch):
    monkeypatch.setattr(settings, "intel_artifact_retention_days", 0.0)
    monkeypatch.setattr(settings, "intel_cache_hours", 12.0)
    assert retention.intel_retention().total_seconds() == 12 * 3600


async def test_idempotency_keys_kept_for_the_replay_window(client, alice):
    async with engine.begin() as conn:
        for key, age in (("fresh", timedelta(hours=1)), ("day-old", timedelta(hours=30)),
                         ("week-old", timedelta(days=8)), ("ancient", timedelta(days=60))):
            await conn.execute(text(
                "INSERT INTO idempotency_keys (user_id, key, request_hash, response, created_at) "
                "VALUES (:u, :k, 'h', '{}'::jsonb, now() - CAST(:age AS interval))"
            ), {"u": alice["id"], "k": key, "age": age})

    assert await retention.purge_idempotency_keys() == 2
    keys = await _count("SELECT string_agg(key, ',' ORDER BY key) FROM idempotency_keys")
    assert keys == "day-old,fresh"


async def test_idempotency_window_has_a_floor(monkeypatch):
    with pytest.raises(ValidationError):
        Settings(idempotency_retention_hours=1)
    # even if patched at runtime, the purge never goes below a day
    monkeypatch.setattr(settings, "idempotency_retention_hours", 0.5)
    assert retention.idempotency_retention().total_seconds() == 24 * 3600


async def test_purges_run_in_batches(client, alice, monkeypatch):
    monkeypatch.setattr(settings, "retention_batch", 2)
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO idempotency_keys (user_id, key, request_hash, created_at) "
            "SELECT :u, 'k' || g, 'h', now() - interval '30 days' FROM generate_series(1, 5) g"
        ), {"u": alice["id"]})
    assert await retention.purge_idempotency_keys(max_batches=2) == 4
    assert await retention.purge_idempotency_keys() == 1


async def test_run_once_covers_every_table_and_spares_business_data(client, alice, monkeypatch):
    market = await _market_id("Does retention leave trades and the ledger alone?")
    r = await client.post(f"/api/markets/{await _slug(market)}/orders",
                          json={"side": "yes", "action": "buy", "dollarsCents": 500},
                          headers={"Idempotency-Key": "retention-order"})
    assert r.status_code == 200, r.text
    async with engine.begin() as conn:
        # age everything far past every window
        for table in ("trades", "price_history", "idempotency_keys", "intel_artifacts"):
            await conn.execute(text(f"UPDATE {table} SET created_at = now() - interval '400 days'"))
        await conn.execute(text("UPDATE sessions SET expires_at = now() - interval '1 day'"))
    business = {t: await _count(f"SELECT count(*) FROM {t}")
                for t in ("users", "markets", "trades", "price_history", "ledger_entries")}

    removed = await retention.run_once()
    assert removed["sessions"] >= 1
    assert removed["idempotency_keys"] == 1
    assert set(removed) >= {"sessions", "intel_artifacts", "idempotency_keys"}
    for table, n in business.items():
        assert await _count(f"SELECT count(*) FROM {table}") == n, table


async def test_one_failing_policy_does_not_stop_the_others(client, alice, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(retention, "purge_intel_artifacts", broken)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE sessions SET expires_at = now() - interval '1 day'"))
    removed = await retention.run_once()
    assert "intel_artifacts" not in removed
    assert removed["sessions"] >= 1
