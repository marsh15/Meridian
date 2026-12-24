"""Phase 8: paged reads, ledger-equivalent aggregates, relay leadership,
consumer recovery, Redis outages mid-run and missed-tick recovery."""

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from app.db import SessionFactory, engine
from app.routers.ledger import NET_MINTED_SUM, USER_CASH_SUM
from consumers import candles, volume
from relay.main import build_message, relay_once
from tests.helpers import creator_post

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")


async def _market(question="Will the performance paths stay correct?", category="Tech") -> str:
    r = await creator_post("/api/markets", json={
        "question": question, "category": category, "closesAt": FUTURE,
        "description": "long text", "resolution": "rules", "initialYes": 50,
    })
    assert r.status_code == 200, r.text
    return r.json()["market"]["slug"]


async def _buy(client, slug, cents=1000, side="yes"):
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": side, "action": "buy", "dollarsCents": cents})
    assert r.status_code == 200, r.text
    return r.json()["fill"]


# --------------------------------- paging -----------------------------------


async def test_market_list_walks_every_page_once(client, alice):
    slugs = [await _market(f"Will paged market number {i} be listed?") for i in range(5)]
    # equal timestamps: the id half of the cursor has to break the tie
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE markets SET created_at = now()"))
    seen, cursor = [], None
    for _ in range(5):
        page = (await client.get("/api/markets", params={
            "limit": 2, **({"cursor": cursor} if cursor else {})})).json()
        seen += [m["slug"] for m in page["markets"]]
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert seen == slugs[::-1]
    for bad in (0, 101):
        assert (await client.get(f"/api/markets?limit={bad}")).status_code == 400


async def test_market_list_filters_and_stays_small(client, alice):
    tech = await _market("Will the 100% literal search work?", "Tech")
    await _market("Will the other market be hidden?", "Sports")
    for params, expected in [
        ({"category": "Tech"}, [tech]),
        ({"q": "SEARCH literal"}, [tech]),  # words match in any order, any case
        ({"q": "100%"}, [tech]),  # LIKE wildcards are plain characters
        ({"q": "_"}, []),
        ({"q": "literal", "category": "Sports"}, []),
    ]:
        body = (await client.get("/api/markets", params=params)).json()
        assert [m["slug"] for m in body["markets"]] == expected, params
    card = (await client.get("/api/markets")).json()["markets"][0]
    assert "description" not in card and "resolution" not in card
    async with engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO price_history (market_id, price_cents, created_at) "
            "SELECT m.id, g, now() + g * interval '1 second' "
            "FROM markets m, generate_series(1, 90) g WHERE m.slug = :s"), {"s": tech})
    listed = (await client.get("/api/markets", params={"category": "Tech"})).json()["markets"][0]
    assert listed["history"] == list(range(59, 91))  # newest 32, oldest first


async def test_categories_cover_markets_beyond_the_first_page(client, alice):
    busy = await _market("Will the busiest market lead its category?")
    for i in range(4):
        await _market(f"Will quiet market number {i} be counted?")
    await _market("Will another category be listed too?", "Sports")
    fill = await _buy(client, busy, 2500)
    from app.routers.markets import reset_categories_memo

    reset_categories_memo()
    cats = (await client.get("/api/categories")).json()["categories"]
    assert [(c["name"], c["count"], c["volumeCents"], c["traders"]) for c in cats] == [
        ("Tech", 5, fill["amountCents"], 1), ("Sports", 1, 0, 0)]
    assert len(cats[0]["top"]) == 3 and cats[0]["top"][0]["slug"] == busy
    assert cats[0]["top"][0]["volumeCents"] == fill["amountCents"]


