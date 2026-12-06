from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncConnection

from .engine import SQLiteDatabase


class SQLiteReadSession:
    """事务外只读连接：检出 → 执行 → 归还，不开 BEGIN IMMEDIATE，也不提交。

    worker 用它在开写事务之前预判有没有待办；判定仍在写事务内的条件 UPDATE 里复核。
    归还之前不得再开写事务：连接池只有 2 个连接，边读边写会把池抽干。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        self.database = database
        self._connection: AsyncConnection | None = None

    @property
    def connection(self) -> AsyncConnection:
        if self._connection is None:
            raise RuntimeError("只读会话尚未打开")
        return self._connection

    async def __aenter__(self) -> SQLiteReadSession:
        self._connection = await self.database.engine.connect()
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        connection = self.connection
        self._connection = None
        await connection.close()
