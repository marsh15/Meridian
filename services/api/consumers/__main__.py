import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from time import monotonic

from aiokafka.errors import KafkaError

from app.telemetry import setup_telemetry
from consumers import analytics, candles, volume
from consumers.common import pump

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("meridian.consumers")


# a pump that ran this long was healthy: its next crash starts a fresh backoff
HEALTHY_AFTER_S = 60.0


async def _supervise(group: str, run: Callable[[], Awaitable[None]]) -> None:
    """Restart one group's pump with backoff when it dies. gather() without
    this would tear down all three groups on any single pump-level failure
    (commit errors, coordinator hiccups) — the groups are supposed to be
    independent. `run` is a factory, not a coroutine: every restart needs a
    fresh pump (new consumer, resuming from the last committed offset)."""
    backoff = 1.0
    while True:
        started = monotonic()
        try:
            await run()
        except asyncio.CancelledError:
            raise
        except Exception:
            if monotonic() - started >= HEALTHY_AFTER_S:
                backoff = 1.0
            log.exception("[%s] pump crashed; restarting in %.0fs", group, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


async def main() -> None:
    """All three consumers in one process, independent groups — each pump is
    supervised separately, so if one wedges the others keep flowing."""
    setup_telemetry(service_name="meridian-consumers")
    await asyncio.gather(
        _supervise(candles.GROUP, partial(pump, candles.GROUP, candles.TOPICS, candles.handle)),
        _supervise(volume.GROUP, partial(pump, volume.GROUP, volume.TOPICS, volume.handle)),
        _supervise(
            analytics.GROUP, partial(pump, analytics.GROUP, analytics.TOPICS, analytics.handle)
        ),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KafkaError as err:  # pragma: no cover - startup guard for operators
        raise SystemExit(
            f"consumers: Kafka unreachable ({err}) — is `make db` up?"
        ) from err
