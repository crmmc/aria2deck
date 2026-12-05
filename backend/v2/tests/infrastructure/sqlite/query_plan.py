"""用仓储真正下发的语句与参数固定执行计划。

手写简化 SQL 做 EXPLAIN 会掩盖运行期实际绑定了什么。部分索引要求查询谓词与索引
谓词精确匹配，`IN (?, ?)` 这种绑定列表不匹配字面量谓词，而手写 SQL 很容易顺手写成
字面量，于是测试是绿的、生产仍在全表扫描。这里捕获仓储真正执行的语句，再对同一份
库执行 `EXPLAIN QUERY PLAN`。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection

from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase

Statement = tuple[str, "Sequence[object] | dict[str, object]"]


async def capture(
    database: SQLiteDatabase, action: Callable[[], Awaitable[object]]
) -> list[Statement]:
    """执行一次业务流程，返回期间引擎下发的全部语句及其参数。"""
    statements: list[Statement] = []

    def record(
        _connection: Connection,
        _cursor: object,
        statement: str,
        parameters: Sequence[object] | dict[str, object] | None,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append((statement, parameters or ()))

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    try:
        await action()
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record)
    return statements


def matching(statements: list[Statement], fragment: str) -> list[Statement]:
    """挑出涉及某张表的语句；事务控制与 PRAGMA 语句不参与计划检查。"""
    return [statement for statement in statements if fragment in statement[0]]


async def explain(connection: AsyncConnection, statement: Statement) -> list[str]:
    sql, parameters = statement
    rows = (await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)).all()
    return [str(row[-1]) for row in rows]


def full_scans(plan: list[str]) -> list[str]:
    """计划里不带 USING 的整表扫描行。

    部分索引的 `SCAN ... USING INDEX` 只遍历索引里的一小段，不算整表扫描；
    不带 USING 的 `SCAN <table>` 才是逐行全表。
    """
    return [line for line in plan if line.startswith("SCAN ") and " USING " not in line]
