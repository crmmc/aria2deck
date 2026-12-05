"""按已发布版本的 DDL 原文造旧库。

旧迁移测试只能从真实发布结构出发：此前用「新库减对象」推导，一旦当前目标删列或改名，
夹具就会悄悄跟着目标漂移，迁移测的其实是目标而不是发布历史。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from aria2deck.infrastructure.sqlite.upgrade import (
    RELEASED_SCHEMA_1_USERS_DDL,
    RELEASED_SCHEMA_2_DDL,
    RELEASED_SCHEMA_3_DDL,
    RELEASED_SCHEMA_4_DDL,
)

# schema 2/3/4 的 app_settings 与 tracker_cache 是同一结构：单行种子只需一份。
SINGLETON_ROWS = """
INSERT INTO app_settings (id, site_title, max_task_size, min_free_disk, aria2_rpc_url,
    aria2_bt_stop_timeout_seconds, hidden_file_extensions_json, pack_format,
    pack_compression_level, ws_reconnect_max_delay_seconds, ws_reconnect_jitter_seconds,
    ws_reconnect_factor, history_retention_days, tracker_fixed_list_json,
    tracker_remote_urls_json, tracker_refresh_interval_minutes,
    download_connection_limits_json, account_security_rate_limit, authenticated_api_rate_limit,
    public_api_rate_limit, share_access_rate_limit, create_task_rate_limit,
    create_torrent_rate_limit, create_pack_rate_limit, aria2_test_rate_limit, rpc_rate_limit,
    file_search_rate_limit, create_share_rate_limit, updated_at_ms)
VALUES (1, 'Aria2Deck', 100, 10, 'http://127.0.0.1:6800/jsonrpc', 300, '[]', 'zip', 6,
    30, 1, 2, 30, '[]', '[]', 0, '{"total_connections":100}', 10, 600, 300, 30, 60, 30,
    30, 10, 600, 120, 60, 0);
INSERT INTO tracker_cache (id, merged_json, remote_json, refresh_status, failed_urls_json)
VALUES (1, '[]', '[]', 'never', '[]');
"""

SCHEMA_1_USERS_COLUMN_ORDER = (
    "id, username, username_key, password_hash, is_admin, quota_bytes, "
    "is_initial_password, rpc_secret_ciphertext, rpc_secret_prefix, credential_generation, "
    "pending_delete, delete_lease_owner, delete_lease_expires_at_ms, delete_retry_count, "
    "created_at_ms, updated_at_ms"
)


def build_from_ddl(path: Path, statements: tuple[str, ...], *, version: int) -> None:
    """按发布 DDL 建库；WAL 与真实部署一致，失败用例才能按字节比对。"""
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
        connection.executescript(SINGLETON_ROWS)
    finally:
        connection.close()


def build_released_schema_2(path: Path) -> None:
    build_from_ddl(path, RELEASED_SCHEMA_2_DDL, version=2)


def build_released_schema_3(path: Path) -> None:
    build_from_ddl(path, RELEASED_SCHEMA_3_DDL, version=3)


def build_released_schema_4(path: Path) -> None:
    build_from_ddl(path, RELEASED_SCHEMA_4_DDL, version=4)


def build_released_schema_1(path: Path) -> None:
    """schema 1 = 已发布 schema 2 把 users 换回发布时的 schema 1 建表语句。"""
    build_from_ddl(path, RELEASED_SCHEMA_2_DDL, version=1)
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute(
            f"CREATE TABLE _users_schema_1_copy AS SELECT {SCHEMA_1_USERS_COLUMN_ORDER} "  # noqa: S608
            "FROM users"
        )
        connection.execute("DROP TABLE users")
        connection.execute(RELEASED_SCHEMA_1_USERS_DDL)
        connection.execute(
            f"INSERT INTO users ({SCHEMA_1_USERS_COLUMN_ORDER}) "  # noqa: S608
            f"SELECT {SCHEMA_1_USERS_COLUMN_ORDER} FROM _users_schema_1_copy"
        )
        connection.execute("DROP TABLE _users_schema_1_copy")
    finally:
        connection.close()
