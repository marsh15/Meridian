"""Migrations against a database with a history, in a scratch database of
their own. The rest of the suite only ever migrates an empty one, which is
the one case production never is: the data steps (genesis journal, name
de-duplication, session hashing, cost repair, state checks) do nothing there."""

import asyncio
import hashlib

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app.config import settings
from app.models import Base
from tests.conftest import TEST_DSN

SERVER = TEST_DSN.replace("+asyncpg", "").rsplit("/", 1)[0]
NAME = "meridian_migrations_test"
DSN = f"{SERVER}/{NAME}"
LIVE = "m0009"  # what the public demo ran before the 1.0 release


def sql(statement: str, *args, db: str = DSN):
    """Rows of one query, or None for a script."""
    async def run():
        conn = await asyncpg.connect(db)
        try:
            if args or statement.lstrip().upper().startswith("SELECT"):
                return [tuple(r) for r in await conn.fetch(statement, *args)]
            return await conn.execute(statement)
        finally:
            await conn.close()

    return asyncio.run(run())


@pytest.fixture
def alembic(monkeypatch):
    admin = f"{SERVER}/postgres"
    sql(f"DROP DATABASE IF EXISTS {NAME}", db=admin)
    sql(f"CREATE DATABASE {NAME}", db=admin)
    monkeypatch.setattr(settings, "database_url", DSN.replace("://", "+asyncpg://"))
    yield Config("alembic.ini")
    sql(f"DROP DATABASE IF EXISTS {NAME}", db=admin)


