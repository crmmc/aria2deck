"""schema 4 → schema 5 升级：删死设置列、收敛连接键、重建 content_objects 去读租约。

夹具全部从 `RELEASED_SCHEMA_4_DDL`（真实 schema 4 库的 sqlite_master 原文）建库，
不用当前目标结构减对象推导；目标结构只作为断言对象出现。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

from aria2deck.infrastructure.sqlite import upgrade as upgrade_module
from aria2deck.infrastructure.sqlite.bootstrap import (
    SchemaSnapshot,
    _expected_snapshot,
    _normalized_sql,
    _snapshot,
    initialize_database,
    validate_database,
)
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.schema import (
    SCHEMA_VERSION,
    create_table_statement,
    index_statement,
)
from aria2deck.infrastructure.sqlite.upgrade import (
    RELEASED_SCHEMA_4_DDL,
    UpgradeRefused,
    _released_schema_4,
    upgrade_database,
)

FIXED_TIME = datetime(2026, 12, 5, 1, 30, tzinfo=UTC)
APP_SETTINGS = "app_settings"
CONTENT_OBJECTS = "content_objects"
CONTENT_INDEX = "ix_content_objects_pending_delete"
COPY_TABLE = "_content_objects_schema_4"
DIGEST = "ab" * 32
OTHER_DIGEST = "cd" * 32
THIRD_DIGEST = "ef" * 32
HASH = "pbkdf2_sha256$120000$00112233445566778899aabbccddeeff$" + "11" * 32
SECOND_HASH = "pbkdf2_sha256$120000$ffeeddccbbaa99887766554433221100$" + "22" * 32
# schema 4 库里的两个旧连接键，迁移必须把它们换成 per_ip / per_link。
OLD_LIMITS = (
    '{"authenticated_per_user_connections":7,'
    '"authenticated_per_file_connections":3,'
    '"anonymous_total_connections":9}'
)
NEW_LIMITS = {
    "per_ip_connections": 7,
    "per_link_connections": 3,
    "anonymous_total_connections": 9,
}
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


def column_names(path: Path, table: str) -> list[str]:
    return [str(row[1]) for row in rows(path, f"PRAGMA table_info({table})")]


def backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.stem}-pre-status-upgrade-*{path.suffix}"))


def ddl_of(path: Path, table: str) -> str:
    (statement,) = rows(
        path, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    )[0]
    return str(statement)


def stored_limits(path: Path) -> object:
    (raw,) = rows(path, "SELECT download_connection_limits_json FROM app_settings")[0]
    return json.loads(str(raw))


async def snapshot_of(path: Path) -> SchemaSnapshot:
    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            return await _snapshot(connection)
    finally:
        await database.close()


def build_from_ddl(path: Path, statements: tuple[str, ...], *, version: int) -> None:
    """按已发布 DDL 原文建库；WAL 与真实部署一致，失败用例才能按字节比对。"""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        for statement in statements:
            connection.execute(statement)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            "INSERT INTO schema_meta (id, schema_version, created_at_ms) VALUES (1, ?, 0)",
            (version,),
        )
    finally:
        connection.close()


def seed(path: Path, *, limits_json: str = OLD_LIMITS, test_rate_limit: int = 37) -> None:
    """每个既有表都灌入真实行：升级只允许改结构与设置，不许动业务数据。"""
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO app_settings (id, site_title, max_task_size, min_free_disk, aria2_rpc_url, "
            "aria2_rpc_secret_ciphertext, aria2_bt_stop_timeout_seconds, hidden_file_extensions_json, "
            "pack_format, pack_compression_level, ws_reconnect_max_delay_seconds, "
            "ws_reconnect_jitter_seconds, ws_reconnect_factor, history_retention_days, "
            "tracker_fixed_list_json, tracker_remote_urls_json, tracker_refresh_interval_minutes, "
            "download_connection_limits_json, account_security_rate_limit, "
            "authenticated_api_rate_limit, public_api_rate_limit, share_access_rate_limit, "
            "create_task_rate_limit, create_torrent_rate_limit, create_pack_rate_limit, "
            "aria2_test_rate_limit, rpc_rate_limit, file_search_rate_limit, create_share_rate_limit, "
            "updated_at_ms) VALUES (1, 'Aria2Deck', 1000, 500, 'http://127.0.0.1:6800/jsonrpc', NULL, "
            "300, '[\".tmp\",\".part\"]', 'tar.zst', 9, 30, 1, 2, 30, '[\"udp://tracker.example:80\"]', "
            "'[]', 0, ?, 11, 601, 301, 31, 61, 31, 31, ?, 601, 121, 61, 99)",
            (limits_json, test_rate_limit),
        )
        connection.execute(
            "INSERT INTO tracker_cache (id, merged_json, remote_json, refresh_status, failed_urls_json, "
            "updated_at_ms) VALUES (1, '[\"udp://tracker.example:80\"]', '[]', 'success', '[]', 99)"
        )
        connection.execute(
            "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
            "is_initial_password, status, credential_generation, pending_delete, "
            "delete_retry_count, created_at_ms, updated_at_ms) "
            "VALUES (1, 'admin', 'admin', ?, 1, 5000, 0, 'active', 2, 0, 0, 10, 10)",
            (HASH,),
        )
        connection.execute(
            "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
            "is_initial_password, status, credential_generation, pending_delete, "
            "delete_retry_count, created_at_ms, updated_at_ms) "
            "VALUES (2, 'second', 'second', ?, 0, 5000, 0, 'locked', 1, 0, 0, 10, 10)",
            (SECOND_HASH,),
        )
        connection.execute(
            "INSERT INTO quota_accounts (user_id, used_bytes, reserved_bytes, revision, updated_at_ms) "
            "VALUES (1, 100, 20, 3, 10)"
        )
        connection.execute(
            "INSERT INTO sessions (id, user_id, credential_generation, created_at_ms, expires_at_ms) "
            "VALUES ('session-1', 1, 2, 1, 1000000000000)"
        )
        connection.execute(
            "INSERT INTO api_tokens (id, user_id, name, token_digest, prefix, created_at_ms) "
            "VALUES (1, 1, 'cli', 'token-digest', 'prefix', 1)"
        )
        connection.execute(
            "INSERT INTO download_sources (id, kind, resource_key, payload_json, options_json, "
            "display_name, created_at_ms) VALUES (1, 'http', 'rk-1', '{}', '{}', 'a.bin', 10)"
        )
        connection.execute(
            "INSERT INTO download_attempts (id, source_id, resource_key, gid, status, "
            "completed_content_id, submission_state, completed_length, physical_reserved_bytes, "
            "created_at_ms, updated_at_ms) "
            "VALUES (1, 1, 'rk-1', 'gid-1', 'completed', 1, 'submitted', 10, 10, 10, 10)"
        )
        connection.execute(
            "INSERT INTO attempt_manifests (attempt_id, files_json, created_at_ms) "
            "VALUES (1, '[{\"path\": \"a.bin\", \"size\": 10}]', 10)"
        )
        connection.execute(
            "INSERT INTO task_subscriptions (id, attempt_id, user_id, status, reserved_bytes, "
            "display_name, created_at_ms, updated_at_ms) "
            "VALUES (1, 1, 1, 'completed', 0, 'a.bin', 10, 10)"
        )
        connection.execute(
            "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
            "deletion_state, read_leases, delete_retry_count, created_at_ms, updated_at_ms) "
            "VALUES (1, 'content-key-1', 'file', ?, 10, 'objects/1', 'active', 5, 0, 10, 10)",
            (DIGEST,),
        )
        connection.execute(
            "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
            "deletion_state, read_leases, delete_retry_count, tombstone_path, created_at_ms, "
            "updated_at_ms, deleted_at_ms) "
            "VALUES (2, 'content-key-2', 'file', ?, 20, 'objects/2', 'tombstoned', 0, 1, "
            "'trash/2', 10, 10, 20)",
            (OTHER_DIGEST,),
        )
        connection.execute(
            "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
            "deletion_state, read_leases, delete_retry_count, next_delete_attempt_at_ms, "
            "created_at_ms, updated_at_ms) "
            "VALUES (3, 'content-key-3', 'directory', ?, 30, 'objects/3', 'pending_delete', 0, 0, "
            "500, 10, 10)",
            (THIRD_DIGEST,),
        )
        connection.execute(
            "INSERT INTO content_entries (id, content_id, parent_path, name, path, entry_kind, size) "
            "VALUES (1, 3, '', 'inner.bin', 'inner.bin', 'file', 30)"
        )
        connection.execute(
            "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
            "VALUES (1, 1, 1, 'a.bin', 10)"
        )
        connection.execute(
            "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
            "VALUES (2, 2, 2, 'b.bin', 10)"
        )
        connection.execute(
            "INSERT INTO share_links (id, code, owner_id, user_file_id, file_name, file_size, "
            "file_kind, content_key, download_count, created_at_ms) "
            "VALUES (1, 'code-1', 1, 1, 'a.bin', 10, 'file', 'content-key-1', 0, 10)"
        )
        connection.execute(
            "INSERT INTO share_links (id, code, owner_id, user_file_id, file_name, file_size, "
            "file_kind, content_key, password_hash, max_downloads, download_count, created_at_ms) "
            "VALUES (2, 'code-2', 2, 2, 'b.bin', 20, 'file', 'content-key-2', 'secret-hash', 10, 2, 10)"
        )
        connection.execute(
            "INSERT INTO pack_jobs (id, owner_id, status, step_progress, pack_format, output_name, "
            "source_size, reserved_bytes, physical_reserved_bytes, prepared_path, prepared_size, "
            "prepared_digest, output_content_id, delete_source, cleanup_pending, retry_count, "
            "created_at_ms, updated_at_ms) "
            "VALUES (1, 1, 'done', 100, 'zip', 'pack.zip', 10, 0, 0, 'packs/1.zip', 10, ?, 1, 0, 0, "
            "0, 10, 10)",
            (DIGEST,),
        )
        connection.execute(
            "INSERT INTO pack_jobs (id, owner_id, status, step_progress, pack_format, output_name, "
            "source_size, reserved_bytes, physical_reserved_bytes, delete_source, cleanup_pending, "
            "retry_count, created_at_ms, updated_at_ms) "
            "VALUES (2, 2, 'pending', 0, 'tar.zst', 'pending.tar.zst', 20, 0, 0, 1, 0, 0, 10, 10)"
        )
        connection.execute(
            "INSERT INTO pack_sources (id, pack_id, source_user_file_id, source_content_id, "
            "content_key, display_name, source_created_at_ms, source_size, cleanup_status) "
            "VALUES (1, 1, 1, 1, 'content-key-1', 'a.bin', 10, 10, 'kept')"
        )
        connection.execute(
            "INSERT INTO download_link_tokens (token_digest, user_id, file_id, path, "
            "credential_generation, issued_at_ms, last_used_ms, max_expires_at_ms) "
            "VALUES (?, 1, 1, NULL, 2, 1000, 1000, 1000000000)",
            (DIGEST,),
        )
        connection.commit()
    finally:
        connection.close()


def make_schema_4(
    path: Path, *, seed_library: bool = True, **seed_kwargs: str | int
) -> Path:
    build_from_ddl(path, RELEASED_SCHEMA_4_DDL, version=4)
    if seed_library:
        seed(path, **seed_kwargs)  # type: ignore[arg-type]
    return path


async def source_version_database(path: Path, version: int) -> Path:
    """按目标源版本造库：1/2/3 复用已发布链的夹具，4 用真实 schema 4 DDL。"""
    if version == 1:
        from tests.infrastructure.sqlite.test_account_status_upgrade import make_schema_1

        return await make_schema_1(path)
    if version == 2:
        from tests.infrastructure.sqlite.test_manifest_upgrade import make_schema_2

        return await make_schema_2(path)
    if version == 3:
        from tests.infrastructure.sqlite.test_download_link_tokens import make_schema_3

        return await make_schema_3(path)
    return make_schema_4(path)


# ---------- 快照锚定 ----------


async def test_released_schema_4_matches_a_database_built_from_its_own_ddl(tmp_path: Path) -> None:
    """快照常量必须能原样建出一份结构：既不能手写近似文本，也不能跟着目标漂移。"""
    path = make_schema_4(tmp_path / "v4.db", seed_library=False)
    assert await snapshot_of(path) == await _released_schema_4()


def test_target_ddl_is_released_schema_4_with_only_the_cleanup_edits() -> None:
    """目标 DDL 相对已发布 schema 4 只能差本任务声明的删列与改名。"""
    released_settings = next(
        statement for statement in RELEASED_SCHEMA_4_DDL if "CREATE TABLE app_settings" in statement
    )
    expected_settings = "\n".join(
        line.replace("aria2_test_rate_limit", "aria2_connection_test_rate_limit")
        for line in released_settings.splitlines()
        if "hidden_file_extensions_json" not in line
    )
    assert _normalized_sql(create_table_statement(APP_SETTINGS)) == _normalized_sql(
        expected_settings
    )

    released_content = next(
        statement
        for statement in RELEASED_SCHEMA_4_DDL
        if "CREATE TABLE content_objects" in statement
    )
    expected_content = "\n".join(
        line for line in released_content.splitlines() if "read_leases" not in line
    )
    assert _normalized_sql(create_table_statement(CONTENT_OBJECTS)) == _normalized_sql(
        expected_content
    )
    assert _normalized_sql(index_statement(CONTENT_INDEX)) in {
        _normalized_sql(statement) for statement in RELEASED_SCHEMA_4_DDL
    }


async def test_schema_1_chain_reaches_released_schema_4(tmp_path: Path) -> None:
    """schema 1 经 2→3→4 之后必须逐项等于已发布 schema 4，快照才算锚在真实链条上。"""
    path = await source_version_database(tmp_path / "v1.db", 1)
    for step in (
        upgrade_module._apply_schema_2,
        upgrade_module._apply_schema_3,
        upgrade_module._apply_schema_4,
    ):
        await upgrade_module._apply_step(path, step)
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert await snapshot_of(path) == await _released_schema_4()


# ---------- 4 → 5 主路径 ----------


async def test_schema_4_upgrades_to_5_preserving_every_business_row(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    before_content_columns = column_names(path, CONTENT_OBJECTS)
    before_rows = {
        table: rows(path, f'SELECT * FROM "{table}"')  # noqa: S608  # 表名取自本文件的内部常量
        for table in BUSINESS_TABLES
    }
    content_without_read_leases = [
        tuple(
            value
            for value, column in zip(row, before_content_columns, strict=True)
            if column != "read_leases"
        )
        for row in before_rows[CONTENT_OBJECTS]
    ]

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_VERSION == 6
    assert (report.active_accounts, report.locked_accounts) == (1, 1)
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert rows(
        path, f'SELECT * FROM "{CONTENT_OBJECTS}" ORDER BY id'  # noqa: S608  # 内部常量表名
    ) == content_without_read_leases
    for table in BUSINESS_TABLES:
        if table == CONTENT_OBJECTS:
            continue
        assert rows(path, f'SELECT * FROM "{table}"') == before_rows[table]  # noqa: S608
    # content_objects 的 inbound 外键引用必须仍然指向现存行。
    assert rows(path, "SELECT completed_content_id FROM download_attempts") == [(1,)]
    assert rows(path, "SELECT content_id FROM content_entries") == [(3,)]
    assert rows(path, "SELECT output_content_id FROM pack_jobs WHERE id = 1") == [(1,)]
    assert rows(path, "PRAGMA foreign_key_check") == []
    assert rows(path, "PRAGMA integrity_check") == [("ok",)]


async def test_cleanup_leaves_no_dead_column_and_restores_the_pending_delete_index(
    tmp_path: Path,
) -> None:
    path = make_schema_4(tmp_path / "v4.db")

    await upgrade_database(path, now=FIXED_TIME)

    settings_columns = column_names(path, APP_SETTINGS)
    assert "hidden_file_extensions_json" not in settings_columns
    assert "aria2_test_rate_limit" not in settings_columns
    assert "aria2_connection_test_rate_limit" in settings_columns
    assert rows(path, "SELECT aria2_connection_test_rate_limit FROM app_settings") == [(37,)]
    # 其它设置值必须原样保留。
    assert rows(
        path,
        "SELECT site_title, max_task_size, min_free_disk, pack_format, pack_compression_level, "
        "history_retention_days, tracker_fixed_list_json, account_security_rate_limit, "
        "updated_at_ms FROM app_settings",
    ) == [
        ("Aria2Deck", 1000, 500, "tar.zst", 9, 30, '["udp://tracker.example:80"]', 11, 99)
    ]
    assert column_names(path, CONTENT_OBJECTS).count("read_leases") == 0
    assert "ck_content_read_leases" not in ddl_of(path, CONTENT_OBJECTS)
    assert rows(
        path, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = ?", (CONTENT_INDEX,)
    ) == [(1,)]
    assert rows(path, "SELECT COUNT(*) FROM sqlite_master WHERE name = ?", (COPY_TABLE,)) == [(0,)]

    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()
    assert await snapshot_of(path) == await _expected_snapshot()


async def test_pending_delete_index_still_selects_the_pending_row(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    await upgrade_database(path, now=FIXED_TIME)

    plan = rows(
        path,
        "EXPLAIN QUERY PLAN SELECT id FROM content_objects WHERE deletion_state = "
        "'pending_delete' AND next_delete_attempt_at_ms <= 1000",
    )
    assert any(CONTENT_INDEX in str(row[-1]) for row in plan)


async def test_settings_old_connection_keys_are_converted_to_the_new_names(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")

    await upgrade_database(path, now=FIXED_TIME)

    assert stored_limits(path) == NEW_LIMITS


async def test_same_value_duplicate_keys_converge_to_one_new_key(tmp_path: Path) -> None:
    path = make_schema_4(
        tmp_path / "v4.db",
        limits_json=(
            '{"authenticated_per_user_connections":7,"per_ip_connections":7,'
            '"total_connections":100}'
        ),
    )

    await upgrade_database(path, now=FIXED_TIME)

    assert stored_limits(path) == {"per_ip_connections": 7, "total_connections": 100}


async def test_backup_keeps_the_schema_4_structure_and_values(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.backup_path is not None and report.backup_path.is_file()
    assert report.backup_path.name == "v4-pre-status-upgrade-20261205T013000Z.db"
    backup = report.backup_path
    assert rows(backup, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert "hidden_file_extensions_json" in column_names(backup, APP_SETTINGS)
    assert "aria2_test_rate_limit" in column_names(backup, APP_SETTINGS)
    assert "read_leases" in column_names(backup, CONTENT_OBJECTS)
    assert rows(backup, "SELECT aria2_test_rate_limit FROM app_settings") == [(37,)]
    assert rows(backup, "SELECT download_connection_limits_json FROM app_settings") == [(OLD_LIMITS,)]
    assert await snapshot_of(backup) == await _released_schema_4()


async def test_repeating_the_upgrade_never_applies_step_five_twice(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    first = await upgrade_database(path, now=FIXED_TIME)
    assert first.backup_path is not None

    second = await upgrade_database(path, now=FIXED_TIME)

    assert second.changed is False
    assert second.backup_path is None
    assert second.version == 6
    assert len(backups(path)) == 1
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert stored_limits(path) == NEW_LIMITS


# ---------- 写入前拒绝 ----------


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("CREATE TABLE rogue_table(id INTEGER PRIMARY KEY)", "表集合"),
        (f"ALTER TABLE {APP_SETTINGS} ADD COLUMN rogue TEXT", APP_SETTINGS),
        (f"ALTER TABLE {CONTENT_OBJECTS} ADD COLUMN rogue TEXT", CONTENT_OBJECTS),
        ("DROP TRIGGER trg_share_links_count_monotonic", "索引或触发器"),
        (f"DROP INDEX {CONTENT_INDEX}", "索引或触发器"),
    ],
)
async def test_schema_4_structural_drift_is_refused_without_writing(
    tmp_path: Path, statement: str, message: str
) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute(statement)
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match=message):
        await upgrade_database(path, now=FIXED_TIME)

    assert path.read_bytes() == before
    assert backups(path) == []
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert "read_leases" in column_names(path, CONTENT_OBJECTS)


@pytest.mark.parametrize(
    ("limits_json", "message"),
    [
        ("not-json", "不是合法 JSON"),
        ("[]", "不是 JSON 对象"),
        ('{"total_connections":"4"}', "不是整数值"),
        ('{"total_connections":true}', "不是整数值"),
        ('{"total_connections":1.5}', "不是整数值"),
        ('{"total_connections":null}', "不是整数值"),
        ('{"total_connections":-1}', r"超出 0\.\.1000"),
        ('{"total_connections":1001}', r"超出 0\.\.1000"),
        ('{"per_ip_connections":1,"authenticated_per_user_connections":2}', "冲突字段"),
        ('{"per_link_connections":1,"authenticated_per_file_connections":2}', "冲突字段"),
        ('{"http":4}', "未知字段"),
    ],
)
async def test_invalid_settings_are_refused_before_the_backup_is_created(
    tmp_path: Path, limits_json: str, message: str
) -> None:
    path = make_schema_4(tmp_path / "v4.db", limits_json=limits_json)
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match=message):
        await upgrade_database(path, now=FIXED_TIME)

    assert backups(path) == []
    assert path.read_bytes() == before
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert "read_leases" in column_names(path, CONTENT_OBJECTS)


@pytest.mark.parametrize("key", [1, 2.5, None, True])
def test_non_string_settings_keys_are_refused(key: object) -> None:
    """JSON 对象键不一定是字符串（数字/布尔键解析后仍非字符串）：必须在写库前拒绝。"""
    with pytest.raises(UpgradeRefused, match="非字符串键"):
        upgrade_module._convert_connection_limits({key: 1})


def test_non_object_settings_payload_is_refused() -> None:
    for parsed in ([], "x", 4, None):
        with pytest.raises(UpgradeRefused, match="不是 JSON 对象"):
            upgrade_module._convert_connection_limits(parsed)


async def test_missing_settings_singleton_is_refused_before_writing(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"DELETE FROM {APP_SETTINGS}")  # noqa: S608  # 内部常量表名
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match="缺少单行配置记录"):
        await upgrade_database(path, now=FIXED_TIME)

    assert backups(path) == []
    assert path.read_bytes() == before
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]


@pytest.mark.parametrize("version", [1, 2, 3, 4])
async def test_any_source_version_rejects_conflicting_limits_before_the_backup(
    tmp_path: Path, version: int
) -> None:
    path = await source_version_database(tmp_path / f"v{version}.db", version)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "UPDATE app_settings SET download_connection_limits_json = ?",
            ('{"authenticated_per_user_connections":7,"per_ip_connections":8}',),
        )
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match="冲突字段"):
        await upgrade_database(path, now=FIXED_TIME)

    assert backups(path) == []
    assert path.read_bytes() == before
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(version,)]


# ---------- 失败回滚与重跑 ----------


async def test_failure_after_the_content_copy_rolls_back_and_reruns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    before_rows = {
        table: rows(path, f'SELECT * FROM "{table}"')  # noqa: S608  # 表名取自本文件的内部常量
        for table in BUSINESS_TABLES
    }
    real_index_statement = upgrade_module.index_statement

    def broken_index_statement(name: str) -> str:
        if name == CONTENT_INDEX:
            raise RuntimeError("模拟恢复索引失败")
        return real_index_statement(name)

    monkeypatch.setattr(upgrade_module, "index_statement", broken_index_statement)
    with pytest.raises(UpgradeRefused, match="已回滚"):
        await upgrade_database(path, now=FIXED_TIME)
    monkeypatch.undo()

    # 半成品不能留在库里：版本、结构、复制表与行都必须回到 schema 4。
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert await snapshot_of(path) == await _released_schema_4()
    assert rows(path, "SELECT COUNT(*) FROM sqlite_master WHERE name = ?", (COPY_TABLE,)) == [(0,)]
    assert "read_leases" in column_names(path, CONTENT_OBJECTS)
    assert "hidden_file_extensions_json" in column_names(path, APP_SETTINGS)
    assert {
        table: rows(path, f'SELECT * FROM "{table}"')  # noqa: S608  # 表名取自本文件的内部常量
        for table in BUSINESS_TABLES
    } == before_rows
    assert rows(path, "PRAGMA foreign_key_check") == []
    assert len(backups(path)) == 1

    report = await upgrade_database(path, now=FIXED_TIME)
    assert report.changed is True
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert "read_leases" not in column_names(path, CONTENT_OBJECTS)


async def test_step_five_failure_after_step_four_leaves_a_valid_schema_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3→4 已提交、4→5 失败：必须停在版本 4 与合法 schema 4 结构，重跑只补 4→5。"""
    path = await source_version_database(tmp_path / "v3.db", 3)

    async def broken_step(connection: object, *, connection_limits_json: str) -> None:
        raise RuntimeError(f"模拟 4→5 失败（{connection_limits_json}）")

    monkeypatch.setattr(upgrade_module, "_apply_schema_5", broken_step)
    with pytest.raises(UpgradeRefused, match="已回滚"):
        await upgrade_database(path, now=FIXED_TIME)
    monkeypatch.undo()

    # 已发布的 3→4 写固定版本 4，不会被递增的 SCHEMA_VERSION 带成 5。
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert await snapshot_of(path) == await _released_schema_4()
    assert "read_leases" in column_names(path, CONTENT_OBJECTS)
    assert "hidden_file_extensions_json" in column_names(path, APP_SETTINGS)

    report = await upgrade_database(path, now=FIXED_TIME)
    assert report.changed is True
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert "read_leases" not in column_names(path, CONTENT_OBJECTS)