async def test_profile_positions_page_without_gaps(client, alice):
    for i in range(5):
        # two pairs share a cost, so paging must break ties by id
        await _buy(client, await _market(f"Will position number {i} be paged?"), 100 * (1 + i // 2))
    url = f"/api/users/id/{alice['id']}/positions"
    seen, cursor = [], None
    for _ in range(4):
        page = (await client.get(url, params={
            "limit": 2, **({"cursor": cursor} if cursor else {})})).json()
        seen += page["positions"]
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert len({p["slug"] for p in seen}) == len(seen) == 5
    assert [p["costCents"] for p in seen] == sorted((p["costCents"] for p in seen), reverse=True)
    profile = (await client.get(f"/api/users/id/{alice['id']}")).json()
    assert profile["positions"] == seen and profile["positionsNextCursor"] is None
    for bad in ("x", "1", "1-2-3", "-1-2"):
        assert (await client.get(url, params={"cursor": bad})).status_code == 400
    r = await client.get(url, params={"cursor": "999999999999999999-9999999999"})
    assert r.status_code == 200 and len(r.json()["positions"]) == 5


# ------------------------------- aggregates ---------------------------------


async def test_leaderboard_equals_the_full_journal_sum(client, alice, bob, user_client):
    """The ranking reads the balance projection; it must agree with summing
    every ledger entry, through trades, a settlement and a reset."""
    a, b = await user_client("alice@test.io"), await user_client("bob@test.io")
    won, held = await _market(), await _market("Will this second market stay open?")
    await _buy(a, won, 5000, "yes")
    await _buy(b, won, 3000, "no")
    await _buy(b, held, 700, "yes")
    assert (await creator_post(f"/api/markets/{won}/resolve",
                               json={"outcome": "yes"})).status_code == 200
    assert (await b.post("/api/account/reset")).status_code == 200

    async with engine.connect() as conn:
        rows = (await conn.execute(text(f"""
            SELECT u.id, {USER_CASH_SUM} AS cash, {NET_MINTED_SUM} AS minted,
                   COALESCE(SUM(e.amount_cents) FILTER (WHERE e.ref_type = 'trade'), 0) AS vol
            FROM users u
            LEFT JOIN ledger_accounts a ON a.kind = 'user_cash' AND a.user_id = u.id
            LEFT JOIN ledger_entries e ON e.account_id = a.id GROUP BY u.id"""))).all()
    expected = {r.id: (int(r.cash), int(r.minted), int(r.vol)) for r in rows}
    board = (await client.get("/api/leaderboard?limit=100")).json()["leaderboard"]
    assert {e["id"]: (e["cashCents"], e["mintedCents"], e["volumeCents"])
            for e in board} == expected
    pnl = [e["realizedPnlCents"] for e in board]
    assert pnl == sorted(pnl, reverse=True) and pnl[0] > 0
    await a.aclose()
    await b.aclose()


async def test_candles_open_and_close_follow_time_not_id(client, alice):
    slug = await _market()
    day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=9)
    async with engine.begin() as conn:
        # inserted newest first, with a tie on the last timestamp
        for hour, price in ((20, 70), (20, 75), (12, 90), (2, 30)):
            await conn.execute(text(
                "INSERT INTO price_history (market_id, price_cents, created_at) "
                "SELECT id, :p, :t FROM markets WHERE slug = :s"),
                {"p": price, "t": day + timedelta(hours=hour), "s": slug})
    first = (await client.get(f"/api/markets/{slug}/candles?range=all")).json()["candles"][0]
    assert (first["o"], first["h"], first["l"], first["c"]) == (30, 90, 30, 75)


async def test_chart_markers_use_the_lifecycle_index(client, alice):
    """Explains the statement the chart really sends, not a copy of it."""
    slug, sent = await _market(), []

    def note(_conn, _cursor, statement, parameters, *_):
        if "FROM outbox_events" in statement:
            sent.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        assert (await client.get(f"/api/markets/{slug}/candles?range=1d")).status_code == 200
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)
    [(statement, parameters)] = sent
    async with engine.connect() as conn:
        await conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await conn.exec_driver_sql(
            f"EXPLAIN {statement}", parameters)).scalars())
        await conn.rollback()
    # the condition too: scanning the whole index would also name it
    assert "ix_outbox_events_lifecycle" in plan and "Index Cond: (aggregate = " in plan, plan


# -------------------------- relay and consumers -----------------------------


class _Producer:
    def __init__(self):
        self.sent = []

    async def send_and_wait(self, topic, key, value):
        self.sent.append(json.loads(value)["outboxId"])


