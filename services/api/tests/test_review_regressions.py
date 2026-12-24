"""Defects found in the full-project review, each reproduced here first."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import engine
from app.routers.markets import _span_window
from tests.helpers import creator_post

FUTURE = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
MARKET = {
    "question": "Will the review regressions stay fixed?", "category": "Tech",
    "closesAt": FUTURE, "initialYes": 50,
}


async def _market(**over) -> str:
    r = await creator_post("/api/markets", json={**MARKET, **over})
    assert r.status_code == 200, r.text
    return r.json()["market"]["slug"]


async def _exec(sql: str, **params) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql), params)


async def test_far_future_market_is_refused_and_cannot_break_the_list(client, alice):
    r = await client.post("/api/markets", json={**MARKET, "closesAt": "9999-12-31"})
    assert r.status_code == 400
    assert "2099 or earlier" in r.json()["error"]

    # a row that predates the limit: closes_at + 7 days overflows a datetime,
    # and one such market used to turn the whole list into a 500
    slug = await _market()
    await _exec("UPDATE markets SET closes_at = '9999-12-31 23:59:59+00' WHERE slug = :s", s=slug)
    for url in ("/api/markets", "/api/categories", f"/api/markets/{slug}"):
        assert (await client.get(url)).status_code == 200, url
    assert (await client.get(f"/api/markets/{slug}")).json()["market"]["autoCancelAt"] is None


async def test_values_postgres_cannot_hold_are_client_errors(client, alice):
    slug = await _market()
    for url in (
        "/api/markets?q=%00", "/api/markets?cursor=%00", "/api/markets?category=%00",
        "/api/markets/%00", "/api/users/%00",
        f"/api/markets/{slug}/trades?before_id=99999999999",
        f"/api/markets/{slug}/history?before_id=99999999999",
    ):
        r = await client.get(url)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid request."}), url

    for question in (r"Will a \u0000 byte be refused?", r"Will a \ud800 surrogate be refused?"):
        r = await client.post(
            "/api/markets", headers={"content-type": "application/json"},
            # raw JSON: the escapes must reach the server undecoded
            content=f'{{"question":"{question}","category":"Tech","closesAt":"{FUTURE}",'
                    '"initialYes":50}',
        )
        assert r.status_code == 400, question


@pytest.mark.parametrize("side", ["yes", "no"])
async def test_a_position_is_valued_at_its_own_sides_price(client, alice, side):
    """NO shares were marked at the YES price in the portfolio and profile."""
    slug = await _market(initialYes=80)
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": side, "action": "buy", "dollarsCents": 1_000,
    })
    assert r.status_code == 200, r.text
    yes = r.json()["market"]["price"]
    want = yes if side == "yes" else 100 - yes

    pos = (await client.get("/api/portfolio")).json()["positions"][0]
    assert pos["priceCents"] == want
    assert pos["valueCents"] == round(pos["shares"] * want)
    # one small buy moves the price a little: the stake is still worth about $10
    assert abs(pos["pnlCents"]) < 150
    profile = (await client.get(f"/api/users/id/{alice['id']}")).json()["positions"][0]
    assert (profile["priceCents"], profile["valueCents"]) == (want, pos["valueCents"])


async def test_signup_grants_the_configured_balance(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "start_balance_cents", 50_000)
    r = await client.post("/api/auth/signup", json={"email": "s@test.io", "password": "secret1"})
    assert r.json()["user"]["balanceCents"] == 50_000
    rec = (await client.get("/api/ledger/reconcile")).json()
    assert rec["balanced"] and rec["userProjectionMatches"]


async def test_one_failing_market_does_not_stop_the_sweep(client, alice, monkeypatch):
    from app import market_lifecycle as lifecycle

    for i in range(3):
        await _market(question=f"Will sweep market number {i} be handled?")
    await _exec("UPDATE markets SET closes_at = now() - interval '30 days'")

    real, seen = lifecycle.cancel_market, []

    async def flaky(market_id, reason):
        seen.append(market_id)
        if len(seen) == 1:
            raise RuntimeError("broken market")
        return await real(market_id, reason)

    monkeypatch.setattr(lifecycle, "cancel_market", flaky)
    assert await lifecycle.sweep_once() == {"closed": 0, "cancelled": 2}
    assert len(seen) == 3


async def test_quiet_market_charts_as_a_flat_line(client, alice):
    slug = await _market(initialYes=60)
    await _exec("UPDATE price_history SET created_at = now() - interval '3 days'")
    body = (await client.get(f"/api/markets/{slug}/candles?range=1d")).json()
    assert [(c["c"], c["v"]) for c in body["candles"]] == [(60, 0), (60, 0)]
    span = body["candles"][1]["t"] - body["candles"][0]["t"]
    assert 86_400 - 900 <= span <= 86_400 + 900


def test_span_window_only_adds_missing_edges():
    hour = timedelta(hours=1)
    since = datetime(2026, 5, 1, 10, 30, tzinfo=UTC)
    until = since + timedelta(hours=5)
    at = lambda h: int(datetime(2026, 5, 1, h, tzinfo=UTC).timestamp())  # noqa: E731
    traded = {"t": at(12), "o": 40, "h": 55, "l": 40, "c": 55, "v": 900}

    out = _span_window([traded], hour, since, 40, until)
    assert [(c["t"], c["c"], c["v"]) for c in out] == [(at(10), 40, 0), (at(12), 55, 900),
                                                      (at(15), 55, 0)]
    # trades already in the edge buckets are never overwritten or duplicated
    edges = [{**traded, "t": at(10)}, {**traded, "t": at(15)}]
    assert _span_window(edges, hour, since, 40, until) == edges
    # nothing known about the past: no invented left edge, and no chart at all
    # when there is no price either
    assert _span_window([], hour, since, None, until) == []


async def test_worker_skips_finished_markets(client, alice, monkeypatch):
    """The starter launched a workflow for every cancelled market."""
    import asyncio

    import worker.__main__ as main  # guarded: importing must not start a worker

    live, cancelled = await _market(), await _market(question="Will this one be cancelled?")
    assert (await creator_post(f"/api/markets/{cancelled}/cancel")).status_code == 200
    started: list[str] = []

    class Client:
        async def start_workflow(self, _run, arg, **_kw):
            started.append(arg.slug)

    monkeypatch.setattr(main, "STARTER_INTERVAL_S", 60)
    task = asyncio.create_task(main.starter(Client()))
    for _ in range(100):
        if started:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    task.cancel()
    assert started == [live]


async def test_resolve_reports_a_market_cancelled_while_waiting(client, alice, monkeypatch):
    """Temporal mode polled only for 'resolved', so losing the race to a
    cancellation answered 202 'settling' for an outcome that can never land."""
    from app import temporal_client
    from app.config import settings
    from app.market_lifecycle import cancel_market

    slug = await _market()

    class Handle:
        async def signal(self, *_a):
            async with engine.connect() as conn:
                mid = (await conn.execute(
                    text("SELECT id FROM markets WHERE slug = :s"), {"s": slug})).scalar_one()
            await cancel_market(mid, "operator")

    class Client:
        async def start_workflow(self, *_a, **_kw):
            return Handle()

    async def get_client():
        return Client()

    monkeypatch.setattr(settings, "settlement_mode", "temporal")
    monkeypatch.setattr(temporal_client, "_get_client", get_client)
    r = await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert r.status_code == 400
    assert "cancelled" in r.json()["error"]


@pytest.mark.parametrize(("table", "change", "constraint"), [
    ("markets", "status = 'banana'", "markets_status_check"),
    ("markets", "status = 'resolved'", "markets_outcome_check"),
    ("markets", "outcome = 'yes'", "markets_outcome_check"),
    ("markets", "status = 'resolved', outcome = 'maybe'", "markets_outcome_check"),
    ("users", "balance_cents = -1", "users_balance_check"),
    ("positions", "shares = -1", "positions_amounts_check"),
    ("positions", "cost_cents = -1", "positions_amounts_check"),
])
async def test_database_refuses_impossible_states(client, alice, table, change, constraint):
    slug = await _market()
    r = await client.post(f"/api/markets/{slug}/orders",
                          json={"side": "yes", "action": "buy", "dollarsCents": 1000})
    assert r.status_code == 200, r.text
    with pytest.raises(IntegrityError, match=constraint):
        await _exec(f"UPDATE {table} SET {change}")
