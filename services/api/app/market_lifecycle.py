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
from app.error_log import record_job_error
from app.events import notify_tick, record_event
from app.redis import invalidate_markets_cache
from app.views import market_view, select_market, yes_price_cents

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


async def _pay_and_clear_book(
    session: AsyncSession, market_id: int, payouts: list[tuple[int, int]],
    *, ref_type: str = "payout", memo: str | None = None,
) -> None:
    """End of a market's book, for settlement and cancellation alike: credit
    each trader, empty every position, journal the payments, and drain what
    is left in escrow (LMSR subsidy or surplus) to the system account."""
    # the balances and the journal must see the same payments: the journal
    # has no entry for an amount that isn't positive
    payouts = [(uid, cents) for uid, cents in payouts if cents > 0]
    if payouts:
        await session.execute(
            text("UPDATE users SET balance_cents = balance_cents + p.cents "
                 "FROM (SELECT user_id, SUM(cents) AS cents "
                 "FROM unnest(CAST(:ids AS integer[]), CAST(:amounts AS bigint[])) "
                 "AS input(user_id, cents) GROUP BY user_id) p WHERE users.id = p.user_id"),
            {"ids": [uid for uid, _ in payouts], "amounts": [c for _, c in payouts]},
        )
    await session.execute(
        text("UPDATE positions SET shares = 0, cost_cents = 0 WHERE market_id = :m"),
        {"m": market_id},
    )
    await ledger.post_payouts(session, market_id, payouts, ref_type=ref_type, memo=memo)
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


async def _lock_holders(session: AsyncSession, market_id: int) -> list[Any]:
    """Every live position, locked. Users before positions: the order all
    other writers take. The market row lock (already held) means no new
    holder can appear between the two statements."""
    await session.execute(
        text("SELECT id FROM users WHERE id IN (SELECT user_id FROM positions "
             "WHERE market_id = :m AND (shares > 0 OR cost_cents > 0)) "
             "ORDER BY id FOR UPDATE"),
        {"m": market_id},
    )
    return list((
        await session.execute(
            text("SELECT user_id, side, shares, cost_cents FROM positions "
                 "WHERE market_id = :m AND (shares > 0 OR cost_cents > 0) "
                 "ORDER BY user_id, side FOR UPDATE"),
            {"m": market_id},
        )
    ).mappings().all())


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

            final_price = 100 if outcome == "yes" else 0
            seq = (
                await session.execute(
                    text("UPDATE markets SET status = 'resolved', outcome = :o, "
                         "event_seq = event_seq + 1 WHERE id = :id RETURNING event_seq"),
                    {"o": outcome, "id": market_id},
                )
            ).scalar_one()
            await session.execute(
                text("INSERT INTO price_history (market_id, price_cents) VALUES (:m, :p)"),
                {"m": market_id, "p": final_price},
            )
            payouts = [
                (p["user_id"], int(Decimal(p["shares"]) * 100))
                for p in await _lock_holders(session, market_id)
                if p["side"] == outcome and p["shares"] > 0
            ]
            await _pay_and_clear_book(session, market_id, payouts)
            await record_event(
                session,
                aggregate=f"market:{m['slug']}",
                event_type="MarketResolved",
                payload={"slug": m["slug"], "seq": seq, "outcome": outcome,
                         "winnersPaid": len(payouts)},
                notify={"type": "tick", "slug": m["slug"], "seq": seq,
                        "price": final_price, "status": "resolved", "outcome": outcome},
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

            per_user: dict[int, int] = {}
            for p in await _lock_holders(session, market_id):
                per_user[p["user_id"]] = per_user.get(p["user_id"], 0) + int(p["cost_cents"])
            refunds = sorted((uid, cents) for uid, cents in per_user.items() if cents > 0)
            await _pay_and_clear_book(
                session, market_id, refunds, ref_type="refund",
                memo=f"cancellation market {market_id}",
            )
            seq = (
                await session.execute(
                    text("UPDATE markets SET status = 'cancelled', outcome = NULL, "
                         "event_seq = event_seq + 1 WHERE id = :id RETURNING event_seq"),
                    {"id": market_id},
                )
            ).scalar_one()
            await record_event(
                session,
                aggregate=f"market:{m['slug']}",
                event_type="MarketCancelled",
                payload={"slug": m["slug"], "seq": seq, "reason": reason,
                         "tradersRefunded": len(refunds),
                         "refundedCents": sum(cents for _, cents in refunds)},
                notify={"type": "tick", "slug": m["slug"], "seq": seq,
                        "price": round(price_yes(m["q_yes"], m["q_no"]) * 100),
                        "status": "cancelled", "outcome": None},
            )
        fresh = await _load_view(session, market_id)
    await invalidate_markets_cache()
    return {"market": market_view(fresh)}


async def hide_market(market_id: int) -> None:
    """Take a market off every public page, for content that shouldn't be
    there. Anyone still holding it is refunded first, so no shares vanish
    with it, and its reports are closed. Idempotent."""
    try:
        await cancel_market(market_id, "operator")
    except LifecycleError as err:
        if err.reason != "already_resolved":  # paid out: nothing left to refund
            raise
    async with SessionFactory() as session, session.begin():
        m = (await session.execute(
            text("UPDATE markets SET hidden_at = COALESCE(hidden_at, now()), "
                 "event_seq = event_seq + 1 WHERE id = :id "
                 "RETURNING slug, event_seq, status, outcome, q_yes, q_no"),
            {"id": market_id},
        )).one()
        await close_reports(session, market_id)
        # open pages drop it now instead of at their next visit
        await notify_tick(session, {
            "type": "tick", "slug": m.slug, "seq": m.event_seq,
            "price": yes_price_cents(m._mapping), "status": m.status,
            "outcome": m.outcome, "hidden": True,
        })
    await invalidate_markets_cache()


async def close_reports(session: AsyncSession, market_id: int) -> int:
    done = await session.execute(
        text("UPDATE market_reports SET closed_at = now() "
             "WHERE market_id = :id AND closed_at IS NULL"),
        {"id": market_id},
    )
    return done.rowcount or 0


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
    for market_id in [*(i for i in due if i not in abandoned), *abandoned]:
        try:
            if market_id in abandoned:
                await cancel_market(market_id, "abandoned")
                cancelled += 1
            else:
                closed += int(await close_market(market_id))
        except LifecycleError:
            # resolved between the scan and the lock — nothing to do
            pass
        except Exception as err:
            # one market must not keep every later one from closing: the scan
            # is ordered, so it would be first again on every sweep
            log.exception("lifecycle sweep: market %s failed; continuing", market_id)
            await record_job_error(f"close or refund market {market_id}", err)
    return {"closed": closed, "cancelled": cancelled}


async def lifecycle_loop() -> None:
    """Runs in the API process (Render has no worker). Never raises."""
    interval = max(1.0, settings.lifecycle_sweep_interval_s)
    while True:
        try:
            done = await sweep_once()
            if any(done.values()):
                log.info("lifecycle sweep %s", done)
        except Exception as err:
            log.exception("lifecycle sweep failed; retrying next interval")
            await record_job_error("lifecycle sweep", err)
        await asyncio.sleep(interval)
