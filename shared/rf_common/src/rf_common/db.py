"""Database engine and session factory (SQLAlchemy 2.0 async + asyncpg, D11).

Plumbing only: each service defines its own tables (own DeclarativeBase) in its own database (D10).
"""

from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


class Database:
    def __init__(self, url: str) -> None:
        # pool_pre_ping: check a pooled connection is alive before using it, so a Postgres
        # restart doesn't surface as errors on the first requests afterwards.
        self.engine: AsyncEngine = create_async_engine(url, pool_pre_ping=True, pool_size=5)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def ping(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as s:
            yield s

    async def dispose(self) -> None:
        await self.engine.dispose()
