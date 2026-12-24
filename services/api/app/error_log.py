"""Unhandled errors, counted in the database: requests that crashed,
background work that failed, and pages that broke in a visitor's browser.

The traceback goes to the service log, which a free host drops within days
and nobody watches. One row per error lets /api/status raise the alarm and
`app.admin errors` show what broke. No request data is stored: the route
pattern (never the address with its ids) and the exception's type.
"""

import asyncio
import logging
from time import monotonic

from fastapi import Request
from sqlalchemy import text

from app.db import SessionFactory

log = logging.getLogger("meridian.api")


# a job that fails every minute is one problem, not sixty an hour
JOB_REPEAT_S = 900.0
_last: dict[tuple[str, str], float] = {}

# rows about browsers start with this; anyone can send one, so they never
# turn /api/status red
BROWSER = "browser "


def route_of(request: Request) -> str:
    """The route pattern. A real address can carry a trader's name."""
    return f"{request.method} {getattr(request.scope.get('route'), 'path', 'unmatched')}"


async def record_error(request: Request, exc: Exception) -> None:
    await save(route_of(request), type(exc).__name__)


async def record_job_error(job: str, exc: Exception) -> None:
    """A failure nobody was waiting for. `job` names the work, for example
    "settle market 12"."""
    key, now = (job, type(exc).__name__), monotonic()
    if now - _last.get(key, -JOB_REPEAT_S) < JOB_REPEAT_S:
        return
    if len(_last) > 1000:
        _last.clear()
    _last[key] = now
    await save(f"job: {job}", key[1])


async def save(route: str, error: str) -> None:
    """Never raises and never holds up the caller for long: the database may
    be the very thing that failed."""
    try:
        async with asyncio.timeout(2), SessionFactory() as session, session.begin():
            await session.execute(
                text("INSERT INTO app_errors (route, error) VALUES (:r, :e)"),
                {"r": route[:200], "e": error[:200]},
            )
    except Exception as err:
        log.warning("could not record the error: %s", type(err).__name__)
