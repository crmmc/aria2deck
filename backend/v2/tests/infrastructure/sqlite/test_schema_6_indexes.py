"""schema 5 → schema 6 升级：只新增两条删除候选部分索引。

夹具从 `RELEASED_SCHEMA_5_DDL`（真实 schema 5 库 sqlite_master 原文）建库，
不用当前目标结构减对象推导；目标结构只作为断言对象出现。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from aria2deck.infrastructure.sqlite import upgrade as upgrade_module
from aria2deck.infrastructure.sqlite.bootstrap import (
    SchemaSnapshot,
    _expected_snapshot,
    _snapshot,
    validate_database,
)
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.schema import SCHEMA_VERSION, index_statement
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from aria2deck.infrastructure.sqlite.upgrade import (
    RELEASED_SCHEMA_5_DDL,
    UpgradeRefused,
    _released_schema_5,
    upgrade_database,
)

from .query_plan import capture, explain, full_scans

FIXED_TIME = datetime(2026, 12, 6, 2, 15, tzinfo=UTC)
TOMBSTONE_INDEX = "ix_content_objects_tombstoned"
USERS_INDEX = "ix_users_pending_delete"
PENDING_INDEX = "ix_content_objects_pending_delete"
BUSINESS_TABLES = (
    "users",
    "quota_accounts",
    "sessions",
    "api_tokens",
    "download_sources",
    "download_attempts",
    "attempt_manifests",
    "task_subscriptions",
    "content_objects",
    "content_entries",
    "user_files",
    "share_links",
    "pack_jobs",
    "pack_sources",
    "tracker_cache",
    "download_link_tokens",
)


def rows(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.stem}-pre-status-upgrade-*{path.suffix}"))


async def snapshot_of(path: Path) -> SchemaSnapshot:
    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            return await _snapshot(connection)
    finally:
        await database.close()


def _settings_row() -> tuple[object, ...]:
    # schema 5 的 app_settings 列顺序（已删隐藏扩展名列、测试限流列已改名）。
    return (
        1,
        "Aria2Deck",
        1000,
        500,
        "http://127.0.0.1:6800/jsonrpc",
        None,
        300,
        "tar.zst",
        9,
        30,
        1,
        2,
        30,
        '["udp://tracker.example:80"]',
        "[]",
        0,
        '{"per_ip_connections":7,"per_link_connections":3}',
        11,
        601,
        301,
        31,
        61,
        31,
        31,
        37,
        601,
        121,
        61,
        99,
    )


def make_schema_5(path: Path) -> Path:
    """按已发布 schema 5 的 DDL 原文建库并灌入一行真实业务数据。"""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        for statement in RELEASED_SCHEMA_5_DDL:
            connection.execute(statement)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            "INSERT INTO schema_meta (id, schema_version, created_at_ms) VALUES (1, 5, 0)"
        )
        connection.executescript(
            """
            INSERT INTO app_settings VALUES (
                1, 'Aria2Deck', 1000, 500, 'http://127.0.0.1:6800/jsonrpc', NULL, 300,
                'tar.zst', 9, 30, 1, 2, 30, '["udp://tracker.example:80"]', '[]', 0,
                '{"per_ip_connections":7,"per_link_connections":3}', 11, 601, 301, 31, 61,
                31, 31, 37, 601, 121, 61, 99
            );
            INSERT INTO tracker_cache (id, merged_json, remote_json, refresh_status,
                failed_urls_json, updated_at_ms) VALUES (1, '[]', '[]', 'success', '[]', 99);
            INSERT INTO users (id, username, username_key, password_hash, is_admin,
                quota_bytes, is_initial_password, status, credential_generation,
                pending_delete, delete_retry_count, created_at_ms, updated_at_ms)
            VALUES (1, 'admin', 'admin', 'hash-1', 1, 5000, 0, 'active', 1, 0, 0, 10, 10);
            INSERT INTO users (id, username, username_key, password_hash, is_admin,
                quota_bytes, is_initial_password, status, credential_generation,
                pending_delete, delete_retry_count, created_at_ms, updated_at_ms)
            VALUES (2, 'leaving', 'leaving', 'hash-2', 0, 5000, 0, 'active', 1, 1, 0, 10, 10);
            INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path,
                deletion_state, delete_retry_count, created_at_ms, updated_at_ms)
            VALUES (1, 'key-1', 'file', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 10, 'objects/1', 'active', 0, 10, 10);
            INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path,
                deletion_state, delete_retry_count, created_at_ms, updated_at_ms)
            VALUES (2, 'key-2', 'file', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 20, 'objects/2', 'pending_delete', 0, 10, 10);
            INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path,
                deletion_state, delete_retry_count, tombstone_path, created_at_ms, updated_at_ms)
            VALUES (3, 'key-3', 'file', 'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc', 30, 'objects/3', 'tombstoned', 1, 'trash/3', 10, 10);
            """
        )
    finally:
        connection.close()
    return path


# ---------- 快照锚定 ----------


async def test_released_schema_5_matches_a_database_built_from_its_own_ddl(
    tmp_path: Path,
) -> None:
    """快照常量必须能原样建出一份结构：既不能手写近似文本，也不能跟着目标漂移。"""
    path = make_schema_5(tmp_path / "v5.db")
    assert await snapshot_of(path) == await _released_schema_5()


def test_target_structure_is_released_schema_5_plus_exactly_two_indexes() -> None:
    """目标相对已发布 schema 5 只允许差本任务声明的两条部分索引。"""

    async def snapshots() -> tuple[SchemaSnapshot, SchemaSnapshot]:
        return await _released_schema_5(), await _expected_snapshot()

    import asyncio

    released, target = asyncio.run(snapshots())
    assert released.tables == target.tables
    assert released.triggers == target.triggers
    assert set(target.indexes) - set(released.indexes) == {TOMBSTONE_INDEX, USERS_INDEX}
    assert set(released.indexes) - set(target.indexes) == set()
    for name, structure in released.indexes.items():
        assert target.indexes[name] == structure


def test_new_indexes_are_partial_and_match_their_predicates() -> None:
    tombstone_sql = index_statement(TOMBSTONE_INDEX)
    users_sql = index_statement(USERS_INDEX)
    assert "WHERE deletion_state = 'tombstoned'" in tombstone_sql
    assert "WHERE pending_delete IS 1" in users_sql


# ---------- 5 → 6 主路径 ----------


async def test_schema_5_upgrades_to_6_adding_only_the_two_indexes(tmp_path: Path) -> None:
    path = make_schema_5(tmp_path / "v5.db")
    before_rows = {
        table: rows(path, f'SELECT * FROM "{table}"')  # noqa: S608  # 表名取自本文件常量
        for table in BUSINESS_TABLES
    }

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_VERSION == 6
    assert report.backup_path is not None
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    for table in BUSINESS_TABLES:
        assert rows(path, f'SELECT * FROM "{table}"') == before_rows[table]  # noqa: S608
    assert rows(
        path, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)",
        (TOMBSTONE_INDEX, USERS_INDEX),
    ) == [(2,)]
    assert rows(path, "PRAGMA foreign_key_check") == []
    assert rows(path, "PRAGMA integrity_check") == [("ok",)]

    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()
    assert await snapshot_of(path) == await _expected_snapshot()


async def test_upgrade_creates_a_backup_at_the_pre_upgrade_version(tmp_path: Path) -> None:
    path = make_schema_5(tmp_path / "v5.db")

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.backup_path is not None
    assert backups(path) == [report.backup_path]
    assert rows(report.backup_path, "SELECT schema_version FROM schema_meta") == [(5,)]
    assert rows(
        report.backup_path,
        "SELECT COUNT(*) FROM sqlite_master WHERE name IN (?, ?)",
        (TOMBSTONE_INDEX, USERS_INDEX),
    ) == [(0,)]


async def test_repeating_the_upgrade_never_applies_step_six_twice(tmp_path: Path) -> None:
    path = make_schema_5(tmp_path / "v5.db")

    first = await upgrade_database(path, now=FIXED_TIME)
    second = await upgrade_database(path, now=FIXED_TIME)

    assert first.changed is True
    assert second.changed is False
    assert second.backup_path is None
    assert second.version == 6
    # 重跑不会因「index already exists」失败：已经在 6 的库走的是纯校验分支。
    assert len(backups(path)) == 1
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]


async def test_schema_1_chain_reaches_schema_6(tmp_path: Path) -> None:
    """1→2→3→4→5→6：每一级都把版本写成自己的发布值，链条末端落在 6。"""
    from tests.infrastructure.sqlite.test_account_status_upgrade import make_schema_1

    path = await make_schema_1(tmp_path / "v1.db")
    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == 6
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert await snapshot_of(path) == await _expected_snapshot()
    assert rows(
        path,
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)",
        (TOMBSTONE_INDEX, USERS_INDEX),
    ) == [(2,)]


async def test_step_six_failure_rolls_back_and_leaves_a_valid_schema_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二条索引建失败时整体回滚：不留下半套索引，版本停在 5。"""
    path = make_schema_5(tmp_path / "v5.db")

    real_index_statement = upgrade_module.index_statement
    calls: list[str] = []

    def flaky_index_statement(name: str) -> str:
        calls.append(name)
        if name == USERS_INDEX:
            raise RuntimeError("模拟第二条索引写入失败")
        return real_index_statement(name)

    monkeypatch.setattr(upgrade_module, "index_statement", flaky_index_statement)
    with pytest.raises(UpgradeRefused):
        await upgrade_database(path, now=FIXED_TIME)
    monkeypatch.undo()

    assert calls == [TOMBSTONE_INDEX, USERS_INDEX]
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(5,)]
    assert rows(
        path,
        "SELECT COUNT(*) FROM sqlite_master WHERE name IN (?, ?)",
        (TOMBSTONE_INDEX, USERS_INDEX),
    ) == [(0,)]
    assert await snapshot_of(path) == await _released_schema_5()

    # 回滚后重跑能正常升到 6。
    assert (await upgrade_database(path, now=FIXED_TIME)).changed is True
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]


