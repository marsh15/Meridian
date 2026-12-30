"""Limits on model calls, counted in Postgres (migration m0014).

Three rolling windows: per user per hour, everyone per hour, everyone per
day. The daily one is the spending bound for a hosted model: at most
INTEL_GLOBAL_PER_DAY generations, however often the service restarts. If the
count can't be read the call doesn't happen; unlike other rate limits, this
one must not fail open.
"""

import math

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.config import settings
from app.db import SessionFactory

# serializes check-then-insert, so simultaneous requests can't all see the
# last free slot
_LOCK = 742392


async def reserve(user_id: int, kind: str) -> int:
    """Take one slot before calling the model; 429 when none is left."""
    windows = (
        ("user", settings.intel_requests_per_hour, 3600, True,
         "You've used your AI requests for this hour."),
        ("global_hour", settings.intel_global_per_hour, 3600, False,
         "AI is at its hourly limit for everyone."),
        ("global_day", settings.intel_global_per_day, 86_400, False,
         "AI is at its daily limit for everyone."),
    )
    async with SessionFactory() as session, session.begin():
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK})
        for scope, limit, seconds, per_user, message in windows:
            # the limit-th newest call in the window is the one that has to
            # age out before another fits
            wait = 0.0 if limit > 0 else float(seconds)
            if limit > 0:
                wait = float((await session.execute(
                    text("SELECT EXTRACT(EPOCH FROM created_at - now()) + CAST(:s AS int) "
                         "FROM intel_usage "
                         "WHERE created_at > now() - make_interval(secs => CAST(:s AS int)) "
                         + ("AND user_id = :u " if per_user else "")
                         + "ORDER BY created_at DESC OFFSET :skip LIMIT 1"),
                    {"s": seconds, "skip": limit - 1, **({"u": user_id} if per_user else {})},
                )).scalar_one_or_none() or 0)
            if wait > 0:
                metrics.ratelimit_rejections.add(1, {"scope": f"intel_{scope}"})
                minutes = max(1, math.ceil(wait / 60))
                when = f"{minutes} min" if minutes < 90 else f"{math.ceil(minutes / 60)} h"
                raise HTTPException(429, f"{message} Try again in about {when}.",
                                    headers={"Retry-After": str(max(1, math.ceil(wait)))})
        return (await session.execute(
            text("INSERT INTO intel_usage (user_id, kind) VALUES (:u, :k) RETURNING id"),
            {"u": user_id, "k": kind},
        )).scalar_one()


async def used(session: AsyncSession) -> dict[str, int]:
    """Calls counted against the shared limits right now."""
    row = (await session.execute(text(
        "SELECT COUNT(*) FILTER (WHERE created_at > now() - interval '1 hour') AS hour, "
        "COUNT(*) AS day FROM intel_usage WHERE created_at > now() - interval '1 day'"))).one()
    return {"hour": row.hour, "day": row.day}


async def release(usage_id: int) -> None:
    """Give the slot back when no model call was made."""
    async with SessionFactory() as session, session.begin():
        await session.execute(text("DELETE FROM intel_usage WHERE id = :i"), {"i": usage_id})
