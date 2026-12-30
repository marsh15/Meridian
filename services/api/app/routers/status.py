"""GET /api/status: is the exchange doing its job, not just answering?

/api/health says the process reaches its database. This says that the books
balance, markets close on time, nothing crashed lately, answers are quick,
and the database and the AI budget have room left. It answers 503 when any
of that is false, so any uptime monitor can alert on it, and it names only
the failing check: details stay in the log and `app.admin`. What to do about
each one is in docs/runbook.md.
"""

import asyncio
import logging
from datetime import timedelta
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionFactory
from app.error_log import BROWSER, save
from app.intel.usage import used
from app.ledger import reconcile
from app.ratelimit import aggregate_limit, client_error_limit
from app.request_log import model_calls, traffic

log = logging.getLogger("meridian.status")
router = APIRouter(prefix="/api")

# reconciliation reads the whole ledger, so visitors share one answer
STATUS_TTL_S = 60.0
FAILED_TTL_S = 10.0
COMPUTE_TIMEOUT_S = 25.0
# the sweep runs every minute; this late means it is stuck, not slow
LATE = timedelta(minutes=15)
ERROR_WINDOW = timedelta(hours=1)
# a free host is slow right after waking, and one bad minute in a quiet hour
# is not an outage: both need enough requests to mean something
SLOW_P95_MS = 3000
MIN_REQUESTS = 50
FAILED_REQUESTS, FAILED_SHARE = 5, 0.02
NEARLY_FULL = 0.8

_memo: tuple[float, dict] | None = None
_lock = asyncio.Lock()


def reset_status_memo() -> None:
    global _memo
    _memo = None


async def database_room(session: AsyncSession) -> dict[str, int]:
    """Storage, and connections by everyone together: numbackends is visible
    to any role, unlike other roles' rows in pg_stat_activity."""
    row = (await session.execute(text("""
        SELECT pg_database_size(current_database()) AS bytes,
               (SELECT SUM(numbackends) FROM pg_stat_database) AS connections,
               current_setting('max_connections')::int
                 - current_setting('superuser_reserved_connections')::int
                 - COALESCE(current_setting('reserved_connections', true), '0')::int
                 AS max_connections
    """))).one()
    return {"bytes": int(row.bytes), "connections": int(row.connections),
            "maxConnections": int(row.max_connections)}


async def compute_status() -> dict:
    async with SessionFactory() as session:
        # one snapshot, or a trade between two of its queries looks like a loss
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        books = await reconcile(session)
        row = (await session.execute(
            text("""
                SELECT
                  (SELECT COUNT(*) FROM markets
                    WHERE (status = 'open' AND closes_at < now() - CAST(:late AS interval))
                       OR (status = 'closed'
                           AND closes_at < now() - CAST(:abandoned AS interval))) AS overdue,
                  (SELECT COUNT(*) FROM app_errors
                    WHERE created_at > now() - CAST(:window AS interval)
                      AND NOT starts_with(route, :browser)) AS errors,
                  (SELECT COUNT(*) FROM app_errors
                    WHERE created_at > now() - interval '1 day'
                      AND starts_with(route, :browser)) AS browser,
                  (SELECT COUNT(DISTINCT market_id) FROM market_reports
                    WHERE closed_at IS NULL) AS reported
            """),
            {"late": LATE, "window": ERROR_WINDOW, "browser": BROWSER,
             "abandoned": timedelta(days=settings.market_abandon_after_days) + LATE},
        )).one()
        room = await database_room(session)
        ai = await used(session) if settings.llm_configured else {"day": 0}
    web, model = traffic(), model_calls()
    size_limit = settings.database_size_limit_mb * 1_000_000
    checks = {
        "ledger": books["balanced"],
        "marketClosing": row.overdue == 0,
        "errors": row.errors == 0,
        "responses": (web["failed"] < FAILED_REQUESTS
                      or web["failed"] < FAILED_SHARE * web["requests"]),
        "speed": web["requests"] < MIN_REQUESTS or web["p95Ms"] < SLOW_P95_MS,
        "databaseRoom": (room["connections"] < NEARLY_FULL * room["maxConnections"]
                         and (not size_limit or room["bytes"] < NEARLY_FULL * size_limit)),
        # the daily limit stops spending by itself; this is the warning before
        # visitors meet it, or that the provider refuses most calls
        "ai": (not settings.llm_configured
               or (ai["day"] < NEARLY_FULL * settings.intel_global_per_day
                   and (model["failed"] < 3 or model["failed"] * 2 < model["requests"]))),
    }
    if not all(checks.values()):
        log.error("status failing: %s (balanced=%s overdue=%s errors=%s traffic=%s "
                  "database=%s ai=%s %s)",
                  ", ".join(k for k, v in checks.items() if not v), books["balanced"],
                  row.overdue, row.errors, web, room, ai, model)
    return {"ok": all(checks.values()),
            "checks": {k: "ok" if v else "failing" for k, v in checks.items()},
            "reportedMarkets": row.reported,
            "browserErrors": row.browser}


@router.get("/status", dependencies=[Depends(aggregate_limit)])
async def status(response: Response) -> dict:
    global _memo
    async with _lock:
        if _memo is None or monotonic() >= _memo[0]:
            try:
                async with asyncio.timeout(COMPUTE_TIMEOUT_S):
                    payload, ttl = await compute_status(), STATUS_TTL_S
            except Exception:
                # shared too, or every caller in the queue would try again
                log.exception("status could not be computed")
                payload, ttl = {"ok": False, "checks": {"status": "failing"}}, FAILED_TTL_S
            _memo = (monotonic() + ttl, payload)
        payload = _memo[1]
    if not payload["ok"]:
        response.status_code = 503
    return payload


class ClientError(BaseModel):
    """What broke, never what was on screen: no message, address or name."""
    page: Literal["home", "market", "u", "portfolio", "leaderboard", "categories", "other"]
    error: Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{1,40}$")]


@router.post("/client-errors", dependencies=[Depends(client_error_limit)])
async def client_error(body: ClientError) -> dict:
    await save(f"{BROWSER}{body.page}", body.error)
    return {"ok": True}
