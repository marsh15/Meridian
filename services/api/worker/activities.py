"""Thin activity wrappers over app.market_lifecycle — all real work happens
in the shared transactional functions, which are idempotent under the
retries Temporal may perform."""

from contextlib import asynccontextmanager

from temporalio import activity

from app import market_lifecycle as lifecycle
from app.error_log import record_job_error


@asynccontextmanager
async def _recorded(job: str):
    """Temporal retries a failure for as long as it takes, which is also how
    a payout can stay stuck without anyone noticing."""
    try:
        yield
    except lifecycle.LifecycleError:
        raise  # a real conflict, and the creator is told
    except Exception as err:
        await record_job_error(job, err)
        raise


@activity.defn
async def close_market(market_id: int) -> bool:
    activity.logger.info("close_market activity: market %s", market_id)
    async with _recorded(f"close market {market_id}"):
        return await lifecycle.close_market(market_id)


@activity.defn
async def settle_market(market_id: int, outcome: str) -> dict:
    activity.logger.info("settle_market activity: market %s → %s", market_id, outcome)
    async with _recorded(f"settle market {market_id}"):
        return await lifecycle.settle_market(market_id, outcome)
