from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, Cookies, Response
from sqlalchemy import text

from aria2deck.bootstrap import create_app
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.download_fakes import install_offline_preflight

PASSWORD = "ab" * 32
OTHER_PASSWORD = "cd" * 32
THIRD_PASSWORD = "ef" * 32


@pytest.fixture(autouse=True)
def _skip_startup_orphan_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    """跳过启动恢复里的 aria2 孤儿扫描。

    `DownloadRecoveryService.recover()` 的最后一步 `purge_orphans()` 会调用
    aria2 RPC `tellActive`。测试环境没有 aria2 进程，每次应用启动都要等
    连接超时（约 1.8 秒），而空库下没有孤儿可清，跳过不改变任何断言。

    用 autouse + 类级 patch：本目录下自行 `create_app()` 的测试同样生效，
    不需要逐个改调用点。直接验证该行为的测试在 `tests/application` 与
    `tests/infrastructure`，不受本 fixture 影响。
    """
    from aria2deck.application.downloads.lifecycle import DownloadLifecycleService

    async def no_orphans(self: DownloadLifecycleService) -> None:
        return None

    monkeypatch.setattr(DownloadLifecycleService, "purge_orphans", no_orphans)


@pytest.fixture(autouse=True)
def _offline_aria2_idle_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """空闲轮询会真连 aria2 `getVersion` 探测健康，测试环境没有 aria2。

    探测结果直接写共享的 `BackendConnectivity` 计数：每次探测失败都给计数器 +1，
    与本目录里手动驱动计数器的用例（`test_settings_system` 的两失败才 degraded）
    叠加后提前越阈。本地有 aria2 监听 6800 时探测成功反而清零，CI 上必然失败，
    于是同一用例本地绿、CI 红——纯时序 flake。

    这里把探测整体置空而不是让它返回成功：成功探测会把计数器清零，同样干扰
    手动计数的用例。探测本身的行为（成功翻转、失败翻转、超时不卡轮询）由
    `tests/application/test_download_lifecycle.py` 用替身后端真实覆盖。
    """
    from aria2deck.application.downloads.lifecycle import DownloadLifecycleService

    async def no_probe(self: DownloadLifecycleService) -> None:
        return None

    monkeypatch.setattr(DownloadLifecycleService, "_probe_backend", no_probe)


@pytest.fixture(autouse=True)
def _offline_tracker_fetcher(app: FastAPI) -> None:
    """保存配置会按远程源重建 Tracker 缓存，API 测试不能让真实 HTTP 出网。

    需要控制抓取结果的测试（`tests/api/test_trackers.py`）自己换掉 fetcher。
    """

    class OfflineFetcher:
        async def fetch_text(self, url: str) -> str:
            return ""

    app.state.tracker_service.fetcher = OfflineFetcher()


@pytest.fixture(autouse=True)
def _offline_http_preflight(app: FastAPI) -> None:
    """HTTP 任务添加前的 GET 预检会真连原站，API 测试不能出网。

    需要控制预检结果的测试自己注入替身（见 `FakePreflightClient`）。
    """
    install_offline_preflight(app.state.download_commands.preflight)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_path=tmp_path / "data" / "v2.db",
        download_directory=tmp_path / "downloads",
        static_directory=tmp_path / "static",
        debug=True,
        # 后台循环小节拍：只对带 `background_workers` 标记的用例生效，未标记的用例
        # 根本不启动 worker（见下方 `app` fixture），于是收敛从「秒级碰运气」变为
        # 确定快速，消除高负载 CI 上的轮询超时型 flaky。
        # 不低于 0.2s：创建响应等「初始态」断言依赖请求窗口内不被认领，
        # 请求内两次 DB 操作 <5ms，0.2s 留 40 倍余量。
        background_poll_interval_seconds=0.2,
    )