def schema() -> dict[str, list]:
    return {
        "columns": sql("SELECT table_name, column_name, data_type, is_nullable, column_default "
                       "FROM information_schema.columns WHERE table_schema = 'public' "
                       "ORDER BY 1, 2"),
        "indexes": sql("SELECT indexname, indexdef FROM pg_indexes "
                       "WHERE schemaname = 'public' ORDER BY 1"),
        "constraints": sql("SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), "
                           "convalidated FROM pg_constraint "
                           "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"),
        "triggers": sql("SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                        "WHERE NOT tgisinternal ORDER BY 1"),
    }


UNBALANCED = ("SELECT transaction_id FROM ledger_entries GROUP BY 1 HAVING "
              "SUM(CASE direction WHEN 'debit' THEN amount_cents ELSE -amount_cents END) <> 0")
OFF_LEDGER = ("SELECT u.id FROM users u WHERE u.balance_cents <> COALESCE((SELECT SUM("
              "CASE e.direction WHEN 'debit' THEN e.amount_cents ELSE -e.amount_cents END) "
              "FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id "
              "WHERE a.kind = 'user_cash' AND a.user_id = u.id), 0)")


def test_revisions_form_one_chain(alembic):
    script = ScriptDirectory.from_config(alembic)
    assert len(script.get_heads()) == 1
    ids = [r.revision for r in script.walk_revisions()][::-1]
    assert ids == [f"m{i:04}" for i in range(1, len(ids) + 1)]


def test_models_match_the_migrated_schema(alembic):
    """The app creates nothing itself: a model column no migration adds works
    in review and fails on the first request in production."""
    command.upgrade(alembic, "head")

    async def differences():
        engine = create_async_engine(settings.database_url)
        async with engine.connect() as conn:
            found = await conn.run_sync(lambda c: compare_metadata(
                MigrationContext.configure(c), Base.metadata))
        await engine.dispose()
        return found

    # tables, indexes and constraints only raw SQL uses are not in the models
    declared = [d for d in asyncio.run(differences())
                if isinstance(d, list) or d[0].startswith("add_")]
    assert declared == []


def test_a_database_with_a_history_reaches_head(alembic):
    # before the ledger: two people sharing a name, a session, and a trade
    command.upgrade(alembic, "m0005")
    sql("""
        INSERT INTO users (id, email, password_hash, display_name, balance_cents) VALUES
          (1, 'one@test.io', 'h', 'Sam', 90000), (2, 'two@test.io', 'h', 'sam', 100000),
          (3, 'three@test.io', 'h', 'Sam 2', 100000);
        INSERT INTO markets (id, slug, ticker, question, category, closes_at, q_yes, q_no, status,
                             outcome) VALUES
          (1, 'open', 'O', 'Open?', 'Tech', now() + interval '9 days', 200, 0, 'open', NULL),
          (2, 'done', 'D', 'Done?', 'Tech', now() - interval '9 days', 0, 0, 'resolved', 'yes');
        INSERT INTO positions (user_id, market_id, side, shares, cost_cents)
          VALUES (1, 1, 'yes', 200, 10000);
        INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, amount_cents)
          VALUES (1, 1, 'yes', 'buy', 200, 50, 10000);
    """)
    command.upgrade(alembic, LIVE)
    assert sql(OFF_LEDGER) == [] == sql(UNBALANCED)

    # the partial-sell bug as the old release left it: half sold, cost wiped
    sql("""
        INSERT INTO trades (market_id, user_id, side, action, shares, price_cents, amount_cents)
          VALUES (1, 1, 'yes', 'sell', 100, 50, 5000);
        UPDATE positions SET shares = 100, cost_cents = 0;
        UPDATE markets SET q_yes = 100 WHERE id = 1;
        UPDATE users SET balance_cents = 95000 WHERE id = 1;
        INSERT INTO ledger_entries (transaction_id, account_id, direction, amount_cents, ref_type)
          SELECT 'trade-2', id, CASE kind WHEN 'user_cash' THEN 'debit' ELSE 'credit' END,
                 5000, 'trade'
          FROM ledger_accounts WHERE user_id = 1 OR market_id = 1;
        INSERT INTO sessions (token, user_id) VALUES ('a-live-token', 1);
    """)
    trades = sql("SELECT * FROM trades ORDER BY id")
    command.upgrade(alembic, "head")

    # nobody loses a trade, a cent, or their sign-in
    assert sql("SELECT * FROM trades ORDER BY id") == trades
    assert sql("SELECT id, balance_cents FROM users ORDER BY id") == [
        (1, 95_000), (2, 100_000), (3, 100_000)]
    assert sql(OFF_LEDGER) == [] == sql(UNBALANCED)
    assert sql("SELECT user_id, token_hash FROM sessions") == [
        (1, hashlib.sha256(b"a-live-token").hexdigest())]
    # the oldest keeps the name; the next free suffix skips the one taken
    assert sql("SELECT display_name FROM users ORDER BY id") == [("Sam",), ("sam 3",), ("Sam 2",)]
    assert sql("SELECT cost_cents FROM positions") == [(5_000,)]
    assert sql("SELECT traded_cents, trader_count FROM markets ORDER BY id") == [
        (15_000, 1), (0, 0)]
    assert all(validated for *_, validated in schema()["constraints"])


def test_a_row_that_breaks_a_rule_stops_the_upgrade_and_can_be_fixed(alembic):
    command.upgrade(alembic, "m0015")
    sql("INSERT INTO users (id, email, password_hash, display_name, balance_cents) "
        "VALUES (1, 'a@test.io', 'h', 'A', -5)")
    with pytest.raises(Exception, match="users_balance_check"):
        command.upgrade(alembic, "head")
    assert sql("SELECT version_num FROM alembic_version") == [("m0015",)]
    sql("UPDATE users SET balance_cents = 0")
    command.upgrade(alembic, "head")
    assert all(validated for *_, validated in schema()["constraints"])


def test_rolling_back_and_forward_gives_the_same_schema(alembic):
    command.upgrade(alembic, LIVE)
    live = schema()
    command.upgrade(alembic, "head")
    head = schema()
    command.downgrade(alembic, LIVE)
    assert schema() == live
    command.upgrade(alembic, "head")
    assert schema() == head
    command.downgrade(alembic, "base")
    assert sql("SELECT table_name FROM information_schema.tables "
               "WHERE table_schema = 'public'") == [("alembic_version",)]
