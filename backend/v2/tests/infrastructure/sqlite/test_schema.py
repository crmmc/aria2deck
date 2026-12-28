from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError, OperationalError

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite import bootstrap as bootstrap_module
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database, validate_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.schema import (
    SCHEMA_CURRENT,
    SCHEMA_MINOR_VERSION,
    SCHEMA_VERSION,
    TARGET_TABLES,
    app_settings,
    download_attempts,
    index_statement,
    share_links,
    tracker_cache,
    users,
)
from aria2deck.infrastructure.sqlite.upgrade import create_backup

EXPECTED_TABLES = {
    "schema_meta",
    "users",
    "sessions",
    "api_tokens",
    "app_settings",
    "download_sources",
    "download_attempts",
    "attempt_manifests",
    "task_subscriptions",
    "content_objects",
    "content_entries",
    "user_files",
    "share_links",
    "share_members",
    "pack_jobs",
    "pack_sources",
    "quota_accounts",
    "tracker_cache",
    "download_link_tokens",
    "download_preferences",
    "torrent_follows",
}


async def test_fresh_database_has_exact_target_tables_and_version(database: SQLiteDatabase) -> None:
    async with database.connection() as connection:
        rows = (await connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ))).scalars().all()
        version = (
            await connection.execute(
                text("SELECT schema_version, schema_minor FROM schema_meta")
            )
        ).one()
    assert set(rows) == EXPECTED_TABLES == set(TARGET_TABLES)
    # 新库直接写程序版本 (major, minor)，不经过任何升级步骤。
    assert (version[0], version[1]) == SCHEMA_CURRENT == (SCHEMA_VERSION, SCHEMA_MINOR_VERSION)
    assert not hasattr(database, "migrate")


async def test_fresh_database_has_no_dead_settings_or_read_leases(database: SQLiteDatabase) -> None:
    """新建库直接就是 schema 5：死设置列、旧限流列名与读租约都不存在。"""
    async with database.connection() as connection:
        settings_columns = {
            str(row[1])
            for row in (await connection.execute(text("PRAGMA table_info(app_settings)"))).all()
        }
        content_columns = {
            str(row[1])
            for row in (await connection.execute(text("PRAGMA table_info(content_objects)"))).all()
        }
        content_ddl = (
            await connection.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'content_objects'")
            )
        ).scalar_one()
    assert "hidden_file_extensions_json" not in settings_columns
    assert "aria2_test_rate_limit" not in settings_columns
    assert "aria2_connection_test_rate_limit" in settings_columns
    assert "read_leases" not in content_columns
    assert "ck_content_read_leases" not in str(content_ddl)


async def test_fresh_database_omits_dead_content_and_share_columns(
    database: SQLiteDatabase,
) -> None:
    async with database.connection() as connection:
        content_columns = {
            str(row[1])
            for row in (await connection.execute(text("PRAGMA table_info(content_objects)"))).all()
        }
        share_columns = {
            str(row[1])
            for row in (await connection.execute(text("PRAGMA table_info(share_links)"))).all()
        }
    assert "deleted_at_ms" not in content_columns
    assert "last_accessed_at_ms" not in share_columns


async def test_opening_an_existing_valid_database_does_not_rewrite_it(tmp_path: Path) -> None:
    path = tmp_path / "v2.db"
    first = SQLiteDatabase(path)
    await initialize_database(first)
    async with first.connection() as connection:
        await connection.commit()
    before = create_backup(path, version=SCHEMA_CURRENT).read_bytes()
    await first.close()

    second = SQLiteDatabase(path)
    await initialize_database(second)
    await second.close()
    after = create_backup(path, version=SCHEMA_CURRENT).read_bytes()
    assert after == before


