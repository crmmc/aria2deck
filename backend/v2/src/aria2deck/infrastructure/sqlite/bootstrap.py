from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import Result, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import StaticPool

from ...domain.errors import DomainError, ErrorCode
from ...domain.settings import SystemSettings
from ..security import CredentialManager
from .engine import SQLiteDatabase
from .schema import (
    DDL_STATEMENTS,
    SCHEMA_CURRENT,
    SCHEMA_MINOR_VERSION,
    SCHEMA_VERSION,
    app_settings,
    schema_meta,
    tracker_cache,
)


@dataclass(frozen=True, slots=True)
class ColumnStructure:
    name: str
    type: str
    required: bool
    default: str | None
    primary_key_position: int


@dataclass(frozen=True, slots=True)
class ForeignKeyStructure:
    table: str
    source: str
    target: str
    on_update: str
    on_delete: str


@dataclass(frozen=True, slots=True)
class IndexStructure:
    table: str
    sql: str | None
    unique: bool
    origin: str
    partial: bool
    columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TableStructure:
    sql: str
    columns: tuple[ColumnStructure, ...]
    foreign_keys: tuple[ForeignKeyStructure, ...]


@dataclass(frozen=True, slots=True)
class SchemaSnapshot:
    tables: dict[str, TableStructure]
    indexes: dict[str, IndexStructure]
    triggers: dict[str, str]


# 结构不一致的统一前缀。启动流程只加这一份；升级流程内部抛出的原因会先剥掉它，
# 否则最终校验失败时消息里会出现两遍同样的前缀。
STRUCTURE_MISMATCH_PREFIX = "数据库结构与当前 V2 定义不一致，拒绝启动："


def _normalized_sql(value: object) -> str:
    return " ".join(str(value).strip().rstrip(";").split())


def _describe_sql(value: str | None) -> str:
    return "不存在" if value is None else _normalized_sql(value)


def _structure_differences(actual: SchemaSnapshot, expected: SchemaSnapshot) -> list[str]:
    """逐类比对两份快照，按「缺少 / 多出 / 定义不同」分组列出具体差异。"""
    differences: list[str] = []
    for kind, actual_items, expected_items in (
        ("表", actual.tables, expected.tables),
        ("索引", actual.indexes, expected.indexes),
        ("触发器", actual.triggers, expected.triggers),
    ):
        for name in sorted(set(expected_items) - set(actual_items)):
            differences.append(f"缺少{kind} {name}，期望：{_describe_item(expected_items[name])}")
        for name in sorted(set(actual_items) - set(expected_items)):
            differences.append(f"多出{kind} {name}，实际：{_describe_item(actual_items[name])}")
        for name in sorted(set(actual_items) & set(expected_items)):
            actual_item = actual_items[name]
            expected_item = expected_items[name]
            if actual_item == expected_item:
                continue
            if isinstance(actual_item, TableStructure) and isinstance(
                expected_item, TableStructure
            ):
                detail = _describe_table_difference(actual_item, expected_item)
            else:
                detail = (
                    f"期望：{_describe_item(expected_item)}，"
                    f"实际：{_describe_item(actual_item)}"
                )
            differences.append(f"{kind} {name} 定义不同，{detail}")
    return differences


def _describe_item(value: TableStructure | IndexStructure | str) -> str:
    if isinstance(value, str):
        return _describe_sql(value)
    return _describe_sql(value.sql)


def _describe_column(column: ColumnStructure) -> str:
    parts = [f"{column.name} {column.type}", "NOT NULL" if column.required else "可空"]
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    if column.primary_key_position:
        parts.append(f"PRIMARY KEY({column.primary_key_position})")
    return " ".join(parts)


