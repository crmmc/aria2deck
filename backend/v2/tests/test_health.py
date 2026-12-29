from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from aria2deck.api.health import ready
from aria2deck.bootstrap import _database_is_ready, create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.instance_lock import InstanceLock
from aria2deck.infrastructure.sqlite.bootstrap import (
    database_is_ready,
    initialize_database,
)
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.schema import SCHEMA_CURRENT


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=True,
    )


def test_bootstrap_injects_one_shutdown_budget_into_both_controls(tmp_path: Path):
    settings = Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=True,
        shutdown_timeout_seconds=1.25,
    )

    app = create_app(settings=settings)

    assert app.state.supervisor._stop_timeout_seconds == 1.25
    assert app.state.pack_dispatcher.writer_control._stop_timeout_seconds == 1.25


@pytest.mark.parametrize("path", ["/api/health", "/api/health/live", "/api/health/ready"])
def test_health_endpoints(tmp_path: Path, path: str) -> None:
    with TestClient(create_app(settings=_settings(tmp_path))) as client:
        response = client.get(path)

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_lifespan_releases_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[SQLiteDatabase] = []
    closed: list[SQLiteDatabase] = []
    original_init = SQLiteDatabase.__init__
    original_close = SQLiteDatabase.close

    def track_init(
        self: SQLiteDatabase,
        path: Path,
        *,
        pool_size: int = 2,
        pool_timeout: float = 30,
    ) -> None:
        original_init(self, path, pool_size=pool_size, pool_timeout=pool_timeout)
        created.append(self)

    async def track_close(database: SQLiteDatabase) -> None:
        closed.append(database)
        await original_close(database)

    monkeypatch.setattr(SQLiteDatabase, "__init__", track_init)
    monkeypatch.setattr(SQLiteDatabase, "close", track_close)
    settings = _settings(tmp_path)
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/api/health/ready").status_code == 200
        assert settings.database_path.is_file()

    # 第一个实例是应用自己的池（create_app 时创建）；启动升级为读版本、每个步骤与最终
    # 校验各开一个一次性实例。两者都必须被关闭，应用池关完不能留下空闲物理连接。
    application_database = created[0]
    assert application_database.path == settings.database_path
    assert application_database in closed
    assert closed[-1] is application_database
    assert len(closed) == len(created)
    assert application_database.engine.pool.checkedin() == 0
    assert application_database.engine.pool.checkedout() == 0