@pytest.fixture
def app(
    settings: Settings, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> FastAPI:
    application = create_app(settings=settings)
    if request.node.get_closest_marker("background_workers") is None:
        # 默认不启动后台 worker：API 测试与 0.2 秒节拍竞争的根源在此关掉，
        # 需要 worker 推进的用例显式标记 background_workers（见 testing-guidelines.md）。
        from aria2deck.application.system.supervisor import WorkerSupervisor

        async def no_start(self: WorkerSupervisor) -> None:
            return None

        monkeypatch.setattr(WorkerSupervisor, "start", no_start)
    return application


class PortalClient:
    """在主 TestClient 的应用循环中发请求，同时隔离 Cookie 与来源地址。"""

    def __init__(
        self, owner: TestClient, *, client: tuple[str, int] = ("testclient", 50000)
    ) -> None:
        self.app = owner.app
        self.portal = owner.portal
        self.client_address = client
        self.cookies = Cookies()
        self._session: AsyncClient | None = None

    def request(self, method: str, path: str, **kwargs: object) -> Response:
        async def send() -> Response:
            if self._session is None:
                transport = ASGITransport(app=self.app, client=self.client_address)
                self._session = AsyncClient(
                    transport=transport, base_url="http://testserver", cookies=self.cookies
                )
                self.cookies = self._session.cookies
            return await self._session.request(method, path, **kwargs)

        if self.portal is None:
            raise RuntimeError("主 TestClient 尚未进入上下文")
        return self.portal.call(send)

    def get(self, path: str, **kwargs: object) -> Response:
        return self.request("GET", path, **kwargs)

    def head(self, path: str, **kwargs: object) -> Response:
        return self.request("HEAD", path, **kwargs)

    def post(self, path: str, **kwargs: object) -> Response:
        return self.request("POST", path, **kwargs)

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.aclose()

    def __enter__(self) -> PortalClient:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.portal is None:
            raise RuntimeError("主 TestClient 的 portal 已提前关闭")
        self.portal.call(self.aclose)


def portal_client(
    owner: TestClient, *, client: tuple[str, int] = ("testclient", 50000)
) -> PortalClient:
    portal = PortalClient(owner, client=client)
    clients = getattr(owner, "portal_clients", None)
    if clients is None:
        clients = []
        owner.portal_clients = clients
    clients.append(portal)
    return portal


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        try:
            yield test_client
        finally:
            for portal in getattr(test_client, "portal_clients", []):
                if test_client.portal is None:
                    raise RuntimeError("主 TestClient 的 portal 已提前关闭")
                test_client.portal.call(portal.aclose)


def create_admin(client: TestClient) -> dict[str, object]:
    response = client.post(
        "/api/v2/users",
        json={"username": "admin", "password": PASSWORD, "is_admin": True},
    )
    assert response.status_code == 201
    return response.json()


def login(client: TestClient, username: str = "admin", password: str = PASSWORD) -> str:
    response = client.post(
        "/api/v2/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200
    return response.cookies["aria2deck_v2_session"]


def create_user(
    client: TestClient,
    username: str = "user",
    *,
    password: str = OTHER_PASSWORD,
    is_admin: bool = False,
) -> dict[str, object]:
    response = client.post(
        "/api/v2/users",
        json={"username": username, "password": password, "is_admin": is_admin},
    )
    assert response.status_code == 201
    return response.json()


def fetch_task(client: TestClient, task_id: int) -> dict[str, object]:
    """按 id 取单个任务投影：先查活动列表，再查历史（GET /tasks/{id} 已移除）。"""
    for path in ("/api/v2/tasks", "/api/v2/history"):
        items = client.get(f"{path}?page=1&page_size=100").json()["items"]
        for item in items:
            if item["id"] == task_id:
                return item
    raise AssertionError(f"任务 {task_id} 既不在活动列表也不在历史中")


def fetch_user(client: TestClient, user_id: int) -> dict[str, object]:
    """按 id 从用户列表取单个用户（GET /users/{id} 已移除）。"""
    items = client.get("/api/v2/users?page=1&page_size=100").json()["items"]
    for item in items:
        if item["id"] == user_id:
            return item
    raise AssertionError(f"用户 {user_id} 不在用户列表中")


def set_user_status(settings: Settings, user_id: int, status: str) -> None:
    """直接把账号写成指定状态：锁定只能由迁移/结构升级产生，没有写它的 HTTP 入口。"""

    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    text("UPDATE users SET status = :status WHERE id = :user_id"),
                    {"status": status, "user_id": user_id},
                )
        finally:
            await database.close()

    asyncio.run(write())
