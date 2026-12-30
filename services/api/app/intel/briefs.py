"""Market brief orchestration: retrieval → rerank → LLM → validated brief.

The LLM sees numbered sources and cites them by index; the server attaches
the real fetched titles/URLs, so a citation can never link somewhere the
retriever never went. Artifacts persist in intel_artifacts with the model
name for provenance.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.intel.grounding import UNTRUSTED_NOTE, clean_inline, settled_since, situation, valid_cite
from app.intel.provider import LLMError, chat_json, structured_list
from app.intel.rerank import rerank
from app.intel.retrieval import RawSource, gather_sources
from app.intel.schemas import Brief, CasePoint, Catalyst, Source

log = logging.getLogger("meridian.intel.briefs")

BRIEF_SYSTEM = (
    "You are a prediction-market analyst. You reason about the probability "
    "the market's question resolves YES, given market data and numbered "
    "sources. Be calibrated, not narrative-hungry: weak evidence means "
    "saying so. Respond with ONLY a JSON object, no markdown, matching "
    'exactly: {"headline": str, "summary": str (2-4 sentences, mention the '
    'current price), "bullish": [{"claim": str, "citation": int|null}] '
    '(2-4 items), "bearish": same shape (2-4 items), "catalysts": '
    '[{"what": str, "when_hint": str, "citation": int|null}] (0-4 items: '
    "dated events that could move this market before close), "
    '"source_assessments": [{"idx": int, "quality": "high"|"medium"|"low"}] '
    "(one per source you used), \"source_note\": str (one sentence on how "
    "trustworthy the sources are for this question)}. `citation` and `idx` "
    "are 1-based source numbers; use null when a claim is your reasoning, "
    "not a source's." + UNTRUSTED_NOTE
)


async def _market_stats(session: AsyncSession, market_id: int) -> dict[str, Any]:
    """Grounding numbers straight from the exchange's own data."""
    hist = (
        await session.execute(
            text("SELECT price_cents FROM price_history WHERE market_id = :m "
                 "ORDER BY created_at DESC, id DESC LIMIT 24"),
            {"m": market_id},
        )
    ).scalars().all()
    holders = (
        await session.execute(
            text("SELECT COALESCE(SUM(shares), 0) FROM positions "
                 "WHERE market_id = :m AND shares > 0"),
            {"m": market_id},
        )
    ).scalar_one()
    top3 = (
        await session.execute(
            text("SELECT shares FROM positions WHERE market_id = :m AND shares > 0 "
                 "ORDER BY shares DESC LIMIT 3"),
            {"m": market_id},
        )
    ).scalars().all()
    trend = list(reversed([int(p) for p in hist]))
    return {
        "recent_prices": trend,
        "direction": ("rising" if trend and trend[-1] > trend[0] else
                      "falling" if trend and trend[-1] < trend[0] else "flat"),
        "open_interest_shares": round(float(holders), 1),
        "top3_concentration": (round(sum(float(s) for s in top3) / float(holders), 2)
                               if float(holders) > 0 else 0.0),
    }


def _sources_block(ranked: list[tuple[float, RawSource]]) -> str:
    if not ranked:
        return "No external sources were retrieved. Reason from the market data; "\
               "set every citation to null and note the gap in source_note."
    lines = []
    for i, (_score, src) in enumerate(ranked, start=1):
        date = src.published_at.strftime("%Y-%m-%d") if src.published_at else "undated"
        snippet = f" — {src.snippet[:220]}" if src.snippet else ""
        lines.append(f"[{i}] {src.title} ({src.publisher}, {date}){snippet}")
    return "\n".join(lines)


