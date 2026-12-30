"""Markets, orders (instant LMSR fills), and resolution — a 1:1 behavior port
of the Express endpoints in server/index.js. Trades serialize on row locks
(market → user → position) inside one transaction; every fill writes a
transactional-outbox event and fires pg_notify for the SSE stream."""

import asyncio
import hashlib
import itertools
import json
import logging
import math
import random
import re
import string
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import ledger, metrics
from app.amm import B, opening_q, price_yes, sell_cents, shares_for_dollars
from app.config import CATEGORIES, settings
from app.db import get_read_session, get_session
from app.deps import current_user, require_user
from app.events import record_event
from app.ratelimit import aggregate_limit, create_market_limit, order_limit, report_limit
from app.redis import (
    MARKETS_CACHE_KEY,
    cache_get_json,
    cache_set_json,
    invalidate_markets_cache,
)
from app.schema_gate import missing_migration
from app.views import decimal_shares, market_card, market_view, select_market

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _slugify(s: str) -> str:
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", s.lower()))[:60]


def market_slug(question: str) -> str:
    base = _slugify(question) or "market"
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"{base}-{suffix}"


async def load_market(session: AsyncSession, where: str, params: dict) -> Any | None:
    """One market, or None. A hidden market (app.admin hide) doesn't exist for
    any route: it has already paid out or refunded everyone."""
    row = (await session.execute(select_market(where), params)).first()
    return row._mapping if row and row.hidden_at is None else None


# ------------------------- keyset pagination pages --------------------------

TRADES_PAGE_DEFAULT, TRADES_PAGE_MAX = 25, 100
HISTORY_PAGE_DEFAULT, HISTORY_PAGE_MAX = 200, 1000


async def _trades_page(
    session: AsyncSession, market_id: int, limit: int, before_id: int | None
) -> tuple[list[dict], int | None]:
    """Newest-first window of trades strictly older than `before_id`;
    `next_before_id` continues the walk (keyset, so live inserts can't skew it).
    The cursor compares the full (created_at, id) sort key: ids and
    timestamps disagree for backdated seed trades and for transactions that
    commit out of start order, and an id-only cursor then skipped or
    repeated rows."""
    sql = ("SELECT t.*, u.display_name FROM trades t JOIN users u ON u.id = t.user_id "
           "WHERE t.market_id = :m")
    params: dict[str, Any] = {"m": market_id}
    if before_id is not None:
        sql += (" AND (t.created_at, t.id) < (SELECT c.created_at, c.id FROM trades c "
                "WHERE c.id = :before AND c.market_id = :m)")
        params["before"] = before_id
    sql += " ORDER BY t.created_at DESC, t.id DESC LIMIT :lim"
    params["lim"] = limit + 1
    rows = (await session.execute(text(sql), params)).mappings().all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_before = rows[-1]["id"] if has_more and rows else None
    trades = [
        {
            "id": t["id"], "trader": t["display_name"], "traderId": t["user_id"],
            "side": t["side"],
            "action": t["action"], "shares": decimal_shares(t["shares"]),
            "priceCents": t["price_cents"], "amountCents": int(t["amount_cents"]),
            "at": t["created_at"].isoformat(),
        }
        for t in rows
    ]
    return trades, next_before


async def _history_page(
    session: AsyncSession, market_id: int, limit: int, before_id: int | None
) -> tuple[list[dict], int | None]:
    """Oldest-to-newest window of price history ending at `before_id` — the
    chart consumes chronological order, pagination walks backwards. Ordered
    and paged by (created_at, id), like the trades page and the list's
    sparkline: seeded points are backdated, so id order is not time order."""
    sql = "SELECT id, price_cents, created_at FROM price_history h WHERE h.market_id = :m"
    params: dict[str, Any] = {"m": market_id}
    if before_id is not None:
        sql += (" AND (h.created_at, h.id) < (SELECT c.created_at, c.id FROM price_history c "
                "WHERE c.id = :before AND c.market_id = :m)")
        params["before"] = before_id
    sql += " ORDER BY h.created_at DESC, h.id DESC LIMIT :lim"
    params["lim"] = limit + 1
    rows = (await session.execute(text(sql), params)).mappings().all()
    has_more = len(rows) > limit
    rows = list(reversed(rows[:limit]))
    next_before = rows[0]["id"] if has_more and rows else None
    history = [{"price": r["price_cents"], "at": r["created_at"].isoformat()} for r in rows]
    return history, next_before


# ------------------------------ list + create ------------------------------


MARKETS_PAGE_DEFAULT, MARKETS_PAGE_MAX = 60, 100
SPARKLINE_POINTS = 32  # drawn 96px wide: more points are not visible
SEARCH_MAX_TOKENS = 8


async def _market_cards(session: AsyncSession, rows: Any) -> list[dict]:
    """Card views for these market rows, with recent prices oldest-first."""
    history = (
        await session.execute(
            text("""
                SELECT ids.id AS market_id, h.price_cents
                FROM unnest(CAST(:ids AS int[])) AS ids(id) CROSS JOIN LATERAL (
                    SELECT price_cents, created_at, id FROM price_history
                    WHERE market_id = ids.id ORDER BY created_at DESC, id DESC LIMIT :n
                ) h ORDER BY ids.id, h.created_at, h.id
            """),
            {"ids": [m["id"] for m in rows], "n": SPARKLINE_POINTS},
        )
    ).mappings().all()
    by_market: dict[int, list[int]] = {}
    for h in history:
        by_market.setdefault(h["market_id"], []).append(h["price_cents"])
    return [market_card(m, by_market.get(m["id"], [])) for m in rows]


