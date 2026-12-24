"""Phase 4 hardening: response headers, docs exposure, sanitized errors,
CORS, the reconcile limit, and bounded external retrieval."""

from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.intel import retrieval


async def test_api_responses_are_not_cacheable(client, alice):
    for path in ("/api/auth/me", "/api/portfolio", "/api/markets"):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert r.headers["cache-control"] == "no-store", path
        assert r.headers["x-content-type-options"] == "nosniff", path


async def test_api_docs_are_off_by_default(client):
    assert settings.expose_api_docs is False
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status_code == 404, path


async def test_unhandled_errors_return_a_generic_body(client, alice, monkeypatch):
    from app.main import app
    from app.routers import ledger

    async def explode(_session):
        raise RuntimeError("password=hunter2 host=db.internal")

    monkeypatch.setattr(ledger, "reconcile", explode)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        c.cookies.update(client.cookies)
        r = await c.get("/api/ledger/reconcile")
    assert r.status_code == 500
    assert r.json() == {"error": "Internal server error."}
    assert "hunter2" not in r.text
    assert r.headers["cache-control"] == "no-store"


async def test_health_failure_names_nothing_internal(client, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    async def broken(self, *args, **kwargs):
        raise OSError("could not connect to db.internal:5432 as avnadmin")

    monkeypatch.setattr(AsyncSession, "execute", broken)
    r = await client.get("/api/health")
    assert r.status_code == 500
    assert r.json() == {"error": "unhealthy: database unreachable"}


async def test_cors_allows_only_listed_origin_methods_and_headers(client):
    allowed = settings.cors_origin_list[0]
    ok = await client.options("/api/markets", headers={
        "Origin": allowed,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,idempotency-key",
    })
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == allowed

    evil = await client.options("/api/markets", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
    })
    assert "access-control-allow-origin" not in evil.headers

    for method, extra in (("DELETE", {}), ("POST", {"Access-Control-Request-Headers": "x-evil"})):
        r = await client.options("/api/markets", headers={
            "Origin": allowed, "Access-Control-Request-Method": method, **extra,
        })
        assert r.status_code == 400, method


@pytest.mark.parametrize("value", [
    "*", "https://*.example.com", "https://app.example.com/path",
    "ftp://app.example.com", "app.example.com", "https://user:pw@app.example.com",
])
def test_cors_origins_must_be_exact(value):
    with pytest.raises(ValidationError):
        Settings(cors_origins=value)


def test_cors_origins_accepts_exact_list():
    s = Settings(cors_origins="https://a.example.com, http://localhost:3001/")
    assert s.cors_origin_list == ["https://a.example.com", "http://localhost:3001"]


async def test_reconcile_is_rate_limited_per_user(client, alice, monkeypatch):
    monkeypatch.setattr(settings, "reconcile_requests_per_minute", 2)
    # windows follow the wall clock: hold it still, or a run that crosses a
    # minute boundary starts a fresh window and the third request is allowed
    monkeypatch.setattr("app.ratelimit.time", SimpleNamespace(time=lambda: 1_000_000.0))
    assert (await client.get("/api/ledger/reconcile")).status_code == 200
    assert (await client.get("/api/ledger/reconcile")).status_code == 200
    r = await client.get("/api/ledger/reconcile")
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1


# ------------------------------ retrieval -----------------------------------


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def test_fetch_refuses_redirects_off_the_allow_list():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    async with _mock_client(handler) as c:
        with pytest.raises(retrieval.RetrievalError):
            await retrieval.fetch_bounded(c, "https://news.google.com/rss/search")


async def test_fetch_follows_a_bounded_number_of_redirects():
    hops = []

    def handler(request):
        hops.append(str(request.url))
        if len(hops) < 3:
            return httpx.Response(301, headers={"location": f"/rss/{len(hops)}"})
        return httpx.Response(200, content=b"<rss/>")

    async with _mock_client(handler) as c:
        assert await retrieval.fetch_bounded(c, "https://news.google.com/rss") == b"<rss/>"

    def loop(request):
        return httpx.Response(302, headers={"location": "https://news.google.com/again"})

    async with _mock_client(loop) as c:
        with pytest.raises(retrieval.RetrievalError, match="redirects"):
            await retrieval.fetch_bounded(c, "https://news.google.com/rss")


async def test_fetch_caps_the_body_while_streaming(monkeypatch):
    monkeypatch.setattr(retrieval, "MAX_BODY_BYTES", 1_000)

    async def chunks():
        for _ in range(10):
            yield b"x" * 500

    # no Content-Length: the cap must hold while streaming
    async with _mock_client(lambda r: httpx.Response(200, content=chunks())) as c:
        with pytest.raises(retrieval.RetrievalError, match="too large"):
            await retrieval.fetch_bounded(c, "https://en.wikipedia.org/w/api.php")


def test_feed_with_a_dtd_is_rejected():
    bomb = (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">'
            b'<!ENTITY b "&a;&a;&a;">]><rss><channel><item><title>&b;</title>'
            b'<link>https://x.test</link></item></channel></rss>')
    with pytest.raises(retrieval.RetrievalError):
        retrieval.parse_feed(bomb, 8)


def test_feed_keeps_only_http_links_and_caps_fields():
    long_title = "T" * 1000
    feed = (
        "<rss><channel>"
        "<item><title>bad</title><link>javascript:alert(1)</link></item>"
        f"<item><title>{long_title}</title><link>https://ok.test/a</link>"
        "<source>Wire</source></item>"
        "</channel></rss>"
    ).encode()
    out = retrieval.parse_feed(feed, 8)
    assert [s.url for s in out] == ["https://ok.test/a"]
    assert len(out[0].title) == retrieval.MAX_TITLE


async def test_wiki_titles_are_encoded_as_one_path_segment(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.raw_path.decode())
        if request.url.path == "/w/api.php":
            return httpx.Response(200, json={"query": {"search": [{"title": "AC/DC ?x=1"}]}})
        return httpx.Response(200, json={
            "extract": "Band.",
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/AC/DC"}},
        })

    monkeypatch.setattr(retrieval, "_client", lambda: _mock_client(handler))
    out = await retrieval.wiki_background("acdc", 1)
    assert seen[1] == "/api/rest_v1/page/summary/AC%2FDC_%3Fx%3D1"
    assert out[0].url == "https://en.wikipedia.org/wiki/AC/DC"


async def test_slow_retrieval_is_cut_off(monkeypatch):
    import asyncio

    monkeypatch.setattr(retrieval, "RETRIEVAL_BUDGET_S", 0.05)

    async def stall(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(retrieval, "news_search", stall)
    monkeypatch.setattr(retrieval, "wiki_background", stall)
    async with asyncio.timeout(2):
        assert await retrieval.gather_sources("anything") == []


@pytest.mark.parametrize("endpoint", ["brief", "explain"])
async def test_ai_generation_rejects_browser_forms(client, alice, endpoint):
    url = f"/api/markets/missing/{endpoint}"
    assert (await client.post(url, data={"intent": "generate"})).status_code == 415
    assert (await client.post(url, headers={"Origin": "https://example.org"})).status_code == 415
    assert (await client.post(url, json={})).status_code == 404
