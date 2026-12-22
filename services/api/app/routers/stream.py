"""SSE live-price streams (ADR 0004, fan-out in ADR 0009).

Ticks originate as pg_notify inside the trade/resolve transaction and are
delivered by Postgres on commit, so a rolled-back trade never reaches the
stream. Delivery to clients goes through the process-wide Redis fan-out
hub: with Redis via a pubsub, without it via an in-memory queue fed by the
hub's single shared Postgres LISTEN connection. A `ping` event at the start
and after every 15 s without output keeps proxies from closing idle
connections, and lets the browser tell a quiet stream from a dead one: the
Next rewrite keeps the browser's side open after this process dies, and
EventSource hides comment heartbeats from the page.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from time import monotonic

import anyio
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from starlette.types import Receive, Scope, Send

from app.config import settings
from app.db import SessionFactory
from app.fanout import tick_hub
from app.views import market_status

router = APIRouter(prefix="/api")

HEADERS = {
    # no-transform: Next's compression (the /api rewrite in the deploy image)
    # skips responses carrying it; without it a gzip-accepting client (every
    # browser, Cloudflare's edge) got the stream stuck in the compressor
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


PING_S = 15.0
PING = "event: ping\ndata: {}\n\n"
SNAPSHOT_TIMEOUT_S = 5.0


def _sse(data: dict) -> str:
    return f"event: tick\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _market_snapshot(slug: str) -> dict | None:
    # Starlette cancels the stream at every await after disconnect. Shield the
    # short read through session close, never the long-lived event loop.
    with anyio.CancelScope(shield=True):
        async with SessionFactory() as session, asyncio.timeout(SNAPSHOT_TIMEOUT_S):
            row = (
                await session.execute(
                    text(
                        "SELECT slug, event_seq, q_yes, q_no, status, outcome, closes_at "
                        "FROM markets WHERE slug = :slug"
                    ),
                    {"slug": slug},
                )
            ).first()
    await anyio.lowlevel.checkpoint_if_cancelled()
    if row is None:
        return None
    from app.amm import price_yes

    price = 100 if row.status == "resolved" and row.outcome == "yes" else (
        0 if row.status == "resolved" else round(price_yes(row.q_yes, row.q_no) * 100)
    )
    return {"type": "tick", "slug": row.slug, "seq": row.event_seq, "price": price,
            "status": market_status(row.status, row.closes_at), "outcome": row.outcome}


def _until_ping(last_output: float) -> float:
    # measured from the last thing THIS client was sent: on a one-market
    # stream, other markets' ticks wake the loop without producing output
    return max(0.0, last_output + PING_S - monotonic())


async def _tick_stream(slug: str | None) -> AsyncIterator[str]:
    pubsub = await tick_hub.subscribe()
    if pubsub is not None:
        tick_hub.active_streams += 1
        try:
            # subscribed before the snapshot, so nothing ticks in between
            if slug is not None:
                try:
                    snapshot = await _market_snapshot(slug)
                except TimeoutError:
                    return  # EventSource reconnects for a fresh snapshot
                if snapshot is not None:
                    yield _sse(snapshot)
            yield PING
            last = monotonic()
            # get_message handles its own timeout per call; wrapping an
            # async generator's __anext__ in wait_for instead corrupts the
            # generator on cancel and busy-loops the event loop
            while True:
                try:
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=_until_ping(last)
                    )
                except Exception:
                    # broken pubsub (redis restart mid-stream): end the
                    # stream; the browser's EventSource reconnects and
                    # falls back or resubscribes
                    return
                if msg is None:
                    if _until_ping(last) == 0:
                        yield PING
                        last = monotonic()
                    continue
                data = json.loads(msg["data"])
                if data.get("type") == "resync":
                    return  # ticks were lost: reconnect for fresh state
                if slug is None or data.get("slug") == slug:
                    yield _sse(data)
                    last = monotonic()
        finally:
            tick_hub.active_streams -= 1
            with contextlib.suppress(Exception):
                await pubsub.aclose()
        return

    # no Redis: one shared Postgres LISTEN per process (TickHub) fans out to
    # a queue per client — connections never scale with browsers
    queue = tick_hub.subscribe_local()
    tick_hub.active_streams += 1
    try:
        try:
            await tick_hub.wait_local_ready()
        except TimeoutError:
            # The database listener is not ready; let EventSource retry.
            return
        if slug is not None:
            try:
                snapshot = await _market_snapshot(slug)
            except TimeoutError:
                return  # EventSource reconnects for a fresh snapshot
            if snapshot is not None:
                yield _sse(snapshot)
        yield PING
        last = monotonic()
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=_until_ping(last))
            except TimeoutError:
                yield PING
                last = monotonic()
                continue
            if payload is None:
                # upstream LISTEN dropped (or hub stopping): end the stream so
                # the browser's EventSource reconnects and re-snapshots
                return
            data = json.loads(payload)
            if slug is None or data.get("slug") == slug:
                yield _sse(data)
                last = monotonic()
    finally:
        tick_hub.active_streams -= 1
        tick_hub.unsubscribe_local(queue)


class LimitedStream(StreamingResponse):
    """Reserve before subscribing and release even on cancellation or send failure."""

    active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if LimitedStream.active >= settings.max_sse_streams:
            raise HTTPException(503, "Stream capacity reached.", headers={"Retry-After": "15"})
        LimitedStream.active += 1
        try:
            await super().__call__(scope, receive, send)
        finally:
            LimitedStream.active -= 1


@router.get("/stream")
async def stream_all() -> StreamingResponse:
    """Every market's ticks — used by the home page ticker tape."""
    return LimitedStream(_tick_stream(None), media_type="text/event-stream", headers=HEADERS)


@router.get("/markets/{slug}/stream")
async def stream_market(slug: str) -> StreamingResponse:
    # The existence check runs on a short-lived session on purpose: a
    # yield-dependency would hold its pooled connection (in an open read
    # transaction) until the stream ends — minutes per viewer — and ~15
    # concurrent viewers would exhaust the pool for the whole API.
    async with SessionFactory() as session:
        exists = await session.execute(text("SELECT 1 FROM markets WHERE slug = :s"), {"s": slug})
        if exists.first() is None:
            raise HTTPException(404, "Market not found.")
    return LimitedStream(_tick_stream(slug), media_type="text/event-stream", headers=HEADERS)
