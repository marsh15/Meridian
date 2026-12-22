"""Unhandled errors, counted in the database.

The traceback goes to the service log, which a free host drops within days
and nobody watches. One row per error lets /api/status raise the alarm and
`app.admin errors` show what broke. No request data is stored: the route
pattern (never the address with its ids) and the exception's type.
"""

import asyncio
import logging

from fastapi import Request
from sqlalchemy import text

from app.db import SessionFactory

log = logging.getLogger("meridian.api")


async def record_error(request: Request, exc: Exception) -> None:
    """Never raises and never holds up the 500 for long: the database may be
    the very thing that failed."""
    route = getattr(request.scope.get("route"), "path", "unmatched")
    try:
        async with asyncio.timeout(2), SessionFactory() as session, session.begin():
            await session.execute(
                text("INSERT INTO app_errors (route, error) VALUES (:r, :e)"),
                {"r": f"{request.method} {route}"[:200], "e": type(exc).__name__},
            )
    except Exception as err:
        log.warning("could not record the error: %s", type(err).__name__)
