"""Check a deployed release from the outside, the way two visitors would.

    uv run --project services/api python scripts/verify-live.py https://<app>.onrender.com
    uv run --project services/api python scripts/verify-live.py https://<app>.onrender.com --trade

Without --trade it only reads. With it, two new accounts create, trade and
settle one market: that writes to the site, and the last lines say how to
take the accounts' names and the market off it again. No database access and
no secrets needed. Exits 1 if anything failed.
"""

import asyncio
import json
import secrets
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> bool:
    print(f"{'ok  ' if ok else 'FAIL'}  {name}{f'  ({detail})' if detail != '' else ''}")
    if not ok:
        failures.append(name)
    return ok


async def first_tick(c: httpx.AsyncClient, path: str, want=lambda _t: True) -> dict | None:
    """The first tick that `want` accepts. Asks for gzip like a browser does:
    a proxy that compresses the stream also holds it back."""
    try:
        async with asyncio.timeout(25), c.stream(
                "GET", path, headers={"Accept-Encoding": "gzip"}) as r:
            if r.headers.get("content-encoding"):
                return None
            async for line in r.aiter_lines():
                if line.startswith("data:") and '"tick"' in line:
                    tick = json.loads(line[5:])
                    if want(tick):
                        return tick
    except (TimeoutError, httpx.HTTPError):
        pass
    return None


async def read_only(c: httpx.AsyncClient, base: str) -> None:
    r = await c.get("/api/health")
    if not check("the site, the API and the database answer", r.status_code == 200, r.status_code):
        return
    r = await c.get("/api/status")
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    red = [k for k, v in body.get("checks", {}).items() if v != "ok"]
    check("every /api/status check passes", r.status_code == 200,
          "" if r.status_code == 200 else red or f"HTTP {r.status_code}: an older release?")
    page = await c.get("/")
    check("the home page is served", page.status_code == 200 and "Meridian" in page.text)
    if base.startswith("https://"):
        plain = await c.get(base.replace("https://", "http://", 1), follow_redirects=False)
        check("http is sent to https", plain.status_code in (301, 302, 307, 308)
              and plain.headers.get("location", "").startswith("https://"))
        check("browsers are told to stay on https", "strict-transport-security" in page.headers)
        origin = urlsplit(base).netloc
        check("link previews name this site", f"https://{origin}/opengraph-image" in page.text)
    check("security headers", "content-security-policy" in page.headers
          and page.headers.get("x-frame-options") == "DENY")
    evil = await c.get("/api/markets", headers={"Origin": "https://evil.example"})
    check("other sites can't read the API", "access-control-allow-origin" not in evil.headers)
    check("the API schema is not public", (await c.get("/api/openapi.json")).status_code == 404)
    check("responses carry a request id", "x-request-id" in evil.headers)
    markets = evil.json().get("markets", [])
    if check("markets are listed", bool(markets), len(markets)):
        slug = markets[0]["slug"]
        check("live prices arrive unbuffered",
              await first_tick(c, f"/api/markets/{slug}/stream") is not None)


async def trade(base: str) -> None:
    ids: list[int] = []
    slugs: list[str] = []
    try:
        await _trade(base, ids, slugs)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as err:
        # an answer without the expected fields: the checks above say which
        check("the trading check ran to its end", False, f"{type(err).__name__}: {err}")
    finally:
        if ids:
            print("\nTo take the traces off the site (services/api, DATABASE_URL set):\n"
                  + "\n".join([f"  uv run python -m app.admin hide {s}" for s in slugs]
                              + [f"  uv run python -m app.admin forget {i}" for i in ids]))


