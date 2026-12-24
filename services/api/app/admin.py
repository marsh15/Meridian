"""Operator commands for markets nobody else can settle.

House-authored sample markets have no creator who can log in, and a
creator can disappear. These commands run the same lifecycle functions
as the API, so state, ledger postings and events are identical:

    python -m app.admin list-due
    python -m app.admin resolve <slug> yes|no
    python -m app.admin cancel <slug>
    python -m app.admin reports
    python -m app.admin hide <slug>
    python -m app.admin dismiss <slug>
    python -m app.admin errors
    python -m app.admin forget <user id>
    python -m app.admin outbox
    python -m app.admin room
    python -m app.admin intel-check

The database comes from DATABASE_URL (and its TLS settings), never from
the command line. See docs/market-lifecycle.md.
"""

import argparse
import asyncio
import secrets
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.config import settings
from app.db import SessionFactory, engine
from app.error_log import BROWSER
from app.intel.provider import LLMError, chat_json
from app.intel.retrieval import news_search, wiki_background
from app.intel.usage import used
from app.market_lifecycle import (
    LifecycleError,
    cancel_market,
    close_reports,
    hide_market,
    settle_market,
)
from app.outbox_cleanup import outbox_health
from app.routers.status import database_room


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


async def _reports() -> None:
    async with SessionFactory() as session:
        rows = (await session.execute(
            text("SELECT m.slug, m.question, r.reason, r.details, r.created_at "
                 "FROM market_reports r JOIN markets m ON m.id = r.market_id "
                 "WHERE r.closed_at IS NULL ORDER BY m.id, r.created_at")
        )).mappings().all()
    if not rows:
        print("no open reports")
    for r in rows:
        # repr: a reader wrote this text, and a terminal obeys control codes
        print(f"{r['slug']}\t{r['created_at']:%Y-%m-%d}\t{r['reason']}\t"
              f"{r['question']!r}\t{r['details']!r}")


async def _dismiss(slug: str) -> None:
    market_id = await _market_id(slug)
    async with SessionFactory() as session, session.begin():
        print(f"dismissed {await close_reports(session, market_id)} report(s) on {slug}")


async def _forget(user_id: int) -> None:
    """Remove who an account belongs to and close it. The trades stay, under
    a neutral name: other people's results depend on them."""
    async with SessionFactory() as session, session.begin():
        old = (await session.execute(
            text("SELECT 1 FROM users WHERE id = :id AND NOT is_house FOR UPDATE"),
            {"id": user_id},
        )).scalar_one_or_none()
        if old is None:
            raise SystemExit(f"no trader with id {user_id}")
        # anyone may already call themselves "Deleted trader 7"
        name = base = f"Deleted trader {user_id}"
        while (await session.execute(
            text("SELECT 1 FROM users WHERE lower(display_name) = lower(:n) AND id <> :id"),
            {"n": name, "id": user_id},
        )).first():
            name = f"{base}-{secrets.token_hex(2)}"
        # Events name the trader but not the account, and names have changed
        # hands (m0010). A fill and its event share one transaction, so the
        # same market and the same instant is the same trade.
        theirs = ("SELECT o.id FROM outbox_events o JOIN trades t ON t.created_at = o.created_at "
                  "JOIN markets m ON m.id = t.market_id AND o.aggregate = 'market:' || m.slug "
                  "WHERE t.user_id = :id AND o.event_type = 'TradeExecuted'")
        for sql in (
            "UPDATE users SET email = 'deleted-' || id || '@invalid', display_name = :name, "
            "password_hash = 'deleted' WHERE id = :id",
            "DELETE FROM sessions WHERE user_id = :id",
            "DELETE FROM idempotency_keys WHERE user_id = :id",
            "UPDATE market_reports SET details = '' WHERE user_id = :id",
            # matched to the trade itself: the event behind it is purged in days
            "UPDATE trade_facts f SET trader = :name FROM trades t WHERE t.user_id = :id "
            "AND f.market_id = t.market_id AND f.occurred_at = t.created_at",
            "UPDATE outbox_events SET payload = "
            "jsonb_set(payload, '{trader}', to_jsonb(CAST(:name AS text))) "
            f"WHERE id IN ({theirs})",
            # answers kept for other people's order retries name the creator
            "UPDATE idempotency_keys SET response = "
            "jsonb_set(response, '{market,creatorName}', to_jsonb(CAST(:name AS text))) "
            "WHERE response->'market'->>'creatorId' = CAST(CAST(:id AS int) AS text)",
        ):
            params = {"id": user_id, "name": name}
            await session.execute(
                text(sql), {k: v for k, v in params.items() if f":{k}" in sql})
    print(f"removed the identity of trader {user_id}")