async def test_pre_existing_foreign_key_damage_is_refused_inside_the_transaction(
    tmp_path: Path,
) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO task_subscriptions (id, attempt_id, user_id, status, reserved_bytes, "
            "display_name, created_at_ms, updated_at_ms) "
            "VALUES (9, 999, 999, 'completed', 0, 'orphan', 1, 1)"
        )
        connection.commit()
    finally:
        connection.close()
    assert rows(path, "PRAGMA foreign_key_check") != []

    with pytest.raises(UpgradeRefused, match="外键校验失败"):
        await upgrade_database(path, now=FIXED_TIME)

    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert await snapshot_of(path) == await _released_schema_4()


# ---------- 升级链与启动链 ----------


@pytest.mark.parametrize("version", [1, 2, 3, 4])
async def test_every_source_version_reaches_the_current_schema(
    tmp_path: Path, version: int
) -> None:
    path = await source_version_database(tmp_path / f"v{version}.db", version)

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_VERSION == 6
    assert report.backup_path is not None
    assert rows(report.backup_path, "SELECT schema_version FROM schema_meta") == [(version,)]
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(6,)]
    assert await snapshot_of(path) == await _expected_snapshot()
    assert "read_leases" not in column_names(path, CONTENT_OBJECTS)
    database = SQLiteDatabase(path)
    try:
        await initialize_database(database)
        await validate_database(database)
    finally:
        await database.close()


