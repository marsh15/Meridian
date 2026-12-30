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
# control message on that channel: ticks were lost upstream, so every stream
# must end and let its client reconnect for fresh state
RESYNC = '{"type":"resync"}'
LOCAL_PROBE_S = 30.0


async def _hold(conn: asyncpg.Connection, probe_s: float) -> None:
    """Keep a LISTEN connection until it is gone, then raise. A server that
    restarts closes it and is noticed at once; a half-dead TCP path (NAT
    timeout, no FIN) never says anything, so that is what the probe is for."""
    dropped = asyncio.Event()
    conn.add_termination_listener(lambda _c: dropped.set())
    while True:
        try:
            async with asyncio.timeout(probe_s):
                await dropped.wait()
        except TimeoutError:
            await conn.execute("SELECT 1")
        else:
            raise ConnectionError("the database closed the listener connection")


class TickHub:
    """Process-wide pg LISTEN → Redis PUBLISH bridge."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._starter: asyncio.Task | None = None
        self._pg: asyncpg.Connection | None = None
        self.active_streams = 0
        # in-memory fan-out (no Redis): one shared LISTEN task, N client queues
        self._local_task: asyncio.Task | None = None
        self._local_pg: asyncpg.Connection | None = None
        self._queues: set[asyncio.Queue] = set()
        self._local_ready = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return self._task is not None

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
        """Hand a tick (or None = end of stream) to every client queue. A
        client too slow to drain its queue is disconnected rather than
        blocking the rest: dropping single ticks could lose the last one of
        a quiet market for good, while a reconnect refetches everything."""
        for q in list(self._queues):
            if q.full():
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)
                self._queues.discard(q)
                continue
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
                await _hold(conn, LOCAL_PROBE_S)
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
        dropped = False
        while True:
            publisher = None
            try:
                conn = await asyncpg.connect(settings.asyncpg_dsn)
                self._pg = conn
                # one queue, one publisher: a task per tick could reach Redis
                # out of order and leave a pre-resolution price on screen
                pending: asyncio.Queue[str] = asyncio.Queue()
                publisher = asyncio.create_task(self._publish_loop(r, pending))

                def on_notify(_c, _pid, _ch, payload: str, _q=pending) -> None:
                    _q.put_nowait(payload)

                await conn.add_listener("market_ticks", on_notify)
                if dropped:
                    # notifications sent while we were away are gone
                    pending.put_nowait(RESYNC)
                    dropped = False
                await _hold(conn, LOCAL_PROBE_S)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("tick bridge dropped — reconnecting in 1s", exc_info=True)
                dropped = True
                await asyncio.sleep(1)
            finally:
                if publisher is not None:
                    publisher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await publisher
                if self._pg is not None:
                    with contextlib.suppress(Exception):
                        await self._pg.close()
                    self._pg = None

    async def _publish_loop(self, r, pending: asyncio.Queue) -> None:
        """Publish in commit order. A tick Redis refuses is lost to the
        clients subscribed there, so once Redis answers again they are told
        to resync before anything newer is sent."""
        missed = False
        while True:
            payload = await pending.get()
            try:
                if missed:
                    await r.publish(CHANNEL, RESYNC)
                    missed = False
                await r.publish(CHANNEL, payload)
            except Exception as err:
                missed = True
                redis_mod.mark_down(err)

    async def subscribe(self):
        """A Redis pubsub subscribed to the tick channel, or None when the
        hub isn't running or Redis is unreachable right now (the caller
        falls back to the in-process fan-out)."""
        r = await redis_mod.get_redis()
        if r is None or not self.enabled:
            return None
        pubsub = r.pubsub()
        try:
            await pubsub.subscribe(CHANNEL)
        except Exception as err:
            redis_mod.mark_down(err)
            with contextlib.suppress(Exception):
                await pubsub.aclose()
            return None
        return pubsub


tick_hub = TickHub()
