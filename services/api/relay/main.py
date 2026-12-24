"""Relay core — one claim→publish→mark cycle per call, no global state,
so tests can drive single cycles with a stub producer."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Protocol

from aiokafka import AIOKafkaProducer
from opentelemetry import metrics as otel_metrics
from opentelemetry.metrics import Observation
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionFactory
from app.outbox_cleanup import purge_published
from app.telemetry import setup_telemetry

log = logging.getLogger("meridian.relay")

TOPIC_TRADES = "exchange.trade-events"
TOPIC_MARKETS = "exchange.market-events"

BATCH = 200
IDLE_SLEEP = 0.25
LAG_INTERVAL = 2.0
PURGE_INTERVAL = 600.0
STANDBY_SLEEP = 1.0

# pg advisory lock key: whoever holds it is the one publishing relay
LEADER_LOCK = 742391

_MARKET_EVENTS = {"MarketCreated", "MarketResolved", "MarketClosed", "MarketCancelled"}

# outbox lag, refreshed by the pump loop and read by the gauge at collection
lag_state: dict[str, float] = {"pending": 0, "oldest_age_s": 0.0}

_meter = otel_metrics.get_meter("meridian.relay")


def _observe_pending(_options: Any) -> list[Observation]:
    return [Observation(lag_state["pending"])]


def _observe_oldest(_options: Any) -> list[Observation]:
    return [Observation(lag_state["oldest_age_s"])]


_meter.create_observable_gauge("meridian.outbox.pending", callbacks=[_observe_pending])
_meter.create_observable_gauge(
    "meridian.outbox.oldest.age", unit="s", callbacks=[_observe_oldest]
)


async def measure_lag() -> None:
    async with SessionFactory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT count(*) AS pending, COALESCE("
                    "EXTRACT(EPOCH FROM (now() - MIN(created_at))), 0) AS oldest "
                    "FROM outbox_events WHERE published_at IS NULL"
                )
            )
        ).first()
    lag_state["pending"] = float(row.pending)
    lag_state["oldest_age_s"] = float(row.oldest)


def topic_for(event_type: str) -> str | None:
    if event_type == "TradeExecuted":
        return TOPIC_TRADES
    if event_type in _MARKET_EVENTS:
        return TOPIC_MARKETS
    return None


# SKIP LOCKED: a second relay instance work-steals instead of blocking,
# and the row locks are held until the marks commit — a concurrent relay
# can never double-publish the same row.
_CLAIM_SQL = text("""
    SELECT o.id, o.aggregate, o.event_type, o.payload, o.created_at,
           m.id AS market_id
    FROM outbox_events o
    LEFT JOIN markets m ON 'market:' || m.slug = o.aggregate
    WHERE o.published_at IS NULL
    ORDER BY o.id
    LIMIT :lim
    FOR UPDATE OF o SKIP LOCKED
""")


async def claim_batch(session: AsyncSession, limit: int = BATCH) -> list[Any]:
    rows = (await session.execute(_CLAIM_SQL, {"lim": limit})).mappings().all()
    return list(rows)


def build_message(row: Any) -> dict:
    return {
        "outboxId": row["id"],
        "type": row["event_type"],
        "aggregate": row["aggregate"],
        "marketId": row["market_id"],
        "occurredAt": row["created_at"].isoformat(),
        "payload": row["payload"],
    }


def message_key(row: Any) -> str:
    return str(row["market_id"]) if row["market_id"] is not None else row["aggregate"]


class Producer(Protocol):
    async def send_and_wait(
        self, topic: str, key: bytes | None, value: bytes | None
    ) -> Any: ...


async def relay_once(producer: Producer, session: AsyncSession) -> int | None:
    """One cycle: take leadership, claim unpublished rows, publish each in
    outbox-id order, mark them published, commit. Returns the number of
    events published, or None when another relay is the leader.

    Per-market order needs exactly ONE relay publishing: SKIP LOCKED alone
    would let a second instance claim the next batch while the first is
    still sending, so a market spanning both could see its events reordered.
    Leadership is a transaction-scoped advisory lock taken in the same
    transaction as the claim. It therefore cannot outlive the row locks or
    be lost separately from them: if this connection dies, both go at once,
    a standby takes over from the first unmarked row, and the overlap is
    duplicates (which consumers drop), never reordering.

    Unroutable event types are quarantined to the DLQ and marked — left in
    the outbox they would sit at the head of the claim order forever and
    wedge every batch behind them."""
    published = 0
    async with session.begin():
        leader = (await session.execute(
            text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LEADER_LOCK}
        )).scalar_one()
        if not leader:
            return None
        rows = await claim_batch(session)
        for row in rows:
            topic = topic_for(row["event_type"])
            if topic is None:
                log.error("no topic routed for event_type=%s id=%s — quarantining to DLQ",
                          row["event_type"], row["id"])
                await producer.send_and_wait(
                    topic="exchange.dlq",
                    key=message_key(row).encode(),
                    value=json.dumps({
                        "unroutedEvent": True,
                        "event_type": row["event_type"],
                        "outboxId": row["id"],
                        "aggregate": row["aggregate"],
                        "payload": row["payload"],
                    }, default=str).encode(),
                )
                continue
            await producer.send_and_wait(
                topic=topic,
                key=message_key(row).encode(),
                value=json.dumps(build_message(row), separators=(",", ":")).encode(),
            )
            published += 1
        if rows:
            await session.execute(
                text("UPDATE outbox_events SET published_at = :now WHERE id = ANY(:ids)"),
                {"now": datetime.now(UTC), "ids": [row["id"] for row in rows]},
            )
    return published


async def main() -> None:
    setup_telemetry(service_name="meridian-relay")
    producer = AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        acks="all",  # a marked row is guaranteed replicated by the broker
        enable_idempotence=True,  # broker retries can't duplicate a send
        linger_ms=5,
    )
    await producer.start()
    log.info("relay started → %s", settings.kafka_bootstrap_servers)
    total = 0
    last_lag = 0.0
    last_purge = 0.0
    backoff = 1.0
    leading: bool | None = None
    try:
        while True:
            try:
                async with SessionFactory() as session:
                    n = await relay_once(producer, session)
                backoff = 1.0
                if leading != (n is not None):
                    leading = n is not None
                    log.info("relay is %s", "leading" if leading else
                             "on standby: another relay is publishing")
                if n is None:
                    await asyncio.sleep(STANDBY_SLEEP)
                    continue
                total += n
                if monotonic() - last_lag >= LAG_INTERVAL:
                    await measure_lag()
                    last_lag = monotonic()
                if monotonic() - last_purge >= PURGE_INTERVAL:
                    last_purge = monotonic()
                    purged = await purge_published()
                    if purged:
                        log.info("purged %d published outbox rows past retention", purged)
                if n == 0:
                    await asyncio.sleep(IDLE_SLEEP)
            except Exception:
                # crash-only was the old story; now a Kafka/DB blip backs
                # off and retries instead of taking the relay down (the
                # outbox keeps every unclaimed event safe either way)
                log.exception("relay cycle failed; retrying in %.0fs", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
    finally:
        await producer.stop()
        log.info("relay stopped after publishing %d events", total)