def test_lifespan_closes_the_aria2_session_before_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭顺序：worker 停 → aria2 会话关 → 数据库关 → 实例锁释放。"""
    from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient

    order: list[str] = []
    original_backend_close = Aria2SubmissionClient.close
    original_database_close = SQLiteDatabase.close

    async def close_backend(client: Aria2SubmissionClient) -> None:
        order.append("aria2")
        await original_backend_close(client)

    async def close_database(database: SQLiteDatabase) -> None:
        order.append("database")
        await original_database_close(database)

    monkeypatch.setattr(Aria2SubmissionClient, "close", close_backend)
    monkeypatch.setattr(SQLiteDatabase, "close", close_database)
    with TestClient(create_app(settings=_settings(tmp_path))) as client:
        assert client.get("/api/health/ready").status_code == 200

    # 启动升级的一次性实例在启动阶段就已关闭，排在 aria2 之前；
    # 关停顺序的关键断言是应用数据库最后关闭、且紧跟在 aria2 会话之后。
    assert order[-2:] == ["aria2", "database"]
    assert order.count("aria2") == 1


@pytest.mark.parametrize(
    ("pending_workers", "active_writers"),
    [(["stubborn-worker"], []), ([], [41])],
)
def test_shutdown_preserves_resources_for_pending_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pending_workers: list[str],
    active_writers: list[int],
):
    from aria2deck.application.downloads.ws_service import WebSocketTaskService
    from aria2deck.application.system.supervisor import WorkerSupervisor
    from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient
    from aria2deck.infrastructure.monitoring_logs import MonitoringLogs
    from aria2deck.infrastructure.pack_writer import PackWriterControl

    released: list[str] = []
    locks: list[InstanceLock] = []
    monitors: list[MonitoringLogs] = []
    backends: list[Aria2SubmissionClient] = []
    original_lock_acquire = InstanceLock.acquire
    original_lock_release = InstanceLock.release
    original_monitor_start = MonitoringLogs.start
    original_monitor_stop = MonitoringLogs.stop
    original_backend_init = Aria2SubmissionClient.__init__
    original_backend_close = Aria2SubmissionClient.close

    async def start_workers(self):
        return None

    async def stop_workers(self):
        return pending_workers

    def acquire_lock(lock):
        original_lock_acquire(lock)
        locks.append(lock)

    def start_monitor(monitor):
        original_monitor_start(monitor)
        monitors.append(monitor)

    def init_backend(client, *args, **kwargs):
        original_backend_init(client, *args, **kwargs)
        backends.append(client)

    async def close_websocket(service):
        released.append("websocket")

    async def close_backend(client):
        released.append("aria2")

    async def close_database(database):
        released.append("database")

    async def stop_monitor(monitor):
        released.append("monitoring_logs")

    def release_lock(lock):
        released.append("instance_lock")

    monkeypatch.setattr(WorkerSupervisor, "start", start_workers)
    monkeypatch.setattr(WorkerSupervisor, "stop", stop_workers)
    monkeypatch.setattr(PackWriterControl, "active_writer_ids", lambda self: active_writers)
    monkeypatch.setattr(InstanceLock, "acquire", acquire_lock)
    monkeypatch.setattr(InstanceLock, "release", release_lock)
    monkeypatch.setattr(MonitoringLogs, "start", start_monitor)
    monkeypatch.setattr(MonitoringLogs, "stop", stop_monitor)
    monkeypatch.setattr(WebSocketTaskService, "shutdown", close_websocket)
    monkeypatch.setattr(Aria2SubmissionClient, "close", close_backend)
    monkeypatch.setattr(Aria2SubmissionClient, "__init__", init_backend)
    monkeypatch.setattr(SQLiteDatabase, "close", close_database)

    try:
        with TestClient(create_app(settings=_settings(tmp_path))):
            released.clear()

        assert released == []
        assert "保留恢复现场" in caplog.text
        for name in pending_workers:
            assert name in caplog.text
        for pack_id in active_writers:
            assert str(pack_id) in caplog.text
    finally:
        for lock in locks:
            original_lock_release(lock)
        for monitor in monitors:
            asyncio.run(original_monitor_stop(monitor))
        for backend in backends:
            asyncio.run(original_backend_close(backend))


def test_shutdown_releases_all_resources_in_order_without_pending_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aria2deck.application.downloads.ws_service import WebSocketTaskService
    from aria2deck.infrastructure.aria2_submission import Aria2SubmissionClient
    from aria2deck.infrastructure.monitoring_logs import MonitoringLogs

    order: list[str] = []
    original_websocket_close = WebSocketTaskService.shutdown
    original_backend_close = Aria2SubmissionClient.close
    original_database_close = SQLiteDatabase.close
    original_monitor_stop = MonitoringLogs.stop
    original_lock_release = InstanceLock.release

    async def close_websocket(service):
        order.append("websocket")
        await original_websocket_close(service)

    async def close_backend(client):
        order.append("aria2")
        await original_backend_close(client)

    async def close_database(database):
        order.append("database")
        await original_database_close(database)

    async def stop_monitor(monitor):
        order.append("monitoring_logs")
        await original_monitor_stop(monitor)

    def release_lock(lock):
        order.append("instance_lock")
        original_lock_release(lock)

    monkeypatch.setattr(WebSocketTaskService, "shutdown", close_websocket)
    monkeypatch.setattr(Aria2SubmissionClient, "close", close_backend)
    monkeypatch.setattr(SQLiteDatabase, "close", close_database)
    monkeypatch.setattr(MonitoringLogs, "stop", stop_monitor)
    monkeypatch.setattr(InstanceLock, "release", release_lock)

    with TestClient(create_app(settings=_settings(tmp_path))):
        pass

    assert order[-5:] == [
        "websocket",
        "aria2",
        "database",
        "monitoring_logs",
        "instance_lock",
    ]


def test_structural_drift_blocks_application_startup(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    database = SQLiteDatabase(settings.database_path)

    async def create_drift() -> None:
        await initialize_database(database)
        async with database.connection() as connection:
            await connection.execute(text("DROP INDEX uq_download_attempts_live_resource"))
            await connection.commit()
        await database.close()

    asyncio.run(create_drift())
    with pytest.raises(DomainError) as caught:
        with TestClient(create_app(settings=settings)) as client:
            assert client.get("/api/health/ready").status_code != 200
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    lock = InstanceLock(settings.instance_lock_path)
    lock.acquire()
    lock.release()


def test_startup_upgrades_an_old_database_before_serving(tmp_path: Path) -> None:
    """换镜像即升级：启动把 (5,0) 库升到程序版本，之后才对外提供 ready。"""
    settings = _settings(tmp_path)

    async def downgrade() -> None:
        database = SQLiteDatabase(settings.database_path)
        await initialize_database(database)
        async with database.connection() as connection:
            await connection.execute(text("DROP INDEX ix_content_objects_tombstoned"))
            await connection.execute(text("DROP INDEX ix_users_pending_delete"))
            await connection.execute(
                text("ALTER TABLE app_settings DROP COLUMN pack_compression_threads")
            )
            await connection.execute(text("ALTER TABLE schema_meta DROP COLUMN schema_minor"))
            await connection.execute(text("UPDATE schema_meta SET schema_version = 5"))
            await connection.commit()
        await database.close()

    asyncio.run(downgrade())

    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/api/health/ready").status_code == 200

    database = SQLiteDatabase(settings.database_path)

    async def read() -> tuple[tuple[int, int], int]:
        async with database.connection() as connection:
            version = (
                await connection.execute(
                    text("SELECT schema_version, schema_minor FROM schema_meta WHERE id = 1")
                )
            ).one()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name IN "
                        "('ix_content_objects_tombstoned', 'ix_users_pending_delete')"
                    )
                )
            ).scalar_one()
        await database.close()
        return (int(version[0]), int(version[1])), int(indexes)

    stored, index_count = asyncio.run(read())
    assert stored == SCHEMA_CURRENT
    assert index_count == 2
    backups = sorted(settings.database_path.parent.glob("v2-pre-upgrade-5.0-*.db"))
    assert len(backups) == 1


def test_startup_does_not_serve_when_the_upgrade_fails(tmp_path: Path) -> None:
    """升级失败必须拦住启动，错误里要能看到步骤、原因与备份路径。"""
    settings = _settings(tmp_path)

    async def prepare_conflict() -> None:
        database = SQLiteDatabase(settings.database_path)
        await initialize_database(database)
        async with database.connection() as connection:
            await connection.execute(text("DROP INDEX ix_content_objects_tombstoned"))
            await connection.execute(text("DROP INDEX ix_users_pending_delete"))
            await connection.execute(text("ALTER TABLE schema_meta DROP COLUMN schema_minor"))
            await connection.execute(text("UPDATE schema_meta SET schema_version = 5"))
            # 同名但定义不同的索引：IF NOT EXISTS 不替换，最终校验必须拒绝。
            await connection.execute(
                text("CREATE INDEX ix_content_objects_tombstoned ON content_objects (deletion_state)")
            )
            await connection.commit()
        await database.close()

    asyncio.run(prepare_conflict())

    with pytest.raises(DomainError) as caught:
        with TestClient(create_app(settings=settings)) as client:
            client.get("/api/health/ready")

    message = str(caught.value)
    assert caught.value.code is ErrorCode.SCHEMA_MISMATCH
    assert "ix_content_objects_tombstoned" in message
    assert "结构校验失败" in message
    assert "升级前备份" in message
    backups = sorted(settings.database_path.parent.glob("v2-pre-upgrade-5.0-*.db"))
    assert len(backups) == 1
    assert str(backups[0]) in message
    # 启动被拒绝后实例锁必须已经释放，重启才有机会继续。
    lock = InstanceLock(settings.instance_lock_path)
    lock.acquire()
    lock.release()


def test_second_application_instance_is_rejected_and_lock_is_released_on_shutdown(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    first = create_app(settings=settings)
    second = create_app(settings=settings)
    with TestClient(first) as client:
        with pytest.raises(DomainError) as caught:
            with TestClient(second):
                pass
        assert caught.value.code is ErrorCode.INVALID_STATE
        assert client.get("/api/health/ready").status_code == 200

    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get("/api/health/ready").status_code == 200


def test_corrupt_database_blocks_application_startup(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.database_path.parent.mkdir(parents=True)
    settings.database_path.write_bytes(b"not a SQLite database")

    with pytest.raises(SQLAlchemyError):
        with TestClient(create_app(settings=settings)):
            pass


def test_runtime_index_drop_keeps_ready_up(tmp_path: Path) -> None:
    """结构验收只在启动与迁移执行：运行中删掉索引不再让 ready 变红，live 照旧。"""

    async def exercise() -> None:
        settings = _settings(tmp_path)
        app = create_app(settings=settings)
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                initial = await client.get("/api/health/ready")
                database = SQLiteDatabase(settings.database_path)
                async with database.connection() as connection:
                    await connection.execute(text("DROP INDEX uq_download_attempts_live_resource"))
                    await connection.commit()
                await database.close()
                still_ready = await client.get("/api/health/ready")
                live = await client.get("/api/health/live")

        assert initial.status_code == 200
        assert initial.json() == {"ok": True}
        assert still_ready.status_code == 200
        assert still_ready.json() == {"ok": True}
        assert live.status_code == 200
        assert live.json() == {"ok": True}
        assert app.state.readiness_check is None

    asyncio.run(exercise())


def test_database_readiness_check_ignores_structural_drift(tmp_path: Path) -> None:
    """`database_is_ready` 只确认 schema_meta 可读，不比对表、列与索引。"""

    async def exercise() -> None:
        database = SQLiteDatabase(_settings(tmp_path).database_path)
        await initialize_database(database)
        assert await _database_is_ready(database)
        async with database.connection() as connection:
            await connection.execute(text("DROP INDEX uq_download_attempts_live_resource"))
            await connection.commit()
        assert await _database_is_ready(database)
        await database.close()

    asyncio.run(exercise())


def test_readiness_check_executes_only_the_lightweight_schema_read(
    tmp_path: Path,
) -> None:
    """一次就绪探测只允许一条数据库语句：完整结构校验是每 2 秒一次的高 CPU 根因。"""

    async def exercise() -> None:
        database = SQLiteDatabase(_settings(tmp_path).database_path)
        await initialize_database(database)
        # 预热连接池：物理连接建立时执行的 PRAGMA 与就绪探测无关。
        async with database.connection() as connection:
            await connection.execute(text("SELECT 1"))
        statements: list[str] = []

        def record(conn: object, cursor: object, statement: str, *args: object) -> None:
            statements.append(" ".join(statement.split()).lower())

        event.listen(database.engine.sync_engine, "before_cursor_execute", record)
        try:
            assert await _database_is_ready(database)
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", record)
        await database.close()

        assert len(statements) == 1
        assert "schema_meta" in statements[0]
        assert "sqlite_master" not in statements[0]
        assert "pragma_" not in statements[0]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE schema_meta",
        "DELETE FROM schema_meta",
        "DROP INDEX ix_content_objects_pending_delete",
    ],
)
def test_readiness_check_fails_closed_only_when_the_row_is_unreadable(
    tmp_path: Path, damage: str
) -> None:
    async def exercise() -> None:
        database = SQLiteDatabase(_settings(tmp_path).database_path)
        await initialize_database(database)
        async with database.connection() as connection:
            await connection.execute(text(damage))
            await connection.commit()
        available = await database_is_ready(database)
        await database.close()

        # 表被删或单行被删都无法读到 schema_meta 行；删索引不影响可读性。
        assert available is ("DROP INDEX ix_content_objects_pending_delete" in damage)

    asyncio.run(exercise())


def test_ready_reports_503_when_the_database_cannot_be_read(tmp_path: Path) -> None:
    """数据库读不出来时 ready 必须 503，而不是因为「不做结构验收」就放行。"""

    async def exercise() -> None:
        settings = _settings(tmp_path)
        app = create_app(settings=settings)
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                assert (await client.get("/api/health/ready")).status_code == 200
                database = SQLiteDatabase(settings.database_path)
                async with database.connection() as connection:
                    await connection.execute(text("DROP TABLE schema_meta"))
                    await connection.commit()
                await database.close()
                unreadable = await client.get("/api/health/ready")

        assert unreadable.status_code == 503
        assert unreadable.json() == {"ok": False, "errors": ["数据库不可用"]}

    asyncio.run(exercise())


def test_ready_uses_the_registered_readiness_check() -> None:
    app = FastAPI()

    async def check() -> bool:
        return True

    app.state.readiness_check = check
    request = Request(
        {"type": "http", "app": app, "method": "GET", "path": "/", "headers": []}
    )

    response = asyncio.run(ready(request))

    assert response.status_code == 200
    assert response.body == b'{"ok":true}'


def test_ready_before_lifespan_startup_is_unavailable(tmp_path: Path) -> None:
    client = TestClient(create_app(settings=_settings(tmp_path)))

    response = client.get("/api/health/ready")

    assert response.status_code == 503
    assert response.json() == {"ok": False, "errors": ["数据库不可用"]}


def test_unknown_api_is_not_served_as_a_page(tmp_path: Path) -> None:
    with TestClient(create_app(settings=_settings(tmp_path))) as client:
        response = client.get("/api/not-registered")

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "接口不存在"}}