async def test_only_one_relay_publishes_and_a_standby_takes_over(client, alice):
    slug = await _market()
    await _buy(client, slug)
    first, second = _Producer(), _Producer()
    holding, release = asyncio.Event(), asyncio.Event()

    class Stalls(_Producer):
        async def send_and_wait(self, topic, key, value):
            await first.send_and_wait(topic, key, value)
            holding.set()
            await release.wait()
            raise ConnectionError("leader died mid-batch")

    async def lead():
        async with SessionFactory() as session:
            await relay_once(Stalls(), session)

    leader = asyncio.create_task(lead())
    await holding.wait()
    async with SessionFactory() as session:
        # not even the rows the leader hasn't claimed: order would break
        await session.execute(text("SELECT 1"))
        await session.commit()
        assert await relay_once(second, session) is None
    assert second.sent == []
    release.set()
    with contextlib.suppress(ConnectionError):
        await leader
    async with SessionFactory() as session:
        assert await relay_once(second, session) == 2  # resumes from the first unmarked row
    assert second.sent == sorted(second.sent) and second.sent[0] == first.sent[0]


async def _events(slug: str) -> list[dict]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT o.id, o.aggregate, o.event_type, o.payload, o.created_at, m.id AS market_id "
            "FROM outbox_events o JOIN markets m ON 'market:' || m.slug = o.aggregate "
            "WHERE m.slug = :s ORDER BY o.id"), {"s": slug})).mappings().all()
    return [json.loads(json.dumps(build_message(r))) for r in rows]


async def test_late_trades_count_but_never_overwrite_the_settlement(client, alice):
    slug = await _market()
    fills = [await _buy(client, slug), await _buy(client, slug, 500)]
    assert (await creator_post(f"/api/markets/{slug}/resolve",
                               json={"outcome": "no"})).status_code == 200
    evs = await _events(slug)
    trades = [e for e in evs if e["type"] == "TradeExecuted"]
    lifecycle = [e for e in evs if e["type"] != "TradeExecuted"]
    # all in one minute, whatever the wall clock did during the test
    minute = datetime.now(UTC).replace(second=0, microsecond=0)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE outbox_events SET created_at = :t"), {"t": minute})
    for e in evs:
        e["occurredAt"] = minute.isoformat()

    for ev in [*lifecycle, *trades, *lifecycle, *trades]:  # late, then all duplicated
        for module in (candles, volume):
            async with SessionFactory() as session, session.begin():
                await module.handle(session, ev)
    async with engine.connect() as conn:
        stats = (await conn.execute(text("SELECT * FROM market_stats"))).mappings().one()
        candle = (await conn.execute(text("SELECT * FROM candles_1m"))).mappings().one()
    total = sum(f["amountCents"] for f in fills)
    assert (stats["status"], stats["last_price_cents"]) == ("resolved", 0)
    assert (stats["trade_count"], stats["volume_cents"]) == (2, total)
    assert (candle["close_cents"], candle["trades"], candle["volume_cents"]) == (0, 2, total)
    assert candle["open_cents"] == fills[0]["priceCents"]


async def test_rebuild_after_resolution_restores_trade_candles(client, alice):
    """Replaying history for an already-resolved market used to skip every
    trade, because the handler asked for the market's status today."""
    slug = await _market()
    fill = await _buy(client, slug)
    assert (await creator_post(f"/api/markets/{slug}/resolve",
                               json={"outcome": "yes"})).status_code == 200
    evs = await _events(slug)
    for e in evs:
        if e["type"] == "TradeExecuted":  # the trade was an hour before settlement
            e["occurredAt"] = (datetime.fromisoformat(e["occurredAt"])
                               - timedelta(hours=1)).isoformat()
        async with SessionFactory() as session, session.begin():
            await candles.handle(session, e)
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT close_cents, trades FROM candles_1m ORDER BY bucket_start"))).all()
    assert [tuple(r) for r in rows] == [(fill["priceCents"], 1), (100, 0)]