@router.get("/markets")
async def list_markets(
    limit: int = Query(MARKETS_PAGE_DEFAULT, ge=1, le=MARKETS_PAGE_MAX),
    cursor: str | None = Query(None, max_length=80),
    category: str | None = Query(None, max_length=40),
    q: str | None = Query(None, max_length=100),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """Newest-first page of markets. `nextCursor` (the last slug) continues
    the walk by (created_at, id), so a market opened meanwhile can't shift
    it. `q` matches when every word appears in the question, ticker or
    category."""
    tokens = (q or "").lower().split()[:SEARCH_MAX_TOKENS]
    # the hot read (every page's first request): the unfiltered first page.
    # Served from Redis for cache_ttl_seconds — ticks keep clients live over
    # SSE, so a couple of seconds of list staleness is invisible.
    hot = limit == MARKETS_PAGE_DEFAULT and not (cursor or category or tokens)
    if hot and (cached := await cache_get_json(MARKETS_CACHE_KEY)) is not None:
        return cached

    where = ["m.hidden_at IS NULL"]
    params: dict[str, Any] = {"lim": limit + 1}
    if cursor:
        where.append("(m.created_at, m.id) < "
                     "(SELECT c.created_at, c.id FROM markets c WHERE c.slug = :cursor)")
        params["cursor"] = cursor
    if category:
        where.append("m.category = :category")
        params["category"] = category
    for i, token in enumerate(tokens):
        # strpos, not LIKE: % and _ in a search are just characters
        where.append(
            f"strpos(lower(m.question || ' ' || m.ticker || ' ' || m.category), :q{i}) > 0")
        params[f"q{i}"] = token
    clause = f" WHERE {' AND '.join(where)}"
    rows = (await session.execute(
        select_market(clause + " ORDER BY m.created_at DESC, m.id DESC LIMIT :lim"), params
    )).mappings().all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    payload = {
        "markets": await _market_cards(session, rows),
        "nextCursor": rows[-1]["slug"] if has_more else None,
    }
    if hot:
        await cache_set_json(MARKETS_CACHE_KEY, payload, settings.cache_ttl_seconds)
    return payload


# exchange-wide totals need every market's volume, so this one is memoized
# in-process (it must be cheap without Redis too); a create clears it
CATEGORIES_TTL_S = 10.0
CATEGORY_TOP = 3
_categories_memo: tuple[float, dict] | None = None
_categories_lock = asyncio.Lock()


def reset_categories_memo() -> None:
    global _categories_memo
    _categories_memo = None


@router.get("/categories")
async def list_categories(session: AsyncSession = Depends(get_read_session)) -> dict:
    """Per-category totals over every market, each with its biggest markets
    by volume. The paged list can't answer either from one page."""
    if (fresh := _fresh_categories()) is not None:
        return fresh
    async with _categories_lock:  # an expiry costs one recompute, not one per viewer
        return _fresh_categories() or await _load_categories(session)


def _fresh_categories() -> dict | None:
    if _categories_memo is not None and perf_counter() < _categories_memo[0]:
        return _categories_memo[1]
    return None


async def _load_categories(session: AsyncSession) -> dict:
    global _categories_memo
    totals = (
        await session.execute(
            text("""
                WITH activity AS (
                    SELECT market_id, SUM(amount_cents) AS cents, COUNT(DISTINCT user_id) AS traders
                    FROM trades GROUP BY market_id
                ), ranked AS (
                    SELECT m.id, m.category,
                           m.seed_volume_cents + COALESCE(a.cents, 0) AS cents,
                           m.seed_traders + COALESCE(a.traders, 0) AS traders,
                           row_number() OVER (
                               PARTITION BY m.category
                               ORDER BY m.seed_volume_cents + COALESCE(a.cents, 0) DESC, m.id DESC
                           ) AS rank
                    FROM markets m LEFT JOIN activity a ON a.market_id = m.id
                    WHERE m.hidden_at IS NULL
                )
                SELECT category, COUNT(*) AS count, SUM(cents) AS cents, SUM(traders) AS traders,
                       array_agg(id ORDER BY rank) FILTER (WHERE rank <= :top) AS top_ids
                FROM ranked GROUP BY category ORDER BY SUM(cents) DESC, category
            """),
            {"top": CATEGORY_TOP},
        )
    ).mappings().all()
    ids = [i for c in totals for i in c["top_ids"]]
    rows = (await session.execute(
        select_market(" WHERE m.id = ANY(CAST(:ids AS int[])) AND m.hidden_at IS NULL"),
        {"ids": ids},
    )).mappings().all()
    cards = dict(zip((m["id"] for m in rows), await _market_cards(session, rows), strict=True))
    payload = {
        "categories": [
            {
                "name": c["category"], "count": int(c["count"]), "volumeCents": int(c["cents"]),
                "traders": int(c["traders"]),
                "top": [cards[i] for i in c["top_ids"] if i in cards],
            }
            for c in totals
        ]
    }
    _categories_memo = (perf_counter() + CATEGORIES_TTL_S, payload)
    return payload


MAX_DESCRIPTION_LEN = 2000
MAX_RESOLUTION_LEN = 2000
# keeps closes_at + the abandonment window inside the calendar
MAX_CLOSE_YEAR = 2099


class CreateMarketBody(BaseModel):
    question: str | None = None
    category: str | None = None
    closesAt: str | None = None
    description: str | None = None
    resolution: str | None = None
    initialYes: float | None = None


@router.post("/markets")
async def create_market(
    body: CreateMarketBody | None = None,
    user: dict = Depends(create_market_limit),
    session: AsyncSession = Depends(get_session),
) -> dict:
    body = body or CreateMarketBody()
    q = (body.question or "").strip()
    if not (10 <= len(q) <= 240):
        raise HTTPException(400, "Question must be 10–240 characters.")
    cat = (body.category or "").strip()
    if cat not in CATEGORIES:
        raise HTTPException(400, f"Category must be one of: {', '.join(CATEGORIES)}.")
    descr = (body.description or "").strip()
    if len(descr) > MAX_DESCRIPTION_LEN:
        raise HTTPException(400, f"Description too long (max {MAX_DESCRIPTION_LEN}).")
    res_rules = (body.resolution or "").strip()
    if len(res_rules) > MAX_RESOLUTION_LEN:
        raise HTTPException(400, f"Resolution rules too long (max {MAX_RESOLUTION_LEN}).")
    if not body.closesAt or not re.match(r"^\d{4}-\d{2}-\d{2}$", body.closesAt):
        raise HTTPException(400, "A valid close date is required.")
    try:
        close = datetime.fromisoformat(f"{body.closesAt}T23:59:59+00:00")
    except ValueError as err:
        raise HTTPException(400, "A valid close date is required.") from err
    if close < datetime.now(UTC):
        raise HTTPException(400, "Close date must be in the future.")
    if close.year > MAX_CLOSE_YEAR:
        raise HTTPException(400, f"Close date must be in {MAX_CLOSE_YEAR} or earlier.")
    p = body.initialYes
    if p is None or not float(p).is_integer() or not 5 <= p <= 95:
        raise HTTPException(400, "Opening YES price must be 5–95¢.")

    q_yes, q_no = opening_q(int(p))

    # random 4-char suffixes collide rarely; retry instead of 500ing on one
    for _ in range(3):
        slug = market_slug(q)
        ticker = (
            re.sub(r"[^A-Z]", "", cat[:4].upper()) + "." + \
                re.sub(r"[^A-Z0-9]", "", slug[-4:].upper())
        ) or "MKT"
        try:
            async with session.begin():
                row = (
                    await session.execute(
                        text(
                            "INSERT INTO markets (slug, ticker, question, category, description, "
                            "resolution_rules, closes_at, creator_id, q_yes, q_no) "
                            "VALUES (:slug,:ticker,:q,:cat,:descr,:res,:close,:"
                            "creator,:qy,:qn) RETURNING *"
                        ),
                        {
                            "slug": slug, "ticker": ticker, "q": q, "cat": cat,
                            "descr": descr, "res": res_rules,
                            "close": close, "creator": user["id"], "qy": q_yes, "qn": q_no,
                        },
                    )
                ).first()
                m = row._mapping
                await session.execute(
                    text("INSERT INTO price_history (market_id, price_cents) VALUES (:m, :p)"),
                    {"m": m["id"], "p": int(p)},
                )
                await record_event(
                    session, aggregate=f"market:{slug}", event_type="MarketCreated",
                    payload={"slug": slug, "question": q, "category": cat,
                             "openingYesCents": int(p)},
                )
            break
        except IntegrityError:
            continue
    else:
        raise HTTPException(500, "Could not allocate a unique market slug — try again.")
    # the committed market must be in the very next list read — a lingering
    # 2s-TTL entry would hide it (post-commit purge; concurrent refills
    # between commit and purge are killed by the delete too)
    await invalidate_markets_cache()
    reset_categories_memo()
    return {
        "market": market_view(
            {**m, "creator_name": user["display_name"], "trade_volume_cents": 0,
             "trade_traders": 0, "price_24h_ago": None},
            history=[int(p)],
        )
    }


# ------------------------------- market detail ------------------------------


@router.get("/markets/{slug}")
async def market_detail(
    slug: str,
    user: dict | None = Depends(current_user),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")

    history, history_next = await _history_page(
        session, m["id"], HISTORY_PAGE_DEFAULT, None
    )
    trades, trades_next = await _trades_page(
        session, m["id"], TRADES_PAGE_DEFAULT, None
    )
    holders = (
        await session.execute(
            text("SELECT p.side, p.shares, p.user_id, u.display_name FROM positions p "
                 "JOIN users u ON u.id = p.user_id "
                 "WHERE p.market_id = :m AND p.shares > 0.004 "
                 "ORDER BY p.shares DESC LIMIT 6"),
            {"m": m["id"]},
        )
    ).mappings().all()

    position = None
    if user:
        pos = (
            await session.execute(
                text("SELECT side, shares, cost_cents FROM positions "
                     "WHERE market_id = :m AND user_id = :u"),
                {"m": m["id"], "u": user["id"]},
            )
        ).mappings().all()
        position = {"yes": {"shares": 0, "costCents": 0}, "no": {"shares": 0, "costCents": 0}}
        for r in pos:
            position[r["side"]] = {"shares": float(r["shares"]), "costCents": int(r["cost_cents"])}

    return {
        "market": market_view(
            m,
            history=history,
            trades=trades,
            tradesNextBeforeId=trades_next,
            historyNextBeforeId=history_next,
            holders=[
                {"trader": h["display_name"], "traderId": h["user_id"], "side": h["side"],
                 "shares": round(float(h["shares"]), 1)}
                for h in holders
            ],
            yourPosition=position,
            isCreator=user["id"] == m["creator_id"] if user else False,
            q={"yes": float(m["q_yes"]), "no": float(m["q_no"])},
            depth=B,
        )
    }


@router.get("/markets/{slug}/trades")
async def market_trades(
    slug: str,
    limit: int = Query(TRADES_PAGE_DEFAULT, ge=1, le=TRADES_PAGE_MAX),
    before_id: int | None = None,
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")
    trades, next_before = await _trades_page(session, m["id"], limit, before_id)
    return {"trades": trades, "nextBeforeId": next_before}


@router.get("/markets/{slug}/history")
async def market_history(
    slug: str,
    limit: int = Query(HISTORY_PAGE_DEFAULT, ge=1, le=HISTORY_PAGE_MAX),
    before_id: int | None = None,
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")
    history, next_before = await _history_page(session, m["id"], limit, before_id)
    return {"history": history, "nextBeforeId": next_before}


# ------------------------------ chart candles -------------------------------

# range → (bucket, lookback window; None = since inception) — asyncpg wants
# timedeltas, which encode to Postgres intervals natively
CHART_RANGES: dict[str, tuple[timedelta, timedelta | None]] = {
    "1h": (timedelta(minutes=1), timedelta(hours=1)),
    "6h": (timedelta(minutes=5), timedelta(hours=6)),
    "1d": (timedelta(minutes=15), timedelta(days=1)),
    "1w": (timedelta(hours=1), timedelta(weeks=1)),
    "1m": (timedelta(hours=6), timedelta(days=30)),
    "all": (timedelta(days=1), None),
}
BUCKET_LABELS = {"1h": "1 minute", "6h": "5 minutes", "1d": "15 minutes",
                 "1w": "1 hour", "1m": "6 hours", "all": "1 day"}
CANDLE_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)  # the date_bin origin below


def _flat(at: datetime, bucket: timedelta, price: int) -> dict:
    """A bucket nobody traded in: the price stood still."""
    start = CANDLE_ORIGIN + (at - CANDLE_ORIGIN) // bucket * bucket
    return {"t": int(start.timestamp()), "o": price, "h": price, "l": price, "c": price, "v": 0}


def _span_window(
    candles: list[dict], bucket: timedelta, since: datetime | None, prior: int | None,
    until: datetime | None,
) -> list[dict]:
    """Extend the traded candles to both edges of the window. A price holds
    until the next trade, so a quiet market is a flat line, not an empty
    chart, and a line never stops short of now."""
    out = list(candles)
    if since is not None and prior is not None:
        left = _flat(since, bucket, prior)
        if not out or out[0]["t"] > left["t"]:
            out.insert(0, left)
    if until is not None and out:
        right = _flat(until, bucket, out[-1]["c"])
        if right["t"] > out[-1]["t"]:
            out.append(right)
    return out


@router.get("/markets/{slug}/candles")
async def market_candles(
    slug: str,
    request: Request,
    range: str = Query("1d", pattern="^(1h|6h|1d|1w|1m|all)$"),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """OHLCV candles for the chart, bucketed server-side from price_history
    (prices) and trades (volume) with date_bin. Also returns lifecycle
    markers (open / close / resolution) positioned on the time axis."""
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")

    if range == "all":
        await aggregate_limit(request)
    bucket, window = CHART_RANGES[range]
    params: dict[str, Any] = {"m": m["id"], "bucket": bucket}
    since_sql = ""
    now = datetime.now(UTC)
    since = prior = None
    if window is not None:
        since = params["since"] = now - window
        since_sql = "AND h.created_at >= :since"
        prior = (await session.execute(
            text("SELECT price_cents FROM price_history "
                 "WHERE market_id = :m AND created_at < :since "
                 "ORDER BY created_at DESC, id DESC LIMIT 1"),
            {"m": m["id"], "since": since},
        )).scalar_one_or_none()

    # open/close come from one index probe per bucket edge instead of sorting
    # every price in the range into arrays. Ordered by (created_at, id) like
    # the history pages: seeded points are backdated, so id is not time order.
    price_rows = (
        await session.execute(
            text(f"""
                SELECT extract(epoch FROM b.start)::bigint AS t,
                       first.price_cents AS o, b.hi, b.lo, last.price_cents AS c
                FROM (
                    SELECT date_bin(CAST(:bucket AS interval), h.created_at,
                                    timestamptz '2000-01-01 00:00+00') AS start,
                           min(h.created_at) AS first_at, max(h.created_at) AS last_at,
                           max(h.price_cents) AS hi, min(h.price_cents) AS lo
                    FROM price_history h
                    WHERE h.market_id = :m {since_sql}
                    GROUP BY 1
                ) b
                CROSS JOIN LATERAL (
                    SELECT price_cents FROM price_history
                    WHERE market_id = :m AND created_at = b.first_at ORDER BY id LIMIT 1
                ) first
                CROSS JOIN LATERAL (
                    SELECT price_cents FROM price_history
                    WHERE market_id = :m AND created_at = b.last_at ORDER BY id DESC LIMIT 1
                ) last
                ORDER BY 1
            """),
            params,
        )
    ).mappings().all()

    vol_params = {**params}
    vol_rows = (
        await session.execute(
            text(f"""
                SELECT extract(epoch FROM date_bin(CAST(:bucket AS interval), t.created_at,
                        timestamptz '2000-01-01 00:00+00'))::bigint AS t,
                       sum(t.amount_cents) AS v
                FROM trades t
                WHERE t.market_id = :m {since_sql.replace('h.', 't.')}
                GROUP BY 1 ORDER BY 1
            """),
            vol_params,
        )
    ).mappings().all()
    volume_by_t = {r["t"]: int(r["v"]) for r in vol_rows}

    candles = [
        {"t": r["t"], "o": r["o"], "h": r["hi"], "l": r["lo"], "c": r["c"],
         "v": volume_by_t.get(r["t"], 0)}
        for r in price_rows
    ]

    marker_rows = (
        await session.execute(
            text("SELECT event_type, created_at FROM outbox_events "
                 "WHERE aggregate = :a AND event_type IN ('MarketCreated', 'MarketClosed', "
                 "'MarketResolved', 'MarketCancelled') ORDER BY created_at"),
            {"a": f"market:{slug}"},
        )
    ).mappings().all()
    markers = [
        {
            "t": int(r["created_at"].timestamp()),
            "kind": {
                "MarketCreated": "open", "MarketClosed": "close", "MarketResolved": "resolved",
                "MarketCancelled": "cancelled",
            }[r["event_type"]],
        }
        for r in marker_rows
    ]

    # event timeline (phase 6): outsized trades and sharp candle-to-candle
    # moves join the lifecycle markers, so the chart explains itself
    threshold = 2000
    if vol_rows:
        amounts = sorted(int(r["v"]) for r in vol_rows)
        threshold = max(2000, amounts[max(0, int(len(amounts) * 0.9) - 1)])
    large_trades = (
        await session.execute(
            text(f"""
                SELECT t.side, t.action, t.amount_cents, t.created_at
                FROM trades t
                WHERE t.market_id = :m {since_sql.replace('h.', 't.')}
                  AND t.amount_cents >= :thr
                ORDER BY t.amount_cents DESC LIMIT 10
            """),
            {**params, "thr": threshold},
        )
    ).all()
    for t in large_trades:
        up = (t.side == "yes") == (t.action == "buy")
        markers.append({
            "t": int(t.created_at.timestamp()),
            "kind": "trade-large",
            "dir": "up" if up else "down",
        })

    if len(candles) >= 3:
        from statistics import median

        deltas = [abs(cur["c"] - prev["c"]) for prev, cur in itertools.pairwise(candles)]
        # median, not mean: the moves being detected are exactly the
        # outliers that would inflate a mean-based threshold
        move_thr = max(8, round(2 * median(deltas)))
        for prev, cur in itertools.pairwise(candles):
            delta = cur["c"] - prev["c"]
            if abs(delta) >= move_thr:
                markers.append({
                    "t": cur["t"], "kind": "move",
                    "dir": "up" if delta > 0 else "down",
                })

    markers.sort(key=lambda mk: mk["t"])
    markers = markers[-60:]  # chart clutter guard

    # a settled market's full history ends where it settled
    live = m["status"] in ("open", "closed")
    return {
        "range": range,
        "bucket": BUCKET_LABELS[range],
        "candles": _span_window(candles, bucket, since, prior,
                                now if live or window is not None else None),
        "markers": markers,
    }


# ------------------------------ orders (fills) ------------------------------


class OrderBody(BaseModel):
    side: str | None = None
    action: str | None = None
    dollarsCents: float | None = None
    shares: float | None = None


def _order_request_hash(slug: str, body: OrderBody) -> str:
    payload = json.dumps(
        {"slug": slug, "side": body.side, "action": body.action,
         "dollarsCents": body.dollarsCents, "shares": body.shares},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


@router.post("/markets/{slug}/orders")
async def place_order(
    slug: str,
    request: Request,
    body: OrderBody | None = None,
    user: dict = Depends(order_limit),
    session: AsyncSession = Depends(get_session),
) -> dict:
    body = body or OrderBody()
    side, action = body.side, body.action
    if side not in ("yes", "no"):
        raise HTTPException(400, "Side must be yes or no.")
    if action not in ("buy", "sell"):
        raise HTTPException(400, "Action must be buy or sell.")
    # NaN/Infinity parse fine on the wire — reject them (and absurd sizes)
    # before they reach Decimal, where they'd surface as raw 500s
    if body.shares is not None and (
        not math.isfinite(body.shares) or not 0 < body.shares <= 1_000_000_000
    ):
        raise HTTPException(400, "Invalid share amount.")
    if body.dollarsCents is not None and not math.isfinite(body.dollarsCents):
        raise HTTPException(400, "Invalid dollar amount.")
    t0 = perf_counter()

    # Idempotency-Key: a retried POST with the same key returns the original
    # fill instead of trading again. The key row lives in the trade's
    # transaction, and ON CONFLICT blocks on an in-flight duplicate until it
    # commits — concurrent double-clicks serialize for free.
    idem = (request.headers.get("idempotency-key") or "").strip()
    if len(idem) > 128:
        raise HTTPException(400, "Idempotency-Key header too long (max 128).")
    req_hash = _order_request_hash(slug, body)

    # matching window opens before the transaction: row-lock queueing time
    # (other traders holding the market lock) belongs in the matching p99
    t_match = perf_counter()
    async with session.begin():
        row = (
            await session.execute(
                text("SELECT * FROM markets WHERE slug = :slug FOR UPDATE"), {"slug": slug}
            )
        ).first()
        # hidden counts as missing even for a retry: the stored answer
        # carries the market's text
        if row is None or row.hidden_at is not None:
            raise HTTPException(404, "Market not found.")
        m = row._mapping
        # A market's author sets the resolution rules and resolves it — they
        # must not also trade it (that would let them front-run their own
        # call). Checked before the idempotency insert so no key is consumed.
        if m["creator_id"] is not None and m["creator_id"] == user["id"]:
            raise HTTPException(403, "You created this market, so you can't trade on it.")

        # The user before the key: inserting the key takes a shared lock on
        # its user, and two orders on different markets that both hold one
        # would deadlock when each asks for the exclusive lock.
        u = (
            await session.execute(
                text("SELECT * FROM users WHERE id = :id FOR UPDATE"), {"id": user["id"]}
            )
        ).one()._mapping
        balance = int(u["balance_cents"])

        # Idempotency replay first — before the status checks. Retries
        # cluster exactly around market close/resolution, and a replayed
        # fill must return the stored response, not "market closed".
        replayed = None
        if idem:
            ins = await session.execute(
                text("INSERT INTO idempotency_keys (user_id, key, request_hash) "
                     "VALUES (:u, :k, :h) ON CONFLICT (user_id, key) DO NOTHING"),
                {"u": user["id"], "k": idem, "h": req_hash},
            )
            if ins.rowcount == 0:
                prev = (
                    await session.execute(
                        text("SELECT request_hash, response FROM idempotency_keys "
                             "WHERE user_id = :u AND key = :k"),
                        {"u": user["id"], "k": idem},
                    )
                ).first()
                if prev is None or prev.response is None:
                    raise HTTPException(409, "That order is still processing — retry in a moment.")
                if prev.request_hash != req_hash:
                    raise HTTPException(409, "Idempotency key reused with a different order.")
                replayed = prev.response
        if replayed is not None:
            return replayed

        if m["status"] == "resolved":
            raise HTTPException(400, f"This market resolved {m['outcome']}. No more trading.")
        if m["status"] == "cancelled":
            raise HTTPException(400, "This market was cancelled and refunded. No more trading.")
        if m["status"] != "open" or m["closes_at"] < datetime.now(UTC):
            raise HTTPException(400, "This market has closed. Awaiting resolution.")

        if action == "buy":
            raw = body.dollarsCents
            amount_cents = round(raw) if (raw is not None and math.isfinite(raw)) else 0
            if amount_cents < 100:
                raise HTTPException(400, "Minimum order is $1.")
            if amount_cents > balance:
                raise HTTPException(400, "Insufficient balance.")
            fill_shares = shares_for_dollars(m["q_yes"], m["q_no"], side, amount_cents / 100)
            if fill_shares < Decimal("0.01"):
                raise HTTPException(400, "Order too small to fill at this price.")
            fill_price_cents = round(Decimal(amount_cents) / fill_shares)

            await session.execute(
                text("UPDATE users SET balance_cents = balance_cents - :a WHERE id = :id"),
                {"a": amount_cents, "id": u["id"]},
            )
            await session.execute(
                text(
                    "INSERT INTO positions (user_id, market_id, side, shares, cost_cents) "
                    "VALUES (:u,:m,:s,:sh,:c) "
                    "ON CONFLICT (user_id, market_id, side) "
                    "DO UPDATE SET shares = positions.shares + :sh, "
                    "cost_cents = positions.cost_cents + :c"
                ),
                {"u": u["id"], "m": m["id"], "s": side, "sh": fill_shares, "c": amount_cents},
            )
            await session.execute(
                text(f"UPDATE markets SET q_{'yes' if side == 'yes' else 'no'} = "
                     f"q_{'yes' if side == 'yes' else 'no'} + :sh WHERE id = :id"),
                {"sh": fill_shares, "id": m["id"]},
            )
        else:
            prow = (
                await session.execute(
                    text("SELECT * FROM positions WHERE market_id = :m AND user_id = :u "
                         "AND side = :s FOR UPDATE"),
                    {"m": m["id"], "u": u["id"], "s": side},
                )
            ).first()
            pos = prow._mapping if prow else None
            sell_shares = (
                Decimal(str(body.shares)).quantize(Decimal("1E-10"))
                if body.shares is not None else Decimal(0)
            )
            if pos is None or sell_shares <= 0 or sell_shares > pos["shares"]:
                raise HTTPException(400, "You do not have that many shares.")
            clamped = min(sell_shares, pos["shares"])

            amount_cents = sell_cents(m["q_yes"], m["q_no"], side, clamped)
            if amount_cents < 1:
                # paying a guaranteed 1¢ would mint money out of escrow —
                # dust positions are simply not sellable (resolution eats
                # them anyway)
                raise HTTPException(400, "Order too small — proceeds are less than 1¢.")
            fill_shares = clamped
            fill_price_cents = round(Decimal(amount_cents) / clamped)

            kept_ratio = 1 - clamped / pos["shares"]
            await session.execute(
                text("UPDATE users SET balance_cents = balance_cents + :a WHERE id = :id"),
                {"a": amount_cents, "id": u["id"]},
            )
            await session.execute(
                # the cast matters: next to a bigint, an untyped ratio is bound
                # as an integer and 0.5 becomes 0
                text("UPDATE positions SET shares = shares - :sh, "
                     "cost_cents = ROUND(cost_cents * CAST(:r AS numeric)) WHERE id = :id"),
                {"sh": clamped, "r": Decimal(str(kept_ratio)), "id": pos["id"]},
            )
            await session.execute(
                text(f"UPDATE markets SET q_{'yes' if side == 'yes' else 'no'} = "
                     f"q_{'yes' if side == 'yes' else 'no'} - :sh WHERE id = :id"),
                {"sh": clamped, "id": m["id"]},
            )

        trade_row = (
            await session.execute(
                text("INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, "
                     "amount_cents) VALUES (:m,:u,:s,:a,:sh,:p,:amt) RETURNING id"),
                {"m": m["id"], "u": u["id"], "s": side, "a": action,
                 "sh": fill_shares, "p": fill_price_cents, "amt": amount_cents},
            )
        ).first()
        await ledger.post_trade(
            session, user_id=u["id"], market_id=m["id"], amount_cents=amount_cents,
            cash="out" if action == "buy" else "in", trade_id=trade_row.id,
        )
        seq_row = (
            await session.execute(
                text("UPDATE markets SET event_seq = event_seq + 1 WHERE id = :id "
                     "RETURNING event_seq, q_yes, q_no, status, outcome"),
                {"id": m["id"]},
            )
        ).first()
        seq = seq_row.event_seq
        price_after = round(price_yes(seq_row.q_yes, seq_row.q_no) * 100)
        await session.execute(
            text("INSERT INTO price_history (market_id, price_cents) VALUES (:m, :p)"),
            {"m": m["id"], "p": price_after},
        )
        await record_event(
            session,
            aggregate=f"market:{m['slug']}",
            event_type="TradeExecuted",
            payload={
                "slug": m["slug"], "seq": seq, "side": side, "action": action,
                "shares": float(fill_shares), "priceCents": fill_price_cents,
                "amountCents": amount_cents, "trader": u["display_name"],
                "idempotencyKey": idem or None,
            },
            notify={"type": "tick", "slug": m["slug"], "seq": seq,
                    "price": price_after, "status": "open", "outcome": None},
        )

        # build the response inside the transaction so its exact body is
        # stored atomically with the fill — a replay returns this snapshot
        fresh = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
        bal = (await session.execute(
            text("SELECT balance_cents FROM users WHERE id = :id"), {"id": user["id"]}
        )).scalar_one()
        pos_rows = (
            await session.execute(
                text("SELECT side, shares, cost_cents FROM positions "
                     "WHERE market_id = :m AND user_id = :u"),
                {"m": fresh["id"], "u": user["id"]},
            )
        ).mappings().all()
        position = {"yes": {"shares": 0, "costCents": 0}, "no": {"shares": 0, "costCents": 0}}
        for r in pos_rows:
            position[r["side"]] = {"shares": float(r["shares"]), "costCents": int(r["cost_cents"])}

        response = {
            "fill": {
                "side": side, "action": action, "shares": float(round(fill_shares, 2)),
                "priceCents": fill_price_cents, "amountCents": amount_cents,
            },
            "market": market_view(fresh),
            "position": position,
            "balanceCents": int(bal),
        }
        if idem:
            await session.execute(
                text("UPDATE idempotency_keys SET response = CAST(:r AS JSONB) "
                     "WHERE user_id = :u AND key = :k"),
                {"r": json.dumps(response), "u": user["id"], "k": idem},
            )

    # fills only — idempotent replays return from inside the transaction and
    # would drag the latency story toward a cached read
    metrics.matching_latency.record(perf_counter() - t_match)
    metrics.order_latency.record(perf_counter() - t0)
    metrics.orders.add(1, {"action": action})
    return response


# -------------------------------- resolution --------------------------------


class ResolveBody(BaseModel):
    outcome: str | None = None


@router.post("/markets/{slug}/resolve")
async def resolve_market(
    slug: str,
    response: Response,
    body: ResolveBody | None = None,
    user: dict = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    body = body or ResolveBody()
    if body.outcome not in ("yes", "no"):
        raise HTTPException(400, "Outcome must be yes or no.")

    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")
    if m["creator_id"] != user["id"]:
        raise HTTPException(403, "Only the market creator can resolve.")
    if m["status"] == "resolved":
        raise HTTPException(400, "Market is already resolved.")
    if m["status"] == "cancelled":
        raise HTTPException(400, "Market was cancelled and refunded.")

    # give the connection back: settlement opens its own, and enough requests
    # holding one while waiting for a second would starve each other
    await session.rollback()

    # settlement is durable execution (ADR 0008): the workflow owns
    # resolution → settlement → payout → notify. "inline" mode runs the
    # identical functions in-process for tests without a worker.
    if settings.settlement_mode == "temporal":
        from temporalio.service import RPCError

        from app.temporal_client import (
            SettlementPending,
            SettlementUnavailable,
            request_resolution,
        )

        try:
            await request_resolution(m, body.outcome)
        except SettlementPending:
            # accepted, not failed: the workflow holds the signal durably
            fresh = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
            if fresh is None:
                raise HTTPException(404, "Market not found.") from None
            response.status_code = 202
            return {"market": market_view(fresh), "settling": True}
        except (SettlementUnavailable, RPCError, OSError) as err:
            raise HTTPException(503, "Settlement unavailable. Please retry shortly.") from err
        settled = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
        if settled is not None and settled["status"] == "cancelled":
            raise HTTPException(400, "Market was cancelled and refunded.")
        if settled is not None and settled["outcome"] not in (None, body.outcome):
            # the workflow keeps the first outcome it received; this request lost
            # that race, so report it the way the inline path does
            raise HTTPException(400, "Market is already resolved.")
    else:
        from app.market_lifecycle import LifecycleError, settle_market

        try:
            await settle_market(m["id"], body.outcome)
        except LifecycleError as err:
            if err.reason == "not_found":
                raise HTTPException(404, "Market not found.") from err
            if err.reason == "cancelled":
                raise HTTPException(400, "Market was cancelled and refunded.") from err
            raise HTTPException(400, "Market is already resolved.") from err

    fresh = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if fresh is None:  # an operator hid it meanwhile
        raise HTTPException(404, "Market not found.")
    return {"market": market_view(fresh)}


@router.post("/markets/{slug}/cancel")
async def cancel_market_route(
    slug: str,
    user: dict = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Creator voids an ambiguous market: every position is refunded its
    cost basis (docs/market-lifecycle.md). Markets left unresolved past the
    abandonment window are cancelled the same way by the lifecycle sweep."""
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")
    if m["creator_id"] != user["id"]:
        raise HTTPException(403, "Only the market creator can cancel.")
    if m["status"] == "resolved":
        raise HTTPException(400, "Market is already resolved.")

    from app.market_lifecycle import LifecycleError, cancel_market

    await session.rollback()  # as in resolve_market
    try:
        return await cancel_market(m["id"], "creator")
    except LifecycleError as err:
        if err.reason == "not_found":
            raise HTTPException(404, "Market not found.") from err
        raise HTTPException(400, "Market is already resolved.") from err


class ReportBody(BaseModel):
    reason: Literal["offensive", "personal", "unclear", "spam", "other"]
    details: str = Field("", max_length=500)


@router.post("/markets/{slug}/report")
async def report_market(
    slug: str,
    body: ReportBody,
    user: dict = Depends(report_limit),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Ask an operator to look at a market (docs/market-lifecycle.md). One
    report per person and market: sending another replaces it, and counts
    again if the first was dismissed."""
    async with session.begin():
        # locked, so hiding it waits and then closes this report too
        market_id = (await session.execute(
            text("SELECT id FROM markets WHERE slug = :s AND hidden_at IS NULL FOR SHARE"),
            {"s": slug},
        )).scalar_one_or_none()
        if market_id is None:
            raise HTTPException(404, "Market not found.")
        await session.execute(
            text("INSERT INTO market_reports (market_id, user_id, reason, details) "
                 "VALUES (:m, :u, :r, :d) ON CONFLICT (market_id, user_id) DO UPDATE SET "
                 "reason = :r, details = :d, created_at = now(), closed_at = NULL"),
            {"m": market_id, "u": user["id"], "r": body.reason, "d": body.details.strip()},
        )
    return {"ok": True}


@router.get("/health")
async def health(session: AsyncSession = Depends(get_read_session)) -> dict:
    try:
        behind = await missing_migration(session)
    except Exception as err:
        # nothing about the driver reaches the client; the traceback is logged
        logger.exception("health check: database unreachable")
        raise HTTPException(500, "unhealthy: database unreachable") from err
    if behind is not None:
        raise HTTPException(503, "unhealthy: waiting for a database migration")
    return {"ok": True}
