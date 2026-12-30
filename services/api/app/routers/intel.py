"""Intelligence endpoints (phase 6): market briefs and move explanations.

GETs are cheap public cache reads (404 when nothing fresh exists). Only
POSTs generate: a model call needs an intentional, authenticated request,
so a cross-site link or image can't spend anyone's quota. A POST that
finds a fresh cached result returns it without touching anyone's limit
(app/intel/usage.py). Every failure mode is a clean error: 503 when no LLM is
configured or reachable, 504 when it is too slow, 502 when its answer is
unusable, 409 when there is nothing to write about.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException
from fastapi.params import Query
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.config import settings
from app.db import SessionFactory, get_read_session, get_session
from app.deps import require_user
from app.intel import briefs, explain, usage
from app.intel.provider import LLMError, LLMNotConfigured, LLMTimeout, LLMUnavailable
from app.request_log import note_model_call
from app.routers.markets import CHART_RANGES, load_market

log = logging.getLogger("meridian.intel")

router = APIRouter(prefix="/api")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def _market_or_404(session: AsyncSession, slug: str):
    m = await load_market(session, " WHERE m.slug = :slug", {"slug": slug})
    if m is None:
        raise HTTPException(404, "Market not found.")
    return m


def _map_llm_error(err: LLMError) -> HTTPException:
    if isinstance(err, LLMNotConfigured):
        return HTTPException(503, "Intelligence layer not configured — set LLM_BASE_URL.")
    # upstream detail (URLs, status bodies, provider messages) stays in the logs
    log.warning("intel model call failed: %s: %s", type(err).__name__, err)
    if isinstance(err, LLMUnavailable):
        return HTTPException(503, "The AI service is unavailable right now. Try again later.",
                             headers={"Retry-After": "60"})
    if isinstance(err, LLMTimeout):
        return HTTPException(504, "The AI took too long to answer. Try again.")
    return HTTPException(502, "The AI's answer wasn't usable. Try again.")


# one generation per artifact at a time: whoever asks meanwhile waits and
# gets the same result instead of paying for a second one. Per process; two
# API processes could still each generate once.
_locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()


async def _generate(
    kind: str,
    key: tuple,
    user: dict,
    load: Callable[[AsyncSession], Awaitable[dict | None]],
    make: Callable[[], Awaitable[dict]],
) -> dict:
    # unconfigured: fail before spending quota or fetching sources
    if not settings.llm_configured:
        raise _map_llm_error(LLMNotConfigured("LLM_BASE_URL is not set"))
    lock = _locks.setdefault((kind, *key), asyncio.Lock())
    async with lock:
        async with SessionFactory() as session:
            if (ready := await load(session)) is not None:
                return ready
        slot = await usage.reserve(user["id"], kind)
        metrics.intel_requests.add(1, {"kind": kind})
        try:
            payload = await make()
        except explain.NothingToExplain as err:
            await usage.release(slot)
            raise HTTPException(
                409, "Nothing traded and the price didn't move in this range. Try a longer one."
            ) from err
        except LLMError as err:
            metrics.intel_failures.add(1, {"kind": kind})
            note_model_call(ok=False)
            if isinstance(err, LLMUnavailable):
                await usage.release(slot)
            raise _map_llm_error(err) from err
    note_model_call(ok=True)
    payload["generatedAt"] = _now_iso()
    return payload


@router.get("/intel/status")
async def intel_status() -> dict:
    """Lets the web app hide AI affordances when no LLM is configured."""
    return {"llmConfigured": settings.llm_configured}


@router.get("/markets/{slug}/brief")
async def get_brief(
    slug: str, session: AsyncSession = Depends(get_read_session)
) -> dict:
    m = await _market_or_404(session, slug)
    cached = await briefs.load_fresh_brief(session, m["id"])
    if cached is None:
        raise HTTPException(404, "No brief yet — POST to generate one.")
    return {"brief": cached}


@router.post("/markets/{slug}/brief")
async def create_brief(
    slug: str,
    user: dict = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    async with session.begin():
        m = await _market_or_404(session, slug)
        cached = await briefs.load_fresh_brief(session, m["id"])
    if cached is not None:
        return {"brief": cached}
    if m["status"] in ("resolved", "cancelled"):
        raise HTTPException(409, "This market is settled, so there are no odds left to brief.")
    return {"brief": await _generate(
        "brief", (m["id"],), user,
        lambda s: briefs.load_fresh_brief(s, m["id"]),
        lambda: briefs.generate_brief(m),
    )}


RANGE = Query("1d", pattern="^(1h|6h|1d|1w|1m|all)$")


@router.get("/markets/{slug}/explain")
async def get_explanation(
    slug: str,
    range: str = RANGE,
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    m = await _market_or_404(session, slug)
    cached = await explain.load_fresh_explanation(session, m["id"], range)
    if cached is None:
        raise HTTPException(404, "No explanation yet — POST to generate one.")
    return {"explanation": cached}


@router.post("/markets/{slug}/explain")
async def create_explanation(
    slug: str,
    range: str = RANGE,
    user: dict = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    async with session.begin():
        m = await _market_or_404(session, slug)
        cached = await explain.load_fresh_explanation(session, m["id"], range)
    if cached is not None:
        return {"explanation": cached}
    return {"explanation": await _generate(
        "explain", (m["id"], range), user,
        lambda s: explain.load_fresh_explanation(s, m["id"], range),
        lambda: explain.generate_explanation(m, range, CHART_RANGES[range][1]),
    )}
