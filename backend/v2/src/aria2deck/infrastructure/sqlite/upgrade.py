"""把数据库自动、幂等地升级到程序版本。

版本是 `(major, minor)` 两列，所有比较按元组：改表结构（表、列、约束、触发器）升 major，
只加索引或可重放的数据修正升 minor。

启动路径：应用取到实例锁后，`initialize_database()` 在建空库之后、结构校验之前调用
`upgrade_to_current()`。它读 `schema_meta` 的 `(schema_version, schema_minor)`
（`schema_minor` 列不存在视为 0），然后：低于 `MINIMUM_VERSION` 拒绝并说明最低起点；
高于程序版本拒绝并打印两个版本；等于程序版本不改动任何东西（结构校验由调用方负责，启动走
`initialize_database()` 末尾的校验，CLI 自己校验一次）；低于程序版本则先做完整性检查，
再备份一次（文件名含升级前的版本），按 `STEPS` 顺序执行 `version > 当前版本` 的步骤，
全部步骤后做完整结构校验。

读版本是每次启动都要跑的一步，只读两列，成本与库大小无关；完整性检查与完整结构校验都只在
真正要动库、或调用方明确要求时才执行。

每一步的结构改动、版本写入与 `PRAGMA foreign_key_check` 在同一个 `BEGIN IMMEDIATE`
事务里提交，异常整体回滚；每条 DDL 都幂等（`CREATE INDEX IF NOT EXISTS`、`pragma_table_info`
守卫的 `ADD COLUMN`）。因此任一步骤失败或进程中断后重新启动，只会重做该步骤。

每次读版本、检查、执行步骤与校验都用一次性 `SQLiteDatabase`（见 `_disposable`），交出事务
后立即 dispose：连接级 PRAGMA 与临时状态不会经调用方连接池泄漏给运行期请求。

CLI 保留给离线与手工场景：`python -m aria2deck.infrastructure.sqlite.upgrade`，
数据库路径取自 `ARIA2DECK_DATABASE_PATH`，取实例锁后走同一条 `upgrade_to_current()`；
没有步骤可执行时它自己补一次结构校验并报告，所以离线执行同样能确认结构没漂移。

回滚：停止应用，用升级前的备份文件替换数据库（同目录的 `-wal`/`-shm` 一并移除），
再用升级前的镜像启动。旧版本二进制不能读新结构，不要对升级后的库手工降级。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from ...domain.errors import DomainError
from ..instance_lock import InstanceLock
from .bootstrap import STRUCTURE_MISMATCH_PREFIX, validate_database
from .engine import SQLiteDatabase
from .schema import (
    SCHEMA_CURRENT,
    SHARE_DOWNLOAD_COUNT_TRIGGER,
    create_table_statement,
    index_statement,
)

# 只支持从这一版起升级：更旧的库结构差异太大，用上一发布版本升到这一版更安全。
MINIMUM_VERSION = (5, 0)

_SCHEMA_META = "schema_meta"
_SCHEMA_MINOR_COLUMN = "schema_minor"
_APP_SETTINGS = "app_settings"
_PACK_COMPRESSION_THREADS_COLUMN = "pack_compression_threads"
_PACK_JOBS_SIGNATURE_COLUMN = "signature"
_PACK_JOBS_SIGNATURE_INDEX = "ix_pack_jobs_signature"
_PACK_JOBS_SIGNATURE_OWNER_INDEX = "ix_pack_jobs_signature_owner_id"
# zlib 的 deflate 等级上限：旧契约允许 zip 存到 22，升级时钳到这个值。
_MAX_ZIP_COMPRESSION_LEVEL = 9
_CONTENT_OBJECTS_TOMBSTONED_INDEX = "ix_content_objects_tombstoned"
_CONTENT_OBJECTS_PENDING_DELETE_INDEX = "ix_content_objects_pending_delete"
_USERS_PENDING_DELETE_INDEX = "ix_users_pending_delete"
_CONTENT_OBJECTS_ACTIVE_KEY_INDEX = "uq_content_objects_active_key"
_QUERY_INDEXES = (
    "ix_download_attempts_completed_content_pending",
    "ix_download_attempts_source",
    "ix_download_attempts_unconsumed_status",
    "ix_download_attempts_resource_status_id",
    "ix_pack_jobs_owner_id",
    "ix_pack_jobs_signature_owner_id",
    "ix_share_links_owner_id",
    "ix_task_subscriptions_status_finished",
    "ix_download_link_tokens_max_expires",
    "ix_download_link_tokens_last_used",
)
_BACKUP_SUFFIX = "-pre-upgrade"
_MAX_BACKUP_CANDIDATES = 100
# `PRAGMA integrity_check` 每个问题返回一行，损坏严重时可能几十行：错误信息只列前几条。
_MAX_INTEGRITY_PROBLEMS = 10


class UpgradeRefused(RuntimeError):
    """库不满足升级前提，或升级过程失败；调用方必须把库当成未升级。"""

    def __init__(self, message: str, *, committed: Sequence[tuple[int, int]] = ()) -> None:
        super().__init__(message)
        # 本次升级已提交的步骤版本：CLI 据此区分「一步没动」与「改到一半停下」。
        self.committed = tuple(committed)


@dataclass(frozen=True, slots=True)
class Step:
    """一条升级步骤：执行完后库的版本，以及这条步骤做了什么。"""

    version: tuple[int, int]
    description: str
    apply: Callable[[AsyncConnection], Awaitable[None]]
    # 重命名被其他表外键引用的表时必须开启：事务前同时设置 legacy_alter_table=ON（RENAME 不改写
    # 引用方的外键定义）与 foreign_keys=OFF（DROP 不做隐式 DELETE 的外键检查），两者缺一不可。
    rebuilds_referenced_table: bool = False


@dataclass(frozen=True, slots=True)
class UpgradeReport:
    version: tuple[int, int]
    backup_path: Path | None
    changed: bool
    steps: tuple[str, ...]


class _StepFailure(Exception):
    """步骤里的某条语句失败：带出操作名与 SQLite 原始错误，供上层拼出可定位的拒绝信息。"""

    def __init__(self, operation: str, detail: str) -> None:
        super().__init__(detail)
        self.operation = operation
        self.detail = detail


def _version_label(version: tuple[int, int]) -> str:
    """错误信息里的版本写法（`(6,1)`）。"""
    return f"({version[0]},{version[1]})"


def _version_text(version: tuple[int, int]) -> str:
    """面向用户的版本写法：`6.1`。"""
    return f"{version[0]}.{version[1]}"


def _committed_text(steps: Sequence[Step]) -> str:
    """已提交步骤只写一次：拒绝信息自带这一段，CLI 不再另起一行重复列出。"""
    if not steps:
        return ""
    labels = "、".join(f"{_version_label(step.version)} {step.description}" for step in steps)
    return f"本次已提交的步骤：{labels}。"


def _original_message(error: BaseException) -> str:
    """取底层驱动的原始错误文本；SQLAlchemy 包装层会丢掉 sqlite3 的原话。"""
    original = getattr(error, "orig", None)
    return str(original if original is not None else error)


def index_statement_if_not_exists(name: str) -> str:
    """按名字取建索引语句并改成可重复执行的形式。"""
    return index_statement(name).replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)


async def _column_exists(connection: AsyncConnection, table: str, column: str) -> bool:
    """表名走绑定参数：`PRAGMA table_info(...)` 语句形式不接受参数，表值函数形式可以。"""
    names = await connection.execute(
        text("SELECT name FROM pragma_table_info(:table_name)"), {"table_name": table}
    )
    return column in names.scalars().all()


async def _execute(
    connection: AsyncConnection,
    operation: str,
    statement: str,
    parameters: dict[str, object] | None = None,
) -> None:
    """执行一条步骤 SQL 并把失败转成带操作名的异常。"""
    try:
        await connection.exec_driver_sql(statement, parameters)
    except Exception as error:
        raise _StepFailure(operation, _original_message(error)) from error


async def prepare_step_connection(connection: AsyncConnection, step: Step) -> None:
    """步骤事务前的连接级 PRAGMA。

    `PRAGMA foreign_keys` 在事务内赋值不生效，所以必须由调用方在 `BEGIN IMMEDIATE` 之前执行；
    连接是一次性实例，关闭即丢弃，不会回流调用方连接池。
    """
    if step.rebuilds_referenced_table:
        await _execute(connection, "关闭外键校验", "PRAGMA foreign_keys = OFF")
        await _execute(connection, "启用旧版表重命名语义", "PRAGMA legacy_alter_table = ON")


async def _index_exists(connection: AsyncConnection, name: str) -> bool:
    row = await connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :name", {"name": name}
    )
    return row.scalar() is not None


async def _add_schema_minor_column(connection: AsyncConnection) -> None:
    if await _column_exists(connection, _SCHEMA_META, _SCHEMA_MINOR_COLUMN):
        return
    # DEFAULT 写在 NOT NULL 之前：SQLite 把这段原样记进 sqlite_master，与全新库由
    # CreateTable 渲染的文本规范化后逐字相等，最终结构校验才不会拒绝升级结果。
    await _execute(
        connection,
        f"为 {_SCHEMA_META} 增加 {_SCHEMA_MINOR_COLUMN} 列",
        "ALTER TABLE schema_meta "
        "ADD COLUMN schema_minor INTEGER DEFAULT 0 NOT NULL",
    )


async def _create_deletion_indexes(connection: AsyncConnection) -> None:
    for name in (_CONTENT_OBJECTS_TOMBSTONED_INDEX, _USERS_PENDING_DELETE_INDEX):
        await _execute(connection, f"创建部分索引 {name}", index_statement_if_not_exists(name))


async def _add_pack_compression_threads_column(connection: AsyncConnection) -> None:
    if not await _column_exists(connection, _APP_SETTINGS, _PACK_COMPRESSION_THREADS_COLUMN):
        # 与 (6,0) 同一写法：DEFAULT 在 NOT NULL 之前，列追加在表尾。
        await _execute(
            connection,
            f"为 {_APP_SETTINGS} 增加 {_PACK_COMPRESSION_THREADS_COLUMN} 列",
            "ALTER TABLE app_settings "
            "ADD COLUMN pack_compression_threads INTEGER DEFAULT 0 NOT NULL",
        )
    # 旧契约不区分格式，允许 (zip, 10..22) 落库；新的领域校验按格式卡上限，这种组合会让
    # 应用启动即失败且无法经 API 修正。这里把非法组合钳到 zlib 上限，幂等可重放；
    # tar.zst 的 10 到 22 是合法值，保持不动。
    await _execute(
        connection,
        f"把 {_APP_SETTINGS} 的 zip 打包压缩等级钳制到 {_MAX_ZIP_COMPRESSION_LEVEL}",
        "UPDATE app_settings SET pack_compression_level = :level"
        " WHERE pack_format = :format AND pack_compression_level > :level",
        {"level": _MAX_ZIP_COMPRESSION_LEVEL, "format": "zip"},
    )


async def _add_share_members(connection: AsyncConnection) -> None:
    existing = await connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'share_members'"
    )
    if existing.scalar() is not None:
        return
    for operation, statement in (
        ("暂存旧分享表", "ALTER TABLE share_links RENAME TO share_links_v7"),
        ("创建分享链接表", create_table_statement("share_links")),
        (
            "复制现有分享记录",
            "INSERT INTO share_links (id, code, owner_id, user_file_id, file_name, file_size, "
            "file_kind, content_key, password_hash, expires_at_ms, max_downloads, "
            "download_count, revoked_at_ms, created_at_ms) "
            "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, "
            "content_key, password_hash, expires_at_ms, max_downloads, download_count, "
            "revoked_at_ms, created_at_ms FROM share_links_v7",
        ),
        ("移除旧分享表", "DROP TABLE share_links_v7"),
        ("重建旧分享索引", index_statement("ix_share_links_active_file")),
        ("重建下载计数触发器", SHARE_DOWNLOAD_COUNT_TRIGGER),
        ("创建分享成员表", create_table_statement("share_members")),
        ("创建分享成员索引", index_statement("ix_share_members_user_file")),
    ):
        await _execute(connection, operation, statement)


async def _update_bt_stop_timeout_default(connection: AsyncConnection) -> None:
    # 只抬升旧默认值：管理员手工改过的其他取值保持不动，语句可重复执行。
    await _execute(
        connection,
        f"把 {_APP_SETTINGS} 的 BT 停止超时旧默认值改为两天",
        "UPDATE app_settings SET aria2_bt_stop_timeout_seconds = :new"
        " WHERE aria2_bt_stop_timeout_seconds = :old",
        {"new": 172800, "old": 300},
    )


async def _revoke_legacy_password_shares(connection: AsyncConnection) -> None:
    # 旧格式是不含 $ 的单次 SHA-256；撤销后公开链在密码校验前统一返回 410 share_revoked。
    await _execute(
        connection,
        "撤销旧格式分享密码的分享",
        "UPDATE share_links SET revoked_at_ms = :now "
        "WHERE password_hash IS NOT NULL AND revoked_at_ms IS NULL "
        "AND instr(password_hash, '$') = 0",
        {"now": int(time.time() * 1000)},
    )


async def _add_pack_signature_column(connection: AsyncConnection) -> None:
    if not await _column_exists(connection, "pack_jobs", _PACK_JOBS_SIGNATURE_COLUMN):
        # 可空列无 DEFAULT，追加在表尾；DDL 文本与 CreateTable 渲染一致，结构校验才能通过。
        await _execute(
            connection,
            f"为 pack_jobs 增加 {_PACK_JOBS_SIGNATURE_COLUMN} 列",
            "ALTER TABLE pack_jobs ADD COLUMN signature TEXT",
        )
    await _execute(
        connection,
        f"创建打包签名索引 {_PACK_JOBS_SIGNATURE_INDEX}",
        index_statement_if_not_exists(_PACK_JOBS_SIGNATURE_INDEX),
    )


async def _rebuild_content_objects_active_key(connection: AsyncConnection) -> None:
    """把表级 `UNIQUE(content_key)` 换成只约束 ACTIVE 行的部分唯一索引。

    SQLite 不能删除表级约束，只能重建表。四张表（download_attempts、content_entries、
    user_files、pack_jobs）用外键引用 content_objects，重命名旧表前必须已由调用方设置
    legacy_alter_table=ON 与 foreign_keys=OFF（见 `Step.rebuilds_referenced_table`），
    否则 SQLite 会把引用方的外键目标改成临时表名。复制保留主键，引用关系与数据不变；
    随旧表一起消失的两条部分索引与新唯一索引都在同一事务内重建。
    """
    if await _index_exists(connection, _CONTENT_OBJECTS_ACTIVE_KEY_INDEX):
        return
    for operation, statement in (
        ("暂存旧内容对象表", "ALTER TABLE content_objects RENAME TO content_objects_v8"),
        ("创建内容对象表", create_table_statement("content_objects")),
        (
            "复制现有内容对象",
            "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
            "deletion_state, delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
            "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms) "
            "SELECT id, content_key, kind, digest, size, storage_path, deletion_state, "
            "delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
            "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms "
            "FROM content_objects_v8",
        ),
        ("移除旧内容对象表", "DROP TABLE content_objects_v8"),
        ("重建待删除候选索引", index_statement(_CONTENT_OBJECTS_PENDING_DELETE_INDEX)),
        ("重建墓碑索引", index_statement(_CONTENT_OBJECTS_TOMBSTONED_INDEX)),
        (
            "创建 ACTIVE 内容键唯一索引",
            index_statement(_CONTENT_OBJECTS_ACTIVE_KEY_INDEX),
        ),
    ):
        await _execute(connection, operation, statement)


async def _rebuild_torrent_follows(connection: AsyncConnection) -> None:
    """把 `torrent_follows.source_attempt_id` 从 NOT NULL 放宽为可空，让上传种子的跟随记录没有源 attempt。

    SQLite 不能改列的 NOT NULL 约束，只能重建表。没有其他表外键引用 `torrent_follows`，
    不需要 `Step.rebuilds_referenced_table` 的两条 PRAGMA。列集与列序不变，`SELECT *` 直接
    拷行；两条唯一约束与 CHECK 约束随 `create_table_statement` 的新表一起回来，随旧表
    一起消失的开放状态部分索引在同一事务内重建。
    """
    # 列已可空（全新库，或 (11,0) 步骤按当前 schema 建出的表）或表还不存在（单步重放）时无事可做。
    notnull = (
        await connection.execute(
            text('SELECT "notnull" FROM pragma_table_info(:table_name) WHERE name = :column'),
            {"table_name": "torrent_follows", "column": "source_attempt_id"},
        )
    ).scalar()
    if notnull != 1:
        return
    for operation, statement in (
        ("暂存旧跟随表", "ALTER TABLE torrent_follows RENAME TO torrent_follows_v12"),
        ("创建跟随表", create_table_statement("torrent_follows")),
        ("复制现有跟随记录", "INSERT INTO torrent_follows SELECT * FROM torrent_follows_v12"),
        ("移除旧跟随表", "DROP TABLE torrent_follows_v12"),
        ("重建开放状态索引", index_statement_if_not_exists("ix_torrent_follows_open")),
    ):
        await _execute(connection, operation, statement)


async def _add_follow_tables(connection: AsyncConnection) -> None:
    for table in ("download_preferences", "torrent_follows"):
        statement = create_table_statement(table).replace(
            "CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1
        )
        await _execute(connection, f"创建 {table} 表", statement)
    await _execute(
        connection,
        "创建应用托管跟随开放状态索引",
        index_statement_if_not_exists("ix_torrent_follows_open"),
    )


async def _add_share_revoke_reason_column(connection: AsyncConnection) -> None:
    if await _column_exists(connection, "share_links", "revoke_reason"):
        return
    await _execute(
        connection,
        "为 share_links 增加 revoke_reason 列",
        "ALTER TABLE share_links ADD COLUMN revoke_reason TEXT",
    )


async def _create_rpc_secret_prefix_index(connection: AsyncConnection) -> None:
    await _execute(
        connection,
        "创建 RPC 密钥前缀索引",
        index_statement_if_not_exists("ix_users_rpc_secret_prefix"),
    )


async def _create_query_indexes(connection: AsyncConnection) -> None:
    for name in _QUERY_INDEXES:
        if name == _PACK_JOBS_SIGNATURE_OWNER_INDEX and not await _column_exists(
            connection, "pack_jobs", _PACK_JOBS_SIGNATURE_COLUMN
        ):
            # 独立步骤重放可从 (5,0) 结构开始，签名复合索引需等 (10,0) 的列存在。
            continue
        await _execute(
            connection,
            f"创建高频查询索引 {name}",
            index_statement_if_not_exists(name),
        )


async def _drop_dead_columns(connection: AsyncConnection) -> None:
    if await _column_exists(connection, "content_objects", "deleted_at_ms"):
        await _execute(
            connection,
            "删除 content_objects.deleted_at_ms 列",
            "ALTER TABLE content_objects DROP COLUMN deleted_at_ms",
        )
    if await _column_exists(connection, "share_links", "last_accessed_at_ms"):
        await _execute(
            connection,
            "删除 share_links.last_accessed_at_ms 列",
            "ALTER TABLE share_links DROP COLUMN last_accessed_at_ms",
        )


STEPS: tuple[Step, ...] = (
    Step((6, 0), "新增 schema_minor 列", _add_schema_minor_column),
    Step((6, 1), "新增删除候选与待删除用户的部分索引", _create_deletion_indexes),
    Step((7, 0), "新增打包压缩线程数设置列并钳制 zip 压缩等级", _add_pack_compression_threads_column),
    Step((8, 0), "支持多文件分享成员", _add_share_members),
    Step((8, 1), "BT 停止超时旧默认值改为两天", _update_bt_stop_timeout_default),
    Step((8, 2), "撤销旧格式分享密码的分享", _revoke_legacy_password_shares),
    Step(
        (9, 0),
        "内容键唯一性限定为 ACTIVE 对象",
        _rebuild_content_objects_active_key,
        rebuilds_referenced_table=True,
    ),
    Step((10, 0), "新增打包签名列与索引", _add_pack_signature_column),
    Step((11, 0), "新增下载偏好与应用托管跟随表", _add_follow_tables),
    Step((12, 0), "跟随来源改可空以支持上传种子", _rebuild_torrent_follows),
    Step((13, 0), "新增分享撤销原因列", _add_share_revoke_reason_column),
    Step((13, 1), "新增 RPC 密钥前缀索引", _create_rpc_secret_prefix_index),
    Step((13, 2), "新增高频查询索引", _create_query_indexes),
    Step((14, 0), "删除内容删除时间与分享访问时间死列", _drop_dead_columns),
)


def _assert_step_order(steps: tuple[Step, ...]) -> None:
    """步骤必须严格升序：升级按 `version > 当前版本` 挑选，乱序会让应执行的步骤被跳过。"""
    versions = tuple(step.version for step in steps)
    if versions != tuple(sorted(set(versions))):
        raise RuntimeError("升级步骤必须按版本严格升序排列")


_assert_step_order(STEPS)


def _version_integer(value: object, column: str) -> int:
    """版本列必须是整数：NULL 或 TEXT 在这里给出可定位的拒绝，而不是原生 TypeError。"""
    if isinstance(value, int):
        return value
    actual = "NULL" if value is None else repr(value)
    raise UpgradeRefused(
        f"schema_meta.{column} 不是整数（实际：{actual}）：请用备份恢复或手工修正后重启"
    )


async def _read_version(connection: AsyncConnection) -> tuple[int, int]:
    has_minor = await _column_exists(connection, _SCHEMA_META, _SCHEMA_MINOR_COLUMN)
    # 旧库没有 schema_minor 列：按列是否存在选一条静态语句，缺失时 minor 视为 0。
    statement = (
        "SELECT schema_version, schema_minor FROM schema_meta WHERE id = 1"
        if has_minor
        else "SELECT schema_version, 0 FROM schema_meta WHERE id = 1"
    )
    try:
        row = (await connection.exec_driver_sql(statement)).first()
    except SQLAlchemyError as error:
        raise UpgradeRefused(f"无法读取 schema 版本：{error}") from error
    if row is None:
        raise UpgradeRefused("schema_meta 缺少单行版本记录")
    return (
        _version_integer(row[0], "schema_version"),
        _version_integer(row[1], _SCHEMA_MINOR_COLUMN),
    )


async def _check_integrity(connection: AsyncConnection) -> None:
    """备份并改建之前的完整性检查：损坏的库不该被备份，也不该在它上面继续加结构。

    只在「版本低于程序版本」这条路径上执行。`PRAGMA integrity_check` 每个问题返回一行，
    严重损坏时可能是几十行，所以按行收集、逐行列出并注明总数。
    """
    rows = (await connection.exec_driver_sql("PRAGMA integrity_check")).all()
    problems = [str(row[0]) for row in rows if str(row[0]).strip().lower() != "ok"]
    if not problems:
        return
    shown = "；".join(problems[:_MAX_INTEGRITY_PROBLEMS])
    if len(problems) > _MAX_INTEGRITY_PROBLEMS:
        shown += f"（共 {len(problems)} 条，只列前 {_MAX_INTEGRITY_PROBLEMS} 条）"
    raise UpgradeRefused(f"SQLite 完整性检查未通过：{shown}")


@asynccontextmanager
async def _disposable(path: Path) -> AsyncIterator[SQLiteDatabase]:
    """一次性数据库实例，用完立即 dispose。

    升级会改连接级 PRAGMA（临时关外键、调缓存），状态只允许活在本次操作自己的实例上，
    不能经调用方的连接池泄漏给运行期请求。
    """
    database = SQLiteDatabase(path)
    try:
        yield database
    finally:
        await database.close()


def backup_path_for(
    path: Path, *, version: tuple[int, int], now: datetime | None = None
) -> Path:
    """升级前备份的文件名：带上升级前的版本，便于回滚时确认该回到哪一版。"""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    prefix = f"{path.stem}{_BACKUP_SUFFIX}-{_version_text(version)}-{stamp}"
    for index in range(_MAX_BACKUP_CANDIDATES):
        suffix = "" if index == 0 else f"-{index}"
        candidate = path.with_name(f"{prefix}{suffix}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise UpgradeRefused("备份文件名候选已用尽，请先整理数据目录")


def create_backup(
    path: Path, *, version: tuple[int, int], now: datetime | None = None
) -> Path:
    """用 SQLite 备份 API 生成独立备份；WAL 内容一并落进单文件，不覆盖已有文件。"""
    target = backup_path_for(path, version=version, now=now)
    try:
        with closing(sqlite3.connect(path)) as source:
            with closing(sqlite3.connect(target)) as destination:
                source.backup(destination)
                destination.execute("PRAGMA journal_mode = delete")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _step_refusal(label: str, operation: str, detail: str, backup: Path) -> UpgradeRefused:
    return UpgradeRefused(
        f"升级在{label} 失败：{operation}：{detail}。升级前备份：{backup}。"
        "修复后重新启动会从该步骤继续；或停止应用并用备份恢复。"
    )


async def _run_step(path: Path, step: Step, backup: Path) -> None:
    """一步独占一个一次性实例：步骤里的连接级 PRAGMA 不回调用方连接池。"""
    label = f"步骤 {_version_label(step.version)} {step.description}"
    try:
        async with _disposable(path) as database, database.connection() as connection:
            await prepare_step_connection(connection, step)
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                await step.apply(connection)
                await _execute(
                    connection,
                    "写回 schema 版本",
                    "UPDATE schema_meta SET schema_version = :major, schema_minor = :minor "
                    "WHERE id = 1",
                    {"major": step.version[0], "minor": step.version[1]},
                )
                broken = (await connection.exec_driver_sql("PRAGMA foreign_key_check")).all()
                if broken:
                    raise _StepFailure(
                        "PRAGMA foreign_key_check", f"外键校验失败（{len(broken)} 行）"
                    )
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
    except _StepFailure as failure:
        raise _step_refusal(label, failure.operation, failure.detail, backup) from failure
    except Exception as error:
        raise _step_refusal(label, "执行步骤", _original_message(error), backup) from error


async def _validate_structure(path: Path) -> None:
    """完整结构校验：在内存里重建目标库，逐表、逐索引、逐触发器比对。

    失败原因去掉启动前缀：通用前缀由 `initialize_database()` 统一加一次，避免重复。
    """
    try:
        async with _disposable(path) as database:
            await validate_database(database)
    except DomainError as error:
        raise UpgradeRefused(str(error).removeprefix(STRUCTURE_MISMATCH_PREFIX)) from error


async def upgrade_to_current(path: Path, *, now: datetime | None = None) -> UpgradeReport:
    """把数据库就地升到程序版本。不取实例锁：调用方（启动流程或 CLI）必须已经持有。

    结构校验只在本次真的执行了步骤之后做；版本相等时由调用方负责（启动走
    `initialize_database()` 末尾的校验，CLI 自己校验一次）。
    """
    if not path.is_file():
        raise UpgradeRefused(f"数据库文件不存在：{path}")
    async with _disposable(path) as database:
        try:
            async with database.connection() as connection:
                stored = await _read_version(connection)
                if stored < MINIMUM_VERSION:
                    raise UpgradeRefused(
                        f"数据库版本 {_version_label(stored)} 低于本程序支持的最低升级起点 "
                        f"{_version_label(MINIMUM_VERSION)}：请先用上一发布版本升级到 "
                        f"{_version_text(MINIMUM_VERSION)}，或用备份重建后再启动。"
                    )
                if stored > SCHEMA_CURRENT:
                    raise UpgradeRefused(
                        f"数据库版本 {_version_label(stored)} 高于程序版本 "
                        f"{_version_label(SCHEMA_CURRENT)}：请使用不低于该版本的程序，"
                        "或用升级前备份恢复。"
                    )
                if stored < SCHEMA_CURRENT:
                    # 只有真要动库时才做完整性检查：全库扫描与库大小成正比，不能挂在每次启动上。
                    await _check_integrity(connection)
        except SQLAlchemyError as error:
            # 打开连接时的 PRAGMA 与读版本都算这里：不是数据库的文件在这个阶段就暴露。
            raise UpgradeRefused(f"无法读取数据库：{error}") from error
    if stored == SCHEMA_CURRENT:
        return UpgradeReport(version=stored, backup_path=None, changed=False, steps=())
    try:
        backup = create_backup(path, version=stored, now=now)
    except (OSError, sqlite3.Error) as error:
        raise UpgradeRefused(f"备份失败，未写入数据库：{error}") from error
    pending = tuple(step for step in STEPS if step.version > stored)
    executed: list[Step] = []
    for step in pending:
        try:
            await _run_step(path, step, backup)
        except UpgradeRefused as error:
            # 已提交的步骤属于这次升级的整体状态：写进拒绝信息，CLI 与启动流程都能看到。
            raise UpgradeRefused(
                f"{error}{_committed_text(executed)}",
                committed=tuple(done.version for done in executed),
            ) from error
        executed.append(step)
    try:
        await _validate_structure(path)
    except UpgradeRefused as error:
        # 版本此时已写成当前版本，重启只会重复校验同一条差异，恢复只有两条路。
        raise UpgradeRefused(
            f"升级到 {_version_label(SCHEMA_CURRENT)} 后结构校验失败：{error}。"
            f"{_committed_text(executed)}升级前备份：{backup}。"
            "重新启动前请按上面的差异把结构改成期望定义（例如删掉定义不同的同名索引、"
            "按期望 DDL 重建），或停止应用并用备份覆盖数据库后重新启动。",
            committed=tuple(step.version for step in executed),
        ) from error
    return UpgradeReport(
        version=SCHEMA_CURRENT,
        backup_path=backup,
        changed=True,
        steps=tuple(step.description for step in pending),
    )


async def upgrade_database(path: Path, *, now: datetime | None = None) -> UpgradeReport:
    """CLI 入口：取实例锁后升级。应用还在运行时取不到锁，避免两侧同时改库。

    启动路径的结构校验由 `initialize_database()` 末尾负责，CLI 没有那一层，
    所以这里在没有执行任何步骤时自己校验一次：离线执行同样能确认结构没漂移。
    """
    if not path.is_file():
        # 先判文件再取锁：不在不存在的数据库旁边留下锁文件。
        raise UpgradeRefused(f"数据库文件不存在：{path}")
    lock = InstanceLock(path.with_name(path.name + ".lock"))
    try:
        lock.acquire()
    except DomainError as error:
        raise UpgradeRefused(f"无法取得实例锁，应用可能仍在运行：{error}") from error
    try:
        report = await upgrade_to_current(path, now=now)
        if not report.changed:
            # 锁内校验：放锁之后再查，别的实例可能已经开始改库。
            await _validate_structure(path)
        return report
    finally:
        lock.release()


def _database_path() -> Path:
    value = os.environ.get("ARIA2DECK_DATABASE_PATH")
    if value is None or not value.strip():
        raise UpgradeRefused("未指定数据库：请设置 ARIA2DECK_DATABASE_PATH")
    return Path(value).expanduser()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aria2deck.infrastructure.sqlite.upgrade",
        description=(
            f"把数据库升级到 {_version_text(SCHEMA_CURRENT)}（当前程序结构）。"
            "应用启动时会自动完成同一件事，这条命令留给离线与手工场景。\n"
            "只支持从 "
            f"{_version_text(MINIMUM_VERSION)} 起升级；升级前自动生成不覆盖旧文件的备份，"
            "任一步骤失败只回滚该步骤，已提交的前序步骤保留；"
            "修复后重新运行会从失败步骤继续。\n"
            "数据库路径取自 ARIA2DECK_DATABASE_PATH；执行前请先停止应用。"
        ),
    )
    parser.parse_args(argv)
    try:
        report = asyncio.run(upgrade_database(_database_path()))
    except (UpgradeRefused, DomainError) as error:
        # 已经提交过步骤时库不再是升级前的样子：不能再报「未执行」。
        # 已提交的步骤由拒绝信息自己带出，这里不再重复打印一份。
        partial = isinstance(error, UpgradeRefused) and bool(error.committed)
        print(f"{'升级未完成' if partial else '升级未执行'}：{error}", file=sys.stderr)
        return 1
    if report.backup_path is not None:
        print(f"升级前备份: {report.backup_path}")
        print(f"数据库已升级到 {_version_text(report.version)}。")
        for description in report.steps:
            print(f"  - {description}")
        return 0
    print(f"数据库已是 {_version_text(report.version)}，无需升级；结构校验通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
