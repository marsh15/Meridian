"""Hold N live-price streams open and check that every one gets every tick.

    cd services/api && uv run python ../../load/sse_streams.py \\
        --base http://127.0.0.1:8394 --streams 100 --seconds 30

Run it beside load/order-path.js, which produces the ticks. Reports how many
streams were accepted, ticks per stream, sequence gaps (a skipped number is a
missed update) and the spread between the first and last client to see the
same tick, which is the fan-out delay. Local stacks only.
"""

import argparse
import asyncio
import json
import statistics
import time
from collections import Counter, defaultdict
from urllib.parse import urlsplit

import httpx


async def listen(client: httpx.AsyncClient, base: str, until: float, seen: dict, out: Counter):
    last: dict[str, int] = {}
    ticks = 0
    try:
        async with client.stream("GET", f"{base}/api/stream") as r:
            out[f"http {r.status_code}"] += 1
            if r.status_code != 200:
                return
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    t = json.loads(line[6:])
                    now = time.monotonic()
                    first_last = seen[(t["slug"], t["seq"])]
                    first_last[0] = min(first_last[0], now)
                    first_last[1] = max(first_last[1], now)
                    if t["slug"] in last and t["seq"] != last[t["slug"]] + 1:
                        out["gaps"] += 1
                    last[t["slug"]] = t["seq"]
                    ticks += 1
                if time.monotonic() >= until:
                    break
            else:
                out["ended early"] += 1
    except httpx.HTTPError as err:
        out[type(err).__name__] += 1
    finally:
        out["ticks"] += ticks


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--base", default="http://127.0.0.1:8393")
    p.add_argument("--streams", type=int, default=100)
    p.add_argument("--seconds", type=float, default=30)
    a = p.parse_args()
    if urlsplit(a.base).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit("refusing to load-test a non-local host")
    seen: dict = defaultdict(lambda: [float("inf"), 0.0])
    out: Counter = Counter()
    limits = httpx.Limits(max_connections=a.streams + 10)
    until = time.monotonic() + a.seconds
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(20.0)) as client:
        await asyncio.gather(*(listen(client, a.base, until, seen, out)
                               for _ in range(a.streams)))
    spread = sorted((hi - lo) * 1000 for lo, hi in seen.values())
    print(dict(out), "distinct ticks:", len(seen))
    if spread:
        print(f"fan-out spread ms: median {statistics.median(spread):.1f} "
              f"p95 {spread[int(len(spread) * 0.95)]:.1f} max {spread[-1]:.1f}")


asyncio.run(main())
