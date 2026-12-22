"""GET /api/status: is the exchange doing its job, not just answering?

/api/health says the process reaches its database. This says that the books
balance, markets close on time and nothing crashed lately. It answers 503
when any of that is false, so any uptime monitor can alert on it, and it
names only the failing check: details stay in the log and `app.admin`.
"""

import asyncio
import logging
from datetime import timedelta
from time import monotonic

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory
from app.ledger import reconcile
from app.ratelimit import aggregate_limit

log = logging.getLogger("meridian.status")
router = APIRouter(prefix="/api")

# reconciliation reads the whole ledger, so visitors share one answer
STATUS_TTL_S = 60.0
# the sweep runs every minute; this late means it is stuck, not slow
LATE = timedelta(minutes=15)
ERROR_WINDOW = timedelta(hours=1)

_memo: tuple[float, dict] | None = None
_lock = asyncio.Lock()


def reset_status_memo() -> None:
    global _memo
    _memo = None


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
                    WHERE created_at > now() - CAST(:window AS interval)) AS errors,
                  (SELECT COUNT(DISTINCT market_id) FROM market_reports
                    WHERE closed_at IS NULL) AS reported
            """),
            {"late": LATE, "window": ERROR_WINDOW,
             "abandoned": timedelta(days=settings.market_abandon_after_days) + LATE},
        )).one()
    checks = {
        "ledger": books["balanced"],
        "marketClosing": row.overdue == 0,
        "errors": row.errors == 0,
    }
    if not all(checks.values()):
        log.error("status failing: balanced=%s overdue=%s errors=%s",
                  books["balanced"], row.overdue, row.errors)
    return {"ok": all(checks.values()),
            "checks": {k: "ok" if v else "failing" for k, v in checks.items()},
            "reportedMarkets": row.reported}


@router.get("/status", dependencies=[Depends(aggregate_limit)])
async def status(response: Response) -> dict:
    global _memo
    async with _lock:
        if _memo is None or monotonic() >= _memo[0]:
            _memo = (monotonic() + STATUS_TTL_S, await compute_status())
        payload = _memo[1]
    if not payload["ok"]:
        response.status_code = 503
    return payload
