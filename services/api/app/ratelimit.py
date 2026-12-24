"""Fixed-window rate limits: Redis when available, in-process otherwise.

One INCR + EXPIRE per request per scope. Windows are aligned to wall-clock
epochs (no per-key timers), so a burst at a window edge can admit up to
2×limit across two adjacent windows — acceptable for abuse prevention, not
a quota system. Every failure mode (Redis disabled, Redis down, command
error) falls back: a limiter outage must never take the API down. Without Redis (REDIS_URL
empty or unreachable) an in-process fixed-window counter takes over: same
limits, same 429 + Retry-After, but per-process — fine for a single-instance
deploy, and bounded in memory (expired windows are pruned).
"""

import ipaddress
import threading
import time

from fastapi import Depends, HTTPException, Request

from app import metrics
from app import redis as redis_mod
from app.config import settings
from app.deps import require_user


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if not settings.trust_proxy_headers:
        return peer
    # Uvicorn runs with --no-proxy-headers. Only the local Next proxy can
    # supply the configured edge chain. Never guess when hops are missing.
    try:
        if not ipaddress.ip_address(peer).is_loopback:
            return peer
        chain = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
        hops = settings.trusted_proxy_hops
        if 1 <= hops <= len(chain):
            return str(ipaddress.ip_address(chain[-hops].strip()))
    except ValueError:
        pass
    return peer


# ---- in-process fallback (no Redis) ----
# key -> [window slug, count, window end]. Expired windows are dead weight,
# so a sweep drops them once the table passes _SWEEP_AT; if it is still over
# _MAX_KEYS afterwards (a flood of distinct IPs inside one window) the
# oldest-inserted entries are evicted, so memory stays bounded.
_local: dict[str, list[float]] = {}
_local_lock = threading.Lock()
_SWEEP_AT = 5_000
_MAX_KEYS = 50_000


def _local_hit(key: str, slug: int, window_end: float, now: float) -> int:
    with _local_lock:
        if len(_local) >= _SWEEP_AT:
            for k in [k for k, v in _local.items() if v[2] <= now]:
                del _local[k]
            while len(_local) > _MAX_KEYS:
                del _local[next(iter(_local))]
        cur = _local.get(key)
        if cur is not None and cur[0] == slug:
            cur[1] += 1
        else:
            cur = _local[key] = [slug, 1, window_end]
        return int(cur[1])


async def _enforce(scope: str, key: str, limit: int, window: int) -> None:
    now = time.time()
    slug = int(now // window)
    count: int | None = None
    r = await redis_mod.get_redis()
    if r is not None:
        redis_key = f"rl:{scope}:{key}:{slug}"
        try:
            # SET NX carries the TTL atomically with the counter's creation —
            # a crash between INCR and EXPIRE can never leave a timeless key
            created = await r.set(redis_key, 1, ex=window + 1, nx=True)
            count = 1 if created else await r.incr(redis_key)
        except Exception as err:
            redis_mod.mark_down(err)
            count = None
    if count is None:
        # Redis disabled or failing: count in-process instead of failing open
        count = _local_hit(f"{scope}:{key}", slug, (slug + 1) * window, now)
    if count > limit:
        metrics.ratelimit_rejections.add(1, {"scope": scope})
        retry = max(1, int(window - (now % window)) + 1)
        raise HTTPException(
            429,
            f"Too many requests. Retry in {retry}s.",
            headers={"Retry-After": str(retry)},
        )


async def auth_limit(request: Request) -> None:
    """Signup/login: per client IP."""
    await _enforce("auth", _client_ip(request), settings.auth_requests_per_minute, 60)


async def order_limit(user: dict = Depends(require_user)) -> dict:
    """Order placement: per user (idempotent replays still count — a client
    retrying a storm is exactly what this catches)."""
    await _enforce("orders", f"u{user['id']}", settings.orders_per_minute, 60)
    return user


async def create_market_limit(user: dict = Depends(require_user)) -> dict:
    await _enforce("creates", f"u{user['id']}", settings.market_creates_per_hour, 3600)
    return user


async def report_limit(user: dict = Depends(require_user)) -> dict:
    await _enforce("reports", f"u{user['id']}", settings.market_reports_per_hour, 3600)
    return user


async def reset_limit(user: dict = Depends(require_user)) -> dict:
    """Account reset: sells back positions and mints the difference."""
    await _enforce("reset", f"u{user['id']}", settings.account_resets_per_hour, 3600)
    return user


async def client_error_limit(request: Request) -> None:
    """Crash reports need no account: few per visitor, and few in total."""
    await _enforce("client-errors", _client_ip(request), 5, 3600)
    await _enforce("client-errors", "everyone", 100, 3600)


async def aggregate_limit(request: Request) -> None:
    """One shared IP budget for expensive uncached reads."""
    await _enforce("aggregates", _client_ip(request), settings.aggregate_reads_per_minute, 60)


async def reconcile_limit(user: dict = Depends(require_user)) -> dict:
    """Reconciliation runs full-table ledger aggregates."""
    await _enforce("reconcile", f"u{user['id']}", settings.reconcile_requests_per_minute, 60)
    return user