async def test_lifecycle_events_apply_without_a_created_row(client, alice):
    slug = await _market()
    assert (await creator_post(f"/api/markets/{slug}/resolve",
                               json={"outcome": "yes"})).status_code == 200
    resolved = next(e for e in await _events(slug) if e["type"] == "MarketResolved")
    async with SessionFactory() as session, session.begin():
        await volume.handle(session, resolved)
    async with engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT status, outcome, last_price_cents FROM market_stats"))).one()
    assert tuple(row) == ("resolved", "yes", 100)


async def test_supervisor_restarts_a_crashed_pump(monkeypatch):
    """The entrypoint itself: it used to call a coroutine object, so no
    consumer ever ran."""
    from consumers import __main__ as entry

    runs = []

    async def fake_pump(group, topics, handler):
        runs.append((group, topics, handler))
        if len(runs) <= 3:
            raise ConnectionError("broker went away")
        await asyncio.Event().wait()

    real_sleep = asyncio.sleep
    monkeypatch.setattr(entry, "pump", fake_pump)
    monkeypatch.setattr(entry, "setup_telemetry", lambda **_: None)
    monkeypatch.setattr(entry.asyncio, "sleep", lambda _s: real_sleep(0))
    task = asyncio.create_task(entry.main())
    try:
        async with asyncio.timeout(5):
            while len(runs) < 6:
                await real_sleep(0.01)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert {r[0] for r in runs[3:]} == {
        "meridian-candles", "meridian-volume", "meridian-analytics"}


class _Msg:
    key, topic, offset = b"1", "t", 7
    value = b'{"outboxId": 1}'


@pytest.mark.parametrize("err,dead_lettered", [
    (OperationalError("q", {}, Exception("server closed the connection")), False),
    (ConnectionRefusedError("postgres is down"), False),
    (DBAPIError("q", {}, type("E", (Exception,), {"sqlstate": "57P01"})()), False),
    (IntegrityError("q", {}, Exception("fk")), True),
    (KeyError("priceCents"), True),
])
async def test_only_poison_is_dead_lettered(monkeypatch, err, dead_lettered):
    from consumers import common

    log = []

    class Consumer:
        def __init__(self, *_a, **_k):
            self.sent = False

        async def start(self): ...
        async def stop(self): ...

        async def getone(self):
            if self.sent:
                raise asyncio.CancelledError
            self.sent = True
            return _Msg()

        async def commit(self):
            log.append("commit")

    class Dlq:
        def __init__(self, **_k): ...
        async def start(self): ...
        async def stop(self): ...

        async def send_and_wait(self, **_k):
            log.append("dlq")

    async def handler(_session, _event):
        raise err

    async def no_lag(_group): ...

    monkeypatch.setattr(common, "AIOKafkaConsumer", Consumer)
    monkeypatch.setattr(common, "AIOKafkaProducer", Dlq)
    monkeypatch.setattr(common, "measure_pending", no_lag)
    with pytest.raises(asyncio.CancelledError if dead_lettered else type(err)):
        await common.pump("g", ["t"], handler)
    assert log == (["dlq", "commit"] if dead_lettered else [])


# ---------------------------- Redis and streams -----------------------------


async def test_redis_dying_mid_run_falls_back_everywhere(client, alice, fake_redis, monkeypatch):
    from app import redis as redis_mod
    from app.fanout import tick_hub
    from app.routers.stream import _tick_stream

    slug = await _market()
    await tick_hub.start()
    stream = None
    try:
        assert tick_hub.enabled
        calls = []

        async def down(*_a, **_k):
            calls.append(1)
            raise ConnectionError("redis is gone")

        for name in ("get", "set", "incr", "delete", "publish", "execute_command"):
            monkeypatch.setattr(fake_redis, name, down)

        class DeadPubSub:
            async def subscribe(self, *_a):
                await down()

            async def aclose(self): ...

        monkeypatch.setattr(fake_redis, "pubsub", DeadPubSub)

        # a new stream is served from Postgres instead of failing
        assert await tick_hub.subscribe() is None
        stream = _tick_stream(slug)
        assert json.loads((await anext(stream)).split("data: ")[1])["slug"] == slug
        assert "event: ping" in await anext(stream)
        fill = await _buy(client, slug)
        async with asyncio.timeout(10):
            tick = json.loads((await anext(stream)).split("data: ")[1])
        assert tick["seq"] == 1 and fill["amountCents"] == 1000

        # reads and rate limits keep working, and the outage costs one failed
        # command per cooldown rather than several per request. The bridge may
        # still be publishing that fill's tick: stop it, it isn't a request
        await tick_hub.stop()
        calls.clear()
        monkeypatch.setattr(redis_mod, "_retry_at", 0.0)
        for _ in range(5):
            assert (await client.get("/api/markets")).status_code == 200
        assert len(calls) == 1
    finally:
        if stream is not None:
            await stream.aclose()
        await tick_hub.stop()


