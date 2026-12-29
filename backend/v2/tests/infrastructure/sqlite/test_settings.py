from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import delete, text, update

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.security import CredentialManager
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.settings import SettingsRepository
from aria2deck.infrastructure.sqlite.schema import app_settings
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

RPC_VALUE = "test-rpc-value"


def repository(uow: SQLiteUnitOfWork) -> SettingsRepository:
    return SettingsRepository(uow.connection, CredentialManager(pepper=None, debug=True))


async def test_settings_repository_encrypts_and_restores_all_values(
    database: SQLiteDatabase,
) -> None:
    expected = replace(
        SystemSettings(),
        site_title="V2",
        aria2_rpc_secret=RPC_VALUE,
        tracker_fixed_list=("udp://tracker.example",),
        download_connection_limits={"total_connections": 4},
        updated_at_ms=123,
    )
    async with SQLiteUnitOfWork(database) as uow:
        await repository(uow).save_settings(expected)
    async with SQLiteUnitOfWork(database) as uow:
        assert await repository(uow).get_settings() == expected
    async with database.connection() as connection:
        ciphertext = (
            await connection.execute(text("SELECT aria2_rpc_secret_ciphertext FROM app_settings"))
        ).scalar_one()
    assert RPC_VALUE not in ciphertext


async def test_settings_repository_rejects_missing_singleton(database: SQLiteDatabase) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(delete(app_settings))
        with pytest.raises(DomainError) as caught:
            await repository(uow).get_settings()
        assert caught.value.code is ErrorCode.INVALID_STATE
        with pytest.raises(DomainError) as caught:
            await repository(uow).save_settings(SystemSettings())
        assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "column,value",
    [
        ("tracker_fixed_list_json", '["valid", 1]'),
        ("download_connection_limits_json", "[]"),
        ("download_connection_limits_json", '{"http": "4"}'),
    ],
)
async def test_settings_repository_rejects_corrupt_json_shapes(
    database: SQLiteDatabase, column: str, value: str
) -> None:
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(update(app_settings).values(**{column: value}))
        with pytest.raises(DomainError) as caught:
            await repository(uow).get_settings()
        assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "legacy_key",
    ["authenticated_per_user_connections", "authenticated_per_file_connections"],
)
async def test_settings_repository_rejects_legacy_connection_keys(
    database: SQLiteDatabase, legacy_key: str
) -> None:
    """旧键只能由 schema 5 迁移转换；仓储读取到旧键必须报错，不得静默接受。"""
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            update(app_settings).values(
                download_connection_limits_json=json.dumps({legacy_key: 7})
            )
        )
        with pytest.raises(DomainError) as caught:
            await repository(uow).get_settings()
        assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_settings_repository_round_trips_the_aria2_connection_test_limit(
    database: SQLiteDatabase,
) -> None:
    """新的 aria2 测试限流列名必须能读能写，值保持原样。"""
    async with SQLiteUnitOfWork(database) as uow:
        await repository(uow).save_settings(
            replace(SystemSettings(), aria2_connection_test_rate_limit=17)
        )
    async with SQLiteUnitOfWork(database) as uow:
        settings = await repository(uow).get_settings()
    assert settings.aria2_connection_test_rate_limit == 17
    async with database.connection() as connection:
        stored = (
            await connection.execute(
                text("SELECT aria2_connection_test_rate_limit FROM app_settings")
            )
        ).scalar_one()
    assert stored == 17


async def test_settings_repository_round_trips_the_pack_compression_threads(
    database: SQLiteDatabase,
) -> None:
    """新列的读写映射必须存在，否则保存后读回会退回默认值。"""
    assert SystemSettings().pack_compression_threads == 0
    async with SQLiteUnitOfWork(database) as uow:
        await repository(uow).save_settings(
            replace(SystemSettings(), pack_compression_threads=-3)
        )
    async with SQLiteUnitOfWork(database) as uow:
        settings = await repository(uow).get_settings()
    assert settings.pack_compression_threads == -3
    async with database.connection() as connection:
        stored = (
            await connection.execute(
                text("SELECT pack_compression_threads FROM app_settings")
            )
        ).scalar_one()
    assert stored == -3


async def test_new_database_initial_settings_require_an_encryptor(tmp_path: Path) -> None:
    database = SQLiteDatabase(tmp_path / "new.db")
    try:
        with pytest.raises(DomainError) as caught:
            await initialize_database(database, initial_settings=SystemSettings())
        assert caught.value.code is ErrorCode.CONFIGURATION_INVALID
    finally:
        await database.close()


async def test_new_database_initial_settings_are_seeded_atomically(tmp_path: Path) -> None:
    database = SQLiteDatabase(tmp_path / "seeded.db")
    expected = SystemSettings(
        aria2_rpc_url="http://aria2:6800/jsonrpc",
        aria2_rpc_secret=RPC_VALUE,
        download_connection_limits={
            "per_link_connections": 7,
            "anonymous_total_connections": 0,
        },
    )
    credentials = CredentialManager(pepper=None, debug=True)
    try:
        await initialize_database(
            database, initial_settings=expected, credentials=credentials
        )
        async with SQLiteUnitOfWork(database) as uow:
            actual = await SettingsRepository(uow.connection, credentials).get_settings()
        assert actual == expected
    finally:
        await database.close()


async def test_existing_database_initial_settings_do_not_override_saved_limits(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path / "existing.db")
    credentials = CredentialManager(pepper=None, debug=True)
    try:
        await initialize_database(
            database,
            initial_settings=SystemSettings(
                download_connection_limits={"anonymous_total_connections": 0}
            ),
            credentials=credentials,
        )
        async with SQLiteUnitOfWork(database) as uow:
            settings_repository = SettingsRepository(uow.connection, credentials)
            saved = replace(
                await settings_repository.get_settings(),
                download_connection_limits={
                    "total_connections": 91,
                    "per_link_connections": 6,
                    "per_ip_connections": 14,
                    "anonymous_total_connections": 31,
                    "anonymous_per_ip_connections": 2,
                    "anonymous_per_file_connections": 1,
                },
                updated_at_ms=123,
            )
            await settings_repository.save_settings(saved)

        await initialize_database(
            database,
            initial_settings=SystemSettings(
                download_connection_limits={
                    key: 1000 for key in saved.download_connection_limits
                }
            ),
            credentials=credentials,
        )
        async with SQLiteUnitOfWork(database) as uow:
            actual = await SettingsRepository(uow.connection, credentials).get_settings()

        assert actual == saved
    finally:
        await database.close()
