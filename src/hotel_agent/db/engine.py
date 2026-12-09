"""Database engine, connection pragmas, and session factory configuration."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from hotel_agent.db.models import Base


def _enable_sqlite_pragmas(dbapi_connection: object, _connection_record: object) -> None:
    """Set SQLite pragmas for single-writer performance and foreign key integrity."""
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA busy_timeout=15000;")
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()


def create_db_engine(db_path: Path | str) -> AsyncEngine:
    """Create an async SQLAlchemy engine for SQLite via aiosqlite."""
    path_str = str(db_path)
    url = f"sqlite+aiosqlite:///{path_str}"
    engine = create_async_engine(url, echo=False, connect_args={"timeout": 15})

    # Attach pragmas to the sync engine underlying aiosqlite connections
    event.listen(engine.sync_engine, "connect", _enable_sqlite_pragmas)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async sessionmaker bound to the given engine."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


async def init_db(engine: AsyncEngine) -> None:
    """Create database tables if they do not exist."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
