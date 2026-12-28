from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

TEST_HASH = "h"


async def test_unit_of_work_commits_and_rolls_back_explicitly(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await AccountRepository(uow.connection).create_user(username="a", password_hash=TEST_HASH, is_admin=True, quota_bytes=10, now_ms=1)
    async with database.connection() as connection:
        assert (await connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one() == 1

    with pytest.raises(DomainError):
        async with SQLiteUnitOfWork(database) as uow:
            await AccountRepository(uow.connection).create_user(username="b", password_hash=TEST_HASH, is_admin=False, quota_bytes=10, now_ms=1)
            raise DomainError(ErrorCode.INVALID_STATE, "测试回滚")
    async with database.connection() as connection:
        assert (await connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one() == 1


async def test_unit_of_work_enables_foreign_keys_and_immediate_transactions(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        assert (await uow.connection.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
        with pytest.raises(Exception) as caught:
            await uow.connection.execute(text("INSERT INTO sessions(id, user_id, credential_generation, created_at_ms, expires_at_ms) VALUES ('s', 999, 1, 1, 2)"))
        assert "FOREIGN KEY" in str(caught.value)


async def test_unit_of_work_cannot_be_reentered_or_used_outside_context(database: SQLiteDatabase) -> None:
    uow = SQLiteUnitOfWork(database)
    with pytest.raises(RuntimeError):
        _ = uow.connection
    async with uow:
        with pytest.raises(RuntimeError):
            await uow.__aenter__()
    with pytest.raises(RuntimeError):
        _ = uow.connection


async def test_read_session_only_exposes_connection_inside_context(database: SQLiteDatabase) -> None:
    session = SQLiteReadSession(database)
    with pytest.raises(RuntimeError):
        _ = session.connection
    async with session:
        assert (await session.connection.execute(text("SELECT 1"))).scalar_one() == 1
        assert database.engine.pool.checkedout() == 1
    assert database.engine.pool.checkedout() == 0, "只读会话退出时必须归还连接"
    with pytest.raises(RuntimeError):
        _ = session.connection


async def test_read_session_rejects_dml_and_restores_the_same_physical_connection(
    database: SQLiteDatabase,
) -> None:
    async with SQLiteReadSession(database) as session:
        raw = (await session.connection.get_raw_connection()).driver_connection
        assert (await session.connection.execute(text("PRAGMA query_only"))).scalar_one() == 1
        with pytest.raises(OperationalError, match="readonly|read-only"):
            await session.connection.execute(
                text("INSERT INTO schema_meta (id, schema_version, schema_minor) "
                     "VALUES (:id, :version, 0)"),
                {"id": 2, "version": 12},
            )

    async with SQLiteUnitOfWork(database) as uow:
        assert (await uow.connection.get_raw_connection()).driver_connection is raw
        assert (await uow.connection.execute(text("PRAGMA query_only"))).scalar_one() == 0
        await AccountRepository(uow.connection).create_user(
            username="writable", password_hash=TEST_HASH, is_admin=True,
            quota_bytes=10, now_ms=1,
        )


async def test_read_session_keeps_one_snapshot_across_queries(
    database: SQLiteDatabase,
) -> None:
    async with SQLiteReadSession(database) as session:
        before = (await session.connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one()
        async with SQLiteUnitOfWork(database) as uow:
            await AccountRepository(uow.connection).create_user(
                username="committed-during-read",
                password_hash=TEST_HASH,
                is_admin=True,
                quota_bytes=10,
                now_ms=1,
            )
        after = (await session.connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one()

        assert (before, after) == (0, 0)

    async with database.connection() as connection:
        assert (await connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one() == 1


async def test_read_session_query_only_failure_closes_connection(
    database: SQLiteDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = AsyncConnection.exec_driver_sql

    async def fail_query_only(
        self: AsyncConnection, statement: str, *args: object, **kwargs: object
    ) -> object:
        if statement == "PRAGMA query_only=ON":
            raise RuntimeError("测试只读设置失败")
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "exec_driver_sql", fail_query_only)
    with pytest.raises(RuntimeError, match="测试只读设置失败"):
        async with SQLiteReadSession(database):
            pass
    assert database.engine.pool.checkedout() == 0


async def test_read_session_entry_failure_after_pragma_restores_writability(
    database: SQLiteDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = AsyncConnection.exec_driver_sql

    async def fail_after_query_only(
        self: AsyncConnection, statement: str, *args: object, **kwargs: object
    ) -> object:
        result = await original(self, statement, *args, **kwargs)
        if statement == "PRAGMA query_only=ON":
            raise RuntimeError("测试只读设置后的进入失败")
        return result

    monkeypatch.setattr(AsyncConnection, "exec_driver_sql", fail_after_query_only)
    with pytest.raises(RuntimeError, match="测试只读设置后的进入失败"):
        async with SQLiteReadSession(database):
            pass
    assert database.engine.pool.checkedout() == 0

    async with SQLiteUnitOfWork(database) as uow:
        assert (await uow.connection.execute(text("PRAGMA query_only"))).scalar_one() == 0
        await AccountRepository(uow.connection).create_user(
            username="writable-after-entry-failure",
            password_hash=TEST_HASH,
            is_admin=True,
            quota_bytes=10,
            now_ms=1,
        )
    async with database.connection() as connection:
        assert (await connection.execute(text("SELECT COUNT(*) FROM users"))).scalar_one() == 1


async def test_begin_failure_closes_the_connection(database: SQLiteDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    original = AsyncConnection.exec_driver_sql

    async def fail_begin(
        self: AsyncConnection, statement: str, *args: object, **kwargs: object
    ) -> object:
        if statement == "BEGIN IMMEDIATE":
            raise RuntimeError("测试开始事务失败")
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "exec_driver_sql", fail_begin)
    with pytest.raises(RuntimeError):
        async with SQLiteUnitOfWork(database):
            pass
    assert database.engine.pool.checkedout() == 0
