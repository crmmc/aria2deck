"""启动自动升级：`(major, minor)` 版本、幂等步骤、备份、拒绝与差异信息。

夹具从当前代码建出的 (14,0) 库反向退回更低版本，不手写任何整库 DDL：
- (13,2)：恢复内容删除时间与分享最近访问时间两个旧列；
- (13,1)：删除 D 组九条高频查询索引；
- (13,0)：删除 RPC 密钥前缀索引；
- (12,0)：删除分享撤销原因列；
- (11,0)：把 `torrent_follows` 退回 `source_attempt_id NOT NULL` 形态；
- (10,0)：删除下载偏好与应用托管跟随两表及开放状态索引；
- (9,0)：删掉 `pack_jobs.signature` 列与它的索引；
- (8,2)：把 `content_objects` 退回表级 `UNIQUE(content_key)` 形态并删掉 ACTIVE 部分唯一索引；
- (5,0)：删两条新索引、删 `schema_minor` 与 `pack_compression_threads` 列、版本写回 5；
- (1,0)/(4,0)/(14,9)：在 (5,0) 库上只改 `schema_version`；
- (6,0)：只执行步骤 (6,0) 的 `apply` 并提交版本，模拟「写完版本就中断」；
- (6,1)：在 (6,0) 库上再执行步骤 (6,1)，模拟「停在 (6,1)」。
"""

from __future__ import annotations

import asyncio
import hashlib
import runpy
import sqlite3
import warnings
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncConnection

from aria2deck.domain.errors import DomainError
from aria2deck.domain.shares import hash_share_password
from aria2deck.infrastructure.instance_lock import InstanceLock
from aria2deck.infrastructure.sqlite import bootstrap as bootstrap_module
from aria2deck.infrastructure.sqlite import upgrade as upgrade_module
from aria2deck.infrastructure.sqlite.bootstrap import (
    STRUCTURE_MISMATCH_PREFIX,
    initialize_database,
    validate_database,
)
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.schema import (
    SCHEMA_CURRENT,
    SCHEMA_MINOR_VERSION,
    SCHEMA_VERSION,
    SHARE_DOWNLOAD_COUNT_TRIGGER,
    create_table_statement,
    index_statement,
)
from aria2deck.infrastructure.sqlite.upgrade import (
    MINIMUM_VERSION,
    STEPS,
    UpgradeRefused,
    create_backup,
    index_statement_if_not_exists,
    upgrade_database,
    upgrade_to_current,
)

FIXED_TIME = datetime(2026, 12, 6, 2, 30, tzinfo=UTC)
TOMBSTONED_INDEX = "ix_content_objects_tombstoned"
USERS_INDEX = "ix_users_pending_delete"
ACTIVE_KEY_INDEX = "uq_content_objects_active_key"
SIGNATURE_INDEX = "ix_pack_jobs_signature"
RPC_PREFIX_INDEX = "ix_users_rpc_secret_prefix"
QUERY_INDEXES = (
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
SIGNATURE_COLUMN = "signature"
CONTENT_OBJECTS_INDEXES = sorted(
    [ACTIVE_KEY_INDEX, "ix_content_objects_pending_delete", TOMBSTONED_INDEX, "sqlite_autoindex_content_objects_1"]
)
NEW_INDEXES = sorted([TOMBSTONED_INDEX, USERS_INDEX])
THREADS_COLUMN = "pack_compression_threads"
STEP_IDS = [f"{step.version[0]}.{step.version[1]}" for step in STEPS]


def normalized(value: object) -> str:
    return " ".join(str(value).strip().rstrip(";").split())


@contextmanager
def record_statements(statements: list[str]) -> Iterator[None]:
    """记录本进程所有引擎下发的语句，含升级用的一次性实例。

    监听挂在 `Engine` 类上而不是某个实例上：升级的读版本、完整性检查、每一步与校验
    各自新建一次性实例，只监听调用方实例会漏掉它们。同步上下文管理器，异步用例里也能用。
    """

    def record(_conn: object, _cursor: object, statement: str, *args: object) -> None:
        statements.append(" ".join(statement.split()).lower())

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def query(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def execute(path: Path, *statements: str, parameters: tuple[object, ...] = ()) -> None:
    """autocommit 连接：DDL 逐条立即生效，最后 checkpoint 保证读得到。"""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in statements:
            connection.execute(statement, parameters)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.stem}-pre-upgrade-*{path.suffix}"))


def new_index_names(path: Path) -> list[str]:
    return [
        str(name)
        for (name,) in query(
            path,
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?) ORDER BY name",
            (TOMBSTONED_INDEX, USERS_INDEX),
        )
    ]


def index_count(path: Path, table: str, name: str) -> int:
    return len(query(path, "SELECT 1 FROM pragma_index_list(?) WHERE name = ?", (table, name)))


def column_names(path: Path, table: str) -> list[str]:
    names = query(path, "SELECT name FROM pragma_table_info(?) ORDER BY cid", (table,))
    return [str(name) for (name,) in names]


def version_of(path: Path) -> tuple[int, int]:
    """按产品语义读版本：`schema_minor` 列不存在时视为 0。"""
    major = int(str(query(path, "SELECT schema_version FROM schema_meta WHERE id = 1")[0][0]))
    has_minor = "schema_minor" in column_names(path, "schema_meta")
    if not has_minor:
        return major, 0
    minor = int(str(query(path, "SELECT schema_minor FROM schema_meta WHERE id = 1")[0][0]))
    return major, minor


def step_at(version: tuple[int, int]) -> upgrade_module.Step:
    return next(step for step in STEPS if step.version == version)


def follow_source_notnull(path: Path) -> int:
    """`torrent_follows.source_attempt_id` 的 notnull 标志：1 为 NOT NULL，0 为可空。"""
    rows = query(
        path,
        "SELECT \"notnull\" FROM pragma_table_info('torrent_follows') WHERE name = 'source_attempt_id'",
    )
    return int(str(rows[0][0]))