async def test_quiet_market_still_gets_heartbeats(client, alice, monkeypatch):
    """Other markets' ticks used to reset the idle timer, so a quiet market's
    stream looked dead for as long as the rest of the exchange was busy."""
    from app.fanout import tick_hub
    from app.routers import stream

    slug = await _market()
    monkeypatch.setattr(stream, "PING_S", 0.4)
    s = stream._tick_stream(slug)

    async def busy_elsewhere():
        while True:
            tick_hub._broadcast('{"type":"tick","slug":"another","seq":1}')
            await asyncio.sleep(0.05)

    noise = None
    try:
        assert "event: tick" in await anext(s)  # snapshot
        assert await anext(s) == stream.PING  # at once, so clients can arm their timer
        noise = asyncio.create_task(busy_elsewhere())
        async with asyncio.timeout(5):
            assert await anext(s) == stream.PING
            assert await anext(s) == stream.PING
    finally:
        if noise is not None:
            noise.cancel()
        await s.aclose()
        await tick_hub.stop()


async def test_ticks_redis_refused_trigger_a_resync():
    from app.fanout import CHANNEL, RESYNC, TickHub

    class Flaky:
        def __init__(self):
            self.down, self.sent = True, []

        async def publish(self, channel, payload):
            if self.down:
                raise ConnectionError
            assert channel == CHANNEL
            self.sent.append(payload)

    r, pending = Flaky(), asyncio.Queue()
    task = asyncio.create_task(TickHub()._publish_loop(r, pending))
    try:
        for p in ("1", "2"):
            pending.put_nowait(p)
        while not pending.empty():
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        r.down = False
        for p in ("3", "4", "5"):
            pending.put_nowait(p)
        async with asyncio.timeout(2):
            while len(r.sent) < 4:
                await asyncio.sleep(0)
        assert r.sent == [RESYNC, "3", "4", "5"]  # one resync, then commit order
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_client_that_cannot_keep_up_is_disconnected():
    from app.fanout import TickHub

    hub = TickHub()
    slow, healthy = asyncio.Queue(maxsize=2), asyncio.Queue(maxsize=10)
    hub._queues |= {slow, healthy}
    for p in ("a", "b", "c"):
        hub._broadcast(p)
    assert slow.get_nowait() is None and slow.empty()  # end of stream → reconnect
    assert [healthy.get_nowait() for _ in range(3)] == ["a", "b", "c"]
    assert slow not in hub._queues


# ------------------------------- monitoring ---------------------------------


async def test_outbox_health_reports_and_warns(client, alice, caplog, monkeypatch):
    from app.config import settings
    from app.outbox_cleanup import log, log_outbox_health

    monkeypatch.setattr(log, "disabled", False)  # alembic's fileConfig turned it off
    await _buy(client, await _market())
    with caplog.at_level("INFO", logger="meridian.outbox"):
        health = await log_outbox_health()
        assert (health["rows"], health["unpublished"]) == (2, 2)
        assert health["bytes"] > 0 and health["database_bytes"] > health["bytes"]
        assert caplog.records[-1].levelname == "INFO"
        monkeypatch.setattr(settings, "outbox_warn_rows", 2)
        await log_outbox_health()
        assert caplog.records[-1].levelname == "WARNING"
