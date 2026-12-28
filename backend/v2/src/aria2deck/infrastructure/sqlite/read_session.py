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
        connection = await self.database.engine.connect()
        try:
            await connection.exec_driver_sql("PRAGMA query_only=ON")
        except BaseException:
            await connection.close()
            raise
        self._connection = connection
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        connection = self.connection
        try:
            await connection.rollback()
        finally:
            try:
                # 与写会话共享连接池：归还原物理连接前必须撤掉只读状态。
                await connection.exec_driver_sql("PRAGMA query_only=OFF")
            finally:
                self._connection = None
                await connection.close()
