from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncConnection

from .engine import SQLiteDatabase


class SQLiteReadSession:
    """Deferred 只读事务：检出 → BEGIN → 执行 → rollback → 归还，不开 BEGIN IMMEDIATE。

    worker 用它在开写事务之前预判有没有待办；判定仍在写事务内的条件 UPDATE 里复核。
    同一事务内的多条查询共享第一条 SELECT 固定的快照。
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
            await connection.exec_driver_sql("BEGIN DEFERRED")
        except BaseException:
            try:
                await connection.rollback()
            finally:
                try:
                    # PRAGMA 已生效后进入也可能失败，归还共享连接前同样恢复可写。
                    await connection.exec_driver_sql("PRAGMA query_only=OFF")
                finally:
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
