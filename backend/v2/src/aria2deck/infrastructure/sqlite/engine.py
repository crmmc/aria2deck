from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from sqlalchemy import event
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry

from ...domain.content import file_type_label


def _casefold(value: str) -> str:
    """SQLite 侧的关键词大小写折叠：与 Python `str.casefold` 同一语义（Unicode，不止 ASCII）。"""
    return value.casefold()


class _SyncCursor(Protocol):
    def execute(self, operation: str) -> object: ...

    def close(self) -> None: ...


class _SyncConnection(Protocol):
    def cursor(self) -> _SyncCursor: ...

    def create_function(
        self, name: str, arity: int, function: Callable[..., object], *, deterministic: bool
    ) -> None: ...

    def close(self) -> None: ...


def _configure_connection(
    dbapi_connection: _SyncConnection, _record: ConnectionPoolEntry
) -> None:
    cursor = dbapi_connection.cursor()
    try:
        try:
            dbapi_connection.create_function("file_type_label", 2, file_type_label, deterministic=True)
            dbapi_connection.create_function("casefold", 1, _casefold, deterministic=True)
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA busy_timeout = 30000")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = NORMAL")
        finally:
            cursor.close()
    except BaseException:
        # 取消可能发生在连接入池前，dispose 看不到它，必须直接停止 aiosqlite 线程。
        dbapi_connection.close()
        raise


class SQLiteDatabase:
    def __init__(
        self, path: Path, *, pool_size: int = 2, pool_timeout: float = 30
    ) -> None:
        self.path = path
        url = URL.create("sqlite+aiosqlite", database=str(path))
        self.engine: AsyncEngine = create_async_engine(
            url,
            poolclass=AsyncAdaptedQueuePool,
            pool_size=pool_size,
            max_overflow=0,
            pool_timeout=pool_timeout,
            connect_args={"timeout": 30},
        )
        event.listen(self.engine.sync_engine, "connect", _configure_connection)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        async with self.engine.connect() as connection:
            yield connection

    async def close(self) -> None:
        await self.engine.dispose()
