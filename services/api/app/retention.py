"""Retention for tables that only ever grow (docs/database-operations.md).

- sessions: until expires_at. An expired session is rejected anyway.
- intel_artifacts: INTEL_ARTIFACT_RETENTION_DAYS (30). Only rows inside
  INTEL_CACHE_HOURS are ever read; never purged inside that window.
- intel_usage: 2 days. Limits look back one day at most.
- idempotency_keys: IDEMPOTENCY_RETENTION_HOURS (168, minimum 24). The web
  client reuses an unanswered order's key for ten minutes at most.
- app_errors: 30 days.
- outbox_events: app/outbox_cleanup.py (published rows; lifecycle events kept).

Business records (users, markets, trades, ledger, price history) are never
purged. Every delete is batched (FOR UPDATE SKIP LOCKED, LIMIT n) so no
single statement holds long locks or writes a burst of WAL, and every
cutoff is computed in the database's clock.
"""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory
from app.error_log import record_job_error
from app.outbox_cleanup import cleanup_once as purge_outbox
from app.outbox_cleanup import log_outbox_health
from app.request_log import log_traffic

log = logging.getLogger("meridian.retention")

# One idempotency replay window is the contract with clients. Never shorter
# than a day, whatever the environment says (config validates this too).
MIN_IDEMPOTENCY_HOURS = 24.0


async def _purge_batches(table: str, key: str, where: str, params: dict, max_batches: int) -> int:
    size = settings.retention_batch
    deleted = 0
    for _ in range(max_batches):
        async with SessionFactory() as session, session.begin():
            result = await session.execute(
                text(f"DELETE FROM {table} WHERE {key} IN ("
                     f"SELECT {key} FROM {table} WHERE {where} "
                     "LIMIT :n FOR UPDATE SKIP LOCKED)"),
                {**params, "n": size},
            )
        n = result.rowcount or 0
        deleted += n
        if n < size:
            break
    return deleted


async def purge_expired_sessions(max_batches: int = 50) -> int:
    return await _purge_batches(
        "sessions", "token_hash", "expires_at <= now()", {}, max_batches
    )


def intel_retention() -> timedelta:
    # never inside the window load_fresh_* reads from
    return max(timedelta(days=settings.intel_artifact_retention_days),
               timedelta(hours=settings.intel_cache_hours))


async def purge_intel_artifacts(max_batches: int = 50) -> int:
    return await _purge_batches(
        "intel_artifacts", "id", "created_at < now() - CAST(:age AS interval)",
        {"age": intel_retention()}, max_batches,
    )


async def purge_intel_usage(max_batches: int = 50) -> int:
    # the longest window anything counts is a day (app/intel/usage.py)
    return await _purge_batches(
        "intel_usage", "id", "created_at < now() - interval '2 days'", {}, max_batches
    )


async def purge_app_errors(max_batches: int = 50) -> int:
    return await _purge_batches(
        "app_errors", "id", "created_at < now() - interval '30 days'", {}, max_batches
    )


def idempotency_retention() -> timedelta:
    return timedelta(hours=max(MIN_IDEMPOTENCY_HOURS, settings.idempotency_retention_hours))


async def purge_idempotency_keys(max_batches: int = 50) -> int:
    # (user_id, key) is the primary key; ctid addresses the row without
    # needing a composite IN
    return await _purge_batches(
        "idempotency_keys", "ctid", "created_at < now() - CAST(:age AS interval)",
        {"age": idempotency_retention()}, max_batches,
    )


async def run_once() -> dict[str, int]:
    """One pass over every policy. Each table is independent: a failure in
    one is logged and the rest still run."""
    jobs = {
        "sessions": purge_expired_sessions,
        "intel_artifacts": purge_intel_artifacts,
        "intel_usage": purge_intel_usage,
        "idempotency_keys": purge_idempotency_keys,
        "app_errors": purge_app_errors,
    }
    if settings.outbox_cleanup_enabled:
        jobs["outbox_events"] = purge_outbox
    removed: dict[str, int] = {}
    for name, job in jobs.items():
        try:
            removed[name] = await job()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.warning("retention for %s failed", name, exc_info=True)
            await record_job_error(f"retention for {name}", err)
    return removed


async def retention_loop() -> None:
    """Hourly in the API process (Render runs no separate worker). Never raises."""
    interval = max(1.0, settings.retention_interval_s)
    while True:
        removed = await run_once()
        if any(removed.values()):
            log.info("retention removed %s", {k: v for k, v in removed.items() if v})
        try:
            await log_outbox_health()
        except Exception:
            log.warning("outbox health check failed", exc_info=True)
        log_traffic()
        await asyncio.sleep(interval)
