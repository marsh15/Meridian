from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.util import await_only

from app.config import settings

engine = create_async_engine(
    settings.database_url,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    # managed Postgres (Aiven free tier) drops idle connections and can be
    # briefly unreachable while it wakes: test a connection before handing it
    # out, retire old ones, and fail fast instead of hanging a request
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args={"timeout": 15},
    # a failed query is logged with its traceback: keep emails and names out
    hide_parameters=True,
)


def _ping(connection: Any) -> bool:
    """The pre-ping in one network round trip instead of three. SQLAlchemy
    wraps its ping in BEGIN and ROLLBACK for pgbouncer's transaction mode,
    which nothing here uses, and the live database is far enough away that
    each round trip shows. The ping itself has to stay: for as long as the
    network takes to deliver the news, a connection the server has closed
    still looks open from here."""
    try:
        await_only(connection._connection.execute("SELECT 1"))
    except Exception as err:
        connection._handle_exception(err)
    return True


engine.sync_engine.dialect.do_ping = _ping
SessionFactory = async_sessionmaker(engine, expire_on_commit=False)
# For code that only reads: same pool, no BEGIN and ROLLBACK around it, which
# are two more round trips. At READ COMMITTED each statement sees its own
# snapshot either way. Never write through it: each statement would commit
# by itself. tests/test_read_sessions.py checks every GET.
ReadSessionFactory = async_sessionmaker(
    engine.execution_options(isolation_level="AUTOCOMMIT"), expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionFactory() as session:
        yield session


async def get_read_session() -> AsyncIterator[AsyncSession]:
    """For GET endpoints. Anything that writes takes get_session."""
    async with ReadSessionFactory() as session:
        yield session
