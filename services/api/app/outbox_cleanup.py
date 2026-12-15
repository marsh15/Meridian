"""Retention for the transactional outbox.

Published rows are only useful until the relay (and any replay window) is
done with them; left alone the table grows forever. `purge_published` deletes
rows published longer ago than the retention window, in small batches so no
single DELETE holds locks or bloats WAL. The relay calls it, and the API runs
`cleanup_loop` in its lifespan.

A deploy with no relay (Render) never marks rows published, so for that case
`purge_stale_unpublished` drops rows that were never published and are older
than a (much longer) window. It runs only from the API loop, never the relay,
and is disabled by default. Enable it only when losing unpublished events is
acceptable and no relay depends on them.

Lifecycle events (MarketCreated / MarketClosed / MarketResolved) are never
purged: the chart's open/close/resolved markers and the move explanations
read them back from this table, and there are at most three per market.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory

log = logging.getLogger("meridian.outbox")

# kept forever: read back as chart markers and explanation context
LIFECYCLE_EVENTS = ("MarketCreated", "MarketClosed", "MarketResolved")
_KEEP = "event_type NOT IN ({})".format(", ".join(f"'{e}'" for e in LIFECYCLE_EVENTS))
_PUBLISHED = f"published_at IS NOT NULL AND published_at < :cutoff AND {_KEEP}"
_UNPUBLISHED = f"published_at IS NULL AND created_at < :cutoff AND {_KEEP}"


async def _purge(where: str, cutoff: datetime, batch: int | None, max_batches: int) -> int:
    size = batch or settings.outbox_cleanup_batch
    deleted = 0
    for _ in range(max_batches):
        async with SessionFactory() as session, session.begin():
            result = await session.execute(
                text("DELETE FROM outbox_events WHERE id IN ("
                     f"SELECT id FROM outbox_events WHERE {where} "
                     "ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED)"),
                {"cutoff": cutoff, "n": size},
            )
        n = result.rowcount or 0
        deleted += n
        if n < size:
            break
    return deleted


async def purge_published(
    *, retention_days: float | None = None, batch: int | None = None,
    max_batches: int = 50, now: datetime | None = None,
) -> int:
    """Delete published outbox rows past retention. Returns rows deleted."""
    days = settings.outbox_retention_days if retention_days is None else retention_days
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    return await _purge(_PUBLISHED, cutoff, batch, max_batches)


async def purge_stale_unpublished(
    *, retention_days: float | None = None, batch: int | None = None,
    max_batches: int = 50, now: datetime | None = None,
) -> int:
    """Delete never-published rows older than the window (no relay running)."""
    days = (settings.outbox_unpublished_retention_days
            if retention_days is None else retention_days)
    if days <= 0:
        return 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    return await _purge(_UNPUBLISHED, cutoff, batch, max_batches)


async def cleanup_once() -> int:
    return await purge_published() + await purge_stale_unpublished()


async def cleanup_loop() -> None:
    """Periodic purge for the API process. Never raises."""
    interval = max(1.0, settings.outbox_cleanup_interval_s)
    while True:
        try:
            n = await cleanup_once()
            if n:
                log.info("outbox cleanup removed %d rows", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("outbox cleanup failed", exc_info=True)
        await asyncio.sleep(interval)
