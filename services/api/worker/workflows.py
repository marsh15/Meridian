"""The market lifecycle workflow: close on a timer, settle on a signal.

Both steps run as activities backed by app.market_lifecycle, so the
durable path and the API's inline path produce identical state. The
workflow is deterministic — all I/O lives in the activities.
"""

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from worker import activities


# Both activities are idempotent, so they retry until the database answers.
# An overall deadline would fail the workflow in a longer outage and lose an
# outcome the creator was already told is recorded. A LifecycleError is a
# real conflict (settled the other way, or cancelled): retrying can't help.
ATTEMPT_TIMEOUT = timedelta(minutes=1)
RETRY = RetryPolicy(
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["LifecycleError"],
)


def workflow_id(market_id: int) -> str:
    return f"market-lifecycle:{market_id}"


@dataclass
class MarketLifecycleInput:
    market_id: int
    slug: str
    closes_at_ts: float


@workflow.defn
class MarketLifecycleWorkflow:
    def __init__(self) -> None:
        self._resolution: str | None = None

    @workflow.run
    async def run(self, ml: MarketLifecycleInput) -> str:
        # 1. sleep until closes_at — or skip straight to settlement if the
        #    creator resolves early. +1s of slack so a market whose close
        #    already passed (workflow started late) transitions immediately.
        until_close = max(ml.closes_at_ts - workflow.now().timestamp(), 0.0) + 1.0
        try:
            await workflow.wait_condition(
                lambda: self._resolution is not None, timeout=until_close
            )
        except TimeoutError:
            await workflow.execute_activity(
                activities.close_market,
                args=[ml.market_id],
                start_to_close_timeout=ATTEMPT_TIMEOUT,
                retry_policy=RETRY,
            )
            # 2. closed, awaiting resolution — a durable, indefinite wait
            #    that survives worker restarts and Temporal downtime
            await workflow.wait_condition(lambda: self._resolution is not None)

        outcome = self._resolution
        await workflow.execute_activity(
            activities.settle_market,
            args=[ml.market_id, outcome],
            start_to_close_timeout=ATTEMPT_TIMEOUT,
            retry_policy=RETRY,
        )
        return outcome or "yes"

    @workflow.signal
    async def resolve(self, outcome: str) -> None:
        # first accepted outcome wins: a second resolve that slips past the
        # API's "already resolved" check before settlement commits (double
        # submit, two tabs) must not overwrite the creator's first call
        if outcome in ("yes", "no") and self._resolution is None:
            self._resolution = outcome