@pytest.mark.parametrize(
    "statement",
    [
        "DROP INDEX uq_download_attempts_live_resource",
        "DROP TRIGGER trg_share_links_count_monotonic",
        "ALTER TABLE users RENAME COLUMN username_key TO login_key",
        "CREATE TABLE unexpected_table(id INTEGER PRIMARY KEY)",
    ],
)
async def test_any_structural_drift_is_rejected(statement: str, tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(db)
    async with db.connection() as connection:
        await connection.execute(text(statement))
        await connection.commit()
    with pytest.raises(DomainError) as caught:
        await validate_database(db)
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    await db.close()


async def test_schema_version_mismatch_is_not_migrated(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(db)
    async with db.connection() as connection:
        await connection.execute(text("UPDATE schema_meta SET schema_version = 99"))
        await connection.commit()
    with pytest.raises(DomainError) as caught:
        await initialize_database(db)
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    # 高版本库拒绝启动时打印两个版本号，并提示用备份恢复。
    message = str(caught.value)
    assert "(99,0)" in message
    assert "(14,0)" in message
    assert "备份恢复" in message
    async with db.connection() as connection:
        assert (await connection.execute(text("SELECT schema_version FROM schema_meta"))).scalar_one() == 99
    await db.close()


async def test_partial_database_is_never_repaired_or_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "v2.db"
    db = SQLiteDatabase(path)
    async with db.connection() as connection:
        await connection.execute(text("CREATE TABLE partial_legacy(id INTEGER PRIMARY KEY)"))
        await connection.commit()
    with pytest.raises(DomainError) as caught:
        await initialize_database(db)
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    async with db.connection() as connection:
        assert (await connection.execute(text("SELECT name FROM sqlite_master WHERE name = 'partial_legacy'"))).scalar_one()
    await db.close()


async def test_missing_database_file_and_zero_length_file_both_initialize(tmp_path: Path) -> None:
    for name in ("new.db", "empty.db"):
        path = tmp_path / name
        if name == "empty.db":
            path.touch()
        db = SQLiteDatabase(path)
        await initialize_database(db)
        await validate_database(db)
        await db.close()


@pytest.mark.parametrize("table", ["app_settings", "tracker_cache"])
async def test_missing_singleton_seed_is_rejected(table: str, tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(db)
    async with db.connection() as connection:
        target = {"app_settings": app_settings, "tracker_cache": tracker_cache}[table]
        await connection.execute(delete(target))
        await connection.commit()
    with pytest.raises(DomainError) as caught:
        await validate_database(db)
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    await db.close()


async def test_failed_initialization_rolls_back_every_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = SQLiteDatabase(tmp_path / "v2.db")
    monkeypatch.setattr(bootstrap_module, "DDL_STATEMENTS", (*bootstrap_module.DDL_STATEMENTS, "INVALID SQL"))
    with pytest.raises(OperationalError):
        await initialize_database(db)
    async with db.connection() as connection:
        count = (await connection.execute(text("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"))).scalar_one()
    assert count == 0
    await db.close()


async def test_fresh_database_defaults_new_accounts_to_active(database: SQLiteDatabase) -> None:
    async with database.connection() as connection:
        await connection.execute(
            text(
                "INSERT INTO users (username, username_key, password_hash, is_admin, quota_bytes, "
                "is_initial_password, credential_generation, pending_delete, delete_retry_count, "
                "created_at_ms, updated_at_ms) "
                "VALUES ('u', 'u', 'h', 0, 0, 0, 1, 0, 0, 0, 0)"
            )
        )
        await connection.commit()
        status = (await connection.execute(text("SELECT status FROM users"))).scalar_one()
    assert status == "active"
    assert SCHEMA_CURRENT == (14, 0)


def test_share_links_revoke_reason_is_nullable_text_column() -> None:
    column = share_links.c.revoke_reason
    assert column.nullable is True
    assert column.default is None


def test_rpc_secret_prefix_lookup_uses_a_plain_index() -> None:
    index = next(
        (item for item in users.indexes if item.name == "ix_users_rpc_secret_prefix"), None
    )
    assert index is not None
    assert index.unique is False
    assert list(index.columns.keys()) == ["rpc_secret_prefix"]


@pytest.mark.parametrize(
    ("name", "expected_ddl"),
    [
        (
            "ix_download_attempts_completed_content_pending",
            "CREATE INDEX ix_download_attempts_completed_content_pending "
            "ON download_attempts (completed_content_id) WHERE result_consumed_at_ms IS NULL",
        ),
        (
            "ix_download_attempts_source",
            "CREATE INDEX ix_download_attempts_source ON download_attempts (source_id)",
        ),
        (
            "ix_download_attempts_unconsumed_status",
            "CREATE INDEX ix_download_attempts_unconsumed_status ON download_attempts (status) "
            "WHERE result_consumed_at_ms IS NULL",
        ),
        (
            "ix_download_attempts_resource_status_id",
            "CREATE INDEX ix_download_attempts_resource_status_id "
            "ON download_attempts (resource_key, status, id DESC)",
        ),
        (
            "ix_pack_jobs_owner_id",
            "CREATE INDEX ix_pack_jobs_owner_id ON pack_jobs (owner_id, id DESC)",
        ),
        (
            "ix_pack_jobs_signature_owner_id",
            "CREATE INDEX ix_pack_jobs_signature_owner_id "
            "ON pack_jobs (signature, owner_id, id)",
        ),
        (
            "ix_share_links_owner_id",
            "CREATE INDEX ix_share_links_owner_id ON share_links (owner_id, id)",
        ),
        (
            "ix_task_subscriptions_status_finished",
            "CREATE INDEX ix_task_subscriptions_status_finished "
            "ON task_subscriptions (status, finished_at_ms)",
        ),
        (
            "ix_download_link_tokens_max_expires",
            "CREATE INDEX ix_download_link_tokens_max_expires "
            "ON download_link_tokens (max_expires_at_ms)",
        ),
        (
            "ix_download_link_tokens_last_used",
            "CREATE INDEX ix_download_link_tokens_last_used ON download_link_tokens (last_used_ms)",
        ),
    ],
)
def test_query_index_definitions_are_stable(name: str, expected_ddl: str) -> None:
    assert " ".join(index_statement(name).split()) == expected_ddl


def test_users_status_column_is_required_with_active_default() -> None:
    column = users.c.status
    assert column.nullable is False
    assert str(column.server_default.arg) == "active"


def test_download_attempt_schema_persists_optional_ingestion_start() -> None:
    column = download_attempts.c.ingestion_started_at_ms
    assert column.nullable is True
    assert column.default is None


def test_index_statement_rejects_an_unknown_index_name() -> None:
    """升级步骤按名字取建索引语句；名字猜错必顶失败，不能静默返回空语句。"""
    with pytest.raises(KeyError):
        index_statement("nope")


async def test_attempt_manifest_is_one_required_row_per_attempt(database: SQLiteDatabase) -> None:
    """清单表由 attempt 派生：一次尝试一份、内容必填、尝试删除时跟着走。"""
    async with database.connection() as connection:
        await connection.execute(
            text(
                "INSERT INTO download_sources (id, kind, resource_key, payload_json, options_json, "
                "display_name, created_at_ms) VALUES (1, 'http', 'rk', '{}', '{}', 'f.bin', 1)"
            )
        )
        await connection.execute(
            text(
                "INSERT INTO download_attempts (id, source_id, resource_key, gid, status, "
                "submission_state, completed_length, physical_reserved_bytes, created_at_ms, "
                "updated_at_ms) VALUES (1, 1, 'rk', 'gid', 'completed', 'submitted', 1, 1, 1, 1)"
            )
        )
        await connection.execute(
            text(
                "INSERT INTO attempt_manifests (attempt_id, files_json, created_at_ms) "
                "VALUES (1, '[{\"path\": \"a.bin\", \"size\": 1}]', 1)"
            )
        )
        await connection.commit()
        stored = (
            await connection.execute(text("SELECT files_json FROM attempt_manifests"))
        ).scalar_one()
        assert json.loads(stored) == [{"path": "a.bin", "size": 1}]

        with pytest.raises(IntegrityError):
            await connection.execute(
                text(
                    "INSERT INTO attempt_manifests (attempt_id, files_json, created_at_ms) "
                    "VALUES (1, '[]', 1)"
                )
            )
        await connection.rollback()
        with pytest.raises(IntegrityError):
            await connection.execute(
                text(
                    "INSERT INTO attempt_manifests (attempt_id, created_at_ms) VALUES (2, 1)"
                )
            )
        await connection.rollback()

        await connection.execute(text("DELETE FROM download_attempts WHERE id = 1"))
        await connection.commit()
        remaining = (
            await connection.execute(text("SELECT COUNT(*) FROM attempt_manifests"))
        ).scalar_one()
    assert remaining == 0
