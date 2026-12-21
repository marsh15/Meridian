"""Market lifecycle transitions (ADR 0008).

close_market, settle_market and cancel_market are the only writers of the
closed/resolved/cancelled states. They are shared by the API (inline settlement mode) and the
Temporal worker (its activities call them), so both paths produce
identical state, events, and ledger postings. Each function owns its
transaction and is idempotent under retry — Temporal activities may
replay, and settle_market re-checks status under the market row lock.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import ledger
from app.amm import price_yes
from app.config import settings
from app.db import SessionFactory
from app.events import record_event
from app.redis import invalidate_markets_cache
from app.views import market_view, select_market

log = logging.getLogger("meridian.lifecycle")


class LifecycleError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


async def _load_view(session: AsyncSession, market_id: int) -> Any | None:
    row = (
        await session.execute(
            select_market(" WHERE m.id = :id"), {"id": market_id}
        )
    ).first()
    return row._mapping if row else None


async def close_market(market_id: int) -> bool:
    """open → closed ('awaiting resolution'): event + SSE tick, once.
    Returns True if this call performed the transition."""
    async with SessionFactory() as session, session.begin():
        row = (
            await session.execute(
                text("SELECT id, slug, q_yes, q_no, status FROM markets "
                     "WHERE id = :id FOR UPDATE"),
                {"id": market_id},
            )
        ).first()
        if row is None or row.status != "open":
            return False
        seq = (
            await session.execute(
                text("UPDATE markets SET status = 'closed', "
                     "event_seq = event_seq + 1 WHERE id = :id RETURNING event_seq"),
                {"id": market_id},
            )
        ).scalar_one()
        await record_event(
            session,
            aggregate=f"market:{row.slug}",
            event_type="MarketClosed",
            payload={"slug": row.slug, "seq": seq},
            notify={
                "type": "tick", "slug": row.slug, "seq": seq,
                "price": round(price_yes(row.q_yes, row.q_no) * 100),
                "status": "closed", "outcome": None,
            },
        )
    # list rows show status — drop the cached payload (fail-open: without
    # Redis there is nothing to drop and the 2s TTL bounds staleness)
    await invalidate_markets_cache()
    return True


async def settle_market(market_id: int, outcome: str) -> dict[str, Any]:
    """Resolution → settlement → payout → notify, in one transaction:
    winners are paid $1/share, the book is cleared, the final price is
    written, ledger payouts post, the market's residual escrow drains to
    the system account, and the MarketResolved event lands in the outbox
    with its SSE tick. Returns the fresh market view. Replaying with the
    same outcome returns the current view (Temporal activities may retry
    after a lost response); a different outcome is an error."""
    async with SessionFactory() as session:
        async with session.begin():
            row = (
                await session.execute(
                    text("SELECT * FROM markets WHERE id = :id FOR UPDATE"),
                    {"id": market_id},
                )
            ).first()
            if row is None:
                raise LifecycleError("not_found")
            m = row._mapping
            if m["status"] == "cancelled":
                raise LifecycleError("cancelled")
            if m["status"] == "resolved":
                if m["outcome"] != outcome:
                    raise LifecycleError("already_resolved")
                # idempotent replay of a settlement that already committed
                fresh = await _load_view(session, market_id)
                return {"market": market_view(fresh)}

            await session.execute(
                text("UPDATE markets SET status = 'resolved', outcome = :o WHERE id = :id"),
                {"o": outcome, "id": market_id},
            )
            await session.execute(
                text("INSERT INTO price_history (market_id, price_cents) VALUES (:m, :p)"),
                {"m": market_id, "p": 100 if outcome == "yes" else 0},
            )
            seq = (
                await session.execute(
                    text("UPDATE markets SET event_seq = event_seq + 1 WHERE id = :id "
                         "RETURNING event_seq"),
                    {"id": market_id},
                )
            ).scalar_one()

            # lock winners' user rows before their positions — the same
            # user → position order every other writer takes
            winner_ids = (
                await session.execute(
                    text("SELECT DISTINCT user_id FROM positions "
                         "WHERE market_id = :m AND side = :s AND shares > 0"),
                    {"m": market_id, "s": outcome},
                )
            ).scalars().all()
            if winner_ids:
                await session.execute(
                    text("SELECT id FROM users WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"),
                    {"ids": sorted(winner_ids)},
                )
            winners = (
                await session.execute(
                    text("SELECT user_id, shares FROM positions "
                         "WHERE market_id = :m AND side = :s AND shares > 0 "
                         "ORDER BY user_id FOR UPDATE"),
                    {"m": market_id, "s": outcome},
                )
            ).mappings().all()
            payouts: list[tuple[int, int]] = []
            for p in winners:
                payout = int(Decimal(p["shares"]) * 100)
                await session.execute(
                    text("UPDATE users SET balance_cents = balance_cents + :pay WHERE id = :id"),
                    {"pay": payout, "id": p["user_id"]},
                )
                payouts.append((p["user_id"], payout))
            # winning shares became cash, losing shares expired — clear the book
            await session.execute(
                text("UPDATE positions SET shares = 0, cost_cents = 0 WHERE market_id = :m"),
                {"m": market_id},
            )
            await ledger.post_payouts(session, market_id, payouts)
            # LMSR payouts can exceed trading receipts. Settle the
            # difference with the system account in either direction.
            residual = (
                await session.execute(
                    text("SELECT COALESCE(SUM(CASE WHEN e.direction = 'debit' "
                         "THEN e.amount_cents ELSE -e.amount_cents END), 0) "
                         "FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id "
                         "WHERE a.kind = 'market_escrow' AND a.market_id = :m"),
                    {"m": market_id},
                )
            ).scalar_one()
            await ledger.clear_settled_escrow(session, market_id, int(residual))
            await record_event(
                session,
                aggregate=f"market:{m['slug']}",
                event_type="MarketResolved",
                payload={"slug": m["slug"], "seq": seq, "outcome": outcome,
                         "winnersPaid": len(winners)},
                notify={"type": "tick", "slug": m["slug"], "seq": seq,
                        "price": 100 if outcome == "yes" else 0,
                        "status": "resolved", "outcome": outcome},
            )

        fresh = await _load_view(session, market_id)
    await invalidate_markets_cache()
    return {"market": market_view(fresh)}


async def cancel_market(market_id: int, reason: str) -> dict[str, Any]:
    """Void a market that will never resolve (abandoned past the grace
    window, or cancelled by its creator as ambiguous). Every open position
    is refunded its cost basis — what the trader still has at risk after
    any sells — the book is cleared, the AMM price is left where it was,
    and whatever escrow remains (LMSR subsidy or surplus) settles with the
    system account exactly as settlement does. Idempotent: cancelling a
    cancelled market returns its view; a resolved market is an error."""
    memo = f"cancellation market {market_id}"
    async with SessionFactory() as session:
        async with session.begin():
            row = (
                await session.execute(
                    text("SELECT * FROM markets WHERE id = :id FOR UPDATE"),
                    {"id": market_id},
                )
            ).first()
            if row is None:
                raise LifecycleError("not_found")
            m = row._mapping
            if m["status"] == "resolved":
                raise LifecycleError("already_resolved")
            if m["status"] == "cancelled":
                fresh = await _load_view(session, market_id)
                return {"market": market_view(fresh)}

            # same user → position lock order as settle_market and trading
            holder_ids = (
                await session.execute(
                    text("SELECT DISTINCT user_id FROM positions "
                         "WHERE market_id = :m AND (shares > 0 OR cost_cents > 0)"),
                    {"m": market_id},
                )
            ).scalars().all()
            if holder_ids:
                await session.execute(
                    text("SELECT id FROM users WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"),
                    {"ids": sorted(holder_ids)},
                )
            rows = (
                await session.execute(
                    text("SELECT user_id, cost_cents FROM positions "
                         "WHERE market_id = :m AND (shares > 0 OR cost_cents > 0) "
                         "ORDER BY user_id, side FOR UPDATE"),
                    {"m": market_id},
                )
            ).mappings().all()
            per_user: dict[int, int] = {}
            for p in rows:
                cost = max(int(p["cost_cents"]), 0)
                per_user[p["user_id"]] = per_user.get(p["user_id"], 0) + cost
            refunds = sorted((uid, amt) for uid, amt in per_user.items() if amt > 0)
            for uid, amt in refunds:
                await session.execute(
                    text("UPDATE users SET balance_cents = balance_cents + :a WHERE id = :id"),
                    {"a": amt, "id": uid},
                )
            await session.execute(
                text("UPDATE positions SET shares = 0, cost_cents = 0 WHERE market_id = :m"),
                {"m": market_id},
            )
            seq = (
                await session.execute(
                    text("UPDATE markets SET status = 'cancelled', outcome = NULL, "
                         "event_seq = event_seq + 1 WHERE id = :id RETURNING event_seq"),
                    {"id": market_id},
                )
            ).scalar_one()
            await ledger.post_payouts(session, market_id, refunds, ref_type="refund", memo=memo)
            residual = (
                await session.execute(
                    text("SELECT COALESCE(SUM(CASE WHEN e.direction = 'debit' "
                         "THEN e.amount_cents ELSE -e.amount_cents END), 0) "
                         "FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id "
                         "WHERE a.kind = 'market_escrow' AND a.market_id = :m"),
                    {"m": market_id},
                )
            ).scalar_one()
            await ledger.clear_settled_escrow(session, market_id, int(residual), memo=memo)
            await record_event(
                session,
                aggregate=f"market:{m['slug']}",
                event_type="MarketCancelled",
                payload={"slug": m["slug"], "seq": seq, "reason": reason,
                         "tradersRefunded": len(refunds),
                         "refundedCents": sum(a for _, a in refunds)},
                notify={"type": "tick", "slug": m["slug"], "seq": seq,
                        "price": round(price_yes(m["q_yes"], m["q_no"]) * 100),
                        "status": "cancelled", "outcome": None},
            )
        fresh = await _load_view(session, market_id)
    await invalidate_markets_cache()
    return {"market": market_view(fresh)}


async def sweep_once(now: datetime | None = None) -> dict[str, int]:
    """One lifecycle pass. Inline mode has no workflow timer, so due markets
    are closed here (recording MarketClosed for SSE and chart markers).
    In both modes, markets still unresolved MARKET_ABANDON_AFTER_DAYS after
    closing are cancelled with refunds. Safe to run in several processes at
    once: each transition re-checks status under the market row lock."""
    now = now or datetime.now(UTC)
    abandon_before = now - timedelta(days=settings.market_abandon_after_days)
    async with SessionFactory() as session:
        due = [] if settings.settlement_mode == "temporal" else (
            await session.execute(
                text("SELECT id FROM markets WHERE status = 'open' AND closes_at <= :now "
                     "ORDER BY closes_at LIMIT 100"),
                {"now": now},
            )
        ).scalars().all()
        abandoned = (
            await session.execute(
                text("SELECT id FROM markets WHERE status IN ('open', 'closed') "
                     "AND closes_at <= :cutoff ORDER BY closes_at LIMIT 100"),
                {"cutoff": abandon_before},
            )
        ).scalars().all()
    closed = cancelled = 0
    for market_id in due:
        if market_id in abandoned:
            continue
        closed += int(await close_market(market_id))
    for market_id in abandoned:
        try:
            await cancel_market(market_id, "abandoned")
            cancelled += 1
        except LifecycleError:
            # resolved between the scan and the lock — nothing to do
            pass
    return {"closed": closed, "cancelled": cancelled}


async def lifecycle_loop() -> None:
    """Runs in the API process (Render has no worker). Never raises."""
    interval = max(1.0, settings.lifecycle_sweep_interval_s)
    while True:
        try:
            done = await sweep_once()
            if any(done.values()):
                log.info("lifecycle sweep %s", done)
        except Exception:
            log.exception("lifecycle sweep failed; retrying next interval")
        await asyncio.sleep(interval)
