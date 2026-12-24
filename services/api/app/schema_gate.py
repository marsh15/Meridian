"""Is the database migrated far enough for this code?

Migrations are applied by hand on the free host, so a new release can start
before them. It then waits, without serving and without its background jobs:
the platform keeps the old release running meanwhile, and the lifecycle sweep
can't pay refunds from costs that m0015 has yet to repair.
"""

import asyncio
import logging
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionFactory

log = logging.getLogger("meridian.schema")

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
REVISIONS = sorted(p.name[:5] for p in _VERSIONS.glob("m[0-9][0-9][0-9][0-9]_*.py"))
HEAD = REVISIONS[-1]
RETRY_S = 2.0


async def missing_migration(session: AsyncSession) -> str | None:
    """What the database is at, if that is too old; None when it is ready.
    A revision this code has never heard of is a newer one: that is ready."""
    try:
        current = (await session.execute(
            text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
    except ProgrammingError:  # no such table: nothing was ever migrated
        current = None
    if current is None:
        return "nothing"
    return current if current in REVISIONS and current != HEAD else None


async def wait_for_migration(*, give_up_on_outage: bool = False) -> None:
    """Return once the schema is ready. With give_up_on_outage, also when the
    database can't be asked: /api/health has to be up to report that."""
    told = None
    while True:
        try:
            async with SessionFactory() as session:
                current = await missing_migration(session)
        except Exception as err:
            if give_up_on_outage:
                log.warning("can't read the schema version: %s", type(err).__name__)
                return
            current = "unreachable"
        if current is None:
            return
        if current != told:
            log.warning("waiting for migrations: database is at %s, this release needs %s "
                        "(alembic upgrade head)", current, HEAD)
            told = current
        await asyncio.sleep(RETRY_S)
