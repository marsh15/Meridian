"""Operator commands for markets nobody else can settle.

House-authored sample markets have no creator who can log in, and a
creator can disappear. These commands run the same lifecycle functions
as the API, so state, ledger postings and events are identical:

    python -m app.admin list-due
    python -m app.admin resolve <slug> yes|no
    python -m app.admin cancel <slug>
    python -m app.admin outbox

The database comes from DATABASE_URL (and its TLS settings), never from
the command line. See docs/market-lifecycle.md.
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory, engine
from app.market_lifecycle import LifecycleError, cancel_market, settle_market
from app.outbox_cleanup import outbox_health


async def _market_id(slug: str) -> int:
    async with SessionFactory() as session:
        market_id = (await session.execute(
            text("SELECT id FROM markets WHERE slug = :s"), {"s": slug}
        )).scalar_one_or_none()
    if market_id is None:
        raise SystemExit(f"no market with slug {slug!r}")
    return market_id


async def _list_due() -> None:
    cutoff = timedelta(days=settings.market_abandon_after_days)
    async with SessionFactory() as session:
        rows = (await session.execute(
            text("SELECT m.slug, m.closes_at, u.display_name AS creator, u.is_house "
                 "FROM markets m LEFT JOIN users u ON u.id = m.creator_id "
                 "WHERE m.status IN ('open', 'closed') AND m.closes_at <= now() "
                 "ORDER BY m.closes_at")
        )).mappings().all()
    if not rows:
        print("no markets are awaiting resolution")
        return
    now = datetime.now(UTC)
    for r in rows:
        left = r["closes_at"] + cutoff - now
        when = f"auto-cancels in {left.days}d {left.seconds // 3600}h" if left.total_seconds() > 0 \
            else "auto-cancel due"
        who = "house" if r["is_house"] else (r["creator"] or "unknown")
        print(f"{r['slug']}\tclosed {r['closes_at']:%Y-%m-%d}\tcreator {who}\t{when}")


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.admin", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-due", help="markets past close and not yet resolved")
    res = sub.add_parser("resolve", help="settle a market and pay winners")
    res.add_argument("slug")
    res.add_argument("outcome", choices=["yes", "no"])
    can = sub.add_parser("cancel", help="void a market and refund cost basis")
    can.add_argument("slug")
    sub.add_parser("outbox", help="size of the event outbox and the database")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "list-due":
            await _list_due()
        elif args.cmd == "resolve":
            out = await settle_market(await _market_id(args.slug), args.outcome)
            print(f"resolved {args.slug} {args.outcome}: status={out['market']['status']}")
        elif args.cmd == "outbox":
            for name, value in (await outbox_health()).items():
                print(f"{name}\t{value}")
        else:
            out = await cancel_market(await _market_id(args.slug), "operator")
            print(f"cancelled {args.slug}: status={out['market']['status']}")
    except LifecycleError as err:
        print(f"refused: {err.reason}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
