"""What the operator is told: the request log, the traffic window, and each
check of /api/status going red for its own reason and no other."""

import asyncio
import io
import json
import logging
import sys

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import error_log, market_lifecycle, request_log, retention
from app.config import settings
from app.db import engine
from app.main import app
from app.routers import status
from tests.test_market_cancel import _create_market, _scalar, _set_close


@pytest.fixture(autouse=True)
def _fresh():
    def clear():
        status.reset_status_memo()
        request_log.reset_traffic()
        error_log._last.clear()
    clear()
    yield
    clear()


async def _failing(client) -> set[str]:
    status.reset_status_memo()
    r = await client.get("/api/status")
    checks = r.json()["checks"]
    red = {k for k, v in checks.items() if v == "failing"}
    assert (r.status_code, r.json()["ok"]) == ((503, False) if red else (200, True))
    return red


def _served(n, route="/api/markets", code=200, ms=20.0, method="GET"):
    now = request_log.time.monotonic()
    request_log._hits.extend(request_log.Hit(now, method, route, code, ms) for _ in range(n))


# ------------------------------- request log --------------------------------


async def test_each_request_is_one_line_without_the_address(client, alice, caplog):
    caplog.set_level(logging.INFO, "meridian.request")
    r = await client.get("/api/users/Alice?token=secret")
    lines = [x for x in caplog.records if x.name == "meridian.request"]
    assert len(lines) == 1
    assert lines[0].fields | {"ms": 0} == {
        "method": "GET", "route": "/api/users/{name}", "status": 200, "ms": 0}
    assert "Alice" not in lines[0].getMessage() and "secret" not in lines[0].getMessage()
    assert len(r.headers["x-request-id"]) == 16
    await client.get("/api/health")
    assert len([x for x in caplog.records if x.name == "meridian.request"]) == 1


async def test_the_edge_names_the_request_only_when_it_is_trusted(client, monkeypatch):
    async def rid(value):
        return (await client.get("/api/health", headers={"Rndr-Id": value})
                ).headers["x-request-id"]

    assert await rid("8f2c1a7e-3b54-4d6b") != "8f2c1a7e-3b54-4d6b"
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    assert await rid("8f2c1a7e-3b54-4d6b") == "8f2c1a7e-3b54-4d6b"
    assert await rid('x" level="ERROR') != 'x" level="ERROR'


async def test_a_crash_is_logged_under_the_id_the_visitor_got(client, monkeypatch):
    from app.routers import markets

    async def boom(*_a, **_k):
        raise RuntimeError("the reason")

    monkeypatch.setattr(markets, "load_market", boom)
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.addFilter(request_log._WithRequestId())
    handler.setFormatter(request_log.JsonFormatter())
    logging.getLogger("meridian").addHandler(handler)
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/api/markets/x")
    finally:
        logging.getLogger("meridian").removeHandler(handler)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert {x["requestId"] for x in lines} == {r.headers["x-request-id"]}
    assert any("RuntimeError: the reason" in x.get("exception", "") for x in lines)
    assert any(x.get("status") == 500 and x["route"] == "/api/markets/{slug}" for x in lines)
    assert request_log.traffic()["failed"] == 1


# ---------------------------------- status -----------------------------------


async def test_failing_and_slow_answers_need_enough_traffic_to_count(client):
    _served(40, code=503, ms=9000)
    assert await _failing(client) == {"responses"}  # too few to call it slow
    request_log.reset_traffic()
    _served(1000)
    _served(6, code=503)
    assert await _failing(client) == set()  # 0.6%
    request_log.reset_traffic()
    _served(60, ms=4000)
    assert await _failing(client) == {"speed"}
    request_log.reset_traffic()
    # open streams and model calls are slow by nature
    _served(60, "/api/markets/{slug}/stream", ms=600_000)
    _served(60, "/api/markets/{slug}/brief", ms=30_000, method="POST")
    # and an address that doesn't exist says nothing about the ones that do
    _served(60, request_log.UNMATCHED, code=404, ms=9000, method="POST")
    assert await _failing(client) == set()


async def test_a_slow_upload_is_not_a_slow_answer(client):
    async def upload():
        yield b'{"page": "nowhere",'
        await asyncio.sleep(2)
        yield b'"error": "no type"}'

    # refused without any work, so the time taken is the upload's or nothing
    r = await client.post("/api/client-errors", content=upload(),
                          headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert request_log.recent()[-1].ms < 1500


async def test_an_hour_later_the_window_is_clean(client, monkeypatch):
    _served(40, code=503)
    now = request_log.time.monotonic()
    monkeypatch.setattr(request_log.time, "monotonic", lambda: now + request_log.WINDOW_S + 1)
    assert request_log.traffic() == {"requests": 0, "failed": 0, "p95Ms": 0}


async def test_running_out_of_storage_or_connections_is_announced(client, monkeypatch):
    async def room(_session, **over):
        return {"bytes": 900_000_000, "connections": 5, "maxConnections": 17, **over}

    monkeypatch.setattr(status, "database_room", room)
    assert await _failing(client) == set()  # no limit configured
    monkeypatch.setattr(settings, "database_size_limit_mb", 1000)
    assert await _failing(client) == {"databaseRoom"}
    monkeypatch.setattr(settings, "database_size_limit_mb", 2000)
    assert await _failing(client) == set()

    async def crowded(session):
        return await room(session, connections=14)

    monkeypatch.setattr(status, "database_room", crowded)
    assert await _failing(client) == {"databaseRoom"}


async def test_ai_budget_and_a_refusing_provider(client, alice, monkeypatch):
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO intel_usage (kind, created_at) SELECT 'brief', "
                                "now() - interval '3 hours' FROM generate_series(1, 8)"))
    monkeypatch.setattr(settings, "intel_global_per_day", 10)
    monkeypatch.setattr(settings, "llm_base_url", "")
    assert await _failing(client) == set()  # AI is off
    monkeypatch.setattr(settings, "llm_base_url", "http://stub:1/v1")
    assert await _failing(client) == {"ai"}
    monkeypatch.setattr(settings, "intel_global_per_day", 100)
    assert await _failing(client) == set()
    _served(4, "/api/markets/{slug}/brief", method="POST")  # cached: never asked the provider
    for _ in range(3):
        request_log.note_model_call(ok=False)
    # not `responses`: the exchange itself is fine
    assert await _failing(client) == {"ai"}