def _describe_table_difference(actual: TableStructure, expected: TableStructure) -> str:
    """表定义不同时先点名到列（哪列、期望什么、实际什么），再给出完整 DDL。"""
    actual_columns = {column.name: column for column in actual.columns}
    expected_columns = {column.name: column for column in expected.columns}
    notes = [
        f"缺少列 {name}（期望：{_describe_column(expected_columns[name])}）"
        for name in sorted(set(expected_columns) - set(actual_columns))
    ]
    notes.extend(
        f"多出列 {name}（实际：{_describe_column(actual_columns[name])}）"
        for name in sorted(set(actual_columns) - set(expected_columns))
    )
    notes.extend(
        f"列 {name} 定义不同（期望：{_describe_column(expected_columns[name])}，"
        f"实际：{_describe_column(actual_columns[name])}）"
        for name in sorted(set(actual_columns) & set(expected_columns))
        if actual_columns[name] != expected_columns[name]
    )
    # 列完全一致却仍有差异：差异在表级约束（CHECK、外键）或空白规范化后的写法上。
    summary = "；".join(notes) if notes else "列定义一致，差异在表级约束（如 CHECK）或外键"
    return (
        f"{summary}；期望 DDL：{_describe_sql(expected.sql)}；"
        f"实际 DDL：{_describe_sql(actual.sql)}"
    )


def _rows(result: Result[Any]) -> list[dict[str, object]]:
    return [dict(cast(Mapping[str, object], row._mapping)) for row in result.all()]


async def _snapshot(connection: AsyncConnection) -> SchemaSnapshot:
    table_rows = _rows(
        await connection.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        )
    )
    trigger_rows = _rows(
        await connection.execute(
            text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        )
    )
    tables: dict[str, TableStructure] = {}
    indexes: dict[str, IndexStructure] = {}
    for row in table_rows:
        table_name = str(row["name"])
        column_rows = _rows(
            await connection.execute(
                text(
                    "SELECT name, type, \"notnull\", dflt_value, pk "
                    "FROM pragma_table_xinfo(:table_name) WHERE hidden = 0 ORDER BY cid"
                ),
                {"table_name": table_name},
            )
        )
        columns = tuple(
            ColumnStructure(
                name=str(column["name"]),
                type=str(column["type"]).upper(),
                required=bool(column["notnull"]),
                default=cast(str | None, column["dflt_value"]),
                primary_key_position=int(cast(int, column["pk"])),
            )
            for column in column_rows
        )
        foreign_key_rows = _rows(
            await connection.execute(
                text(
                    "SELECT \"table\", \"from\", \"to\", on_update, on_delete "
                    "FROM pragma_foreign_key_list(:table_name) ORDER BY id DESC, seq"
                ),
                {"table_name": table_name},
            )
        )
        foreign_keys = tuple(
            ForeignKeyStructure(
                table=str(key["table"]),
                source=str(key["from"]),
                target=str(key["to"]),
                on_update=str(key["on_update"]),
                on_delete=str(key["on_delete"]),
            )
            for key in foreign_key_rows
        )
        tables[table_name] = TableStructure(
            sql=_normalized_sql(row["sql"]), columns=columns, foreign_keys=foreign_keys
        )
        index_rows = _rows(
            await connection.execute(
                text(
                    "SELECT name, \"unique\", origin, partial "
                    "FROM pragma_index_list(:table_name) ORDER BY name"
                ),
                {"table_name": table_name},
            )
        )
        for index in index_rows:
            index_name = str(index["name"])
            index_sql_row = _rows(
                await connection.execute(
                    text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"),
                    {"name": index_name},
                )
            )
            index_sql = _normalized_sql(index_sql_row[0]["sql"]) if index_sql_row else None
            index_column_rows = _rows(
                await connection.execute(
                    text(
                        "SELECT name FROM pragma_index_info(:index_name) ORDER BY seqno"
                    ),
                    {"index_name": index_name},
                )
            )
            indexes[index_name] = IndexStructure(
                table=table_name,
                sql=index_sql,
                unique=bool(index["unique"]),
                origin=str(index["origin"]),
                partial=bool(index["partial"]),
                columns=tuple(str(column["name"]) for column in index_column_rows),
            )
    triggers = {
        str(row["name"]): _normalized_sql(row["sql"])
        for row in trigger_rows
    }
    return SchemaSnapshot(tables=tables, indexes=indexes, triggers=triggers)


async def _expected_snapshot() -> SchemaSnapshot:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    try:
        async with engine.connect() as connection:
            for statement in DDL_STATEMENTS:
                await connection.exec_driver_sql(statement)
            return await _snapshot(connection)
    finally:
        await engine.dispose()


