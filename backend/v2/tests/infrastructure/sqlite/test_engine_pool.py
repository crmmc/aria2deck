from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry

from aria2deck.infrastructure.sqlite import engine as engine_module
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork


async def _assert_connection_pragmas(connection: AsyncConnection) -> None:
    assert (await connection.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
    assert (await connection.execute(text("PRAGMA busy_timeout"))).scalar_one() == 30000
    assert (await connection.execute(text("PRAGMA journal_mode"))).scalar_one() == "wal"
    assert (await connection.execute(text("PRAGMA synchronous"))).scalar_one() == 1


async def test_default_pool_has_two_connections_and_configures_each_once(
    tmp_path: Path,
) -> None:
    # 计数挂在应用实例自己的引擎上：启动升级为读版本、每个步骤与最终校验各开一个
    # 一次性实例，它们的物理连接不属于本用例考察的应用连接池。
    configured: list[int] = []

    def counted_configure(
        connection: AsyncAdapt_aiosqlite_connection, record: ConnectionPoolEntry
    ) -> None:
        configured.append(id(connection))
        engine_module._configure_connection(connection, record)

    database = SQLiteDatabase(tmp_path / "v2.db")
    event.listen(database.engine.sync_engine, "connect", counted_configure)
    try:
        assert isinstance(database.engine.pool, AsyncAdaptedQueuePool)
        assert database.engine.pool.size() == 2
        assert database.engine.pool.timeout() == 30
        await initialize_database(database)
        first = await database.engine.connect()
        second = await database.engine.connect()
        try:
            await _assert_connection_pragmas(first)
            await _assert_connection_pragmas(second)
        finally:
            await first.close()
            await second.close()
        assert len(configured) == 2
        assert len(set(configured)) == 2

        for _ in range(4):
            async with SQLiteUnitOfWork(database):
                pass
            async with database.connection() as connection:
                await _assert_connection_pragmas(connection)
        assert len(configured) == 2
        assert database.engine.pool.checkedout() == 0
    finally:
        await database.close()


async def test_returning_an_open_transaction_rolls_back_writes(
    database: SQLiteDatabase,
) -> None:
    async with database.connection() as connection:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        await connection.execute(
            text(
                "INSERT INTO users (username, username_key, password_hash, is_admin, "
                "quota_bytes, is_initial_password, credential_generation, pending_delete, "
                "delete_retry_count, created_at_ms, updated_at_ms) "
                "VALUES ('dirty', 'dirty', 'h', 0, 0, 0, 1, 0, 0, 1, 1)"
            )
        )

    async with database.connection() as connection:
        assert (
            await connection.execute(text("SELECT COUNT(*) FROM users WHERE username = 'dirty'"))
        ).scalar_one() == 0
        await connection.rollback()


async def test_pool_timeout_is_real_and_returned_connection_remains_usable(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path / "v2.db", pool_size=1, pool_timeout=0.05)
    try:
        await initialize_database(database)
        held = await database.engine.connect()
        with pytest.raises(SQLAlchemyTimeoutError):
            await database.engine.connect()
        assert database.engine.pool.checkedout() == 1
        await held.close()
        async with database.connection() as connection:
            await _assert_connection_pragmas(connection)
        assert database.engine.pool.checkedout() == 0
    finally:
        await database.close()


async def test_cancelling_physical_configuration_closes_aiosqlite_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = set(threading.enumerate())
    started = asyncio.Event()
    original = engine_module._configure_connection

    def configure(
        connection: AsyncAdapt_aiosqlite_connection, record: ConnectionPoolEntry
    ) -> None:
        started.set()
        original(connection, record)

    monkeypatch.setattr(engine_module, "_configure_connection", configure)
    database = SQLiteDatabase(tmp_path / "cancel.db")

    async def connect() -> AsyncConnection:
        return await database.engine.connect()

    task = asyncio.create_task(connect())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await database.close()

    created_threads = set(threading.enumerate()) - baseline
    for thread in created_threads:
        if type(thread).__module__.startswith("aiosqlite"):
            await asyncio.to_thread(thread.join, 1)
    alive = [
        thread.name
        for thread in created_threads
        if type(thread).__module__.startswith("aiosqlite") and thread.is_alive()
    ]
    assert alive == []


async def test_dispose_closes_idle_physical_connections(tmp_path: Path) -> None:
    database = SQLiteDatabase(tmp_path / "v2.db")
    await initialize_database(database)
    assert database.engine.pool.checkedin() >= 1
    await database.close()
    assert database.engine.pool.checkedout() == 0
    assert database.engine.pool.checkedin() == 0
