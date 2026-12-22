"""Candle/price aggregator: 1-minute OHLCV candles per market, built from
TradeExecuted fill prices; MarketResolved closes the final candle at the
settlement price (100/0). Duplicate deliveries are filtered by
processed_events, so the incremental upsert stays exact."""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from consumers.common import TOPIC_MARKETS, TOPIC_TRADES, Event, mark_processed, parse_ts

GROUP = "meridian-candles"
TOPICS = [TOPIC_TRADES, TOPIC_MARKETS]


def _minute(iso: str) -> datetime:
    return parse_ts(iso).replace(second=0, microsecond=0)


async def _upsert_candle(
    session: AsyncSession, market_id: int, bucket: datetime, price: int, amount: int, trades: int,
    *, keep_close: bool = False,
) -> None:
    await session.execute(
        text("""
            INSERT INTO candles_1m (market_id, bucket_start, open_cents, high_cents,
                                    low_cents, close_cents, volume_cents, trades)
            VALUES (:m, :b, :p, :p, :p, :p, :a, :t)
            ON CONFLICT (market_id, bucket_start) DO UPDATE SET
              high_cents   = GREATEST(candles_1m.high_cents, EXCLUDED.high_cents),
              low_cents    = LEAST(candles_1m.low_cents, EXCLUDED.low_cents),
              close_cents  = CASE WHEN :keep THEN candles_1m.close_cents
                                  ELSE EXCLUDED.close_cents END,
              -- open stays the first trade's price; a row with no trades is
              -- the settlement alone, written before this (late) trade
              open_cents   = CASE WHEN candles_1m.trades = 0 THEN EXCLUDED.open_cents
                                  ELSE candles_1m.open_cents END,
              volume_cents = candles_1m.volume_cents + EXCLUDED.volume_cents,
              trades       = candles_1m.trades + EXCLUDED.trades
        """),
        {"m": market_id, "b": bucket, "p": price, "a": amount, "t": trades,
         "keep": keep_close},
    )


async def _settled_in(session: AsyncSession, aggregate: str, bucket: datetime) -> bool:
    """Has this group already applied a settlement in this very minute?
    (MarketResolved rows are never purged from the outbox.)"""
    return (await session.execute(
        text("SELECT 1 FROM outbox_events o JOIN processed_events p "
             "ON p.outbox_id = o.id AND p.consumer_group = :g "
             "WHERE o.aggregate = :a AND o.event_type = 'MarketResolved' "
             "AND o.created_at >= :b AND o.created_at < :b + interval '1 minute' LIMIT 1"),
        {"g": GROUP, "a": aggregate, "b": bucket},
    )).first() is not None


async def handle(session: AsyncSession, ev: Event) -> None:
    if not await mark_processed(session, GROUP, ev["outboxId"]):
        return
    etype, payload = ev["type"], ev["payload"]
    if etype == "TradeExecuted":
        # Trade and resolve events ride different topics, so Kafka can
        # deliver a pre-resolution trade AFTER MarketResolved. It is still a
        # real trade (volume, range), but the settlement keeps the close.
        # Judged from what this group has applied, not from the market's
        # current status: during a backlog or a rebuild the market is already
        # resolved while its whole trade history is still to come.
        bucket = _minute(ev["occurredAt"])
        await _upsert_candle(
            session, ev["marketId"], bucket,
            int(payload["priceCents"]), int(payload["amountCents"]), 1,
            keep_close=await _settled_in(session, ev["aggregate"], bucket),
        )
    elif etype == "MarketResolved":
        final = 100 if payload.get("outcome") == "yes" else 0
        await _upsert_candle(
            session, ev["marketId"], _minute(ev["occurredAt"]), final, 0, 0
        )
    # MarketCreated/MarketClosed move no price; candles come from fills.