async def test_upgraded_database_accepts_settings_writes_after_a_restart(tmp_path: Path) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    await upgrade_database(path, now=FIXED_TIME)

    for _restart in range(2):
        database = SQLiteDatabase(path)
        try:
            await initialize_database(database)
            async with database.connection() as connection:
                await connection.exec_driver_sql(
                    "UPDATE app_settings SET aria2_connection_test_rate_limit = 10, "
                    "download_connection_limits_json = ? WHERE id = 1",
                    ('{"total_connections":100,"per_link_connections":8}',),
                )
                await connection.commit()
        finally:
            await database.close()

    assert rows(path, "SELECT aria2_connection_test_rate_limit FROM app_settings") == [(10,)]
    assert rows(path, "SELECT download_connection_limits_json FROM app_settings") == [
        ('{"total_connections":100,"per_link_connections":8}',)
    ]
    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()


def test_cli_describes_the_current_schema_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_schema_4(tmp_path / "v4.db")
    monkeypatch.setenv("ARIA2DECK_DATABASE_PATH", str(path))

    assert upgrade_module.main([]) == 0
    first = capsys.readouterr().out
    assert "升级前备份" in first
    assert "数据库已升级到 schema 6。" in first
    assert "schema 版本: 6" in first

    assert upgrade_module.main([]) == 0
    second = capsys.readouterr().out
    assert "数据库已是 schema 6，无需升级。" in second
    assert "升级前备份" not in second


def test_help_text_names_the_supported_chain_and_current_schema() -> None:
    parser_text = upgrade_module.__doc__ or ""
    assert "schema 6" in parser_text
    with pytest.raises(SystemExit):
        upgrade_module.main(["--help"])


async def test_settings_read_failure_is_refused_and_closes_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结构校验已通过后读设置仍失败（并发改库或磁盘 I/O）：必须拒绝并关掉连接。"""
    closed: list[bool] = []

    class _FailingDatabase:
        def __init__(self, _path: Path) -> None:
            pass

        @asynccontextmanager
        async def connection(self) -> AsyncIterator[object]:
            raise SQLAlchemyError("disk I/O error")
            yield  # pragma: no cover  # 生成器语法所需，永不执行

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(upgrade_module, "SQLiteDatabase", _FailingDatabase)

    with pytest.raises(UpgradeRefused, match="无法读取系统配置"):
        await upgrade_module._read_migration_settings(tmp_path / "v4.db")

    assert closed == [True]