def _mismatch(*, reason: str) -> DomainError:
    """结构不一致的拒绝信息：固定前缀 + 具体原因（差异列表或说明）。"""
    return DomainError(ErrorCode.SCHEMA_MISMATCH, f"{STRUCTURE_MISMATCH_PREFIX}{reason}")


async def validate_database(database: SQLiteDatabase) -> None:
    expected = await _expected_snapshot()
    async with database.connection() as connection:
        actual = await _snapshot(connection)
        if actual != expected:
            raise _mismatch(reason="；".join(_structure_differences(actual, expected)))
        version_rows = _rows(await connection.execute(select(schema_meta)))
        settings_count = (await connection.execute(select(app_settings.c.id))).all()
        tracker_count = (await connection.execute(select(tracker_cache.c.id))).all()
    if len(version_rows) != 1 or version_rows[0]["id"] != 1:
        raise _mismatch(reason="schema_meta 必须恰好一行，id = 1")
    stored = (
        int(cast(int, version_rows[0]["schema_version"])),
        int(cast(int, version_rows[0]["schema_minor"])),
    )
    if stored != SCHEMA_CURRENT:
        raise _mismatch(
            reason=(
                f"schema 版本为 ({stored[0]},{stored[1]})，"
                f"期望 ({SCHEMA_CURRENT[0]},{SCHEMA_CURRENT[1]})"
            )
        )
    if len(settings_count) != 1 or settings_count[0][0] != 1:
        raise _mismatch(reason="app_settings 缺少单行配置记录")
    if len(tracker_count) != 1 or tracker_count[0][0] != 1:
        raise _mismatch(reason="tracker_cache 缺少单行记录")


async def database_is_ready(database: SQLiteDatabase) -> bool:
    """运行期就绪探测：只确认 schema_meta 单行可读。

    结构验收走 `validate_database`，它要重建内存目标库并逐表逐索引比对，
    成本在百毫秒级；放在启动与迁移里执行，健康检查每 2 秒一次只需要知道数据库可读。
    """
    try:
        async with database.connection() as connection:
            result = await connection.execute(
                select(schema_meta.c.id).where(schema_meta.c.id == 1)
            )
            return result.first() is not None
    except (DomainError, SQLAlchemyError):
        return False


async def initialize_database(
    database: SQLiteDatabase,
    *,
    initial_settings: SystemSettings | None = None,
    credentials: CredentialManager | None = None,
) -> None:
    database.path.parent.mkdir(parents=True, exist_ok=True)
    failure: BaseException | None = None
    async with database.connection() as connection:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            existing = await connection.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
                )
            )
            if existing.first() is None:
                for statement in DDL_STATEMENTS:
                    await connection.exec_driver_sql(statement)
                await connection.execute(
                    schema_meta.insert().values(
                        id=1,
                        schema_version=SCHEMA_VERSION,
                        schema_minor=SCHEMA_MINOR_VERSION,
                        created_at_ms=0,
                    )
                )
                if initial_settings is None:
                    await connection.execute(app_settings.insert().values(id=1))
                else:
                    if credentials is None:
                        raise DomainError(
                            ErrorCode.CONFIGURATION_INVALID, "全新数据库缺少配置加密器"
                        )
                    secret = initial_settings.aria2_rpc_secret
                    await connection.execute(
                        app_settings.insert().values(
                            id=1,
                            aria2_rpc_url=initial_settings.aria2_rpc_url,
                            aria2_rpc_secret_ciphertext=(
                                credentials.encrypt(secret) if secret is not None else None
                            ),
                            download_connection_limits_json=json.dumps(
                                initial_settings.download_connection_limits,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        )
                    )
                await connection.execute(tracker_cache.insert().values(id=1))
            await connection.commit()
        except BaseException as error:
            failure = error
            await connection.rollback()
    if failure is not None:
        raise failure
    # 升级失败一律转成启动拒绝：结构不能停在半升级状态上继续对外服务。
    # 延迟导入：upgrade 依赖本模块的快照与校验，顶层导入会形成循环。
    from .upgrade import UpgradeRefused, upgrade_to_current

    try:
        await upgrade_to_current(database.path)
    except UpgradeRefused as error:
        # 通用前缀由 _mismatch 统一加一次；升级流程抛出的原因已剥掉它，不会重复。
        raise _mismatch(reason=str(error)) from error
    await validate_database(database)
