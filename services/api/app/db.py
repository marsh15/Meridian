from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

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
SessionFactory = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionFactory() as session:
        yield session