def schema_meta_ddl(path: Path) -> str:
    rows = query(path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'")
    return str(rows[0][0])


def app_settings_ddl(path: Path) -> str:
    rows = query(
        path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'app_settings'"
    )
    return str(rows[0][0])


async def make_current(path: Path) -> Path:
    """用当前代码建库；下面所有旧版本都由它退回。"""
    database = SQLiteDatabase(path)
    try:
        await initialize_database(database)
    finally:
        await database.close()
    return path


async def make_schema_10(path: Path) -> Path:
    """退回 (10,0) 形态：没有下载偏好与应用托管跟随表。"""
    await make_schema_11(path)
    execute(
        path,
        "DROP TABLE torrent_follows",
        "DROP TABLE download_preferences",
        "UPDATE schema_meta SET schema_version = 10, schema_minor = 0",
    )
    return path


async def make_schema_13_2(path: Path) -> Path:
    """构造 (13,2) 形态；当前结构已删除两个死列时，在夹具中恢复旧定义。"""
    await make_current(path)
    share_ddl = create_table_statement("share_links")
    if "last_accessed_at_ms" not in share_ddl:
        share_ddl = share_ddl.replace(
            "revoke_reason TEXT,",
            "last_accessed_at_ms INTEGER,\n\trevoke_reason TEXT,",
        )
    execute(
        path,
        "DROP TABLE share_members",
        "DROP TABLE share_links",
        share_ddl,
        create_table_statement("share_members"),
        index_statement("ix_share_links_active_file"),
        index_statement("ix_share_members_user_file"),
        index_statement("ix_share_links_owner_id"),
        SHARE_DOWNLOAD_COUNT_TRIGGER,
        "UPDATE schema_meta SET schema_version = 13, schema_minor = 2",
    )
    if "deleted_at_ms" not in column_names(path, "content_objects"):
        execute(path, "ALTER TABLE content_objects ADD COLUMN deleted_at_ms INTEGER")
    return path


async def make_schema_13_1(path: Path) -> Path:
    """退回 (13,1) 形态：保留 RPC 前缀索引，没有 D 组高频查询索引。"""
    await make_schema_13_2(path)
    execute(
        path,
        *(f"DROP INDEX IF EXISTS {name}" for name in QUERY_INDEXES),
        "UPDATE schema_meta SET schema_version = 13, schema_minor = 1",
    )
    return path


async def make_schema_13(path: Path) -> Path:
    """退回 (13,0) 形态：保留撤销原因列，没有 RPC 密钥前缀索引。"""
    await make_schema_13_1(path)
    execute(
        path,
        f"DROP INDEX IF EXISTS {RPC_PREFIX_INDEX}",
        "UPDATE schema_meta SET schema_version = 13, schema_minor = 0",
    )
    return path


async def make_schema_12(path: Path) -> Path:
    """退回 (12,0) 形态：`share_links` 没有 `revoke_reason` 列。"""
    await make_schema_13(path)
    execute(
        path,
        "ALTER TABLE share_links DROP COLUMN revoke_reason",
        "UPDATE schema_meta SET schema_version = 12, schema_minor = 0",
    )
    return path


async def make_schema_11(path: Path) -> Path:
    """退回 (11,0) 形态：`torrent_follows.source_attempt_id` 仍是 NOT NULL。

    重建手法与 (12,0) 步骤相同：没有其他表引用 `torrent_follows`，直接改名、按旧 DDL 重建、拷行。
    """
    await make_schema_12(path)
    old_ddl = create_table_statement("torrent_follows").replace(
        "source_attempt_id INTEGER, ", "source_attempt_id INTEGER NOT NULL, "
    )
    execute(
        path,
        "ALTER TABLE torrent_follows RENAME TO torrent_follows_v11",
        old_ddl,
        "INSERT INTO torrent_follows SELECT * FROM torrent_follows_v11",
        "DROP TABLE torrent_follows_v11",
        index_statement("ix_torrent_follows_open"),
        "UPDATE schema_meta SET schema_version = 11, schema_minor = 0",
    )
    return path


async def make_schema_9(path: Path) -> Path:
    """退回 (9,0) 形态：`pack_jobs` 没有 `signature` 列与签名索引。"""
    await make_schema_10(path)
    execute(
        path,
        f"DROP INDEX IF EXISTS {SIGNATURE_INDEX}",
        f"ALTER TABLE pack_jobs DROP COLUMN {SIGNATURE_COLUMN}",
        "UPDATE schema_meta SET schema_version = 9, schema_minor = 0",
    )
    return path


async def make_schema_8(path: Path) -> Path:
    """退回 (8,2) 形态：`content_objects` 带表级 UNIQUE(content_key)，没有 ACTIVE 部分唯一索引。

    重建手法与 (9,0) 步骤相同：legacy_alter_table=ON 让 RENAME 不改写引用方外键，
    foreign_keys=OFF 让 DROP 不做隐式外键检查，两条缺一不可。
    """
    await make_schema_9(path)
    old_ddl = create_table_statement("content_objects")
    if "deleted_at_ms" not in old_ddl:
        old_ddl = old_ddl.replace(
            "updated_at_ms BIGINT NOT NULL,",
            "updated_at_ms BIGINT NOT NULL,\n\tdeleted_at_ms INTEGER,",
        )
    old_ddl = old_ddl.replace(
        "CONSTRAINT uq_content_objects_path UNIQUE (storage_path), ",
        "CONSTRAINT uq_content_objects_key UNIQUE (content_key), "
        "CONSTRAINT uq_content_objects_path UNIQUE (storage_path), ",
    )
    execute(
        path,
        "PRAGMA foreign_keys = OFF",
        "PRAGMA legacy_alter_table = ON",
        f"DROP INDEX {ACTIVE_KEY_INDEX}",
        "ALTER TABLE content_objects RENAME TO content_objects_v9",
        old_ddl,
        "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
        "deletion_state, delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
        "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms, deleted_at_ms) "
        "SELECT id, content_key, kind, digest, size, storage_path, deletion_state, "
        "delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
        "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms, deleted_at_ms "
        "FROM content_objects_v9",
        "DROP TABLE content_objects_v9",
        index_statement("ix_content_objects_pending_delete"),
        index_statement(TOMBSTONED_INDEX),
        "UPDATE schema_meta SET schema_version = 8, schema_minor = 2",
    )
    return path


async def make_schema_7(path: Path) -> Path:
    old_ddl = create_table_statement("share_links")
    if "last_accessed_at_ms" not in old_ddl:
        old_ddl = old_ddl.replace(
            "revoke_reason TEXT,",
            "last_accessed_at_ms INTEGER,\n\trevoke_reason TEXT,",
        )
    old_ddl = (
        old_ddl.replace("content_key TEXT,", "content_key TEXT NOT NULL,")
        .replace("'file', 'directory', 'group'", "'file', 'directory'")
    )
    old_ddl = "\n".join(
        line
        for line in old_ddl.splitlines()
        if "ck_share_group_fields" not in line and "revoke_reason" not in line
    )
    execute(
        path,
        "DROP TABLE share_members",
        "DROP TABLE share_links",
        old_ddl,
        index_statement("ix_share_links_active_file"),
        SHARE_DOWNLOAD_COUNT_TRIGGER,
        "UPDATE schema_meta SET schema_version = 7, schema_minor = 0",
    )
    return path


async def make_version(path: Path, version: tuple[int, int]) -> Path:
    """把库退回指定版本：结构退到 (5,0) 形态，再把版本写成目标值。

    minor 非 0 的版本（如 (9,9)）保留 `schema_minor` 列再写入，这样读取方看到的就是
    真实的两列版本，而不是被列缺失压成 0 的假值。
    """
    await make_current(path)
    await make_schema_8(path)
    await make_schema_7(path)
    # 版本号来自参数化用例，走绑定参数。
    execute(path, "UPDATE schema_meta SET schema_version = ?, schema_minor = ?", parameters=version)
    statements = [
        f"DROP INDEX IF EXISTS {TOMBSTONED_INDEX}",
        f"DROP INDEX IF EXISTS {USERS_INDEX}",
        # 新列只属于 (7,0)：退回更低版本时必须一起删掉，否则夹具不是真实的旧结构。
        f"ALTER TABLE app_settings DROP COLUMN {THREADS_COLUMN}",
    ]
    if version[1] == 0:
        # 没有 minor 列的旧库按产品语义读回 minor 0，所以删列即可，不必再写 minor。
        statements.append("ALTER TABLE schema_meta DROP COLUMN schema_minor")
    execute(path, *statements)
    return path


async def _apply_step_and_write_version(path: Path, step: upgrade_module.Step) -> Path:
    """在一次性实例上执行一个步骤并提交版本，模拟「该步骤已提交、进程随即中断」。"""
    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            await upgrade_module.prepare_step_connection(connection, step)
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            await step.apply(connection)
            await connection.exec_driver_sql(
                "UPDATE schema_meta SET schema_version = :major, schema_minor = :minor WHERE id = 1",
                {"major": step.version[0], "minor": step.version[1]},
            )
            await connection.commit()
    finally:
        await database.close()
    return path


async def make_interrupted_after_first_step(path: Path) -> Path:
    """模拟「步骤 (6,0) 已提交、进程随即中断」：库停在 (6,0)，两条索引都不存在。"""
    await make_version(path, (5, 0))
    return await _apply_step_and_write_version(path, STEPS[0])


async def make_interrupted_after_second_step(path: Path) -> Path:
    """模拟「停在 (6,1)」：(6,0)、(6,1) 已提交，只剩 (7,0) 要执行。"""
    await make_interrupted_after_first_step(path)
    return await _apply_step_and_write_version(path, STEPS[1])


@pytest.fixture
async def schema_5(tmp_path: Path) -> AsyncIterator[Path]:
    yield await make_version(tmp_path / "v2.db", (5, 0))


# ---------- 版本表示与步骤表 ----------


def test_program_version_is_a_tuple_and_steps_ascend_strictly() -> None:
    assert SCHEMA_CURRENT == (SCHEMA_VERSION, SCHEMA_MINOR_VERSION) == (14, 0)
    assert MINIMUM_VERSION == (5, 0)
    assert [step.version for step in STEPS] == [
        (6, 0), (6, 1), (7, 0), (8, 0), (8, 1), (8, 2), (9, 0), (10, 0),
        (11, 0), (12, 0), (13, 0), (13, 1), (13, 2), (14, 0),
    ]
    assert [step.description for step in STEPS] == [
        "新增 schema_minor 列",
        "新增删除候选与待删除用户的部分索引",
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    ]
    assert [step.rebuilds_referenced_table for step in STEPS] == [
        False, False, False, False, False, False, True,
        False, False, False, False, False, False, False,
    ]


async def test_follow_tables_upgrade_from_10(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    await make_schema_10(path)

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.version == (14, 0)
    assert version_of(path) == (14, 0)
    assert query(
        path,
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('download_preferences', 'torrent_follows') ORDER BY name",
    ) == [("download_preferences",), ("torrent_follows",)]


async def test_follow_tables_upgrade_step_is_idempotent(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")

    await _apply_step_and_write_version(path, step_at((11, 0)))
    await _apply_step_and_write_version(path, step_at((11, 0)))

    assert query(path, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'ix_torrent_follows_open'") == [(1,)]


async def test_follow_tables_fresh_and_upgraded_ddl_match(tmp_path: Path) -> None:
    fresh = await make_current(tmp_path / "fresh.db")
    upgraded = await make_current(tmp_path / "upgraded.db")
    await make_schema_10(upgraded)
    await upgrade_to_current(upgraded, now=FIXED_TIME)

    for table in ("download_preferences", "torrent_follows"):
        expected = normalized(create_table_statement(table))
        assert normalized(query(fresh, "SELECT sql FROM sqlite_master WHERE name = ?", (table,))[0][0]) == expected
        assert normalized(query(upgraded, "SELECT sql FROM sqlite_master WHERE name = ?", (table,))[0][0]) == expected


async def test_follow_tables_bt_task_foreign_key_sets_null(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")

    rows = query(path, "SELECT `from`, on_delete FROM pragma_foreign_key_list('torrent_follows')")

    assert ("bt_task_id", "SET NULL") in rows


@pytest.mark.parametrize(
    "versions",
    [
        ((7, 0), (6, 1)),
        ((6, 1), (6, 0)),
        ((6, 0), (6, 0)),
        ((6, 0), (6, 2), (6, 2)),
    ],
)
def test_step_order_guard_rejects_duplicate_or_descending_versions(
    versions: tuple[tuple[int, int], ...],
) -> None:
    steps = tuple(upgrade_module.Step(version, "d", STEPS[0].apply) for version in versions)
    with pytest.raises(RuntimeError, match="严格升序"):
        upgrade_module._assert_step_order(steps)


def test_index_statement_if_not_exists_only_changes_the_prefix() -> None:
    for name in NEW_INDEXES:
        statement = index_statement_if_not_exists(name)
        assert statement == index_statement(name).replace(
            "CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1
        )
        assert statement.startswith("CREATE INDEX IF NOT EXISTS ")


async def test_fresh_database_writes_both_version_columns(database: SQLiteDatabase) -> None:
    async with database.connection() as connection:
        row = (
            await connection.exec_driver_sql(
                "SELECT schema_version, schema_minor FROM schema_meta WHERE id = 1"
            )
        ).first()
        ddl = (
            await connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
            )
        ).scalar_one()
    assert (row[0], row[1]) == SCHEMA_CURRENT
    # 新库与升级结果必须写出同一段建表语句，否则最终结构校验会拒绝其中一方。
    assert normalized(ddl) == normalized(create_table_statement("schema_meta"))


async def test_schema_five_fixture_really_lacks_the_minor_column(schema_5: Path) -> None:
    """夹具必须真的是 (5,0) 形态：否则升级测试会在错误的起点上自证。"""
    assert version_of(schema_5) == (5, 0)
    assert "schema_minor" not in column_names(schema_5, "schema_meta")
    assert new_index_names(schema_5) == []
    assert "schema_minor" not in schema_meta_ddl(schema_5)


# ---------- AC1：(5,0) → (7,0) ----------


async def test_schema_5_upgrades_to_current_with_backup(schema_5: Path) -> None:
    report = await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_CURRENT
    assert report.backup_path is not None and report.backup_path.is_file()
    assert report.steps == (
        "新增 schema_minor 列",
        "新增删除候选与待删除用户的部分索引",
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    # 新列追加在表尾：升级库与全新库的 app_settings 建表语句必须逐字相等。
    assert normalized(app_settings_ddl(schema_5)) == normalized(
        create_table_statement("app_settings")
    )
    assert column_names(schema_5, "app_settings")[-1] == THREADS_COLUMN
    assert version_of(schema_5) == SCHEMA_CURRENT
    assert new_index_names(schema_5) == NEW_INDEXES
    assert query(schema_5, "PRAGMA foreign_key_check") == []
    assert query(schema_5, "PRAGMA integrity_check") == [("ok",)]
    # 升级结果与全新库的建表语句逐字相等。
    assert normalized(schema_meta_ddl(schema_5)) == normalized(
        create_table_statement("schema_meta")
    )

    database = SQLiteDatabase(schema_5)
    try:
        await validate_database(database)
    finally:
        await database.close()


async def test_new_indexes_are_partial_and_match_their_predicates(schema_5: Path) -> None:
    await upgrade_to_current(schema_5, now=FIXED_TIME)

    tombstone_row = query(
        schema_5, "SELECT sql FROM sqlite_master WHERE name = ?", (TOMBSTONED_INDEX,)
    )
    users_row = query(schema_5, "SELECT sql FROM sqlite_master WHERE name = ?", (USERS_INDEX,))
    assert "WHERE deletion_state = 'tombstoned'" in str(tombstone_row[0][0])
    assert "ON content_objects (id)" in str(tombstone_row[0][0])
    assert "WHERE pending_delete IS 1" in str(users_row[0][0])


async def test_backup_holds_the_pre_upgrade_version_and_objects(schema_5: Path) -> None:
    report = await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert report.backup_path is not None
    assert report.backup_path.name == "v2-pre-upgrade-5.0-20261206T023000Z.db"
    assert backups(schema_5) == [report.backup_path]
    assert query(report.backup_path, "SELECT schema_version FROM schema_meta") == [(5,)]
    assert "schema_minor" not in schema_meta_ddl(report.backup_path)
    assert new_index_names(report.backup_path) == []


async def test_backup_filenames_never_overwrite_each_other(schema_5: Path) -> None:
    first = create_backup(schema_5, version=(5, 0), now=FIXED_TIME)
    second = create_backup(schema_5, version=(5, 0), now=FIXED_TIME)

    assert first != second
    assert second.name.endswith("-1.db")
    assert first.is_file() and second.is_file()


async def test_second_attempt_creates_no_backup_and_runs_no_step(schema_5: Path) -> None:
    first = await upgrade_to_current(schema_5, now=FIXED_TIME)
    second = await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert first.changed is True
    assert second.changed is False
    assert second.backup_path is None
    assert second.steps == ()
    assert second.version == SCHEMA_CURRENT
    assert len(backups(schema_5)) == 1
    assert version_of(schema_5) == SCHEMA_CURRENT


async def test_startup_upgrades_the_database_on_initialize(schema_5: Path) -> None:
    """`initialize_database()` 自己完成升级，调用方不需要预先跑 CLI。"""
    database = SQLiteDatabase(schema_5)
    try:
        await initialize_database(database)
    finally:
        await database.close()

    assert version_of(schema_5) == SCHEMA_CURRENT
    assert new_index_names(schema_5) == NEW_INDEXES
    assert len(backups(schema_5)) == 1


async def test_restarting_twice_keeps_a_single_backup(schema_5: Path) -> None:
    for _ in range(2):
        database = SQLiteDatabase(schema_5)
        try:
            await initialize_database(database)
        finally:
            await database.close()

    assert len(backups(schema_5)) == 1
    assert version_of(schema_5) == SCHEMA_CURRENT


# ---------- AC2：步骤 SQL 单独重复执行无副作用 ----------


@pytest.mark.parametrize("step", STEPS, ids=STEP_IDS)
async def test_each_step_is_idempotent_when_reapplied(
    schema_5: Path, step: upgrade_module.Step
) -> None:
    """同一步在同一份库上跑两次：结果与跑一次完全相同，不报「已存在」。"""
    database = SQLiteDatabase(schema_5)
    try:
        for _ in range(2):
            async with database.connection() as connection:
                await upgrade_module.prepare_step_connection(connection, step)
                await connection.exec_driver_sql("BEGIN IMMEDIATE")
                await step.apply(connection)
                await connection.commit()
    finally:
        await database.close()

    if step.version == (6, 0):
        assert column_names(schema_5, "schema_meta").count("schema_minor") == 1
    if step.version == (7, 0):
        assert column_names(schema_5, "app_settings").count(THREADS_COLUMN) == 1
    # (6,1) 新建两条索引；(9,0) 重建 content_objects 时顺带重建它的墓碑索引。
    expected = NEW_INDEXES if step.version == (6, 1) else ([TOMBSTONED_INDEX] if step.version == (9, 0) else [])
    assert new_index_names(schema_5) == expected


async def test_index_creation_twice_leaves_exactly_two_indexes(schema_5: Path) -> None:
    execute(
        schema_5,
        index_statement_if_not_exists(TOMBSTONED_INDEX),
        index_statement_if_not_exists(USERS_INDEX),
    )
    execute(
        schema_5,
        index_statement_if_not_exists(TOMBSTONED_INDEX),
        index_statement_if_not_exists(USERS_INDEX),
    )

    assert new_index_names(schema_5) == NEW_INDEXES
    assert index_count(schema_5, "content_objects", TOMBSTONED_INDEX) == 1
    assert index_count(schema_5, "users", USERS_INDEX) == 1


# ---------- AC3：中断后恢复只执行剩余步骤 ----------


async def test_interrupted_after_first_step_runs_every_remaining_step(tmp_path: Path) -> None:
    """停在 (6,0)：恢复后必须把 (6,1) 与 (7,0) 都执行完。"""
    path = await make_interrupted_after_first_step(tmp_path / "v2.db")
    assert version_of(path) == (6, 0)
    assert new_index_names(path) == []
    assert THREADS_COLUMN not in column_names(path, "app_settings")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增删除候选与待删除用户的部分索引",
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    assert new_index_names(path) == NEW_INDEXES
    assert column_names(path, "schema_meta").count("schema_minor") == 1
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()


@pytest.mark.parametrize(
    "pack_format,stored_level,expected_level",
    [
        # 合法现值仍不迁移：zip 的 0 到 9 与 tar.zst 的 10 到 22 原样保留。
        ("zip", 6, 6),
        ("zip", 9, 9),
        ("tar.zst", 15, 15),
        ("tar.zst", 22, 22),
        # 旧契约允许落库、新领域校验会拒绝启动的组合，升级时钳到 zlib 上限。
        ("zip", 15, 9),
        ("zip", 22, 9),
    ],
)
async def test_upgrade_keeps_legal_levels_and_clamps_only_zip_over_the_deflate_limit(
    tmp_path: Path, pack_format: str, stored_level: int, expected_level: int
) -> None:
    """既有库的合法等级不改；(zip, 10..22) 钳到 9；新列回填 0（全核）。"""
    # (6,1) 形态本来就没有新列，升级必须真的执行 (7,0)：钳制语句写在 ADD COLUMN 的守卫之外，
    # 列已存在的库也会被修正，但这里要连同 ALTER 一起验证。
    path = await make_interrupted_after_second_step(tmp_path / "v2.db")
    execute(
        path,
        "UPDATE app_settings SET pack_format = ?, pack_compression_level = ?",
        parameters=(pack_format, stored_level),
    )
    assert version_of(path) == (6, 1)

    await upgrade_to_current(path, now=FIXED_TIME)
    again = await upgrade_to_current(path, now=FIXED_TIME)

    assert again.changed is False, "重跑升级流程不得再改动任何值"
    assert query(path, "SELECT pack_format, pack_compression_level FROM app_settings") == [
        (pack_format, expected_level)
    ]
    assert query(path, "SELECT pack_compression_threads FROM app_settings") == [(0,)]
    assert version_of(path) == SCHEMA_CURRENT


async def test_zip_level_clamp_is_idempotent_when_the_step_is_replayed(tmp_path: Path) -> None:
    """数据修正幂等：同一步重放两次，等级与线程数都不再变化。"""
    path = await make_interrupted_after_second_step(tmp_path / "v2.db")
    execute(
        path,
        "UPDATE app_settings SET pack_format = ?, pack_compression_level = ?",
        parameters=("zip", 20),
    )
    database = SQLiteDatabase(path)
    try:
        for _ in range(2):
            async with database.connection() as connection:
                await connection.exec_driver_sql("BEGIN IMMEDIATE")
                await STEPS[2].apply(connection)
                await connection.commit()
    finally:
        await database.close()

    assert query(path, "SELECT pack_compression_level FROM app_settings") == [(9,)]
    assert query(path, "SELECT pack_compression_threads FROM app_settings") == [(0,)]


async def test_interrupted_after_second_step_only_runs_the_last_one(tmp_path: Path) -> None:
    """停在 (6,1)：恢复后只执行 (7,0)，新列追加在 app_settings 表尾。"""
    path = await make_interrupted_after_second_step(tmp_path / "v2.db")
    assert version_of(path) == (6, 1)
    assert new_index_names(path) == NEW_INDEXES
    assert THREADS_COLUMN not in column_names(path, "app_settings")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    assert column_names(path, "app_settings")[-1] == THREADS_COLUMN
    assert normalized(app_settings_ddl(path)) == normalized(
        create_table_statement("app_settings")
    )
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()


# ---------- AC4：版本拒绝 ----------


@pytest.mark.parametrize("stored", [(1, 0), (4, 0)])
async def test_libraries_below_the_minimum_are_refused(
    tmp_path: Path, stored: tuple[int, int]
) -> None:
    path = await make_version(tmp_path / "v2.db", stored)
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    message = str(caught.value)
    assert f"({stored[0]},{stored[1]})" in message
    assert "(5,0)" in message
    assert "上一发布版本" in message
    assert "备份重建" in message
    assert path.read_bytes() == before
    assert backups(path) == []


async def test_library_above_the_program_version_is_refused(tmp_path: Path) -> None:
    path = await make_version(tmp_path / "v2.db", (14, 9))
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    message = str(caught.value)
    assert "(14,9)" in message
    assert "(14,0)" in message
    assert "备份恢复" in message
    assert path.read_bytes() == before
    assert backups(path) == []


@pytest.mark.parametrize("stored", [(1, 0), (4, 0)])
def test_startup_refuses_old_libraries_with_actionable_text(
    tmp_path: Path, stored: tuple[int, int]
) -> None:
    """启动路径包装成 SCHEMA_MISMATCH，文本仍带最低起点与处理办法。"""
    path = asyncio.run(make_version(tmp_path / "v2.db", stored))
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            asyncio.run(initialize_database(database))
    finally:
        asyncio.run(database.close())

    message = str(caught.value)
    assert "数据库结构与当前 V2 定义不一致" in message
    assert "(5,0)" in message
    assert "上一发布版本" in message


def test_startup_refuses_a_library_newer_than_the_program(tmp_path: Path) -> None:
    path = asyncio.run(make_version(tmp_path / "v2.db", (14, 9)))
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            asyncio.run(initialize_database(database))
    finally:
        asyncio.run(database.close())

    message = str(caught.value)
    assert "数据库结构与当前 V2 定义不一致" in message
    assert "(14,9)" in message
    assert "(14,0)" in message


async def test_schema_meta_without_the_single_row_is_refused(tmp_path: Path) -> None:
    """单行记录是结构前提：升级路径在读版本时就要拒绝，不能带着未知版本往下走。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "DELETE FROM schema_meta")

    with pytest.raises(UpgradeRefused, match="缺少单行版本记录"):
        await upgrade_to_current(path)


async def test_validation_reports_a_missing_version_row_explicitly(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    execute(path, "DELETE FROM schema_meta")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await validate_database(database)
    finally:
        await database.close()

    assert "schema_meta 必须恰好一行" in str(caught.value)


async def test_stale_version_with_the_current_structure_runs_the_missing_steps(
    tmp_path: Path,
) -> None:
    """结构已是最新、版本号落后时按版本补步骤：幂等步骤不破坏已有结构。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "UPDATE schema_meta SET schema_version = 6, schema_minor = 0")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增删除候选与待删除用户的部分索引",
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    assert column_names(path, "app_settings").count(THREADS_COLUMN) == 1


async def test_validation_names_a_version_drift_when_called_directly(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    # 程序已是 (14,0)：把 major 退回 8 才能制造版本漂移（结构不动）。
    execute(path, "UPDATE schema_meta SET schema_version = 8, schema_minor = 0")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await validate_database(database)
    finally:
        await database.close()

    message = str(caught.value)
    assert "schema 版本为 (8,0)" in message
    assert "期望 (14,0)" in message


async def test_backup_failure_is_reported_without_touching_the_database(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_backup(*_args: object, **_kwargs: object) -> Path:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(upgrade_module, "create_backup", failing_backup)
    before = schema_5.read_bytes()

    with pytest.raises(UpgradeRefused, match="备份失败") as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert "disk I/O error" in str(caught.value)
    assert schema_5.read_bytes() == before
    assert backups(schema_5) == []
    assert version_of(schema_5) == (5, 0)


async def test_half_written_backup_is_removed(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """备份写到一半失败：半成品文件必须删掉，不能留下一个看似可用的备份。"""

    class _BrokenDestination(sqlite3.Connection):
        """真实连接，但结尾那条 PRAGMA 失败：模拟备份写到一半磁盘出问题。"""

        def execute(self, statement: str, *args: object) -> sqlite3.Cursor:
            if "journal_mode" in statement:
                raise sqlite3.OperationalError("disk full")
            return super().execute(statement, *args)  # type: ignore[arg-type]

    real_connect = sqlite3.connect

    def fake_connect(target: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if str(target).endswith("pre-upgrade-5.0-20261206T023000Z.db"):
            return real_connect(target, *args, factory=_BrokenDestination, **kwargs)  # type: ignore[arg-type]
        return real_connect(target, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(upgrade_module.sqlite3, "connect", fake_connect)

    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        create_backup(schema_5, version=(5, 0), now=FIXED_TIME)

    assert backups(schema_5) == []


async def test_backup_name_candidates_running_out_is_refused(schema_5: Path) -> None:
    for index in range(100):
        suffix = "" if index == 0 else f"-{index}"
        (schema_5.parent / f"v2-pre-upgrade-5.0-20261206T023000Z{suffix}.db").touch()

    with pytest.raises(UpgradeRefused, match="候选已用尽"):
        await upgrade_to_current(schema_5, now=FIXED_TIME)


async def test_step_sql_error_keeps_the_sqlite_message(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """步骤里的 SQL 失败要带出 SQLite 原话，而不是 SQLAlchemy 的包装说明。"""
    original = upgrade_module.index_statement_if_not_exists

    def broken_sql(name: str) -> str:
        if name == USERS_INDEX:
            return "CREATE INDEX IF NOT EXISTS ix_users_pending_delete ON users (nonexistent)"
        return original(name)

    monkeypatch.setattr(upgrade_module, "index_statement_if_not_exists", broken_sql)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert "创建部分索引 ix_users_pending_delete" in message
    assert "no such column: nonexistent" in message
    assert "(sqlite3.OperationalError)" not in message


async def test_a_corrupt_file_is_refused_before_any_backup(tmp_path: Path) -> None:
    """不是 SQLite 数据库的文件：读取阶段就拒绝，不留备份、不动文件。"""
    path = tmp_path / "v2.db"
    path.write_bytes(b"not a SQLite database")
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    assert "无法读取数据库" in str(caught.value)
    assert path.read_bytes() == before
    assert backups(path) == []


def _integrity_stub(monkeypatch: pytest.MonkeyPatch, problems: tuple[str, ...]) -> None:
    """让 `PRAGMA integrity_check` 返回给定行，其余语句仍走真实连接。

    真实页损坏无法稳定构造：`PRAGMA integrity_check` 能否检出取决于损坏落在哪一页，
    实测多数字节篡改仍报 ok，损坏严重到必然报错时又连打开都失败。所以这里只替换这一条
    语句的返回，升级的其他动作（备份、步骤、校验）保持真实执行。
    """

    class _StubResult:
        """按 `Result` 的真实语义返回：`scalar_one` 在多行时必须抛 `MultipleResultsFound`。"""

        def all(self) -> list[tuple[str]]:
            return [(problem,) for problem in problems]

        def scalar_one(self) -> str:
            if len(problems) != 1:
                raise MultipleResultsFound()
            return problems[0]

    class _StubConnection:
        def __init__(self, inner: AsyncConnection) -> None:
            self._inner = inner

        async def exec_driver_sql(self, statement: str, parameters: object = None) -> object:
            if statement == "PRAGMA integrity_check":
                return _StubResult()
            return await self._inner.exec_driver_sql(statement, parameters)

        async def execute(self, statement: object, parameters: object = None) -> object:
            return await self._inner.execute(statement, parameters)

    real_disposable = upgrade_module._disposable

    @asynccontextmanager
    async def stub_disposable(target: Path) -> AsyncIterator[object]:
        async with real_disposable(target) as database:
            yield _StubDatabase(database)

    class _StubDatabase:
        def __init__(self, inner: SQLiteDatabase) -> None:
            self.path = inner.path
            self._inner = inner

        @asynccontextmanager
        async def connection(self) -> AsyncIterator[_StubConnection]:
            async with self._inner.connection() as connection:
                yield _StubConnection(connection)

        async def close(self) -> None:
            await self._inner.close()

    monkeypatch.setattr(upgrade_module, "_disposable", stub_disposable)


@pytest.mark.parametrize(
    "problems, expected",
    [
        (("*** in database main ***\nPage 12 is never used",), "Page 12 is never used"),
        (
            tuple(f"*** in database main ***\nfault {index}" for index in range(12)),
            "共 12 条，只列前 10 条",
        ),
    ],
)
async def test_integrity_check_problems_are_listed_line_by_line(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch, problems: tuple[str, ...], expected: str
) -> None:
    """每条问题单独一行：不能只读第一行，也不能因为多行结果直接失败成读取错误。"""
    _integrity_stub(monkeypatch, problems)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert "完整性检查未通过" in message
    assert expected in message
    # 完整性检查不过时不备份、不动库。
    assert backups(schema_5) == []
    assert version_of(schema_5) == (5, 0)


async def test_integrity_check_runs_once_and_before_the_backup(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整性检查早于备份：损坏的库连备份都不该留下。"""
    statements: list[str] = []
    position_at_backup = -1
    original_backup = upgrade_module.create_backup

    def recording_backup(*args: object, **kwargs: object) -> Path:
        nonlocal position_at_backup
        position_at_backup = len(statements)
        return original_backup(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(upgrade_module, "create_backup", recording_backup)
    with record_statements(statements):
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert statements.count("pragma integrity_check") == 1
    # 备份用的是 sqlite3 直连，不进 SQLAlchemy 语句流；用当时已记录的语句数定位它。
    assert 0 <= position_at_backup < len(statements)
    assert statements.index("pragma integrity_check") < position_at_backup


async def test_integrity_check_is_skipped_when_the_version_already_matches(
    tmp_path: Path,
) -> None:
    """版本相等时只读版本：完整性检查是全库扫描，不能挂在每次启动上。"""
    path = await make_current(tmp_path / "v2.db")
    statements: list[str] = []

    with record_statements(statements):
        report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is False
    assert not any("integrity_check" in statement for statement in statements)
    assert backups(path) == []


@pytest.mark.parametrize("stored", [(4, 0), (1, 0), (14, 9)])
async def test_integrity_check_is_skipped_when_the_version_is_refused(
    tmp_path: Path, stored: tuple[int, int]
) -> None:
    """版本被拒时也不做完整性检查：拒绝原因已经明确，扫描没有意义。"""
    path = await make_version(tmp_path / "v2.db", stored)
    statements: list[str] = []

    with pytest.raises(UpgradeRefused), record_statements(statements):
        await upgrade_to_current(path, now=FIXED_TIME)

    assert not any("integrity_check" in statement for statement in statements)


async def test_step_error_without_a_sqlite_origin_is_still_reported(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """异常没有 `orig` 包装时取异常本身：错误文本不能变成空字符串。"""
    original = upgrade_module.index_statement

    def failing(name: str) -> str:
        if name == TOMBSTONED_INDEX:
            raise ValueError("纯 Python 异常")
        return original(name)

    monkeypatch.setattr(upgrade_module, "index_statement", failing)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert "纯 Python 异常" in str(caught.value)


async def test_missing_database_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(UpgradeRefused, match="不存在"):
        await upgrade_to_current(tmp_path / "missing.db")


# ---------- AC5：失败注入 ----------


async def test_conflicting_index_definition_is_caught_by_the_final_validation(
    schema_5: Path,
) -> None:
    """同名但定义不同的索引：`IF NOT EXISTS` 不替换旧定义，最终结构校验以差异拒绝。

    用 users 上的索引制造冲突：content_objects 会被 (9,0) 重建，它上面的索引冲突会被自愈。
    """
    execute(schema_5, f"CREATE INDEX {USERS_INDEX} ON users (pending_delete)")

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert "结构校验失败" in message
    assert USERS_INDEX in message
    assert "定义不同" in message
    # 三条步骤都已提交：拒绝信息与异常携带的已提交步骤必须一致，否则 CLI 会误报「未执行」。
    assert "本次已提交的步骤：" in message
    assert str(backups(schema_5)[0]) in message
    assert caught.value.committed == (
        (6, 0), (6, 1), (7, 0), (8, 0), (8, 1), (8, 2), (9, 0),
        (10, 0), (11, 0), (12, 0), (13, 0), (13, 1), (13, 2), (14, 0),
    )
    # 版本已写成当前版本，重启只会重复同一条差异：提示必须给出可执行的恢复动作。
    assert "用备份覆盖数据库" in message


async def test_failing_step_reports_step_operation_error_and_backup(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_index(name: str) -> str:
        raise RuntimeError("模拟索引渲染失败")

    monkeypatch.setattr(upgrade_module, "index_statement", broken_index)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert "步骤 (6,1) 新增删除候选与待删除用户的部分索引" in message
    assert "模拟索引渲染失败" in message
    assert "升级前备份" in message
    assert "修复后重新启动会从该步骤继续" in message
    # 失败步骤整体回滚：(6,0) 已提交，(6,1) 的索引一个都没有。
    assert version_of(schema_5) == (6, 0)
    assert new_index_names(schema_5) == []


async def test_repaired_database_continues_from_the_failed_step(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = upgrade_module.index_statement

    def broken_on_second(name: str) -> str:
        if name == USERS_INDEX:
            raise RuntimeError("模拟第二条索引失败")
        return original(name)

    monkeypatch.setattr(upgrade_module, "index_statement", broken_on_second)
    with pytest.raises(UpgradeRefused):
        await upgrade_to_current(schema_5, now=FIXED_TIME)
    monkeypatch.undo()

    report = await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增删除候选与待删除用户的部分索引",
        "新增打包压缩线程数设置列并钳制 zip 压缩等级",
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(schema_5) == SCHEMA_CURRENT
    assert new_index_names(schema_5) == NEW_INDEXES


async def test_foreign_key_damage_rolls_back_the_step(schema_5: Path) -> None:
    connection = sqlite3.connect(schema_5)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
            "VALUES (999, 1, 424242, 'ghost.bin', 10)"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert "PRAGMA foreign_key_check" in message
    assert "外键校验失败" in message
    # 第一个步骤自己就会做外键检查：失败后版本停在 (5,0)，不留下半结构。
    assert version_of(schema_5) == (5, 0)
    assert new_index_names(schema_5) == []


async def test_version_column_written_by_a_step_is_part_of_its_transaction(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """版本写入与结构同事务：结构写成功但版本写失败时整体回滚。"""
    original_execute = upgrade_module._execute

    async def failing_execute(
        connection: object, operation: str, statement: str, parameters: object = None
    ) -> None:
        if operation == "写回 schema 版本":
            raise upgrade_module._StepFailure(operation, "模拟版本写入失败")
        await original_execute(connection, operation, statement, parameters)  # type: ignore[arg-type]

    monkeypatch.setattr(upgrade_module, "_execute", failing_execute)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    assert "写回 schema 版本" in str(caught.value)
    assert version_of(schema_5) == (5, 0)
    assert "schema_minor" not in column_names(schema_5, "schema_meta")


async def test_startup_validation_of_a_current_database_names_the_missing_object(
    tmp_path: Path,
) -> None:
    """版本相等时结构校验由 `initialize_database()` 负责，差异同样要点名到对象。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "DROP INDEX ix_user_files_user")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await initialize_database(database)
    finally:
        await database.close()

    message = str(caught.value)
    assert "ix_user_files_user" in message
    assert "缺少索引" in message


# ---------- AC6：CLI 离线路径 ----------


async def test_cli_upgrades_and_releases_the_instance_lock(schema_5: Path) -> None:
    report = await upgrade_database(schema_5, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_CURRENT
    assert version_of(schema_5) == SCHEMA_CURRENT
    # 锁已释放：同一路径可以再次取到锁。
    lock = InstanceLock(schema_5.with_name(schema_5.name + ".lock"))
    lock.acquire()
    lock.release()


async def test_cli_refuses_while_another_instance_holds_the_lock(schema_5: Path) -> None:
    lock = InstanceLock(schema_5.with_name(schema_5.name + ".lock"))
    lock.acquire()
    try:
        with pytest.raises(UpgradeRefused, match="实例锁"):
            await upgrade_database(schema_5, now=FIXED_TIME)
    finally:
        lock.release()

    assert version_of(schema_5) == (5, 0)
    assert backups(schema_5) == []


def test_cli_main_prints_both_version_components(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(schema_5))

    assert upgrade_module.main([]) == 0

    output = capsys.readouterr().out
    assert "5.0" in output
    assert "14.0" in output
    assert "升级前备份" in output
    assert "新增 schema_minor 列" in output
    assert version_of(schema_5) == SCHEMA_CURRENT


def test_cli_main_reports_the_refusal_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(tmp_path / "missing.db"))

    assert upgrade_module.main([]) == 1

    assert "升级未执行" in capsys.readouterr().err


STRUCTURE_QUERY = (
    "from sqlite_master where type = 'table' and name not like 'sqlite_%' order by name"
)


def structure_checks(statements: list[str]) -> int:
    """一次完整结构校验在真实库上拿「全部表名与 DDL」查一次，期望库上也查一次。

    `_snapshot` 对表、索引、触发器分别查 `sqlite_master`；只数这条按表名排序的查询，
    一个完整校验因此正好命中两次。
    """
    return sum(STRUCTURE_QUERY in statement for statement in statements)


async def test_startup_validates_the_structure_exactly_once_when_versions_match(
    tmp_path: Path,
) -> None:
    """版本相等时启动只校验一次：升级流程与 `initialize_database()` 不要各查一遍。"""
    path = await make_current(tmp_path / "v2.db")
    statements: list[str] = []
    database = SQLiteDatabase(path)
    try:
        with record_statements(statements):
            await initialize_database(database)
    finally:
        await database.close()

    assert structure_checks(statements) == 2
    assert not any("integrity_check" in statement for statement in statements)


def test_cli_validates_the_structure_exactly_once_for_a_current_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI 没有启动流程末尾的校验，必须自己补一次，且只补一次。"""
    path = asyncio.run(make_current(tmp_path / "v2.db"))
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(path))
    statements: list[str] = []

    with record_statements(statements):
        assert upgrade_module.main([]) == 0

    assert structure_checks(statements) == 2
    assert "结构校验通过" in capsys.readouterr().out


def test_cli_main_requires_a_database_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ARIA2DECK_DATABASE_PATH", raising=False)

    assert upgrade_module.main([]) == 1

    assert "ARIA2DECK_DATABASE_PATH" in capsys.readouterr().err


def test_cli_reports_a_partial_upgrade_as_unfinished(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(6,0) 已提交、(6,1) 失败时库已经变了：不能报「升级未执行」。"""

    def broken(name: str) -> str:
        raise RuntimeError("模拟索引渲染失败")

    monkeypatch.setattr(upgrade_module, "index_statement", broken)
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(schema_5))

    assert upgrade_module.main([]) == 1

    error = capsys.readouterr().err
    assert error.startswith("升级未完成：")
    # 步骤列表只在拒绝信息里出现一次，CLI 不再另起一行重复。
    assert error.count("本次已提交的步骤") == 1
    assert "本次已提交的步骤：(6,0) 新增 schema_minor 列。" in error
    # 前一步已提交：库停在 (6,0)，不是升级前的 (5,0)。
    assert version_of(schema_5) == (6, 0)


def test_cli_reports_a_final_validation_failure_as_unfinished_once(
    schema_5: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """最终校验失败时两条步骤都已提交：报「升级未完成」，且步骤列表只出现一次。"""
    execute(schema_5, f"CREATE INDEX {USERS_INDEX} ON users (pending_delete)")
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(schema_5))

    assert upgrade_module.main([]) == 1

    error = capsys.readouterr().err
    assert error.startswith("升级未完成：")
    assert "结构校验失败" in error
    assert error.count("本次已提交的步骤") == 1
    assert (
        "本次已提交的步骤：(6,0) 新增 schema_minor 列、"
        "(6,1) 新增删除候选与待删除用户的部分索引、"
        "(7,0) 新增打包压缩线程数设置列并钳制 zip 压缩等级、(8,0) 支持多文件分享成员、"
        "(8,1) BT 停止超时旧默认值改为两天、"
        "(8,2) 撤销旧格式分享密码的分享、"
        "(9,0) 内容键唯一性限定为 ACTIVE 对象、"
        "(10,0) 新增打包签名列与索引、(11,0) 新增下载偏好与应用托管跟随表、"
        "(12,0) 跟随来源改可空以支持上传种子、"
        "(13,0) 新增分享撤销原因列、(13,1) 新增 RPC 密钥前缀索引、"
        "(13,2) 新增高频查询索引、(14,0) 删除内容删除时间与分享访问时间死列。" in error
    )
    assert version_of(schema_5) == SCHEMA_CURRENT


def test_cli_reports_a_refusal_before_any_step_as_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """一步都没提交时仍是「升级未执行」，且不出现已提交步骤那一段。"""
    path = asyncio.run(make_version(tmp_path / "v2.db", (4, 0)))
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(path))

    assert upgrade_module.main([]) == 1

    error = capsys.readouterr().err
    assert error.startswith("升级未执行：")
    assert "本次已提交的步骤" not in error
    assert version_of(path) == (4, 0)


def test_cli_main_reports_an_already_current_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = asyncio.run(make_current(tmp_path / "v2.db"))
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(path))

    assert upgrade_module.main([]) == 0

    output = capsys.readouterr().out
    assert "无需升级" in output
    assert "结构校验通过" in output


# ---------- 步骤必须跑在独立、用完即弃的实例上 ----------


async def test_step_connection_state_never_leaks_into_the_caller_pool(schema_5: Path) -> None:
    """步骤可能改连接级 PRAGMA：它必须留在一次性实例上，不能污染应用连接池。

    走真实启动路径 `initialize_database(应用实例)`：升级步骤若复用应用实例的池连接，
    连接级 PRAGMA 会随物理连接回到池里，下一次检出就带着它。用 `cache_size` 作观测点——
    `foreign_keys` 在事务内赋值不生效（SQLite 语义），而 `cache_size` 在事务里生效且
    会随物理连接被池复用，因此它能区分「步骤跑在应用池上」与「步骤跑在一次性实例上」。
    """
    caller = SQLiteDatabase(schema_5, pool_size=1)
    original_apply = upgrade_module.STEPS[1].apply
    try:
        async with caller.connection() as connection:
            baseline = (await connection.exec_driver_sql("PRAGMA cache_size")).scalar_one()

        async def apply_with_pragma(connection: AsyncConnection) -> None:
            await connection.exec_driver_sql("PRAGMA cache_size = -60000")
            await original_apply(connection)

        replaced = upgrade_module.Step(
            upgrade_module.STEPS[1].version,
            upgrade_module.STEPS[1].description,
            apply_with_pragma,
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                upgrade_module,
                "STEPS",
                (upgrade_module.STEPS[0], replaced, *upgrade_module.STEPS[2:]),
            )
            await initialize_database(caller)

        async with caller.connection() as connection:
            observed = (await connection.exec_driver_sql("PRAGMA cache_size")).scalar_one()
            foreign_keys = (await connection.exec_driver_sql("PRAGMA foreign_keys")).scalar_one()
        assert observed == baseline
        assert foreign_keys == 1
        assert version_of(schema_5) == SCHEMA_CURRENT
        assert new_index_names(schema_5) == NEW_INDEXES
    finally:
        await caller.close()


# ---------- 启动失败文本只带一次通用前缀 ----------


async def test_final_validation_failure_has_the_startup_prefix_once(schema_5: Path) -> None:
    """升级内部抛出的原因先剥掉通用前缀，启动流程再统一加一次。"""
    execute(schema_5, f"CREATE INDEX {USERS_INDEX} ON users (pending_delete)")

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(schema_5, now=FIXED_TIME)

    message = str(caught.value)
    assert STRUCTURE_MISMATCH_PREFIX not in message
    assert message.startswith("升级到 (14,0) 后结构校验失败：索引 ix_users_pending_delete")
    assert "定义不同" in message


def test_startup_message_carries_the_prefix_exactly_once(tmp_path: Path) -> None:
    """启动路径：通用前缀出现且只出现一次，后面紧跟具体差异。"""
    path = asyncio.run(make_version(tmp_path / "v2.db", (5, 0)))
    execute(path, f"CREATE INDEX {USERS_INDEX} ON users (pending_delete)")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            asyncio.run(initialize_database(database))
    finally:
        asyncio.run(database.close())

    message = str(caught.value)
    assert message.count(STRUCTURE_MISMATCH_PREFIX) == 1
    assert message.startswith(STRUCTURE_MISMATCH_PREFIX)
    assert "结构校验失败" in message
    assert USERS_INDEX in message


# ---------- 结构差异要点名到列 ----------


async def test_table_difference_names_the_missing_column(tmp_path: Path) -> None:
    """表定义不同时必须说清哪一列、期望什么：只给两段整表 DDL 无法定位。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "ALTER TABLE sessions DROP COLUMN last_seen_at_ms")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await validate_database(database)
    finally:
        await database.close()

    message = str(caught.value)
    assert "表 sessions 定义不同" in message
    assert "缺少列 last_seen_at_ms" in message
    assert "期望：" in message
    assert "期望 DDL：" in message
    assert "实际 DDL：" in message


async def test_table_difference_names_an_extra_and_a_changed_column(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    execute(
        path,
        "ALTER TABLE sessions ADD COLUMN legacy_flag INTEGER NOT NULL DEFAULT 0",
    )
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await validate_database(database)
    finally:
        await database.close()

    message = str(caught.value)
    assert "多出列 legacy_flag" in message


async def test_table_difference_still_reports_when_columns_match(tmp_path: Path) -> None:
    """列一致但表级约束不同：不能只说「列定义一致」就结束，仍要给出完整 DDL。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "ALTER TABLE sessions RENAME TO sessions_old")
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await validate_database(database)
    finally:
        await database.close()

    message = str(caught.value)
    assert "缺少表 sessions" in message
    assert "多出表 sessions_old" in message


# ---------- 版本列类型异常 ----------


@pytest.mark.parametrize(
    "statements, column, actual",
    [
        # 列被外部工具以可空、无默认值的形式加回来：既有行因此是 NULL。
        (
            (
                "ALTER TABLE schema_meta DROP COLUMN schema_minor",
                "ALTER TABLE schema_meta ADD COLUMN schema_minor INTEGER",
            ),
            "schema_minor",
            "NULL",
        ),
        (("UPDATE schema_meta SET schema_minor = 'abc'",), "schema_minor", "'abc'"),
        (("UPDATE schema_meta SET schema_version = 'abc'",), "schema_version", "'abc'"),
    ],
)
async def test_non_integer_version_columns_are_refused_with_a_readable_message(
    tmp_path: Path, statements: tuple[str, ...], column: str, actual: str
) -> None:
    """NULL 或 TEXT 版本不能逃出原生 TypeError：必须给出可定位的拒绝。

    两列都声明了 NOT NULL，正常写入拿不到 NULL；用「可空列重新加回」与「TEXT 存进
    INTEGER 列（affinity 转换失败时原样保留）」这两种真实可能出现的异常库来触发。
    """
    path = await make_current(tmp_path / "v2.db")
    execute(path, *statements)

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    message = str(caught.value)
    assert f"schema_meta.{column} 不是整数" in message
    assert f"实际：{actual}" in message
    assert "请用备份恢复或手工修正后重启" in message


# ---------- CLI 帮助文本与实际行为一致 ----------


def test_cli_help_describes_step_level_rollback(capsys: pytest.CaptureFixture[str]) -> None:
    """任一步骤失败只回滚该步骤，已提交的前序步骤保留。"""
    with pytest.raises(SystemExit):
        upgrade_module.main(["--help"])

    output = capsys.readouterr().out
    assert "任一步骤失败只回滚该步骤" in output
    assert "已提交的前序步骤保留" in output
    assert "从失败步骤继续" in output
    assert "任何一步失败都不写入" not in output


def test_module_entry_exits_with_the_cli_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`python -m ...` 入口把 `main()` 的状态码交给解释器。"""
    monkeypatch.delenv("ARIA2DECK_DATABASE_PATH", raising=False)
    monkeypatch.setattr("sys.argv", ["upgrade"])

    with warnings.catch_warnings():
        # 模块已被 import 过，runpy 会就此告警；这是本测试手法的副作用。
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as caught:
            runpy.run_module("aria2deck.infrastructure.sqlite.upgrade", run_name="__main__")

    assert caught.value.code == 1
    assert "ARIA2DECK_DATABASE_PATH" in capsys.readouterr().err


async def test_unreadable_version_query_is_refused_with_the_driver_message(
    tmp_path: Path,
) -> None:
    """读版本那条 SELECT 失败时给出中文拒绝，而不是让驱动异常裸奔到启动流程。

    直接构造 `schema_meta` 被删掉的库：`_column_exists` 对不存在的表返回 False，
    随后的 SELECT 命中 `no such table`，走的是真实的 SQLAlchemyError 分支。
    """
    path = await make_current(tmp_path / "v2.db")
    execute(path, "DROP TABLE schema_meta")

    with pytest.raises(UpgradeRefused) as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    message = str(caught.value)
    assert "无法读取 schema 版本" in message
    assert "no such table" in message


async def test_missing_column_description_names_default_and_primary_key(tmp_path: Path) -> None:
    """列描述要带出非空、默认值与主键位置：否则「期望」看不出这一列该怎么建。"""
    path = await make_current(tmp_path / "v2.db")
    # 删掉主键列不可能（表会被重建）；改用会话表的一个可空列，并在同表删掉主键列的表达
    # 力不足，因此这里直接对快照描述函数取期望文本。
    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            actual = await bootstrap_module._snapshot(connection)
    finally:
        await database.close()
    columns = {column.name: column for column in actual.tables["schema_meta"].columns}
    described = bootstrap_module._describe_column(columns["id"])
    assert "id INTEGER" in described
    assert "NOT NULL" in described
    assert "PRIMARY KEY(1)" in described
    minor = bootstrap_module._describe_column(columns["schema_minor"])
    assert "DEFAULT 0" in minor


async def test_schema_7_share_rows_and_counter_trigger_survive_upgrade(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    await make_schema_7(path)
    execute(path, """
        INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes,
                           is_initial_password, credential_generation, pending_delete, delete_retry_count,
                           created_at_ms, updated_at_ms)
        VALUES (1, 'user', 'user', 'hash', 0, 0, 0, 1, 0, 0, 0, 0)
    """, """
        INSERT INTO share_links (id, code, owner_id, file_name, file_size, file_kind, content_key,
                                 password_hash, expires_at_ms, max_downloads, download_count,
                                 revoked_at_ms, created_at_ms, last_accessed_at_ms)
        VALUES (4, 'regular', 1, 'a.bin', 12, 'file', 'key-a', NULL, 20, 5, 3, 17, 1, 10),
               (9, 'folder', 1, 'docs', 48, 'directory', 'key-b', 'pbkdf2_sha256$120000$00000000000000000000000000000000$1111111111111111111111111111111111111111111111111111111111111111', NULL, NULL, 0, NULL, 2, NULL)
    """)
    rows = query(
        path,
        "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms, last_accessed_at_ms FROM share_links ORDER BY id",
    )
    report = await upgrade_to_current(path, now=FIXED_TIME)
    assert report.steps == (
        "支持多文件分享成员",
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert query(path, "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms FROM share_links ORDER BY id") == [row[:-1] for row in rows]
    after_rows = query(path, "SELECT * FROM share_links ORDER BY id")
    assert [row[:-1] for row in after_rows] == [row[:-1] for row in rows]
    assert {row[-1] for row in after_rows} == {None}
    assert query(path, "PRAGMA foreign_key_check") == []
    assert report.backup_path is not None
    assert query(report.backup_path, "SELECT id, code, owner_id, user_file_id, file_name, file_size, "
        "file_kind, content_key, password_hash, expires_at_ms, max_downloads, download_count, "
        "revoked_at_ms, created_at_ms, last_accessed_at_ms FROM share_links ORDER BY id") == rows
    with pytest.raises(sqlite3.IntegrityError, match="share download count invariant"):
        execute(path, "UPDATE share_links SET download_count = 2 WHERE id = 4")


async def test_upgrade_to_8_2_revokes_legacy_password_shares(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    legacy_hash = hashlib.sha256(b"legacy-code\0legacy-pw").hexdigest()
    new_hash = hash_share_password("new-code", "new-pw")
    execute(
        path,
        "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
        "is_initial_password, credential_generation, pending_delete, delete_retry_count, "
        "created_at_ms, updated_at_ms) "
        "VALUES (1, 'owner', 'owner', 'user-hash', 0, 0, 0, 1, 0, 0, 0, 0)",
    )
    insert_share = (
        "INSERT INTO share_links (code, owner_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms) "
        "VALUES (?, 1, ?, 12, 'file', ?, ?, NULL, NULL, 0, NULL, 1)"
    )
    execute(path, insert_share, parameters=("legacy-code", "a.bin", "key-a", legacy_hash))
    execute(path, insert_share, parameters=("new-code", "b.bin", "key-b", new_hash))
    execute(path, insert_share, parameters=("open-code", "c.bin", "key-c", None))
    execute(path, "UPDATE schema_meta SET schema_version = 8, schema_minor = 1")

    await upgrade_to_current(path, now=FIXED_TIME)

    by_code = dict(query(path, "SELECT code, revoked_at_ms FROM share_links"))
    assert by_code["legacy-code"] is not None
    assert by_code["new-code"] is None
    assert by_code["open-code"] is None
    assert version_of(path) == SCHEMA_CURRENT

    first_rows = query(path, "SELECT code, revoked_at_ms FROM share_links ORDER BY code")
    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert query(path, "SELECT code, revoked_at_ms FROM share_links ORDER BY code") == first_rows


async def test_fresh_database_uses_two_day_bt_stop_timeout(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    assert query(path, "SELECT aria2_bt_stop_timeout_seconds FROM app_settings") == [(172800,)]


async def test_bt_stop_timeout_legacy_default_is_raised_to_two_days(tmp_path: Path) -> None:
    path = await make_current(tmp_path / "v2.db")
    execute(path, "UPDATE schema_meta SET schema_version = 8, schema_minor = 0")
    execute(path, "UPDATE app_settings SET aria2_bt_stop_timeout_seconds = 300")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.steps == (
        "BT 停止超时旧默认值改为两天",
        "撤销旧格式分享密码的分享",
        "内容键唯一性限定为 ACTIVE 对象",
        "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引",
        "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    assert query(path, "SELECT aria2_bt_stop_timeout_seconds FROM app_settings") == [(172800,)]

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert query(path, "SELECT aria2_bt_stop_timeout_seconds FROM app_settings") == [(172800,)]


async def test_bt_stop_timeout_custom_value_is_preserved(tmp_path: Path) -> None:
    """管理员手工调过的值不是旧默认值，迁移不得覆盖。"""
    path = await make_current(tmp_path / "v2.db")
    execute(path, "UPDATE schema_meta SET schema_version = 8, schema_minor = 0")
    execute(path, "UPDATE app_settings SET aria2_bt_stop_timeout_seconds = 600")

    await upgrade_to_current(path, now=FIXED_TIME)

    assert query(path, "SELECT aria2_bt_stop_timeout_seconds FROM app_settings") == [(600,)]


async def test_share_table_rebuild_rolls_back_on_migration_error(tmp_path: Path, monkeypatch) -> None:
    path = await make_current(tmp_path / "v2.db")
    await make_schema_7(path)
    original = query(path, "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'share_links' ORDER BY name")
    run_sql = upgrade_module._execute

    async def fail_at_member_index(connection, operation, statement, parameters=None):
        if operation == "创建分享成员索引":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_member_index)
    with pytest.raises(UpgradeRefused, match="创建分享成员索引"):
        await upgrade_to_current(path, now=FIXED_TIME)
    assert version_of(path) == (7, 0)
    assert query(path, "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'share_links' ORDER BY name") == original
    assert query(path, "SELECT name FROM sqlite_master WHERE name IN ('share_members', 'share_links_v7')") == []
    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    assert (await upgrade_to_current(path, now=FIXED_TIME)).version == SCHEMA_CURRENT


# ---------- (9,0)：content_objects 重建为 ACTIVE 部分唯一索引 ----------

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def seed_content_rows(path: Path) -> None:
    execute(
        path,
        """
        INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes,
                           is_initial_password, credential_generation, pending_delete, delete_retry_count,
                           created_at_ms, updated_at_ms)
        VALUES (1, 'user', 'user', 'hash', 0, 0, 0, 1, 0, 0, 0, 0)
        """,
        "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
        "VALUES (10, 1, 1, 'a.bin', 1)",
        "INSERT INTO content_entries (content_id, parent_path, name, path, entry_kind, size, modified_at_ms) "
        "VALUES (1, '', 'a.bin', 'a.bin', 'file', 3, 1)",
        "INSERT INTO pack_jobs (id, owner_id, status, pack_format, output_name, source_size, "
        "reserved_bytes, physical_reserved_bytes, retry_count, output_content_id, "
        "delete_source, cleanup_pending, step_progress, created_at_ms, updated_at_ms) "
        "VALUES (5, 1, 'done', 'zip', 'a.zip', 3, 0, 0, 0, 1, 0, 0, 0, 1, 1)",
    )
    execute(
        path,
        "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, deletion_state, "
        "delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
        "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms) "
        "VALUES (1, :key_a, 'file', :digest_a, 3, :path_a, 'active', NULL, NULL, 0, NULL, NULL, 1, 1), "
        "       (2, :key_b, 'file', :digest_b, 4, :path_b, 'pending_delete', "
        "               'content-deletion', 9, 0, 7, NULL, 1, 1)",
        parameters={
            "key_a": f"file:{DIGEST_A}", "digest_a": DIGEST_A, "path_a": f"objects/file-{DIGEST_A}",
            "key_b": f"file:{DIGEST_B}", "digest_b": DIGEST_B, "path_b": f"objects/file-{DIGEST_B}",
        },
    )


def content_index_names(path: Path) -> list[str]:
    return [
        str(name)
        for (name,) in query(path, "SELECT name FROM pragma_index_list('content_objects') ORDER BY name")
    ]


async def test_upgrade_to_9_0_keeps_rows_references_and_rebuilds_indexes(tmp_path: Path) -> None:
    """(8,2) → (9,0)：重建 content_objects 后行、四张引用方的外键定义与三条索引都必须到位。"""
    path = await make_current(tmp_path / "v2.db")
    await make_schema_8(path)
    assert version_of(path) == (8, 2)
    assert ACTIVE_KEY_INDEX not in content_index_names(path)
    seed_content_rows(path)
    row_queries = {
        "content_objects": "SELECT id, content_key, kind, digest, size, storage_path, "
        "deletion_state, delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
        "next_delete_attempt_at_ms, tombstone_path, created_at_ms, updated_at_ms "
        "FROM content_objects ORDER BY id",
        "user_files": "SELECT * FROM user_files ORDER BY id",
        "content_entries": "SELECT * FROM content_entries ORDER BY id",
        # 升到当前版本会顺带执行 (10,0)，pack_jobs 多出 signature 列；这里比对升级前已有的业务列。
        "pack_jobs": "SELECT id, owner_id, status, pack_format, output_name, source_size, "
        "output_content_id, delete_source, cleanup_pending, created_at_ms, updated_at_ms "
        "FROM pack_jobs ORDER BY id",
    }
    foreign_key_queries = {
        "user_files": 'SELECT "from", "table" FROM pragma_foreign_key_list(\'user_files\')',
        "content_entries": 'SELECT "from", "table" FROM pragma_foreign_key_list(\'content_entries\')',
        "pack_jobs": 'SELECT "from", "table" FROM pragma_foreign_key_list(\'pack_jobs\')',
        "download_attempts": 'SELECT "from", "table" FROM pragma_foreign_key_list(\'download_attempts\')',
    }
    before = {table: query(path, sql) for table, sql in row_queries.items()}
    foreign_keys_before = {table: query(path, sql) for table, sql in foreign_key_queries.items()}

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.steps == (
        "内容键唯一性限定为 ACTIVE 对象", "新增打包签名列与索引",
        "新增下载偏好与应用托管跟随表", "跟随来源改可空以支持上传种子",
        "新增分享撤销原因列", "新增 RPC 密钥前缀索引", "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert report.backup_path is not None
    assert version_of(path) == SCHEMA_CURRENT
    for table, sql in row_queries.items():
        assert query(path, sql) == before[table], table
    for table, sql in foreign_key_queries.items():
        keys = query(path, sql)
        assert keys == foreign_keys_before[table], table
        parents = {parent for _, parent in keys}
        assert "content_objects" in parents, table
        assert not any(parent.startswith("content_objects_") for parent in parents), table
    assert content_index_names(path) == CONTENT_OBJECTS_INDEXES
    assert query(path, "SELECT name FROM sqlite_master WHERE name = 'content_objects_v8'") == []
    table_ddl = query(path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'content_objects'")
    assert normalized(table_ddl[0][0]) == normalized(create_table_statement("content_objects"))
    assert query(path, "PRAGMA foreign_key_check") == []
    # 部分唯一索引的语义：两个 ACTIVE 同键仍拒绝，同键的 pending_delete 与 ACTIVE 可以并存。
    insert_active = (
        "INSERT INTO content_objects (content_key, kind, digest, size, storage_path, deletion_state, "
        "delete_retry_count, created_at_ms, updated_at_ms) "
        "VALUES (:key_a, 'file', :digest_a, 3, :path_a, 'active', 0, 1, 1)"
    )
    insert_active_params = {
        "key_a": f"file:{DIGEST_A}", "digest_a": DIGEST_A, "path_a": f"objects/file-{DIGEST_A}-a7",
    }
    with pytest.raises(sqlite3.IntegrityError):
        execute(path, insert_active, parameters=insert_active_params)
    execute(path, "UPDATE content_objects SET deletion_state = 'pending_delete' WHERE id = 1")
    execute(path, insert_active, parameters=insert_active_params)
    assert query(path, "PRAGMA foreign_key_check") == []

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False


async def test_content_objects_rebuild_rolls_back_on_migration_error(
    tmp_path: Path, monkeypatch
) -> None:
    path = await make_current(tmp_path / "v2.db")
    await make_schema_8(path)
    seed_content_rows(path)
    original = query(
        path, "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'content_objects' ORDER BY type, name"
    )
    run_sql = upgrade_module._execute

    async def fail_at_tombstoned_index(connection, operation, statement, parameters=None):
        if operation == "重建墓碑索引":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_tombstoned_index)
    with pytest.raises(UpgradeRefused, match="重建墓碑索引"):
        await upgrade_to_current(path, now=FIXED_TIME)
    assert version_of(path) == (8, 2)
    assert query(
        path, "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'content_objects' ORDER BY type, name"
    ) == original
    assert query(path, "SELECT name FROM sqlite_master WHERE name = 'content_objects_v8'") == []
    assert query(path, "SELECT * FROM user_files") == [(10, 1, 1, "a.bin", 1)]
    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    assert (await upgrade_to_current(path, now=FIXED_TIME)).version == SCHEMA_CURRENT


# ---------- (10,0)：pack_jobs 新增签名列与索引 ----------


async def test_upgrade_to_10_0_adds_the_signature_column_and_index(tmp_path: Path) -> None:
    """(9,0) → (10,0)：行逐行保留、列追加在表尾、旧行签名为 NULL、索引到位、重跑无步骤。"""
    path = await make_current(tmp_path / "v2.db")
    await make_schema_9(path)
    assert version_of(path) == (9, 0)
    assert SIGNATURE_COLUMN not in column_names(path, "pack_jobs")
    seed_content_rows(path)
    before = query(path, "SELECT * FROM pack_jobs ORDER BY id")
    columns_before = column_names(path, "pack_jobs")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.steps == (
        "新增打包签名列与索引", "新增下载偏好与应用托管跟随表",
        "跟随来源改可空以支持上传种子", "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引", "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    columns_after = column_names(path, "pack_jobs")
    assert columns_after == [*columns_before, SIGNATURE_COLUMN], "新列必须追加在表尾"
    after = query(path, "SELECT * FROM pack_jobs ORDER BY id")
    assert [row[:-1] for row in after] == before
    assert {row[-1] for row in after} == {None}, "升级前的任务没有签名，不得猜测"
    assert index_count(path, "pack_jobs", SIGNATURE_INDEX) == 1
    table_ddl = query(path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pack_jobs'")
    assert normalized(table_ddl[0][0]) == normalized(create_table_statement("pack_jobs"))
    assert query(path, "PRAGMA foreign_key_check") == []

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False


async def test_pack_signature_step_rolls_back_when_the_index_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """索引语句失败时加列一起回滚：版本、列与索引都保持升级前形态。"""
    path = await make_current(tmp_path / "v2.db")
    await make_schema_9(path)
    run_sql = upgrade_module._execute

    async def fail_at_signature_index(connection, operation, statement, parameters=None):
        if operation == f"创建打包签名索引 {SIGNATURE_INDEX}":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_signature_index)
    with pytest.raises(UpgradeRefused, match="创建打包签名索引"):
        await upgrade_to_current(path, now=FIXED_TIME)
    assert version_of(path) == (9, 0)
    assert SIGNATURE_COLUMN not in column_names(path, "pack_jobs")
    assert index_count(path, "pack_jobs", SIGNATURE_INDEX) == 0
    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    assert (await upgrade_to_current(path, now=FIXED_TIME)).version == SCHEMA_CURRENT


# ---------- (12,0)：torrent_follows.source_attempt_id 改可空 ----------


def seed_follow_rows(path: Path) -> list[tuple[object, ...]]:
    """一名用户、三个源任务各一条跟随记录：升级后三行都要原样保留。"""
    execute(
        path,
        "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
        "is_initial_password, credential_generation, pending_delete, delete_retry_count, "
        "created_at_ms, updated_at_ms) VALUES (1, 'user', 'user', 'hash', 0, 0, 0, 1, 0, 0, 0, 0)",
        "INSERT INTO download_sources (id, kind, resource_key, payload_json, options_json, "
        "display_name, created_at_ms) VALUES "
        "(1, 'http', 'res-1', '{}', '{}', 'a', 1), (2, 'http', 'res-2', '{}', '{}', 'b', 1), "
        "(3, 'http', 'res-3', '{}', '{}', 'c', 1)",
        "INSERT INTO download_attempts (id, source_id, resource_key, gid, status, submission_state, "
        "completed_length, physical_reserved_bytes, created_at_ms, updated_at_ms) VALUES "
        "(11, 1, 'res-1', 'gid-1', 'completed', 'submitted', 0, 0, 1, 1), "
        "(12, 2, 'res-2', 'gid-2', 'completed', 'submitted', 0, 0, 1, 1), "
        "(13, 3, 'res-3', 'gid-3', 'completed', 'submitted', 0, 0, 1, 1)",
        "INSERT INTO torrent_follows (id, source_attempt_id, user_id, state, requires_selection, "
        "source_delivered, created_at_ms, updated_at_ms) VALUES "
        "(21, 11, 1, 'followed', 0, 0, 1, 1), (22, 12, 1, 'followed', 0, 0, 1, 1), "
        "(23, 13, 1, 'followed', 0, 0, 1, 1)",
    )
    return query(path, "SELECT * FROM torrent_follows ORDER BY id")


async def test_upgrade_11_to_12_makes_follow_source_nullable(tmp_path: Path) -> None:
    """(11,0) → (12,0)：跟随记录原样保留，`source_attempt_id` 可写 NULL 且同一用户多行 NULL 不撞唯一约束。"""
    path = await make_current(tmp_path / "v2.db")
    await make_schema_11(path)
    assert version_of(path) == (11, 0)
    assert follow_source_notnull(path) == 1
    seed_follow_rows(path)
    before = query(path, "SELECT * FROM torrent_follows ORDER BY id")

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.steps == (
        "跟随来源改可空以支持上传种子", "新增分享撤销原因列",
        "新增 RPC 密钥前缀索引", "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert version_of(path) == SCHEMA_CURRENT
    assert follow_source_notnull(path) == 0
    assert query(path, "SELECT * FROM torrent_follows ORDER BY id") == before
    assert query(path, "PRAGMA foreign_key_check") == []
    assert index_count(path, "torrent_follows", "ix_torrent_follows_open") == 1
    assert query(path, "SELECT name FROM sqlite_master WHERE name = 'torrent_follows_v12'") == []
    table_ddl = query(
        path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'torrent_follows'"
    )
    assert normalized(table_ddl[0][0]) == normalized(create_table_statement("torrent_follows"))
    insert_without_source = (
        "INSERT INTO torrent_follows (source_attempt_id, user_id, state, requires_selection, "
        "source_delivered, created_at_ms, updated_at_ms) "
        "VALUES (NULL, 1, 'pending_selection', 1, 0, 1, 1)"
    )
    execute(path, insert_without_source)
    execute(path, insert_without_source)
    assert query(path, "SELECT COUNT(*) FROM torrent_follows WHERE source_attempt_id IS NULL") == [(2,)]
    assert query(path, "PRAGMA foreign_key_check") == []

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False


# ---------- (13,0)：share_links 新增可空撤销原因列 ----------


def seed_share_rows_for_revoke_reason(path: Path) -> list[tuple[object, ...]]:
    """在 (12,0) 库上写入活跃、主动撤销与下载耗尽的分享，升级后应原样保留。"""
    seed_content_rows(path)
    execute(
        path,
        "INSERT INTO share_links (id, code, owner_id, user_file_id, file_name, file_size, file_kind, "
        "content_key, password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms, last_accessed_at_ms) VALUES "
        "(1, 'active-pw', 1, 10, 'a.bin', 12, 'file', :key, 'legacy-hash', 5000, 5, 2, NULL, 10, NULL), "
        "(2, 'manual-revoked', 1, 10, 'a.bin', 12, 'file', :key, NULL, NULL, NULL, 0, 7, 11, NULL), "
        "(3, 'exhausted', 1, 10, 'a.bin', 12, 'file', :key, NULL, NULL, 1, 1, NULL, 12, NULL)",
        parameters={"key": f"file:{DIGEST_A}"},
    )
    return query(
        path,
        "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms, last_accessed_at_ms FROM share_links ORDER BY id",
    )


async def test_share_revoke_reason_upgrade_from_12_preserves_existing_shares(tmp_path: Path) -> None:
    """(12,0) → 当前版本：原有分享逐列保留、原因列为 NULL、新库与升级库 DDL 一致、备份可追溯。"""
    path = await make_schema_12(tmp_path / "v2.db")
    assert version_of(path) == (12, 0)
    assert "revoke_reason" not in column_names(path, "share_links")
    before = seed_share_rows_for_revoke_reason(path)

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增分享撤销原因列", "新增 RPC 密钥前缀索引", "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert report.version == (14, 0)
    assert report.backup_path is not None
    assert report.backup_path.name == "v2-pre-upgrade-12.0-20261206T023000Z.db"
    assert query(report.backup_path, "SELECT schema_version, schema_minor FROM schema_meta") == [(12, 0)]
    assert "revoke_reason" not in column_names(report.backup_path, "share_links")
    assert query(
        report.backup_path,
        "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms, last_accessed_at_ms FROM share_links ORDER BY id",
    ) == before

    assert version_of(path) == (14, 0)
    assert column_names(path, "share_links")[-1] == "revoke_reason"
    assert query(
        path,
        "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms FROM share_links ORDER BY id",
    ) == [row[:-1] for row in before]
    assert query(path, "SELECT revoke_reason FROM share_links ORDER BY id") == [(None,), (None,), (None,)]
    table_ddl = query(path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'share_links'")
    assert normalized(table_ddl[0][0]) == normalized(create_table_statement("share_links"))
    fresh = await make_current(tmp_path / "fresh.db")
    fresh_ddl = query(fresh, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'share_links'")
    assert normalized(fresh_ddl[0][0]) == normalized(table_ddl[0][0])
    assert query(path, "PRAGMA foreign_key_check") == []
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert backups(path) == [report.backup_path]


async def test_share_revoke_reason_step_is_idempotent_when_reapplied(tmp_path: Path) -> None:
    path = await make_schema_12(tmp_path / "v2.db")
    step = step_at((13, 0))
    await _apply_step_and_write_version(path, step)
    await _apply_step_and_write_version(path, step)

    assert version_of(path) == (13, 0)
    assert column_names(path, "share_links").count("revoke_reason") == 1


async def test_share_revoke_reason_step_rolls_back_when_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await make_schema_12(tmp_path / "v2.db")
    before = seed_share_rows_for_revoke_reason(path)
    run_sql = upgrade_module._execute

    async def fail_at_revoke_reason_column(connection, operation, statement, parameters=None):
        if operation == "为 share_links 增加 revoke_reason 列":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_revoke_reason_column)
    with pytest.raises(UpgradeRefused, match="为 share_links 增加 revoke_reason 列") as caught:
        await upgrade_to_current(path, now=FIXED_TIME)
    assert str(backups(path)[0]) in str(caught.value)
    assert version_of(path) == (12, 0)
    assert "revoke_reason" not in column_names(path, "share_links")
    assert query(
        path,
        "SELECT id, code, owner_id, user_file_id, file_name, file_size, file_kind, content_key, "
        "password_hash, expires_at_ms, max_downloads, download_count, revoked_at_ms, "
        "created_at_ms, last_accessed_at_ms FROM share_links ORDER BY id",
    ) == before

    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    assert (await upgrade_to_current(path, now=FIXED_TIME)).version == SCHEMA_CURRENT


# ---------- (13,1)：users 新增 RPC 密钥前缀普通索引 ----------


async def test_rpc_prefix_index_upgrade_preserves_users_and_matches_fresh_schema(
    tmp_path: Path,
) -> None:
    path = await make_schema_13(tmp_path / "v2.db")
    execute(
        path,
        "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
        "is_initial_password, rpc_secret_ciphertext, rpc_secret_prefix, credential_generation, "
        "pending_delete, delete_retry_count, created_at_ms, updated_at_ms) VALUES "
        "(1, 'rpc-user', 'rpc-user', 'test-hash', 0, 100, 0, 'test-ciphertext', "
        "'test-prefix', 1, 0, 0, 1, 1)",
    )
    before = query(path, "SELECT * FROM users ORDER BY id")
    assert version_of(path) == (13, 0)
    assert index_count(path, "users", RPC_PREFIX_INDEX) == 0

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == (
        "新增 RPC 密钥前缀索引", "新增高频查询索引",
        "删除内容删除时间与分享访问时间死列",
    )
    assert report.version == (14, 0)
    assert report.backup_path is not None
    assert report.backup_path.name == "v2-pre-upgrade-13.0-20261206T023000Z.db"
    assert query(report.backup_path, "SELECT * FROM users ORDER BY id") == before
    assert index_count(report.backup_path, "users", RPC_PREFIX_INDEX) == 0
    assert version_of(path) == (14, 0)
    assert query(path, "SELECT * FROM users ORDER BY id") == before
    assert index_count(path, "users", RPC_PREFIX_INDEX) == 1
    assert query(path, "PRAGMA foreign_key_check") == []

    fresh = await make_current(tmp_path / "fresh.db")
    index_sql = "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?"
    assert normalized(query(path, index_sql, (RPC_PREFIX_INDEX,))[0][0]) == normalized(
        query(fresh, index_sql, (RPC_PREFIX_INDEX,))[0][0]
    )
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert backups(path) == [report.backup_path]


async def test_rpc_prefix_index_step_is_idempotent_when_reapplied(tmp_path: Path) -> None:
    path = await make_schema_13(tmp_path / "v2.db")
    step = step_at((13, 1))

    await _apply_step_and_write_version(path, step)
    await _apply_step_and_write_version(path, step)

    assert version_of(path) == (13, 1)
    assert index_count(path, "users", RPC_PREFIX_INDEX) == 1


async def test_rpc_prefix_index_step_rolls_back_when_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await make_schema_13(tmp_path / "v2.db")
    before = query(path, "SELECT * FROM users ORDER BY id")
    run_sql = upgrade_module._execute

    async def fail_at_rpc_prefix_index(connection, operation, statement, parameters=None):
        if operation == "创建 RPC 密钥前缀索引":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_rpc_prefix_index)
    with pytest.raises(UpgradeRefused, match="创建 RPC 密钥前缀索引") as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    assert str(backups(path)[0]) in str(caught.value)
    assert version_of(path) == (13, 0)
    assert index_count(path, "users", RPC_PREFIX_INDEX) == 0
    assert query(path, "SELECT * FROM users ORDER BY id") == before

    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    assert (await upgrade_to_current(path, now=FIXED_TIME)).version == SCHEMA_CURRENT


# ---------- (13,2)：高频查询持久索引 ----------


BUSINESS_COUNT_QUERIES = {
    "users": "SELECT COUNT(*) FROM users",
    "sessions": "SELECT COUNT(*) FROM sessions",
    "api_tokens": "SELECT COUNT(*) FROM api_tokens",
    "app_settings": "SELECT COUNT(*) FROM app_settings",
    "download_sources": "SELECT COUNT(*) FROM download_sources",
    "download_attempts": "SELECT COUNT(*) FROM download_attempts",
    "attempt_manifests": "SELECT COUNT(*) FROM attempt_manifests",
    "task_subscriptions": "SELECT COUNT(*) FROM task_subscriptions",
    "content_objects": "SELECT COUNT(*) FROM content_objects",
    "content_entries": "SELECT COUNT(*) FROM content_entries",
    "user_files": "SELECT COUNT(*) FROM user_files",
    "share_links": "SELECT COUNT(*) FROM share_links",
    "share_members": "SELECT COUNT(*) FROM share_members",
    "pack_jobs": "SELECT COUNT(*) FROM pack_jobs",
    "pack_sources": "SELECT COUNT(*) FROM pack_sources",
    "quota_accounts": "SELECT COUNT(*) FROM quota_accounts",
    "tracker_cache": "SELECT COUNT(*) FROM tracker_cache",
    "download_link_tokens": "SELECT COUNT(*) FROM download_link_tokens",
    "download_preferences": "SELECT COUNT(*) FROM download_preferences",
    "torrent_follows": "SELECT COUNT(*) FROM torrent_follows",
}


def business_counts(path: Path) -> dict[str, int]:
    return {
        table: int(str(query(path, statement)[0][0]))
        for table, statement in BUSINESS_COUNT_QUERIES.items()
    }


def query_index_names(path: Path) -> list[str]:
    return [
        name
        for name in QUERY_INDEXES
        if query(path, "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,))
    ]


def seed_query_index_business_rows(path: Path) -> None:
    seed_content_rows(path)
    execute(
        path,
        "INSERT INTO download_sources (id, kind, resource_key, payload_json, options_json, "
        "display_name, created_at_ms) VALUES (1, 'http', 'rk', '{}', '{}', 'a.bin', 1)",
        "INSERT INTO download_attempts (id, source_id, resource_key, gid, status, "
        "completed_content_id, submission_state, total_length, completed_length, "
        "physical_reserved_bytes, created_at_ms, updated_at_ms, finished_at_ms, "
        "result_consumed_at_ms) VALUES (1, 1, 'rk', 'gid', 'completed', 1, 'submitted', "
        "10, 10, 0, 1, 1, 1, 1)",
        "INSERT INTO task_subscriptions (id, attempt_id, user_id, status, reserved_bytes, "
        "display_name, created_at_ms, updated_at_ms, finished_at_ms) "
        "VALUES (1, 1, 1, 'completed', 0, 'a.bin', 1, 1, 1)",
        "INSERT INTO share_links (id, code, owner_id, user_file_id, file_name, file_size, "
        "file_kind, content_key, download_count, created_at_ms) "
        "VALUES (1, 'share', 1, 10, 'a.bin', 3, 'file', :key, 0, 1)",
        "INSERT INTO download_link_tokens (token_digest, user_id, file_id, "
        "credential_generation, issued_at_ms, last_used_ms, max_expires_at_ms) "
        "VALUES (:digest, 1, 10, 1, 1, 1, 100)",
        parameters={"key": f"file:{DIGEST_A}", "digest": "ef" * 32},
    )


async def test_query_index_upgrade_preserves_business_rows_and_matches_fresh_schema(
    tmp_path: Path,
) -> None:
    path = await make_schema_13_1(tmp_path / "v2.db")
    seed_query_index_business_rows(path)
    before = business_counts(path)
    assert version_of(path) == (13, 1)
    assert query_index_names(path) == []

    report = await upgrade_to_current(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.steps == ("新增高频查询索引", "删除内容删除时间与分享访问时间死列")
    assert report.version == (14, 0)
    assert report.backup_path is not None
    assert report.backup_path.name == "v2-pre-upgrade-13.1-20261206T023000Z.db"
    assert business_counts(report.backup_path) == before
    assert query_index_names(report.backup_path) == []
    assert version_of(path) == (14, 0)
    assert business_counts(path) == before
    assert query_index_names(path) == list(QUERY_INDEXES)
    assert query(path, "PRAGMA foreign_key_check") == []

    fresh = await make_current(tmp_path / "fresh.db")
    index_sql = "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?"
    for name in QUERY_INDEXES:
        assert normalized(query(path, index_sql, (name,))[0][0]) == normalized(
            query(fresh, index_sql, (name,))[0][0]
        ), name
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert backups(path) == [report.backup_path]
    print(
        f"UPGRADE (13,1)->{report.version} steps={report.steps} "
        f"backup={report.backup_path} business_before={before} "
        f"business_after={business_counts(path)} indexes={query_index_names(path)}"
    )
    print(f"UPGRADE_REPLAY changed={again.changed} backup_count={len(backups(path))}")


async def test_schema_13_2_replay(tmp_path: Path) -> None:
    path = await make_schema_13_1(tmp_path / "v2.db")
    step = step_at((13, 2))

    await _apply_step_and_write_version(path, step)
    await _apply_step_and_write_version(path, step)

    assert version_of(path) == (13, 2)
    assert query_index_names(path) == list(QUERY_INDEXES)
    report = await upgrade_to_current(path, now=FIXED_TIME)
    assert report.changed is True
    assert report.steps == ("删除内容删除时间与分享访问时间死列",)
    assert len(backups(path)) == 1
    print(
        f"SCHEMA_13_2_REPLAY version={version_of(path)} changed={report.changed} "
        f"index_count={len(query_index_names(path))} backup_count={len(backups(path))}"
    )


async def test_query_index_step_rolls_back_when_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await make_schema_13_1(tmp_path / "v2.db")
    seed_query_index_business_rows(path)
    before = business_counts(path)
    run_sql = upgrade_module._execute

    async def fail_at_pack_owner_index(connection, operation, statement, parameters=None):
        if operation == "创建高频查询索引 ix_pack_jobs_owner_id":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_pack_owner_index)
    with pytest.raises(UpgradeRefused, match="ix_pack_jobs_owner_id") as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    assert str(backups(path)[0]) in str(caught.value)
    assert version_of(path) == (13, 1)
    assert query_index_names(path) == []
    assert business_counts(path) == before

    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    report = await upgrade_to_current(path, now=FIXED_TIME)
    assert report.version == SCHEMA_CURRENT
    assert query_index_names(path) == list(QUERY_INDEXES)
    assert business_counts(path) == before


# ---------- (14,0)：删除两个无写入列 ----------


DEAD_CONTENT_COLUMN = "deleted_at_ms"
DEAD_SHARE_COLUMN = "last_accessed_at_ms"
DEAD_COLUMN_STEP_DESCRIPTION = "删除内容删除时间与分享访问时间死列"


def business_rows(path: Path) -> dict[str, list[tuple[object, ...]]]:
    return {
        table: query(path, statement.replace("COUNT(*)", "*") + " ORDER BY rowid")
        for table, statement in BUSINESS_COUNT_QUERIES.items()
    }


def preserved_business_rows(path: Path) -> dict[str, list[tuple[object, ...]]]:
    rows = business_rows(path)
    excluded = {
        "content_objects": DEAD_CONTENT_COLUMN,
        "share_links": DEAD_SHARE_COLUMN,
    }
    preserved: dict[str, list[tuple[object, ...]]] = {}
    for table, table_rows in rows.items():
        columns = column_names(path, table)
        retained = [
            index
            for index, name in enumerate(columns)
            if name != excluded.get(table)
        ]
        preserved[table] = [tuple(row[index] for index in retained) for row in table_rows]
    preserved["schema_meta"] = query(
        path, "SELECT id, created_at_ms FROM schema_meta ORDER BY id"
    )
    return preserved


def seed_dead_column_rows(path: Path) -> None:
    seed_query_index_business_rows(path)
    execute(
        path,
        "UPDATE content_objects SET deleted_at_ms = id + 100",
        "UPDATE share_links SET last_accessed_at_ms = 900, revoke_reason = 'user-request'",
        "INSERT INTO share_members (share_id, member_id, user_file_id) VALUES (1, 1, 10)",
    )


def table_root_pages(path: Path) -> list[tuple[object, ...]]:
    return query(
        path,
        "SELECT name, rootpage FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('content_objects', 'share_links') ORDER BY name",
    )


def schema_objects_except_target_table_ddl(path: Path) -> list[tuple[object, ...]]:
    return query(
        path,
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' "
        "AND NOT (type = 'table' AND name IN ('content_objects', 'share_links')) "
        "ORDER BY type, name",
    )


async def test_dead_column_upgrade_preserves_rows_backup_and_matches_fresh_schema(
    tmp_path: Path,
) -> None:
    path = await make_schema_13_2(tmp_path / "v2.db")
    seed_dead_column_rows(path)
    assert version_of(path) == (13, 2)
    assert DEAD_CONTENT_COLUMN in column_names(path, "content_objects")
    assert DEAD_SHARE_COLUMN in column_names(path, "share_links")
    full_before = business_rows(path)
    preserved_before = preserved_business_rows(path)
    roots_before = table_root_pages(path)
    objects_before = schema_objects_except_target_table_ddl(path)
    statements: list[str] = []

    with record_statements(statements):
        report = await upgrade_to_current(path, now=FIXED_TIME)

    assert DEAD_CONTENT_COLUMN not in column_names(path, "content_objects")
    assert DEAD_SHARE_COLUMN not in column_names(path, "share_links")
    assert report.changed is True
    assert report.steps == (DEAD_COLUMN_STEP_DESCRIPTION,)
    assert report.version == (14, 0)
    assert version_of(path) == (14, 0)
    assert preserved_business_rows(path) == preserved_before
    assert table_root_pages(path) == roots_before
    assert schema_objects_except_target_table_ddl(path) == objects_before
    assert not any(
        "rename to" in statement
        and ("content_objects" in statement or "share_links" in statement)
        for statement in statements
    )
    assert query(path, "PRAGMA foreign_key_check") == []

    assert report.backup_path is not None
    assert report.backup_path.name == "v2-pre-upgrade-13.2-20261206T023000Z.db"
    assert query(
        report.backup_path, "SELECT schema_version, schema_minor FROM schema_meta"
    ) == [(13, 2)]
    assert business_rows(report.backup_path) == full_before
    assert query(
        report.backup_path, "SELECT id, deleted_at_ms FROM content_objects ORDER BY id"
    ) == [(1, 101), (2, 102)]
    assert query(
        report.backup_path, "SELECT id, last_accessed_at_ms FROM share_links"
    ) == [(1, 900)]
    restored = tmp_path / "restored.db"
    restored.write_bytes(report.backup_path.read_bytes())
    assert business_rows(restored) == full_before
    assert query(restored, "PRAGMA foreign_key_check") == []

    fresh = await make_current(tmp_path / "fresh.db")
    assert DEAD_CONTENT_COLUMN not in column_names(fresh, "content_objects")
    assert DEAD_SHARE_COLUMN not in column_names(fresh, "share_links")
    for table in ("content_objects", "share_links"):
        ddl_sql = "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?"
        assert normalized(query(path, ddl_sql, (table,))[0][0]) == normalized(
            query(fresh, ddl_sql, (table,))[0][0]
        )
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()

    again = await upgrade_to_current(path, now=FIXED_TIME)
    assert again.changed is False
    assert again.steps == ()
    assert backups(path) == [report.backup_path]
    assert preserved_business_rows(path) == preserved_before
    preserved_cells = sum(
        len(row) for rows in preserved_before.values() for row in rows
    )
    print(
        f"DEAD_COLUMN_UPGRADE (13,2)->{report.version} steps={report.steps} "
        f"preserved_cells={preserved_cells} roots={roots_before} "
        f"foreign_key_violations={query(path, 'PRAGMA foreign_key_check')}"
    )
    print(
        f"DEAD_COLUMN_BACKUP path={report.backup_path} restored={restored} "
        "backup_rows_match=True"
    )
    print(
        f"DEAD_COLUMN_UPGRADE_REPLAY changed={again.changed} "
        f"backup_count={len(backups(path))}"
    )


async def test_dead_column_step_is_idempotent_when_reapplied(tmp_path: Path) -> None:
    path = await make_schema_13_2(tmp_path / "v2.db")
    seed_dead_column_rows(path)
    preserved_before = preserved_business_rows(path)
    step = step_at((14, 0))
    await _apply_step_and_write_version(path, step)
    statements: list[str] = []

    with record_statements(statements):
        await _apply_step_and_write_version(path, step)

    assert version_of(path) == (14, 0)
    assert DEAD_CONTENT_COLUMN not in column_names(path, "content_objects")
    assert DEAD_SHARE_COLUMN not in column_names(path, "share_links")
    assert not any("drop column" in statement for statement in statements)
    assert preserved_business_rows(path) == preserved_before
    assert query(path, "PRAGMA foreign_key_check") == []
    print(
        "DEAD_COLUMN_STEP_REPLAY "
        f"drop_count={sum('drop column' in statement for statement in statements)} "
        f"version={version_of(path)}"
    )


async def test_dead_column_step_rolls_back_when_second_drop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await make_schema_13_2(tmp_path / "v2.db")
    seed_dead_column_rows(path)
    full_before = business_rows(path)
    roots_before = table_root_pages(path)
    run_sql = upgrade_module._execute

    async def fail_at_share_drop(connection, operation, statement, parameters=None):
        if operation == "删除 share_links.last_accessed_at_ms 列":
            await run_sql(connection, operation, "INVALID SQL")
            return
        await run_sql(connection, operation, statement, parameters)

    monkeypatch.setattr(upgrade_module, "_execute", fail_at_share_drop)
    with pytest.raises(UpgradeRefused, match="删除 share_links.last_accessed_at_ms 列") as caught:
        await upgrade_to_current(path, now=FIXED_TIME)

    message = str(caught.value)
    assert "(14,0)" in message
    assert DEAD_COLUMN_STEP_DESCRIPTION in message
    created_backups = backups(path)
    assert len(created_backups) == 1
    assert str(created_backups[0]) in message
    assert business_rows(created_backups[0]) == full_before
    assert version_of(path) == (13, 2)
    assert DEAD_CONTENT_COLUMN in column_names(path, "content_objects")
    assert DEAD_SHARE_COLUMN in column_names(path, "share_links")
    assert business_rows(path) == full_before
    assert table_root_pages(path) == roots_before
    assert query(path, "PRAGMA foreign_key_check") == []
    print(
        f"DEAD_COLUMN_ROLLBACK version={version_of(path)} "
        f"content_columns={column_names(path, 'content_objects')} "
        f"share_columns={column_names(path, 'share_links')} "
        f"backup={created_backups[0]}"
    )

    monkeypatch.setattr(upgrade_module, "_execute", run_sql)
    report = await upgrade_to_current(path, now=FIXED_TIME)
    assert report.version == SCHEMA_CURRENT
    assert DEAD_CONTENT_COLUMN not in column_names(path, "content_objects")
    assert DEAD_SHARE_COLUMN not in column_names(path, "share_links")