async def _errors() -> None:
    async with SessionFactory() as session:
        # Fifty of each kind, ours first: anyone can send a browser report, and
        # enough of them would push a real crash off a shared list.
        rows = (await session.execute(
            text("SELECT * FROM (SELECT g.*, ROW_NUMBER() OVER "
                 "(PARTITION BY browser ORDER BY last DESC) AS place FROM "
                 "(SELECT route, error, starts_with(route, :browser) AS browser, "
                 "COUNT(*) AS n, MAX(created_at) AS last "
                 "FROM app_errors GROUP BY route, error) g) ranked "
                 "WHERE place <= 50 ORDER BY browser, place"),
            {"browser": BROWSER},
        )).mappings().all()
    if not rows:
        print("no unhandled errors in the last 30 days")
    for r in rows:
        print(f"{r['last']:%Y-%m-%d %H:%M} UTC\t{r['n']}x\t{r['route']}\t{r['error']}")


async def _room() -> None:
    """What the plans allow and how much of it is in use."""
    async with SessionFactory() as session:
        db, ai = await database_room(session), await used(session)
    limit = settings.database_size_limit_mb
    print(f"storage\t{db['bytes'] / 1e6:.0f} MB of {f'{limit} MB' if limit else 'no set limit'}")
    print(f"connections\t{db['connections']} of {db['maxConnections']}")
    print(f"AI calls\t{ai['hour']} of {settings.intel_global_per_hour} this hour, "
          f"{ai['day']} of {settings.intel_global_per_day} today"
          f"{'' if settings.llm_configured else ' (AI is off)'}")


async def _intel_check() -> int:
    """Each provider once, for real. Costs one very short model call."""
    ok = True
    for name, search in (("news", news_search), ("wikipedia", wiki_background)):
        found = await search("Federal Reserve interest rates", 2)
        ok &= bool(found)
        print(f"{name}\t{'ok' if found else 'FAILED (see the log above)'}\t"
              f"{found[0].title if found else ''}")
    if not settings.llm_configured:
        print("model\toff\tLLM_BASE_URL is empty, so AI features are hidden")
        return 0 if ok else 1
    try:
        reply = await chat_json(
            [{"role": "system", "content": 'Respond with ONLY this JSON object: {"ok": true}'},
             {"role": "user", "content": "Check."}], max_tokens=200)
        print(f"model\tok\t{settings.llm_model} answered {reply}")
    except LLMError as err:
        ok = False
        print(f"model\tFAILED\t{settings.llm_model}: {type(err).__name__}: {err}")
    return 0 if ok else 1


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.admin", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-due", help="markets past close and not yet resolved")
    res = sub.add_parser("resolve", help="settle a market and pay winners")
    res.add_argument("slug")
    res.add_argument("outcome", choices=["yes", "no"])
    can = sub.add_parser("cancel", help="void a market and refund cost basis")
    can.add_argument("slug")
    sub.add_parser("reports", help="markets readers have reported")
    hide = sub.add_parser("hide", help="refund a market and take it off every page")
    hide.add_argument("slug")
    dis = sub.add_parser("dismiss", help="close a market's reports and keep it")
    dis.add_argument("slug")
    forget = sub.add_parser("forget", help="remove an account's email, name and sign-in")
    forget.add_argument("user_id", type=int)
    sub.add_parser("errors", help="crashes, failed jobs and broken pages, 30 days")
    sub.add_parser("outbox", help="size of the event outbox and the database")
    sub.add_parser("room", help="storage, connections and AI calls against their limits")
    sub.add_parser("intel-check", help="reach the news, Wikipedia and model providers")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "list-due":
            await _list_due()
        elif args.cmd == "resolve":
            out = await settle_market(await _market_id(args.slug), args.outcome)
            print(f"resolved {args.slug} {args.outcome}: status={out['market']['status']}")
        elif args.cmd == "reports":
            await _reports()
        elif args.cmd == "hide":
            await hide_market(await _market_id(args.slug))
            print(f"hidden {args.slug}")
        elif args.cmd == "dismiss":
            await _dismiss(args.slug)
        elif args.cmd == "forget":
            await _forget(args.user_id)
        elif args.cmd == "errors":
            await _errors()
        elif args.cmd == "room":
            await _room()
        elif args.cmd == "intel-check":
            return await _intel_check()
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
