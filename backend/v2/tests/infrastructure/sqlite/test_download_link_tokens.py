"""下载链接令牌表：结构、用户状态触发器与摘要行仓储。"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from aria2deck.application.library.models import LINK_IDLE_MS, LINK_MAX_MS, LinkRecord
from aria2deck.domain.accounts import AccountStatus
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.download_links import DownloadLinkRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

TOKENS = "download_link_tokens"
DIGEST = "ab" * 32
OTHER_DIGEST = "cd" * 32
REAL_HASH = "pbkdf2_sha256$120000$00112233445566778899aabbccddeeff$" + "11" * 32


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
    max_expires_at_ms: int | None = None,
) -> None:
    record = LinkRecord(
        user_id=user_id,
        file_id=file_id,
        path=None,
        credential_generation=1,
        issued_at_ms=issued_at_ms,
        last_used_ms=issued_at_ms if last_used_ms is None else last_used_ms,
        max_expires_at_ms=(
            issued_at_ms + LINK_MAX_MS if max_expires_at_ms is None else max_expires_at_ms
        ),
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


async def test_purge_expired_covers_absolute_idle_both_and_live_boundaries(
    database: SQLiteDatabase,
) -> None:
    user_id = await _create_user(database)
    now_ms = 10_000
    idle_ms = 1_000
    idle_boundary = now_ms - idle_ms
    for category in range(1, 5):
        max_expired = category in {1, 3}
        idle_expired = category in {2, 3}
        await _insert_token(
            database,
            user_id=user_id,
            digest=f"{category:064x}",
            issued_at_ms=now_ms - 2_000,
            last_used_ms=idle_boundary if idle_expired else idle_boundary + 1,
            max_expires_at_ms=now_ms if max_expired else now_ms + 1,
        )

    async with SQLiteUnitOfWork(database) as uow:
        purged = await DownloadLinkRepository(uow.connection).purge_expired(
            now_ms=now_ms, idle_ms=idle_ms
        )

    assert purged == 3
    assert await _digests(database) == [f"{4:064x}"]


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