async def test_a_payout_that_fails_in_the_background_raises_the_alarm(client, alice, monkeypatch):
    from datetime import timedelta

    slug = (await _create_market())["slug"]
    await _set_close(slug, timedelta(days=-30))

    async def broken(*_a):
        raise RuntimeError("no payout today")

    monkeypatch.setattr(market_lifecycle, "cancel_market", broken)
    for _ in range(3):  # three minutes of sweeps, one row
        await market_lifecycle.sweep_once()
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT route, error FROM app_errors"))).all()
    assert len(rows) == 1 and rows[0].error == "RuntimeError"
    assert rows[0].route.startswith("job: close or refund market ")
    assert await _failing(client) == {"errors", "marketClosing"}


async def test_failed_worker_and_retention_jobs_are_recorded(client, monkeypatch):
    from worker import activities

    async def broken(*_a, **_k):
        raise RuntimeError("x")

    async def conflict(*_a, **_k):
        raise market_lifecycle.LifecycleError("already_resolved")

    monkeypatch.setattr(activities.activity, "logger", logging.getLogger("test"))
    monkeypatch.setattr(market_lifecycle, "settle_market", broken)
    with pytest.raises(RuntimeError):
        await activities.settle_market(7, "yes")
    monkeypatch.setattr(market_lifecycle, "settle_market", conflict)
    with pytest.raises(market_lifecycle.LifecycleError):
        await activities.settle_market(8, "yes")
    monkeypatch.setattr(retention, "purge_app_errors", broken)
    await retention.run_once()
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT route FROM app_errors ORDER BY id"))).scalars()
        assert list(rows) == ["job: settle market 7", "job: retention for app_errors"]


# ------------------------------- broken pages --------------------------------


async def test_a_visitor_can_report_a_crash_but_not_raise_the_alarm(client):
    for body in ({"page": "/u/Sam", "error": "TypeError"}, {"page": "u", "error": "Sam's x"},
                 {"page": "u"}, {"page": "u", "error": "E" * 41}):
        assert (await client.post("/api/client-errors", json=body)).status_code == 400
    from app import ratelimit
    ratelimit._local.clear()
    codes = [(await client.post("/api/client-errors", json={"page": "u", "error": "TypeError"})
              ).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]
    assert await _scalar("SELECT COUNT(*) FROM app_errors WHERE route = 'browser u'") == 5
    assert await _failing(client) == set()
    assert (await client.get("/api/status")).json()["browserErrors"] == 5


async def test_the_hourly_summary_names_the_slow_and_the_broken(caplog):
    caplog.set_level(logging.INFO, "meridian.request")
    request_log.log_traffic()
    assert not caplog.records  # nothing happened, nothing to say
    _served(20)
    _served(2, "/api/leaderboard", code=500, ms=900)
    request_log.log_traffic()
    line = caplog.records[-1].getMessage()
    assert "requests=22 failed=2" in line
    assert "GET /api/leaderboard 900ms" in line and "failing=GET /api/leaderboard 2x" in line


async def test_a_status_that_cannot_be_computed_says_so_once(client, monkeypatch):
    calls = 0

    async def broken():
        nonlocal calls
        calls += 1
        raise OSError("db.internal")

    monkeypatch.setattr(status, "compute_status", broken)
    for _ in range(3):  # the answer is shared, or a queue of callers would each retry
        r = await client.get("/api/status")
        assert (r.status_code, r.json()) == (503, {"ok": False, "checks": {"status": "failing"}})
    assert calls == 1


async def test_a_rejected_value_is_not_logged(client, caplog):
    with caplog.at_level("WARNING"):
        r = await client.get("/api/users/private%00name")
    assert r.status_code == 400
    assert "GET /api/users/{name}" in caplog.text and "private" not in caplog.text


async def test_the_values_of_a_refused_row_are_not_logged(alice):
    for formatter in (request_log.JsonFormatter(), request_log.TextFormatter()):
        try:
            async with engine.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO users (email, password_hash, display_name) "
                    "SELECT email, 'x', 'Someone' FROM users WHERE id = :id"), {"id": alice["id"]})
        except IntegrityError:
            record = logging.LogRecord("x", logging.ERROR, "", 0, "failed", None, sys.exc_info())
        line = formatter.format(record)
        assert "alice@test.io" not in line
        assert "users_email" in line and "INSERT INTO users" in line  # still says what broke
