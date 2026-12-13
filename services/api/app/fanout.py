"""SSE tick fan-out (phase 5, ADR 0009).

Either way the process holds ONE Postgres LISTEN connection on
`market_ticks` — connections scale with processes, never with browsers.
Without Redis that connection fans each tick out in memory to every
subscribed SSE client (one bounded asyncio.Queue each). With Redis, the
bridge instead republishes every committed tick to the Redis channel
`meridian:ticks` and SSE clients subscribe there. Postgres keeps its
transactional semantics (pg_notify still fires only on commit — Redis is
pure fan-out, never the source of truth), and with >1 API instance every
instance's clients see every tick.
"""

import asyncio
import contextlib
import logging

import asyncpg

from app import redis as redis_mod
from app.config import settings

log = logging.getLogger("meridian.fanout")

CHANNEL = "meridian:ticks"
LOCAL_PROBE_S = 30.0


class TickHub:
    """Process-wide pg LISTEN → Redis PUBLISH bridge."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._starter: asyncio.Task | None = None
        self._pg: asyncpg.Connection | None = None
        self.active_streams = 0
        # fire-and-forget publish tasks must be referenced or the GC may
        # cancel them mid-flight; the discard callback keeps the set small
        self._bg_tasks: set[asyncio.Task] = set()
        # in-memory fan-out (no Redis): one shared LISTEN task, N client queues
        self._local_task: asyncio.Task | None = None
        self._local_pg: asyncpg.Connection | None = None
        self._queues: set[asyncio.Queue] = set()
        self._local_ready = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return self._task is not None

    @property
    def local_subscribers(self) -> int:
        return len(self._queues)

    async def start(self) -> None:
        if self._task is not None or self._starter is not None:
            return
        r = await redis_mod.get_redis()
        if r is not None:
            self._task = asyncio.create_task(self._bridge(r))
            return
        # no Redis (disabled, or briefly down at boot): serve clients from
        # the shared in-process LISTEN; if Redis is merely late, keep
        # retrying in the background and switch over when it comes up
        self._ensure_local()
        if settings.redis_url:
            self._starter = asyncio.create_task(self._start_when_ready())

    async def _start_when_ready(self) -> None:
        while settings.redis_url:
            await asyncio.sleep(5.0)
            r = await redis_mod.get_redis()
            if r is not None:
                self._starter = None
                self._task = asyncio.create_task(self._bridge(r))
                # end in-memory streams; browsers reconnect onto Redis
                await self._stop_local()
                return
        self._starter = None

    async def stop(self) -> None:
        for attr in ("_starter", "_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(self, attr, None)
        if self._pg is not None:
            with contextlib.suppress(Exception):
                await self._pg.close()
            self._pg = None
        await self._stop_local()

    # ---- in-memory fan-out (no Redis) ----

    def _ensure_local(self) -> None:
        if self._local_task is None or self._local_task.done():
            self._local_task = asyncio.create_task(self._listen_local())

    async def _stop_local(self) -> None:
        self._local_ready.clear()
        task, self._local_task = self._local_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._local_pg is not None:
            with contextlib.suppress(Exception):
                await self._local_pg.close()
            self._local_pg = None
        self._broadcast(None)

    def _broadcast(self, payload: str | None) -> None:
        """Hand a tick (or None = end of stream) to every client queue. A slow
        client's queue drops its oldest entry rather than blocking the rest;
        each tick carries the full price state, so a newer one supersedes."""
        for q in list(self._queues):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(payload)

    def subscribe_local(self) -> asyncio.Queue:
        """A queue fed by the shared LISTEN connection (started on demand).
        None on the queue means the upstream dropped: end the stream and let
        the client reconnect. Pair with unsubscribe_local()."""
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._queues.add(q)
        self._ensure_local()
        return q

    def unsubscribe_local(self, q: asyncio.Queue) -> None:
        self._queues.discard(q)

    async def wait_local_ready(self) -> None:
        """Wait until LISTEN is registered before reading a client snapshot."""
        await asyncio.wait_for(self._local_ready.wait(), timeout=10.0)

    async def _listen_local(self) -> None:
        loop = asyncio.get_running_loop()
        backoff = 1.0
        while True:
            conn = None
            try:
                conn = await asyncpg.connect(settings.asyncpg_dsn)
                self._local_pg = conn

                def on_notify(_c, _pid, _ch, payload: str) -> None:
                    loop.call_soon_threadsafe(self._broadcast, payload)

                await conn.add_listener("market_ticks", on_notify)
                self._local_ready.set()
                backoff = 1.0
                # probe so a half-dead TCP path surfaces as a reconnect
                while True:
                    await asyncio.sleep(LOCAL_PROBE_S)
                    await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("tick listener dropped — reconnecting in %.0fs", backoff,
                            exc_info=True)
                # ticks may have been missed; make clients resync via reconnect
                self._broadcast(None)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                self._local_ready.clear()
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
                self._local_pg = None

    async def _bridge(self, r) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                conn = await asyncpg.connect(settings.asyncpg_dsn)
                self._pg = conn

                def on_notify(_c, _pid, _ch, payload: str) -> None:
                    # called on the event-loop thread; schedule the publish
                    loop.call_soon_threadsafe(self._publish_now, r, payload)

                await conn.add_listener("market_ticks", on_notify)
                # a half-dead TCP path (NAT idle timeout, no FIN) never
                # raises — probe the connection so the link failure turns
                # into the reconnect below instead of silent ticklessness
                while True:
                    await asyncio.sleep(30.0)
                    await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("tick bridge dropped — reconnecting in 1s", exc_info=True)
                await asyncio.sleep(1)
            finally:
                if self._pg is not None:
                    with contextlib.suppress(Exception):
                        await self._pg.close()
                    self._pg = None

    def _publish_now(self, r, payload: str) -> None:
        async def _publish() -> None:
            try:
                await r.publish(CHANNEL, payload)
            except Exception:
                log.warning("tick publish failed", exc_info=True)

        task = asyncio.ensure_future(_publish())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def subscribe(self):
        """A Redis pubsub subscribed to the tick channel, or None when the
        hub isn't running (caller falls back to direct pg LISTEN)."""
        r = await redis_mod.get_redis()
        if r is None or not self.enabled:
            return None
        pubsub = r.pubsub()
        await pubsub.subscribe(CHANNEL)
        return pubsub


tick_hub = TickHub()
