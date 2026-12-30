"""Full pipeline against a live broker: trade → outbox → relay → Kafka →
consumers → read models, and a consumer that outlives a database outage.
Skips on a machine without Kafka: every DB-side behavior is covered by
test_relay/test_consumers. CI sets REQUIRE_KAFKA, so there a missing broker
fails the run instead of quietly dropping these tests.

Each test uses its own throwaway topics, so residue from dev-world events
never reaches the test database's foreign keys."""

import asyncio
import contextlib
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from aiokafka import AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.db import SessionFactory, engine
from consumers import analytics, candles, volume
from consumers.common import pump_once
from relay import main as relay_main
from tests.helpers import creator_post

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")


def _kafka_up() -> bool:
    try:
        with socket.create_connection(("localhost", 9092), timeout=0.5):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _kafka_up() and not os.environ.get("REQUIRE_KAFKA"),
    reason="Kafka not running — `docker compose up -d kafka`"
)


@pytest.fixture(autouse=True)
async def topics(monkeypatch):
    """Two topics of this test's own, with the relay pointed at them."""
    suffix = uuid.uuid4().hex[:8]
    names = [f"exchange.test-trade-events-{suffix}", f"exchange.test-market-events-{suffix}"]
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.kafka_bootstrap_servers)
    await admin.start()
    try:
        await admin.create_topics([NewTopic(n, 1, 1) for n in names])
        monkeypatch.setattr(relay_main, "TOPIC_TRADES", names[0])
        monkeypatch.setattr(relay_main, "TOPIC_MARKETS", names[1])
        yield names
        await admin.delete_topics(names)
    finally:
        await admin.close()


async def _publish_outbox() -> int:
    producer = AIOKafkaProducer(bootstrap_servers=settings.kafka_bootstrap_servers)
    await producer.start()
    try:
        async with SessionFactory() as session:
            return await relay_main.relay_once(producer, session)
    finally:
        await producer.stop()


async def test_outbox_through_kafka_into_read_models(client, alice, topics):
    r = await creator_post("/api/markets", json={
        "question": "Will the live Kafka pipeline test pass by October 2026?",
        "category": "Tech", "closesAt": FUTURE,
        "description": "d", "resolution": "r", "initialYes": 50,
    })
    assert r.status_code == 200, r.text
    slug = r.json()["market"]["slug"]
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": "yes", "action": "buy", "dollarsCents": 1_500,
    })
    assert r.status_code == 200, r.text

    assert await _publish_outbox() == 2

    # fresh groups read the topics from the beginning
    suffix = uuid.uuid4().hex[:8]
    processed = 0
    for module in (candles, volume, analytics):
        processed += await pump_once(
            f"{module.GROUP}-it-{suffix}", topics, module.handle
        )
    assert processed >= 3 * 2  # each group saw both events

    async with engine.connect() as conn:
        market_id = (await conn.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug}
        )).scalar_one()
        candle = (await conn.execute(
            text("SELECT volume_cents, trades FROM candles_1m WHERE market_id = :m"),
            {"m": market_id},
        )).first()
        stats = (await conn.execute(
            text("SELECT status, trade_count, volume_cents FROM market_stats WHERE market_id = :m"),
            {"m": market_id},
        )).first()
        facts = (await conn.execute(
            text("SELECT COUNT(*) FROM trade_facts WHERE market_id = :m"), {"m": market_id}
        )).scalar_one()

    assert candle is not None and candle.trades == 1 and candle.volume_cents == 1_500
    assert stats is not None and stats.trade_count == 1 and stats.volume_cents == 1_500
    assert stats.status == "open"
    assert facts == 1


async def test_consumer_process_survives_a_database_outage(client, alice, topics, monkeypatch):
    """The real entrypoint on a real broker. While the database refuses
    writes nothing may be dead-lettered or skipped; once it is back every
    event applies exactly once."""
    from consumers import __main__ as entry
    from consumers import common

    slug = (await creator_post("/api/markets", json={
        "question": "Will the consumers outlive a database outage?",
        "category": "Tech", "closesAt": FUTURE, "initialYes": 50,
    })).json()["market"]["slug"]
    for _ in range(3):
        r = await client.post(f"/api/markets/{slug}/orders", json={
            "side": "yes", "action": "buy", "dollarsCents": 500})
        assert r.status_code == 200, r.text
    assert await _publish_outbox() == 4

    outage, refused, dead = True, [], []
    suffix = uuid.uuid4().hex[:8]
    for module in (candles, volume, analytics):
        real = module.handle

        async def handle(session, ev, _real=real):
            if outage:
                refused.append(ev["outboxId"])
                raise OperationalError("q", {}, Exception("connection refused"))
            await _real(session, ev)

        monkeypatch.setattr(module, "handle", handle)
    monkeypatch.setattr(entry, "setup_telemetry", lambda **_: None)

    async def pump(group, _topics, handler):
        await common.pump(f"{group}-it-{suffix}", topics, handler)

    async def dead_letter(*args):
        dead.append(args)

    monkeypatch.setattr(entry, "pump", pump)
    monkeypatch.setattr(common, "_dead_letter", dead_letter)
    task = asyncio.create_task(entry.main())
    try:
        async with asyncio.timeout(60):
            while len(refused) < 6:  # each group tried, twice
                await asyncio.sleep(0.1)
            outage = False
            while True:
                async with engine.connect() as conn:
                    got = (await conn.execute(text(
                        "SELECT (SELECT sum(trades) FROM candles_1m), "
                        "(SELECT trade_count FROM market_stats), "
                        "(SELECT count(*) FROM trade_facts)"))).one()
                if tuple(got) == (3, 3, 3):
                    break
                await asyncio.sleep(0.2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert dead == []