async def generate_brief(market: Any) -> dict[str, Any]:
    """Full pipeline for one market; returns the artifact payload. Owns its
    session so callers never juggle a read transaction around the insert."""
    from app.db import SessionFactory

    m = market
    query = f"{m['question']} {m['category']}"
    raw = await gather_sources(query)
    ranked = rerank(m["question"], m["description"] or "", m["category"], raw)
    async with SessionFactory() as session, session.begin():
        stats = await _market_stats(session, m["id"])

    from app.views import market_view

    view = market_view(m)
    closes = (
        m["closes_at"].isoformat()
        if hasattr(m["closes_at"], "isoformat")
        else m["closes_at"]
    )
    user_prompt = (
        f"{situation(m, datetime.now(UTC))}"
        f"Market: {m['question']}\n"
        f"Category: {m['category']}\n"
        f"Description: {m['description'] or '(none)'}\n"
        f"Resolution rules: {m['resolution_rules'] or '(none)'}\n"
        f"Closes: {closes}\n"
        f"Current YES price: {view['price']} cents (24h change {view['change24h']:+d})\n"
        f"Volume traded: ${view['volumeCents'] / 100:,.0f} across {view['traders']} traders\n"
        f"Price trend (oldest→newest, cents): {stats['recent_prices'][-12:]} "
        f"({stats['direction']})\n"
        f"Open interest: {stats['open_interest_shares']} shares; "
        f"top-3 holders own {int(stats['top3_concentration'] * 100)}%\n\n"
        f"Sources:\n{_sources_block(ranked)}\n\n"
        "Write the brief."
    )

    data = await chat_json([
        {"role": "system", "content": BRIEF_SYSTEM},
        {"role": "user", "content": user_prompt},
    ])

    # model output is untrusted: coerce idx defensively (anything that
    # isn't an int-like ≥1 is skipped) and clamp quality to the enum — a
    # capitalized "High" must 502-proof the pipeline, not 500 it
    def _valid_quality(v: Any) -> str | None:
        v = v.strip().lower() if isinstance(v, str) else None
        return v if v in ("high", "medium", "low") else None

    assessments: dict[int, str | None] = {}
    for a in structured_list(data, "source_assessments"):
        if not isinstance(a, dict):
            continue
        idx = a.get("idx")
        if type(idx) is not int:
            continue
        if idx >= 1:
            assessments[idx] = _valid_quality(a.get("quality"))
    sources = [
        Source(
            idx=i,
            title=src.title,
            url=src.url,
            publisher=src.publisher,
            published_at=src.published_at.isoformat() if src.published_at else None,
            quality=assessments.get(i),
        )
        for i, (_score, src) in enumerate(ranked, start=1)
    ]

    def _prose(value: Any, cap: int) -> str:
        return clean_inline(str(value or ""), len(sources))[:cap]

    def _point(item: Any) -> CasePoint | None:
        if not isinstance(item, dict) or not item.get("claim"):
            return None
        return CasePoint(claim=_prose(item["claim"], 400),
                         citation=valid_cite(item.get("citation"), len(sources)))

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise LLMError("model returned an empty or invalid summary")
    brief = Brief(
        headline=_prose(data.get("headline") or view["question"], 200),
        summary=_prose(summary, 1200),
        bullish=[p for p in (_point(x) for x in structured_list(data, "bullish")) if p][:4],
        bearish=[p for p in (_point(x) for x in structured_list(data, "bearish")) if p][:4],
        catalysts=[
            Catalyst(what=_prose(c["what"], 300), when_hint=_prose(c.get("when_hint"), 80),
                     citation=valid_cite(c.get("citation"), len(sources)))
            for c in structured_list(data, "catalysts") if isinstance(c, dict) and c.get("what")
        ][:4],
        source_note=_prose(data.get("source_note"), 300),
        sources=sources,
    )
    payload = brief.model_dump(by_alias=True)
    async with SessionFactory() as session:
        await session.execute(
            text("INSERT INTO intel_artifacts (market_id, kind, range_key, payload, model) "
                 "VALUES (:m, 'brief', NULL, CAST(:p AS JSONB), :model)"),
            {"m": m["id"], "p": json.dumps(payload), "model": settings.llm_model},
        )
        await session.commit()
    log.info("brief generated for market %s (%d sources)", m["slug"], len(sources))
    return {**payload, "model": settings.llm_model}


async def load_fresh_brief(session: AsyncSession, market_id: int) -> dict[str, Any] | None:
    """Newest brief younger than the cache window, with generatedAt added.
    One written before the market settled is stale whatever its age."""
    from datetime import timedelta

    row = (
        await session.execute(
            text("SELECT payload, model, created_at FROM intel_artifacts "
                 "WHERE market_id = :m AND kind = 'brief' "
                 "AND created_at > now() - CAST(:age AS interval) "
                 "ORDER BY created_at DESC LIMIT 1"),
            {"m": market_id, "age": timedelta(hours=settings.intel_cache_hours)},
        )
    ).first()
    if row is None or await settled_since(session, market_id, row.created_at):
        return None
    payload = dict(row.payload)
    payload["generatedAt"] = row.created_at.isoformat()
    payload["model"] = row.model
    return payload
