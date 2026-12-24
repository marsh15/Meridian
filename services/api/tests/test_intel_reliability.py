"""Phase 9: limits that survive restarts, one generation at a time, honest
failure codes, grounded output, and trading that never waits for the AI."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory, engine
from app.intel import briefs, explain, provider, retrieval
from app.intel.grounding import clean_inline
from app.intel.provider import LLMError, LLMTimeout, LLMUnavailable
from app.intel.retrieval import RawSource
from tests.helpers import creator_post

BRIEF = {"headline": "H", "summary": "Priced at 50 cents.", "bullish": [], "bearish": [],
         "catalysts": [], "source_note": "thin"}
EXPLAIN = {"narrative": "One buy moved it.", "confidence": "high",
           "drivers": [{"kind": "trade_flow", "weight": 1, "evidence": "$30 buy"}]}


def _news(title, **ago) -> RawSource:
    return RawSource(title=title, url=f"https://example.com/{title.replace(' ', '-')}",
                     publisher="Wire", published_at=datetime.now(UTC) - timedelta(**ago))


@pytest.fixture
def ai(monkeypatch):
    """A configured model whose behaviour each test scripts."""
    class Ai:
        def __init__(self):
            self.calls, self.prompts, self.out, self.sources = 0, [], None, []

        async def chat(self, messages, *, max_tokens=1400):
            self.calls += 1
            self.prompts.append(messages[1]["content"])
            out = self.out() if callable(self.out) else self.out
            if asyncio.iscoroutine(out):
                out = await out
            if isinstance(out, Exception):
                raise out
            return out

        async def gather(self, query, *, limit=8, since=None):
            return self.sources

    stub = Ai()
    monkeypatch.setattr(settings, "llm_base_url", "http://stub:1/v1")
    for module in (briefs, explain):
        monkeypatch.setattr(module, "chat_json", stub.chat)
        monkeypatch.setattr(module, "gather_sources", stub.gather)
    return stub


async def _market(question="Will the AI layer stay out of the way?") -> str:
    r = await creator_post("/api/markets", json={
        "question": question, "category": "Tech", "closesAt": "2099-01-01", "initialYes": 50})
    assert r.status_code == 200, r.text
    return r.json()["market"]["slug"]


async def _buy(client, slug, cents=3000, side="yes"):
    r = await client.post(f"/api/markets/{slug}/orders", json={
        "side": side, "action": "buy", "dollarsCents": cents})
    assert r.status_code == 200, r.text


async def _used() -> int:
    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT count(*) FROM intel_usage"))


# --------------------------------- limits -----------------------------------


@pytest.mark.parametrize("setting,message", [
    ("intel_requests_per_hour", "your AI requests"),
    ("intel_global_per_hour", "hourly limit"),
    ("intel_global_per_day", "daily limit"),
])
async def test_limits_live_in_the_database(client, alice, ai, monkeypatch, setting, message):
    from app import ratelimit

    ai.out = BRIEF
    monkeypatch.setattr(settings, setting, 1)
    first, second = await _market(), await _market("Will a second brief be refused?")
    assert (await client.post(f"/api/markets/{first}/brief")).status_code == 200
    ratelimit._local.clear()  # what a restart does to in-process counters
    r = await client.post(f"/api/markets/{second}/brief")
    assert r.status_code == 429 and message in r.json()["error"]
    window = 86_400 if setting.endswith("day") else 3600
    assert window - 60 < int(r.headers["retry-after"]) <= window
    assert ai.calls == 1
    # the window rolls: once the first call ages out, there is room again
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE intel_usage SET created_at = now() - "
                                "make_interval(secs => :s)"), {"s": float(window + 1)})
    assert (await client.post(f"/api/markets/{second}/brief")).status_code == 200


async def test_user_limit_is_per_user_and_global_is_not(client, alice, bob, user_client, ai,
                                                        monkeypatch):
    ai.out = BRIEF
    monkeypatch.setattr(settings, "intel_requests_per_hour", 1)
    monkeypatch.setattr(settings, "intel_global_per_hour", 2)
    slugs = [await _market(f"Will market {i} share the budget?") for i in range(3)]
    a, b = await user_client("alice@test.io"), await user_client("bob@test.io")
    assert (await a.post(f"/api/markets/{slugs[0]}/brief")).status_code == 200
    assert (await a.post(f"/api/markets/{slugs[1]}/brief")).status_code == 429
    assert (await b.post(f"/api/markets/{slugs[1]}/brief")).status_code == 200
    await a.aclose()
    await b.aclose()


async def test_simultaneous_requests_cannot_overshoot_the_limit(client, alice, ai, monkeypatch):
    ai.out = BRIEF
    monkeypatch.setattr(settings, "intel_requests_per_hour", 2)
    slugs = [await _market(f"Will racing request {i} slip through?") for i in range(5)]
    codes = [r.status_code for r in await asyncio.gather(
        *(client.post(f"/api/markets/{s}/brief") for s in slugs))]
    assert sorted(codes) == [200, 200, 429, 429, 429]
    assert ai.calls == 2


async def test_same_brief_requested_twice_generates_once(client, alice, ai):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return BRIEF

    ai.out = slow
    slug = await _market()
    both = [asyncio.create_task(client.post(f"/api/markets/{slug}/brief")) for _ in range(2)]
    await asyncio.sleep(0.3)
    gate.set()
    results = await asyncio.gather(*both)
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json()["brief"]["headline"] == results[1].json()["brief"]["headline"]
    assert ai.calls == 1 and await _used() == 1


# -------------------------------- failures ----------------------------------


@pytest.mark.parametrize("failure,status,charged", [
    (LLMUnavailable("connect to http://secret-host refused"), 503, 0),
    (LLMTimeout("60s"), 504, 1),
    (LLMError("garbage from http://secret-host"), 502, 1),
])
async def test_failures_are_distinct_private_and_fairly_charged(
    client, alice, ai, failure, status, charged
):
    ai.out = failure
    slug = await _market()
    r = await client.post(f"/api/markets/{slug}/brief")
    assert r.status_code == status
    assert "secret-host" not in r.text
    assert await _used() == charged
    ai.out = BRIEF  # and a retry works
    assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 200


def _transport(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(settings, "llm_base_url", "http://stub:1/v1")
    monkeypatch.setattr(provider.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_provider_timeout_covers_the_whole_call(monkeypatch):
    attempts = []

    async def handler(request):
        attempts.append(json.loads(request.content))
        await asyncio.sleep(0.2)
        return httpx.Response(400)  # makes the client try a second time

    _transport(monkeypatch, handler)
    monkeypatch.setattr(settings, "llm_timeout_s", 0.3)
    with pytest.raises(LLMTimeout):
        await provider.chat_json([{"role": "user", "content": "x"}])
    assert len(attempts) == 2


@pytest.mark.parametrize("status,error", [
    (401, LLMUnavailable), (429, LLMUnavailable), (503, LLMUnavailable), (418, LLMError)])
async def test_provider_refusals_are_told_apart(monkeypatch, status, error):
    _transport(monkeypatch, lambda _r: httpx.Response(status, text="no"))
    with pytest.raises(LLMError) as exc:
        await provider.chat_json([{"role": "user", "content": "x"}])
    assert type(exc.value) is error


# -------------------------------- grounding ---------------------------------


@pytest.mark.parametrize("raw,clean", [
    ("Up [1] on news [7].", "Up [1] on news."),
    ("Mixed [1, 9] and [0].", "Mixed [1] and."),
    ("Array[2] stays, [note] too.", "Array [2] stays, [note] too."),
])
def test_inline_citations_must_exist(raw, clean):
    assert clean_inline(raw, 2) == clean


async def test_brief_without_sources_claims_none(client, alice, ai):
    ai.out = {**BRIEF, "summary": "Reuters says so [1].",
              "bullish": [{"claim": "Cited [2] claim", "citation": 1}],
              "source_assessments": [{"idx": 1, "quality": "high"}]}
    slug = await _market()
    brief = (await client.post(f"/api/markets/{slug}/brief")).json()["brief"]
    assert brief["sources"] == []
    assert brief["summary"] == "Reuters says so."
    assert brief["bullish"] == [{"claim": "Cited claim", "citation": None}]
    assert "No external sources" in ai.prompts[0]
    assert brief["model"] == settings.llm_model and brief["generatedAt"]


async def test_unrated_sources_are_not_given_a_rating(client, alice, ai):
    ai.sources = [_news("AI layer outage", days=1), _news("AI layer way forward", days=2)]
    ai.out = {**BRIEF, "source_assessments": [{"idx": 1, "quality": "High"}]}
    slug = await _market()
    brief = (await client.post(f"/api/markets/{slug}/brief")).json()["brief"]
    assert [s["quality"] for s in brief["sources"]] == ["high", None]


async def test_explanation_matches_the_selected_window(client, alice, ai):
    slug = await _market()
    await _buy(client, slug)
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        # yesterday's history: a trade and a 20-cent swing, outside "1h"
        await conn.execute(text(
            "INSERT INTO price_history (market_id, price_cents, created_at) "
            "SELECT id, p, now() - h * interval '1 hour' FROM markets, "
            "(VALUES (30, 30), (50, 20)) v(p, h) WHERE slug = :s"), {"s": slug})
        await conn.execute(text(
            "INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, "
            "amount_cents, created_at) SELECT id, :u, 'no', 'buy', 10, 70, 77700, "
            "now() - interval '20 hours' FROM markets WHERE slug = :s"),
            {"s": slug, "u": alice["id"]})
    ai.out = EXPLAIN
    seen = {}
    for range_key in ("1h", "1d", "all"):
        r = await client.post(f"/api/markets/{slug}/explain?range={range_key}")
        assert r.status_code == 200, r.text
        seen[range_key] = r.json()["explanation"]
    short, day, whole = ai.prompts
    assert "Trades in window: 1 " in short and "$777" not in short
    assert "Trades in window: 2 " in day and "BUY NO $777" in day
    assert "YES price: 30¢" in whole and "YES price: 50¢" in day
    assert "YES-bought $30 vs YES-sold $777" in day
    facts = seen["1d"]["facts"]
    assert (facts["startPrice"], facts["trades"]) == (50, 2)
    assert (facts["yesBoughtCents"], facts["yesSoldCents"]) == (3000, 77700)

    def start(key):
        return datetime.fromisoformat(seen[key]["window"]["from"])

    assert abs(start("1h") - (now - timedelta(hours=1))) < timedelta(minutes=1)
    # "all" starts where the chart does, at the first price
    assert abs(start("all") - (now - timedelta(hours=30))) < timedelta(minutes=1)
    assert [seen[k]["range"] for k in seen] == ["1h", "1d", "all"]


async def test_prompts_state_the_date_status_and_what_a_price_is(client, alice, ai):
    slug = await _market()
    await _buy(client, slug)
    ai.out = BRIEF
    assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 200
    ai.out = EXPLAIN
    assert (await client.post(f"/api/markets/{slug}/explain?range=1h")).status_code == 200
    for prompt in ai.prompts:
        assert f"Today is {datetime.now(UTC):%Y-%m-%d}" in prompt
        assert "NOT KNOWN yet" in prompt and "NOT the price of any asset" in prompt
    await creator_post(f"/api/markets/{slug}/resolve", json={"outcome": "yes"})
    assert (await client.post(f"/api/markets/{slug}/explain?range=1h")).status_code == 200
    assert "RESOLVED YES" in ai.prompts[-1] and "NOT KNOWN" not in ai.prompts[-1]


async def test_syndicated_story_counts_once(monkeypatch):
    async def news(_q, limit=8):
        a, b = _news("Fed holds rates", hours=2), _news("Fed Holds Rates!", hours=1)
        b.publisher = "Another"
        return [a, b, _news("Fed cuts", hours=1)]

    async def wiki(*_a):
        return []

    monkeypatch.setattr(retrieval, "news_search", news)
    monkeypatch.setattr(retrieval, "wiki_background", wiki)
    assert [s.title for s in await retrieval.gather_sources("fed")] == [
        "Fed holds rates", "Fed cuts"]


async def test_quiet_range_is_refused_without_a_model_call(client, alice, ai):
    slug = await _market()
    r = await client.post(f"/api/markets/{slug}/explain?range=1d")
    assert r.status_code == 409 and "longer" in r.json()["error"]
    assert ai.calls == 0 and await _used() == 0


async def test_news_drivers_need_news(client, alice, ai):
    slug = await _market()
    await _buy(client, slug)
    ai.out = {"narrative": "Moved on headlines [1].", "drivers": [
        {"kind": "news", "weight": 0.9, "evidence": "Reuters", "citation": 1},
        {"kind": "trade_flow", "weight": 0.1, "evidence": "$30 buy"}]}
    ex = (await client.post(f"/api/markets/{slug}/explain?range=1h")).json()["explanation"]
    assert [d["kind"] for d in ex["drivers"]] == ["trade_flow"]
    assert ex["narrative"] == "Moved on headlines."
    assert ex["confidence"] == "low"  # none given is not "medium"
    assert "do not attribute the move to news" in ai.prompts[0]


async def test_time_boxed_news_is_dated_and_inside_the_window(monkeypatch):
    queries = []

    async def news(query, limit=8):
        queries.append(query)
        undated = _news("undated", hours=0)
        undated.published_at = None
        return [_news("old", days=9), undated, _news("fresh", hours=2), _news("future", hours=-3)]

    async def wiki(*_a):
        raise AssertionError("undated background has no place in a time window")

    monkeypatch.setattr(retrieval, "news_search", news)
    monkeypatch.setattr(retrieval, "wiki_background", wiki)
    since = datetime.now(UTC) - timedelta(days=1)
    assert [s.title for s in await retrieval.gather_sources("fed", since=since)] == ["fresh"]
    assert queries == [f"fed after:{since:%Y-%m-%d}"]


# --------------------------------- expiry -----------------------------------


async def test_settling_retires_what_the_ai_wrote_before(client, alice, ai):
    slug = await _market()
    await _buy(client, slug)
    ai.out = BRIEF
    assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 200
    ai.out = EXPLAIN
    assert (await client.post(f"/api/markets/{slug}/explain?range=1h")).status_code == 200
    assert (await creator_post(f"/api/markets/{slug}/resolve",
                               json={"outcome": "yes"})).status_code == 200
    assert (await client.get(f"/api/markets/{slug}/brief")).status_code == 404
    assert (await client.get(f"/api/markets/{slug}/explain?range=1h")).status_code == 404
    calls = ai.calls
    assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 409
    assert ai.calls == calls
    # a settled market's move can still be explained
    assert (await client.post(f"/api/markets/{slug}/explain?range=1h")).status_code == 200


async def test_brief_cache_expires(client, alice, ai):
    ai.out = BRIEF
    slug = await _market()
    assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 200
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE intel_artifacts SET created_at = now() - interval '13 h'"))
    assert (await client.get(f"/api/markets/{slug}/brief")).status_code == 404


async def test_old_usage_rows_are_purged(client, alice):
    from app import retention

    async with SessionFactory() as s, s.begin():
        await s.execute(text(
            "INSERT INTO intel_usage (user_id, kind, created_at) "
            "SELECT :u, 'brief', now() - d * interval '1 day' FROM generate_series(0, 4) d"),
            {"u": alice["id"]})
    assert (await retention.run_once())["intel_usage"] == 3
    assert await _used() == 2


# ------------------------------- independence -------------------------------


async def test_trading_continues_while_the_ai_hangs(client, alice, ai, monkeypatch):
    """Twenty stuck generations, more than the 15 database connections."""
    gate = asyncio.Event()

    async def hang():
        await gate.wait()
        return BRIEF

    ai.out = hang
    monkeypatch.setattr(settings, "intel_requests_per_hour", 100)
    monkeypatch.setattr(settings, "market_creates_per_hour", 100)
    slugs = [await _market(f"Will stuck market {i} still trade?") for i in range(20)]
    stuck = [asyncio.create_task(client.post(f"/api/markets/{s}/brief")) for s in slugs]
    try:
        async with asyncio.timeout(30):
            while ai.calls < 20:
                await asyncio.sleep(0.05)
            assert engine.pool.checkedout() == 0
            await _buy(client, slugs[0])
            for path in ("", "/candles?range=1d"):
                assert (await client.get(f"/api/markets/{slugs[0]}{path}")).status_code == 200
    finally:
        gate.set()
        results = await asyncio.gather(*stuck)
    assert {r.status_code for r in results} == {200}


async def test_trading_and_charts_work_with_the_ai_off_or_broken(client, alice, monkeypatch):
    slug = await _market()
    for url in ("", "http://127.0.0.1:9/v1"):  # not configured, then unreachable
        monkeypatch.setattr(settings, "llm_base_url", url)
        monkeypatch.setattr(briefs, "gather_sources", lambda *_a, **_k: asyncio.sleep(0, []))
        assert (await client.post(f"/api/markets/{slug}/brief")).status_code == 503
        await _buy(client, slug, 200)
        assert (await client.get(f"/api/markets/{slug}/candles?range=1d")).status_code == 200
    assert await _used() == 0


def test_llm_timeout_stays_below_the_proxy_limit():
    from pathlib import Path

    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(llm_timeout_s=241)
    config = (Path(__file__).parents[3] / "apps/web/next.config.ts").read_text()
    limit = int(config.split("proxyTimeout: ")[1].split(",")[0].replace("_", "")) / 1000
    assert limit > 240 + retrieval.RETRIEVAL_BUDGET_S
