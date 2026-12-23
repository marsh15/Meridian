"""Hold a new release back until the database has its migrations.

Migrations are applied by hand on the free plan (docs/deploy.md). A release
that starts too early can't list markets, and its first lifecycle sweep would
pay refunds from costs a migration is about to repair. So startup waits here:
the port stays closed, the host keeps the old release serving, and the moment
the migrations land this one carries on.
"""

import asyncio
import logging
from pathlib import Path

from sqlalchemy import text

from app.db import SessionFactory

log = logging.getLogger("meridian.schema")

VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
POLL_S = 2.0
REMIND_EVERY = 15  # polls


def known_revisions() -> list[str]:
    return sorted(p.stem[:5] for p in VERSIONS.glob("m[0-9]*_*.py"))


async def _current() -> str | None:
    async with SessionFactory() as session:
        if not await session.scalar(text("SELECT to_regclass('alembic_version') IS NOT NULL")):
            return None
        return await session.scalar(text("SELECT version_num FROM alembic_version"))


async def wait_for_schema() -> None:
    known = known_revisions()
    if not known:
        return  # migrations not shipped with the code: nothing to compare
    behind = {None, *known[:-1]}
    polls = 0
    while True:
        try:
            current = await _current()
        except Exception as err:
            # an outage is not a missing migration: start, answer health
            # checks with the truth, and recover with the database
            log.warning("can't read the schema version (%s); starting anyway",
                        type(err).__name__)
            return
        # a revision this code doesn't know is newer: an application rollback
        if current not in behind:
            return
        if polls % REMIND_EVERY == 0:
            log.warning("WAITING for migrations: the database is at %s, this release needs %s. "
                        "Run `alembic upgrade head` (docs/database-operations.md)",
                        current, known[-1])
        polls += 1
        await asyncio.sleep(POLL_S)