async def test_schema_5_structural_drift_is_refused_without_writing(tmp_path: Path) -> None:
    """源结构漂移一律拒绝：多出的列不在发布快照里。"""
    path = make_schema_5(tmp_path / "v5.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute("ALTER TABLE users ADD COLUMN rogue TEXT")
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match="已发布的 schema 5 定义"):
        await upgrade_database(path, now=FIXED_TIME)

    assert path.read_bytes() == before
    assert backups(path) == []
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(5,)]


async def test_schema_5_with_a_stray_index_is_refused(tmp_path: Path) -> None:
    """多建一条索引同样属于漂移：升级不做「顺手兼容」。"""
    path = make_schema_5(tmp_path / "v5.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE INDEX ix_rogue ON users (username)")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(UpgradeRefused, match="已发布的 schema 5 定义"):
        await upgrade_database(path, now=FIXED_TIME)


async def test_step_six_refuses_when_foreign_keys_are_already_broken(
    tmp_path: Path,
) -> None:
    """同事务外键检查是最后一道闸门：源库已有外键损坏时拒绝提交并回滚。"""
    path = make_schema_5(tmp_path / "v5.db")
    # 外键约束只在启用时强制；这里直接写一条悬空引用模拟「以前落进来的坏行」。
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
            "VALUES (999, 1, 424242, 'ghost.bin', 10)"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(UpgradeRefused, match="外键校验失败"):
        await upgrade_database(path, now=FIXED_TIME)

    assert rows(path, "SELECT schema_version FROM schema_meta") == [(5,)]
    assert rows(
        path,
        "SELECT COUNT(*) FROM sqlite_master WHERE name IN (?, ?)",
        (TOMBSTONE_INDEX, USERS_INDEX),
    ) == [(0,)]
    assert await snapshot_of(path) == await _released_schema_5()


