"""下载链接令牌表：schema 4 结构、用户状态触发器、摘要行仓储与 3→4 迁移。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from aria2deck.application.library.models import LINK_IDLE_MS, LINK_MAX_MS, LinkRecord
from aria2deck.domain.accounts import AccountStatus
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite import upgrade as upgrade_module
from aria2deck.infrastructure.sqlite.bootstrap import (
    SchemaSnapshot,
    _expected_snapshot,
    _snapshot,
    initialize_database,
    validate_database,
)
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.download_links import DownloadLinkRepository
from aria2deck.infrastructure.sqlite.schema import SCHEMA_VERSION
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from aria2deck.infrastructure.sqlite.upgrade import (
    UpgradeRefused,
    _released_schema_3,
    upgrade_database,
)

FIXED_TIME = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
TOKENS = "download_link_tokens"
DIGEST = "ab" * 32
OTHER_DIGEST = "cd" * 32
REAL_HASH = "pbkdf2_sha256$120000$00112233445566778899aabbccddeeff$" + "11" * 32


def rows(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def table_names(path: Path) -> list[str]:
    return [str(name) for (name,) in rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'")]


def backup_paths(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.stem}-pre-status-upgrade-*{path.suffix}"))


async def snapshot_of(path: Path) -> SchemaSnapshot:
    database = SQLiteDatabase(path)
    try:
        async with database.connection() as connection:
            return await _snapshot(connection)
    finally:
        await database.close()


async def _create_user(database: SQLiteDatabase, username: str = "user") -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username=username,
            password_hash=REAL_HASH,
            is_admin=True,
            quota_bytes=1000,
            now_ms=1,
        )


async def _insert_token(
    database: SQLiteDatabase,
    *,
    user_id: int,
    digest: str = DIGEST,
    file_id: int = 7,
    issued_at_ms: int = 1_000,
    last_used_ms: int | None = None,
) -> None:
    record = LinkRecord(
        user_id=user_id,
        file_id=file_id,
        path=None,
        credential_generation=1,
        issued_at_ms=issued_at_ms,
        last_used_ms=issued_at_ms if last_used_ms is None else last_used_ms,
        max_expires_at_ms=issued_at_ms + LINK_MAX_MS,
    )
    async with SQLiteUnitOfWork(database) as uow:
        await DownloadLinkRepository(uow.connection).insert_token(digest=digest, record=record)


async def _digests(database: SQLiteDatabase) -> list[str]:
    async with database.connection() as connection:
        return [
            str(value)
            for value in (
                await connection.execute(text("SELECT token_digest FROM download_link_tokens"))
            ).scalars()
        ]


async def _execute(database: SQLiteDatabase, sql: str, parameters: dict[str, object]) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(text(sql), parameters)


# ---------- schema 结构 ----------


async def test_token_table_stores_only_digests_keyed_by_digest(database: SQLiteDatabase) -> None:
    async with database.connection() as connection:
        columns = {
            str(row[1]): (str(row[2]).upper(), int(row[3]), int(row[5]))
            for row in (
                await connection.execute(text("PRAGMA table_info(download_link_tokens)"))
            ).all()
        }
        index_names = {
            str(row[1])
            for row in (
                await connection.execute(text("PRAGMA index_list(download_link_tokens)"))
            ).all()
        }
    assert columns == {
        "token_digest": ("TEXT", 1, 1),
        "user_id": ("INTEGER", 1, 0),
        "file_id": ("INTEGER", 1, 0),
        "path": ("TEXT", 0, 0),
        "credential_generation": ("INTEGER", 1, 0),
        "issued_at_ms": ("BIGINT", 1, 0),
        "last_used_ms": ("BIGINT", 1, 0),
        "max_expires_at_ms": ("BIGINT", 1, 0),
    }
    assert "ix_download_link_tokens_user" in index_names


@pytest.mark.parametrize(
    "values",
    [
        {"token_digest": "not-a-digest"},
        {"token_digest": "AB" * 32},
        {"credential_generation": 0},
        {"max_expires_at_ms": 999},
    ],
)
async def test_token_row_invariants_are_enforced(
    database: SQLiteDatabase, values: dict[str, object]
) -> None:
    user_id = await _create_user(database)
    payload: dict[str, object] = {
        "token_digest": DIGEST,
        "user_id": user_id,
        "file_id": 7,
        "path": None,
        "credential_generation": 1,
        "issued_at_ms": 1_000,
        "last_used_ms": 1_000,
        "max_expires_at_ms": 1_000 + LINK_MAX_MS,
    }
    payload.update(values)
    async with database.connection() as connection:
        with pytest.raises(IntegrityError):
            await connection.execute(
                text(
                    "INSERT INTO download_link_tokens (token_digest, user_id, file_id, path, "
                    "credential_generation, issued_at_ms, last_used_ms, max_expires_at_ms) "
                    "VALUES (:token_digest, :user_id, :file_id, :path, :credential_generation, "
                    ":issued_at_ms, :last_used_ms, :max_expires_at_ms)"
                ),
                payload,
            )
        await connection.rollback()


# ---------- 用户状态触发器 ----------


async def test_deleting_user_cascades_its_tokens(database: SQLiteDatabase) -> None:
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id)
    await _execute(database, "DELETE FROM users WHERE id = :id", {"id": user_id})
    assert await _digests(database) == []


@pytest.mark.parametrize(
    ("sql", "parameters"),
    [
        ("UPDATE users SET status = 'frozen' WHERE id = :id", {}),
        ("UPDATE users SET status = 'locked' WHERE id = :id", {}),
        ("UPDATE users SET pending_delete = 1 WHERE id = :id", {}),
        ("UPDATE users SET credential_generation = credential_generation + 1 WHERE id = :id", {}),
    ],
)
async def test_user_state_and_credential_changes_revoke_tokens_in_the_same_transaction(
    database: SQLiteDatabase, sql: str, parameters: dict[str, object]
) -> None:
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id)
    async with database.connection() as connection:
        await connection.commit()
    await _execute(database, sql, {**parameters, "id": user_id})
    assert await _digests(database) == []


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE users SET quota_bytes = 2000 WHERE id = :id",
        "UPDATE users SET updated_at_ms = 99 WHERE id = :id",
        "UPDATE users SET is_initial_password = 0 WHERE id = :id",
    ],
)
async def test_unrelated_user_updates_keep_tokens(database: SQLiteDatabase, sql: str) -> None:
    """配额、时间戳等改动不触发撤销；只有状态、待删除与凭证代数会。"""
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id)
    await _execute(database, sql, {"id": user_id})
    assert await _digests(database) == [DIGEST]


async def test_account_update_keeps_tokens_when_status_stays_active(
    database: SQLiteDatabase,
) -> None:
    """管理员改配额走的是全字段 UPDATE：status 出现在 SET 里但值不变，不得误删链接。"""
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        user = await repository.get_user(user_id)
        await repository.update_user(
            user_id=user_id,
            username=user.username,
            username_key=user.username.lower(),
            password_hash=user.password_hash,
            is_admin=user.is_admin,
            quota_bytes=4321,
            is_initial_password=user.is_initial_password,
            status=user.status,
            now_ms=42,
        )
    assert await _digests(database) == [DIGEST]

    # 同一入口把状态改成冻结：撤销与用户行更新同事务
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        user = await repository.get_user(user_id)
        await repository.update_user(
            user_id=user_id,
            username=user.username,
            username_key=user.username.lower(),
            password_hash=user.password_hash,
            is_admin=user.is_admin,
            quota_bytes=4321,
            is_initial_password=user.is_initial_password,
            status=AccountStatus.FROZEN,
            now_ms=43,
        )
    assert await _digests(database) == []


async def test_login_does_not_revoke_tokens(database: SQLiteDatabase) -> None:
    """普通重新登录只写会话行，不碰用户表的状态/凭证列。"""
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        await repository.revoke_user_sessions(user_id=user_id, now_ms=5)
        await repository.create_session(
            session_id="session-1",
            user_id=user_id,
            credential_generation=1,
            now_ms=5,
            expires_at_ms=10_000,
        )
    assert await _digests(database) == [DIGEST]


# ---------- 摘要行仓储 ----------


async def test_repository_round_trip_touch_and_missing_record(database: SQLiteDatabase) -> None:
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id, issued_at_ms=1_000)
    async with SQLiteUnitOfWork(database) as uow:
        repository = DownloadLinkRepository(uow.connection)
        record = await repository.get_token(DIGEST)
        assert record == LinkRecord(
            user_id=user_id,
            file_id=7,
            path=None,
            credential_generation=1,
            issued_at_ms=1_000,
            last_used_ms=1_000,
            max_expires_at_ms=1_000 + LINK_MAX_MS,
        )
        assert await repository.touch_token(
            digest=DIGEST, now_ms=50_000, idle_ms=LINK_IDLE_MS
        ) is True
        assert await repository.touch_token(
            digest=OTHER_DIGEST, now_ms=50_000, idle_ms=LINK_IDLE_MS
        ) is False
        slide = await repository.get_token(DIGEST)
    assert slide is not None and slide.last_used_ms == 50_000
    assert slide.issued_at_ms == 1_000


async def test_touch_refuses_expired_or_idle_records(database: SQLiteDatabase) -> None:
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id, issued_at_ms=1_000)
    async with SQLiteUnitOfWork(database) as uow:
        repository = DownloadLinkRepository(uow.connection)
        assert await repository.touch_token(
            digest=DIGEST, now_ms=1_000 + LINK_IDLE_MS, idle_ms=LINK_IDLE_MS
        ) is False
        assert await repository.touch_token(
            digest=DIGEST, now_ms=1_000 + LINK_MAX_MS, idle_ms=LINK_MAX_MS * 10
        ) is False
        unchanged = await repository.get_token(DIGEST)
    assert unchanged is not None and unchanged.last_used_ms == 1_000


async def test_purge_removes_expired_rows_and_keeps_live_ones(database: SQLiteDatabase) -> None:
    user_id = await _create_user(database)
    await _insert_token(database, user_id=user_id, digest=DIGEST, issued_at_ms=1_000)
    await _insert_token(
        database,
        user_id=user_id,
        digest=OTHER_DIGEST,
        issued_at_ms=1_000,
        last_used_ms=1_000 + LINK_IDLE_MS,
    )
    async with SQLiteUnitOfWork(database) as uow:
        repository = DownloadLinkRepository(uow.connection)
        # 只有 DIGEST 静置到 30 分钟：OTHER_DIGEST 刚被用过，不该被清。
        purged = await repository.purge_expired(
            now_ms=1_000 + LINK_IDLE_MS, idle_ms=LINK_IDLE_MS
        )
        remaining = await repository.get_token(OTHER_DIGEST)
    assert purged == 1
    assert remaining is not None
    assert await _digests(database) == [OTHER_DIGEST]

    async with SQLiteUnitOfWork(database) as uow:
        purged_absolute = await DownloadLinkRepository(uow.connection).purge_expired(
            now_ms=1_000 + LINK_MAX_MS, idle_ms=LINK_MAX_MS
        )
    assert purged_absolute == 1
    assert await _digests(database) == []


# ---------- schema 3 → 4 迁移 ----------


async def make_schema_3(path: Path, *, seeded: bool = True) -> Path:
    """全新库去掉 schema 4 的 token 表与撤销触发器并把版本写回 3。"""
    database = SQLiteDatabase(path)
    try:
        await initialize_database(database)
    finally:
        await database.close()
    if seeded:
        seed_schema_3(path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TRIGGER trg_download_link_tokens_revocation")
        connection.execute(f"DROP TABLE {TOKENS}")  # noqa: S608  # 内部常量
        connection.execute("UPDATE schema_meta SET schema_version = 3")
        connection.commit()
    finally:
        connection.close()
    return path


def seed_schema_3(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO users (id, username, username_key, password_hash, is_admin, quota_bytes, "
            "is_initial_password, credential_generation, pending_delete, delete_retry_count, "
            "created_at_ms, updated_at_ms, status) "
            "VALUES (1, 'user', 'user', ?, 0, 1000, 0, 2, 0, 0, 10, 10, 'active')",
            (REAL_HASH,),
        )
        connection.execute(
            "INSERT INTO quota_accounts (user_id, used_bytes, reserved_bytes, revision, "
            "updated_at_ms) VALUES (1, 100, 0, 1, 10)"
        )
        connection.execute(
            "INSERT INTO content_objects (id, content_key, kind, digest, size, storage_path, "
            "deletion_state, read_leases, delete_retry_count, created_at_ms, updated_at_ms) "
            "VALUES (1, 'content-key', 'file', ?, 10, 'objects/file-1', 'active', 0, 0, 10, 10)",
            ("ab" * 32,),
        )
        connection.execute(
            "INSERT INTO user_files (id, user_id, content_id, display_name, created_at_ms) "
            "VALUES (1, 1, 1, 'a.bin', 10)"
        )
        connection.commit()
    finally:
        connection.close()


async def test_released_schema_3_is_the_target_structure_without_token_objects() -> None:
    released = await _released_schema_3()
    target = await _expected_snapshot()
    assert set(target.tables) - set(released.tables) == {TOKENS}
    assert set(target.indexes) - set(released.indexes) == {
        "ix_download_link_tokens_user",
        "sqlite_autoindex_download_link_tokens_1",
    }
    assert set(target.triggers) - set(released.triggers) == {
        "trg_download_link_tokens_revocation"
    }
    for name, table in released.tables.items():
        assert table == target.tables[name]


async def test_schema_3_matches_a_generated_schema_3_database(tmp_path: Path) -> None:
    path = await make_schema_3(tmp_path / "v2.db", seeded=False)
    assert await snapshot_of(path) == await _released_schema_3()


async def test_schema_3_library_upgrades_to_4_without_touching_existing_rows(tmp_path: Path) -> None:
    path = await make_schema_3(tmp_path / "v2.db")
    before_users = rows(path, "SELECT id, username, password_hash, quota_bytes FROM users")
    assert TOKENS not in table_names(path)

    report = await upgrade_database(path, now=FIXED_TIME)

    assert report.changed is True
    assert report.version == SCHEMA_VERSION == 4
    assert report.backup_path is not None and report.backup_path.is_file()
    assert report.backup_path.name == "v2-pre-status-upgrade-20261202T030000Z.db"
    assert rows(report.backup_path, "SELECT schema_version FROM schema_meta") == [(3,)]
    assert TOKENS not in table_names(report.backup_path)
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert rows(path, "SELECT id, username, password_hash, quota_bytes FROM users") == before_users
    assert rows(path, "SELECT display_name FROM user_files") == [("a.bin",)]
    assert rows(path, "SELECT COUNT(*) FROM download_link_tokens") == [(0,)]
    assert rows(path, "PRAGMA foreign_key_check") == []

    database = SQLiteDatabase(path)
    try:
        await validate_database(database)
    finally:
        await database.close()
    assert await snapshot_of(path) == await _expected_snapshot()


async def test_repeating_the_upgrade_never_applies_step_four_twice(tmp_path: Path) -> None:
    path = await make_schema_3(tmp_path / "v2.db")
    first = await upgrade_database(path, now=FIXED_TIME)
    assert first.backup_path is not None

    second = await upgrade_database(path, now=FIXED_TIME)

    assert second.changed is False
    assert second.backup_path is None
    assert second.version == 4
    assert len(backup_paths(path)) == 1
    assert table_names(path).count(TOKENS) == 1
    assert rows(
        path, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'trg_download_link_tokens_revocation'"
    ) == [(1,)]


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("CREATE TABLE rogue_table(id INTEGER PRIMARY KEY)", "表集合"),
        ("ALTER TABLE users ADD COLUMN rogue TEXT", "users"),
        ("DROP TRIGGER trg_share_links_count_monotonic", "索引或触发器"),
        ("DROP INDEX ix_user_files_user", "索引或触发器"),
    ],
)
async def test_schema_3_structural_drift_is_refused_without_writing(
    tmp_path: Path, statement: str, message: str
) -> None:
    path = await make_schema_3(tmp_path / "v2.db")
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
    assert backup_paths(path) == []
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(3,)]
    assert TOKENS not in table_names(path)


async def test_schema_3_library_that_already_has_the_token_table_is_refused(tmp_path: Path) -> None:
    """半升级过的库不能当成普通 schema 3：先建表再建表会失败，必须在写入前就拒绝。"""
    path = await make_schema_3(tmp_path / "v2.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            f"CREATE TABLE {TOKENS} (token_digest TEXT PRIMARY KEY, user_id INTEGER NOT NULL)"  # noqa: S608
        )
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()

    with pytest.raises(UpgradeRefused, match="表集合"):
        await upgrade_database(path, now=FIXED_TIME)

    assert path.read_bytes() == before
    assert backup_paths(path) == []


async def test_failed_step_four_rolls_back_and_leaves_a_valid_schema_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await make_schema_3(tmp_path / "v2.db")
    released = await _released_schema_3()

    def broken_ddl(_name: str) -> str:
        raise RuntimeError("模拟建表失败")

    monkeypatch.setattr(upgrade_module, "create_table_statement", broken_ddl)
    with pytest.raises(UpgradeRefused, match="已回滚"):
        await upgrade_database(path, now=FIXED_TIME)
    monkeypatch.undo()

    assert TOKENS not in table_names(path)
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(3,)]
    assert await snapshot_of(path) == released
    assert len(backup_paths(path)) == 1

    # 修好之后再跑一次只补做 3→4，不需要重来。
    report = await upgrade_database(path, now=FIXED_TIME)
    assert report.changed is True
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert TOKENS in table_names(path)


async def test_failed_step_four_after_step_three_leaves_a_valid_schema_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2→3 已提交、3→4 失败：库必须停在合法的 schema 3（版本号 3），重跑只补 3→4。"""
    from tests.infrastructure.sqlite.test_manifest_upgrade import make_schema_2

    path = await make_schema_2(tmp_path / "v2.db", seeded=False)
    original = upgrade_module.create_table_statement

    def broken(statement_table: str) -> str:
        if statement_table == TOKENS:
            raise RuntimeError("模拟建表失败")
        return original(statement_table)

    monkeypatch.setattr(upgrade_module, "create_table_statement", broken)
    with pytest.raises(UpgradeRefused, match="已回滚"):
        await upgrade_database(path, now=FIXED_TIME)
    monkeypatch.undo()

    assert rows(path, "SELECT schema_version FROM schema_meta") == [(3,)]
    assert TOKENS not in table_names(path)
    assert await snapshot_of(path) == await _released_schema_3()

    report = await upgrade_database(path, now=FIXED_TIME)
    assert report.changed is True
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(4,)]
    assert TOKENS in table_names(path)


