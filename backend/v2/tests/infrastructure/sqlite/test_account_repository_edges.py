from __future__ import annotations

import pytest
from sqlalchemy import text

from aria2deck.domain.accounts import AccountStatus
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

HASH = "ab" * 32
LOOKUP_VALUE = "test-lookup-value"


async def create_user(database: SQLiteDatabase) -> int:
    async with SQLiteUnitOfWork(database) as uow:
        return await AccountRepository(uow.connection).create_user(
            username="admin",
            password_hash=HASH,
            is_admin=True,
            quota_bytes=100,
            now_ms=1,
        )


async def test_account_repository_missing_rows_and_conditional_writes(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        assert await repository.find_user_by_username("missing") is None
        assert len(await repository.list_users(offset=0, limit=20)) == 1
        with pytest.raises(DomainError) as caught:
            await repository.get_quota(999)
        assert caught.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(DomainError) as caught:
            await repository.update_user(
                user_id=999,
                username="missing",
                username_key="missing",
                password_hash=HASH,
                is_admin=False,
                quota_bytes=1,
                is_initial_password=False,
                status=AccountStatus.ACTIVE,
                now_ms=2,
            )
        assert caught.value.code is ErrorCode.NOT_FOUND
        assert not await repository.change_password(
            user_id=user_id,
            expected_generation=999,
            password_hash=HASH,
            is_initial_password=False,
            status=AccountStatus.ACTIVE,
            now_ms=2,
        )
        with pytest.raises(DomainError):
            await repository.mark_pending_delete(user_id=999, now_ms=2)
        assert await repository.get_session_user("missing") is None
        assert await repository.get_api_token_user("missing") is None
        with pytest.raises(DomainError) as caught:
            await repository.set_rpc_secret(
                user_id=999, ciphertext=None, prefix=None, now_ms=2
            )
        assert caught.value.code is ErrorCode.NOT_FOUND
        assert not await repository.hard_delete_user(user_id)


async def test_rpc_secret_candidates_are_narrowed_by_prefix(
    database: SQLiteDatabase,
) -> None:
    first_id = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        second_id = await repository.create_user(
            username="second",
            password_hash=HASH,
            is_admin=False,
            quota_bytes=100,
            now_ms=1,
        )
        await repository.set_rpc_secret(
            user_id=first_id, ciphertext="first-ciphertext", prefix="first-prefix", now_ms=1
        )
        await repository.set_rpc_secret(
            user_id=second_id, ciphertext="second-ciphertext", prefix="second-prefix", now_ms=1
        )

        matching = await repository.list_rpc_enabled_users(prefix="second-prefix")
        missing = await repository.list_rpc_enabled_users(prefix="missing-prefix")

    assert [user.id for user in matching] == [second_id]
    assert missing == []


async def test_token_repository_round_trip_and_missing_delete(
    database: SQLiteDatabase,
) -> None:
    user_id = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        token_id = await repository.create_api_token(
            user_id=user_id,
            name="CLI",
            token_digest=LOOKUP_VALUE,
            prefix="prefix",
            now_ms=1,
        )
        await repository.touch_api_token(token_id=token_id, now_ms=2)
        result = await repository.get_api_token_user(LOOKUP_VALUE)
        assert result is not None
        token, owner = result
        assert token.id == token_id
        assert token.last_used_at_ms == 2
        assert owner.id == user_id
        assert await repository.count_api_tokens(user_id) == 1
        assert len(await repository.list_api_tokens(user_id=user_id, offset=0, limit=20)) == 1
        await repository.delete_api_token(token_id=token_id, user_id=user_id)
        with pytest.raises(DomainError) as caught:
            await repository.delete_api_token(token_id=token_id, user_id=user_id)
        assert caught.value.code is ErrorCode.NOT_FOUND

    async with database.connection() as connection:
        assert (await connection.execute(text("SELECT COUNT(*) FROM api_tokens"))).scalar_one() == 0


@pytest.mark.parametrize(("offset_ms", "expired"), [(-1, True), (0, True), (1, False)])
async def test_expired_session_delete_follows_the_expiry_boundary(
    database: SQLiteDatabase, offset_ms: int, expired: bool
) -> None:
    """expires_at_ms <= now_ms 视为过期：恰好到期即删，晚 1 毫秒仍保留。"""
    user_id = await create_user(database)
    now_ms = 10_000
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        await repository.create_session(
            session_id="boundary",
            user_id=user_id,
            credential_generation=1,
            now_ms=1,
            expires_at_ms=now_ms + offset_ms,
        )
        assert await repository.count_expired_sessions(now_ms) == int(expired)
        assert await repository.delete_expired_sessions(now_ms) == int(expired)
    async with database.connection() as connection:
        remaining = (await connection.execute(text("SELECT id FROM sessions"))).scalars().all()
    assert remaining == ([] if expired else ["boundary"])


async def test_expired_session_cleanup_keeps_revoked_rows_until_expiry(
    database: SQLiteDatabase,
) -> None:
    """撤销不是删除条件：已撤销但未过期的行留到过期，重复执行零删除不报错。"""
    user_id = await create_user(database)
    now_ms = 10_000
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        for session_id, expires_at_ms, revoked_at_ms in (
            ("fresh", now_ms + 60_000, None),
            ("revoked-fresh", now_ms + 60_000, 1),
            ("expired", now_ms - 1, None),
            ("revoked-expired", now_ms - 1, 1),
        ):
            await repository.create_session(
                session_id=session_id,
                user_id=user_id,
                credential_generation=1,
                now_ms=1,
                expires_at_ms=expires_at_ms,
            )
            if revoked_at_ms is not None:
                await repository.revoke_session(session_id=session_id, now_ms=revoked_at_ms)
        assert await repository.count_expired_sessions(now_ms) == 2
        assert await repository.delete_expired_sessions(now_ms) == 2
        assert await repository.count_expired_sessions(now_ms) == 0
        assert await repository.delete_expired_sessions(now_ms) == 0
    async with database.connection() as connection:
        remaining = (await connection.execute(text("SELECT id FROM sessions"))).scalars().all()
    assert sorted(remaining) == ["fresh", "revoked-fresh"]


async def test_pending_users_page_follows_the_id_cursor(database: SQLiteDatabase) -> None:
    """键集分页：id > after_id 按升序取 limit 条，游标到末尾返回空页。"""
    first = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        second = await repository.create_user(
            username="second", password_hash=HASH, is_admin=False, quota_bytes=100, now_ms=2
        )
        third = await repository.create_user(
            username="third", password_hash=HASH, is_admin=False, quota_bytes=100, now_ms=3
        )
        for user_id in (first, second, third):
            await repository.mark_pending_delete(user_id=user_id, now_ms=4)

        assert await repository.list_pending_users(after_id=0, limit=2) == [first, second]
        assert await repository.list_pending_users(after_id=second, limit=2) == [third]
        assert await repository.list_pending_users(after_id=third, limit=2) == []
        assert await repository.list_pending_users(after_id=0, limit=1) == [first]


async def test_status_round_trip_and_active_admin_counting(database: SQLiteDatabase) -> None:
    admin_id = await create_user(database)
    async with SQLiteUnitOfWork(database) as uow:
        repository = AccountRepository(uow.connection)
        assert (await repository.get_user(admin_id)).status is AccountStatus.ACTIVE
        assert await repository.count_active_admins() == 1

        await repository.update_user(
            user_id=admin_id,
            username="admin",
            username_key="admin",
            password_hash=HASH,
            is_admin=True,
            quota_bytes=100,
            is_initial_password=False,
            status=AccountStatus.LOCKED,
            now_ms=3,
        )
        assert (await repository.get_user(admin_id)).status is AccountStatus.LOCKED
        assert await repository.count_active_admins() == 0

        assert await repository.change_password(
            user_id=admin_id,
            expected_generation=1,
            password_hash=HASH,
            is_initial_password=True,
            status=AccountStatus.ACTIVE,
            now_ms=4,
        )
        assert (await repository.get_user(admin_id)).status is AccountStatus.ACTIVE
        assert await repository.count_active_admins() == 1

        second = await repository.create_user(
            username="second",
            password_hash=HASH,
            is_admin=True,
            quota_bytes=100,
            now_ms=5,
        )
        assert await repository.count_active_admins() == 2
        await repository.mark_pending_delete(user_id=second, now_ms=6)
        assert await repository.count_active_admins() == 1