# ---------- 升级后的索引确实被真实仓储语句选中 ----------

# 规模要大到计划器确实会评估索引：行数太少时无论有没有部分索引都直接扫完全表。
_SCALED_ROWS = 4000

_SEED_SQL = """
INSERT INTO content_objects (content_key, kind, digest, size, storage_path,
    deletion_state, delete_retry_count, tombstone_path, created_at_ms, updated_at_ms)
WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total)
SELECT 'scaled-' || v, 'file', printf('%064x', v + 100000), 10, 'objects/scaled-' || v,
       CASE WHEN v % 50 = 0 THEN 'tombstoned'
            WHEN v % 25 = 0 THEN 'pending_delete' ELSE 'active' END,
       0, CASE WHEN v % 50 = 0 THEN 'trash/scaled-' || v ELSE NULL END, 10, 10
FROM seq;

INSERT INTO users (username, username_key, password_hash, is_admin, quota_bytes,
    is_initial_password, status, credential_generation, pending_delete,
    delete_retry_count, created_at_ms, updated_at_ms)
WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total)
SELECT 'scaled-user-' || v, 'scaled-user-' || v, 'hash', 0, 5000, 0, 'active', 1,
       CASE WHEN v % 7 = 0 THEN 1 ELSE 0 END, 0, 10, 10
FROM seq;

INSERT INTO pack_jobs (owner_id, status, step_progress, pack_format, output_name,
    source_size, reserved_bytes, physical_reserved_bytes, delete_source,
    cleanup_pending, retry_count, next_attempt_at_ms, created_at_ms, updated_at_ms)
WITH RECURSIVE seq(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM seq WHERE v < :total)
SELECT 1, CASE WHEN v % 2 = 0 THEN 'pending' ELSE 'failed' END,
       0, 'zip', 'job-' || v || '.zip', 1, 1, 1, 0, 0, 0, NULL, 10, 10
FROM seq;
"""