async def test_step_four_detects_pre_existing_foreign_key_damage(tmp_path: Path) -> None:
    """FK 关着写进来的孤儿行不能被带进 schema 4：建表事务里查出来就整体回滚。"""
    path = await make_schema_3(tmp_path / "v2.db")
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO task_subscriptions (attempt_id, user_id, status, reserved_bytes, "
            "display_name, created_at_ms, updated_at_ms) VALUES (999, 999, 'completed', 0, 'x', 1, 1)"
        )
        connection.commit()
    finally:
        connection.close()
    assert rows(path, "PRAGMA foreign_key_check") != []

    with pytest.raises(UpgradeRefused, match="外键校验失败"):
        await upgrade_database(path, now=FIXED_TIME)

    assert TOKENS not in table_names(path)
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(3,)]


async def test_schema_3_library_is_refused_at_startup(tmp_path: Path) -> None:
    """老库不会被启动流程隐式升级：只能拒绝启动，由显式升级工具处理。"""
    path = await make_schema_3(tmp_path / "v2.db", seeded=False)
    database = SQLiteDatabase(path)
    try:
        with pytest.raises(DomainError) as caught:
            await initialize_database(database)
    finally:
        await database.close()
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    assert rows(path, "SELECT schema_version FROM schema_meta") == [(3,)]
    assert TOKENS not in table_names(path)
