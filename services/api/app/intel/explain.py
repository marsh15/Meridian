""""Explain this move": a chart range → a grounded narrative.

Time-boxed retrieval in both senses that matter — the exchange's own data
(prices, trades, lifecycle events inside the window) and news published
inside the window. The model explains OUR numbers; sources only add
context.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.intel.grounding import UNTRUSTED_NOTE, clean_inline, settled_since, situation, valid_cite
from app.intel.provider import LLMError, chat_json, structured_list
from app.intel.rerank import rerank
from app.intel.retrieval import gather_sources
from app.intel.schemas import Driver, Explanation

log = logging.getLogger("meridian.intel.explain")

EXPLAIN_SYSTEM = (
    "You explain price moves on a prediction market using the exchange's "
    "own trade data plus time-boxed news. Distinguish what the data shows "
    "from what news suggests. Respond with ONLY a JSON object, no markdown, "
    'exactly: {"narrative": str (3-6 sentences), "drivers": [{"kind": '
    '"trade_flow"|"news"|"lifecycle"|"liquidity"|"other", "weight": float '
    "0-1 (drivers sum to ~1), \"evidence\": str, \"citation\": int|null}] (2-4 "
    "drivers; citation is the 1-based number of the news item the evidence "
    "comes from, null when it comes from exchange data), "
    '"confidence": "low"|"medium"|"high"}. If the data does not show why the '
    "price moved, say so and use low confidence." + UNTRUSTED_NOTE
)

EXPLAIN_CACHE_MINUTES = 15

DRIVER_KINDS = ("trade_flow", "news", "lifecycle", "liquidity", "other")


class NothingToExplain(Exception):
    """The window holds no trade and no price change."""


async def _window_start(
    session: AsyncSession, market_id: int, window: timedelta | None, now: datetime
) -> datetime:
    """The same left edge the chart draws: now − window, or the first price
    for "all" (seeded history predates the market row)."""
    if window is not None:
        return now - window
    first = (await session.execute(
        text("SELECT min(created_at) FROM price_history WHERE market_id = :m"),
        {"m": market_id},
    )).scalar_one_or_none()
    return first or now


async def _window_data(
    session: AsyncSession, market_id: int, since: datetime, until: datetime
) -> dict[str, Any]:
    # aggregated in the database: a busy market's window can hold tens of
    # thousands of rows, and only these totals reach the prompt
    params = {"m": market_id, "s": since, "t": until}
    p = (await session.execute(
        text("""
            SELECT count(*) AS points, COALESCE(max(abs(step)), 0) AS biggest,
                   (array_agg(price_cents ORDER BY created_at, id))[1] AS first,
                   (array_agg(price_cents ORDER BY created_at DESC, id DESC))[1] AS last
            FROM (SELECT id, price_cents, created_at,
                         price_cents - lag(price_cents) OVER (ORDER BY created_at, id) AS step
                  FROM price_history
                  WHERE market_id = :m AND created_at BETWEEN :s AND :t) h
        """), params,
    )).one()
    flow = (await session.execute(
        text("""
            SELECT count(*) AS trades,
                   COALESCE(sum(amount_cents) FILTER (
                       WHERE (side = 'yes') = (action = 'buy')), 0) AS yes_bought,
                   COALESCE(sum(amount_cents) FILTER (
                       WHERE (side = 'yes') <> (action = 'buy')), 0) AS yes_sold
            FROM trades WHERE market_id = :m AND created_at BETWEEN :s AND :t
        """), params,
    )).one()
    largest = (await session.execute(
        text("SELECT side, action, price_cents, amount_cents, created_at FROM trades "
             "WHERE market_id = :m AND created_at BETWEEN :s AND :t "
             "ORDER BY amount_cents DESC, id LIMIT 5"), params,
    )).all()
    events = (await session.execute(
        text("SELECT event_type, created_at FROM outbox_events "
             "WHERE aggregate = (SELECT 'market:' || slug FROM markets WHERE id = :m) "
             "AND event_type IN ('MarketCreated', 'MarketClosed', 'MarketResolved', "
             "'MarketCancelled') "
             "AND created_at BETWEEN :s AND :t ORDER BY created_at"), params,
    )).all()
    return {
        "start_price": p.first,
        "end_price": p.last,
        "points": int(p.points),
        "biggest_single_move_cents": int(p.biggest),
        "trade_count": int(flow.trades),
        "yes_bought_cents": int(flow.yes_bought),
        "yes_sold_cents": int(flow.yes_sold),
        "largest_trades": [
            f"{t.action.upper()} {t.side.upper()} ${int(t.amount_cents) / 100:,.0f} "
            f"@ {int(t.price_cents)}¢ at {t.created_at.strftime('%Y-%m-%d %H:%M')} UTC"
            for t in largest
        ],
        "lifecycle_events": [
            f"{e.event_type} at {e.created_at.strftime('%Y-%m-%d %H:%M')} UTC" for e in events
        ],
    }


async def generate_explanation(
    market: Any, range_key: str, window: timedelta | None
) -> dict[str, Any]:
    from app.db import SessionFactory

    now = datetime.now(UTC)
    async with SessionFactory() as session:
        since = await _window_start(session, market["id"], window, now)
        data = await _window_data(session, market["id"], since, now)
    if data["trade_count"] == 0 and data["biggest_single_move_cents"] == 0:
        raise NothingToExplain

    in_window = await gather_sources(
        f"{market['question']} {market['category']}", since=since)
    ranked = rerank(market["question"], market["description"] or "",
                    market["category"], in_window, top=4, now=now)

    delta = (data["end_price"] - data["start_price"]
             if data["start_price"] is not None and data["end_price"] is not None else None)
    news_lines = [
        f"[{i}] {s.title} ({s.publisher}, "
        f"{s.published_at.strftime('%m-%d %H:%M') if s.published_at else 'undated'} UTC)"
        for i, (_score, s) in enumerate(ranked, start=1)
    ] or ["(none found; do not attribute the move to news)"]

    user_prompt = (
        f"{situation(market, now)}"
        f"Market: {market['question']} (closes {market['closes_at']})\n"
        f"Range analyzed: {range_key} ({since.strftime('%Y-%m-%d %H:%M')} → now)\n"
        f"YES price: {data['start_price']}¢ → {data['end_price']}¢ "
        f"({'+' if delta is not None and delta >= 0 else ''}{delta}¢) "
        f"over {data['points']} price points\n"
        f"Biggest single move: {data['biggest_single_move_cents']}¢\n"
        f"Trades in window: {data['trade_count']} "
        f"(YES-bought ${data['yes_bought_cents'] / 100:,.0f} vs YES-sold "
        f"${data['yes_sold_cents'] / 100:,.0f})\n"
        f"Largest trades:\n" + "\n".join(f"- {t}" for t in data["largest_trades"]) + "\n"
        f"Lifecycle events in window: "
        f"{data['lifecycle_events'] or 'none'}\n\n"
        f"News published inside the window:\n" + "\n".join(news_lines) + "\n\n"
        "Explain the move."
    )

    raw_out = await chat_json([
        {"role": "system", "content": EXPLAIN_SYSTEM},
        {"role": "user", "content": user_prompt},
    ])

    count = len(ranked)

    def _driver(d: Any) -> Driver | None:
        if not isinstance(d, dict) or not d.get("evidence"):
            return None
        try:
            weight = max(0.0, min(1.0, float(d.get("weight", 0.5))))
        except (TypeError, ValueError):
            weight = 0.5
        kind = d.get("kind") if d.get("kind") in DRIVER_KINDS else "other"
        if kind == "news" and count == 0:
            return None  # there was no news to draw on: this one is invented
        return Driver(kind=kind, weight=round(weight, 2),
                      evidence=clean_inline(str(d["evidence"]), count)[:300],
                      citation=valid_cite(d.get("citation"), count))

    narrative = raw_out.get("narrative")
    if not isinstance(narrative, str) or not narrative.strip():
        raise LLMError("model returned an empty or invalid narrative")
    explanation = Explanation(
        narrative=clean_inline(narrative, count)[:2000],
        drivers=[d for d in (_driver(x) for x in structured_list(raw_out, "drivers")) if d][:4],
        confidence=raw_out.get("confidence") if raw_out.get("confidence")
        in ("low", "medium", "high") else "low",
    )
    payload = explanation.model_dump(by_alias=True)
    payload["range"] = range_key
    # computed here, never by the model: shown beside its text for comparison
    payload["facts"] = {
        "startPrice": data["start_price"], "endPrice": data["end_price"],
        "trades": data["trade_count"],
        "yesBoughtCents": data["yes_bought_cents"], "yesSoldCents": data["yes_sold_cents"],
    }
    payload["window"] = {"from": since.isoformat(), "to": now.isoformat()}
    payload["sources"] = [
        {"idx": i, "title": s.title, "url": s.url, "publisher": s.publisher,
         "publishedAt": s.published_at.isoformat() if s.published_at else None}
        for i, (_score, s) in enumerate(ranked, start=1)
    ]
    async with SessionFactory() as session:
        await session.execute(
            text("INSERT INTO intel_artifacts (market_id, kind, range_key, payload, model) "
                 "VALUES (:m, 'explain', :r, CAST(:p AS JSONB), :model)"),
            {"m": market["id"], "r": range_key, "p": json.dumps(payload),
             "model": settings.llm_model},
        )
        await session.commit()
    log.info("explanation generated for market %s range=%s", market["slug"], range_key)
    return {**payload, "model": settings.llm_model}


async def load_fresh_explanation(
    session: AsyncSession, market_id: int, range_key: str
) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text("SELECT payload, model, created_at FROM intel_artifacts "
                 "WHERE market_id = :m AND kind = 'explain' AND range_key = :r "
                 "AND created_at > now() - make_interval(mins => :mins) "
                 "ORDER BY created_at DESC LIMIT 1"),
            {"m": market_id, "r": range_key, "mins": EXPLAIN_CACHE_MINUTES},
        )
    ).first()
    if row is None or await settled_since(session, market_id, row.created_at):
        return None
    payload = dict(row.payload)
    payload["generatedAt"] = row.created_at.isoformat()
    payload["model"] = row.model
    return payload