def _seed_scaled(path: Path) -> None:
    """按生产型分布灌数据：候选只占总量一小部分，全表扫描要为绝大多数无关行付代价。"""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(_SEED_SQL.replace(":total", str(_SCALED_ROWS)))
        connection.commit()
    finally:
        connection.close()


async def _plans_of_real_statements(
    database: SQLiteDatabase, repository_statement: Callable[[AsyncConnection], Awaitable[object]]
) -> list[str]:
    """跑一次真实仓储方法，返回它下发的每条语句的执行计划。"""

    async def run() -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await repository_statement(uow.connection)

    statements = await capture(database, run)
    async with database.connection() as connection:
        plans = [await explain(connection, statement) for statement in statements]
    return [line for plan in plans for line in plan]


async def test_upgraded_indexes_are_used_by_real_repository_queries(tmp_path: Path) -> None:
    """迁移交付的索引必须对运行期真实语句生效，且这些查询都不再整表扫描。

    手写简化 SQL 做 EXPLAIN 会掩盖运行期实际绑定了什么：部分索引要求查询谓词与
    索引谓词精确匹配，`IN (?, ?)` 这种绑定列表不匹配字面量谓词。因此这里升级一份
    schema 5 库、灌入生产型分布，再对仓储真正下发的语句与参数做 EXPLAIN。
    """
    path = make_schema_5(tmp_path / "v5.db")
    await upgrade_database(path, now=FIXED_TIME)
    _seed_scaled(path)

    database = SQLiteDatabase(path)
    try:
        deletion = await _plans_of_real_statements(
            database,
            lambda connection: ContentRepository(connection).list_deletion_candidates(
                owner="worker-a", now_ms=10_000
            ),
        )
        pending_users = await _plans_of_real_statements(
            database, lambda connection: AccountRepository(connection).list_pending_users()
        )
        pack_dispatch = await _plans_of_real_statements(
            database,
            lambda connection: PackRepository(connection).claim_next_pending(now_ms=10_000),
        )
    finally:
        await database.close()

    assert any(TOMBSTONE_INDEX in line for line in deletion), deletion
    assert any(PENDING_INDEX in line for line in deletion), deletion
    assert any(USERS_INDEX in line for line in pending_users), pending_users
    assert any("ix_pack_jobs_dispatch" in line for line in pack_dispatch), pack_dispatch
    for plan in (deletion, pending_users, pack_dispatch):
        assert full_scans(plan) == [], plan


async def test_tombstoned_query_no_longer_scans_the_whole_table(tmp_path: Path) -> None:
    """AC3：拆分后 tombstoned 分支的计划里不能再出现整表 SCAN。"""
    path = make_schema_5(tmp_path / "v5.db")
    await upgrade_database(path, now=FIXED_TIME)

    plan = [
        str(row[-1])
        for row in rows(
            path,
            "EXPLAIN QUERY PLAN SELECT id, deletion_state, storage_path, tombstone_path "
            "FROM content_objects WHERE deletion_state = 'tombstoned'",
        )
    ]

    assert plan[0].startswith("SEARCH content_objects USING INDEX"), plan
    assert TOMBSTONE_INDEX in plan[0], plan


async def test_upgraded_database_keeps_accepting_writes(tmp_path: Path) -> None:
    """索引不影响写入：升级后新建内容对象与待删除用户都成功。"""
    path = make_schema_5(tmp_path / "v5.db")
    await upgrade_database(path, now=FIXED_TIME)

    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            await connection.execute(
                text(
                    "INSERT INTO content_objects (id, content_key, kind, digest, size, "
                    "storage_path, deletion_state, delete_retry_count, tombstone_path, "
                    "created_at_ms, updated_at_ms) "
                    "VALUES (4, 'key-4', 'file', 'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd', 40, 'objects/4', 'tombstoned', 0, "
                    "'trash/4', 10, 10)"
                )
            )
            await connection.commit()
            stored = (
                await connection.execute(
                    text("SELECT COUNT(*) FROM content_objects WHERE deletion_state = 'tombstoned'")
                )
            ).scalar_one()
    finally:
        await database.close()

    assert stored == 2