async def _trade(base: str, ids: list[int], slugs: list[str]) -> None:
    tag = secrets.token_hex(3)
    options = {"base_url": base, "timeout": 90, "headers": {"Origin": base}}
    async with httpx.AsyncClient(**options) as maker, httpx.AsyncClient(**options) as trader:
        for c, who in ((maker, "maker"), (trader, "trader")):
            account = {"email": f"release-{who}-{tag}@example.com",
                       "password": secrets.token_urlsafe(18), "displayName": f"Release {who} {tag}"}
            r = await c.post("/api/auth/signup", json=account)
            if not check(f"{who} signs up", r.status_code == 200, r.status_code):
                return
            ids.append(r.json()["user"]["id"])
            if who == "trader":
                flags = r.headers.get("set-cookie", "").lower()
                want = ["httponly", "samesite=lax"] + ["secure"] * base.startswith("https://")
                check("the session cookie is locked down", all(f in flags for f in want))
                await c.post("/api/auth/logout", json={})
                me = (await c.get("/api/auth/me")).json()["user"]
                r = await c.post("/api/auth/login", json=account)
                check("signing out and in again", me is None and r.status_code == 200)

        r = await maker.post("/api/markets", json={
            "question": f"Will release check {tag} settle correctly?", "category": "Tech",
            "closesAt": (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d"),
            "resolution": "Resolves YES when the release check completes.", "initialYes": 50})
        if not check("a market is created", r.status_code == 200, r.status_code):
            return
        slug = r.json()["market"]["slug"]
        slugs.append(slug)
        url = f"/api/markets/{slug}"
        denied = await maker.post(f"{url}/orders",
                                  json={"side": "yes", "action": "buy", "dollarsCents": 100})
        check("its creator can't trade it", denied.status_code == 403)

        watching = asyncio.create_task(first_tick(maker, f"{url}/stream", lambda t: t["seq"] > 0))
        await asyncio.sleep(3)
        key = {"Idempotency-Key": secrets.token_hex(16)}
        order = {"side": "yes", "action": "buy", "dollarsCents": 10_000}
        r = await trader.post(f"{url}/orders", json=order, headers=key)
        check("the trader buys", r.status_code == 200, r.status_code)
        check("the other visitor sees the price move live", await watching is not None)
        again = await trader.post(f"{url}/orders", json=order, headers=key)
        check("the same order sent twice fills once",
              again.status_code == 200 and again.json()["fill"] == r.json()["fill"])
        held = (await trader.get(url)).json()["market"]["yourPosition"]["yes"]
        r = await trader.post(f"{url}/orders", json={
            "side": "yes", "action": "sell", "shares": held["shares"] / 2})
        check("half is sold and half the cost stays", r.status_code == 200
              and abs(r.json()["position"]["yes"]["costCents"] - held["costCents"] / 2) <= 1)
        cash, shares = r.json()["balanceCents"], r.json()["position"]["yes"]["shares"]
        r = await maker.post(f"{url}/resolve", json={"outcome": "yes"})
        check("the market settles", r.status_code == 200, r.status_code)

        book = (await trader.get("/api/portfolio")).json()
        # shares are reported rounded, the payout is not
        check("the winner is paid $1 a share",
              abs(book["cashCents"] - cash - shares * 100) <= 1, f"{book['cashCents']} cents")
        profit = book["cashCents"] - 100_000
        check("the portfolio shows the profit", book["realizedPnlCents"] == profit)
        board = (await trader.get("/api/leaderboard?limit=100")).json()["leaderboard"]
        mine = next((e for e in board if e["id"] == ids[1]), None)
        check("the leaderboard shows the same", mine is None or mine["realizedPnlCents"] == profit,
              "not among the first 100" if mine is None else "")
        books = (await trader.get("/api/ledger/reconcile")).json()
        check("the books balance", books["balanced"], f"{books['entryCount']} entries")


async def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--trade"]
    if len(args) != 1 or urlsplit(args[0]).scheme not in ("http", "https"):
        sys.exit(__doc__)
    base = args[0].rstrip("/")
    # a sleeping free host needs up to a minute to wake
    async with httpx.AsyncClient(base_url=base, timeout=90) as c:
        await read_only(c, base)
    if "--trade" in sys.argv and not failures:
        await trade(base)
    print(f"\n{len(failures)} check(s) failed" if failures else "\nall checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
