from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from aria2deck.application.downloads.broadcast import BroadcastMessage, TaskBroadcast
from aria2deck.application.downloads.lifecycle import DownloadLifecycleService
from aria2deck.application.downloads.projection import TaskProjector
from aria2deck.application.downloads.queries import DownloadQueryService
from aria2deck.application.downloads.ws_service import (
    ConnectionRegistry,
    WebSocketTaskService,
)
from aria2deck.application.settings.rate_limit import RateLimiter
from aria2deck.domain.accounts import AccountStatus, CredentialKind, User
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

from .test_download_lifecycle import GID, Runtime, observation, runtime

SESSION = "session-raw-id"
PRINCIPAL_USER_ID = 11


def _user() -> User:
    return User(
        id=PRINCIPAL_USER_ID,
        username="ws-user",
        username_key="ws-user",
        password_hash="x",  # noqa: S106  # 测试假数据，非真实凭证
        status=AccountStatus.ACTIVE,
        is_admin=False,
        quota_bytes=100,
        is_initial_password=False,
        pending_delete=False,
        credential_generation=1,
        created_at_ms=1,
        updated_at_ms=1,
    )


class FakeAuthenticator:
    def __init__(self) -> None:
        self.valid = True
        self.calls = 0

    async def authenticate_session(self, raw_session_id: str) -> object:
        self.calls += 1
        if not self.valid or raw_session_id != SESSION:
            raise DomainError(ErrorCode.UNAUTHENTICATED, "会话无效")
        from aria2deck.application.accounts.models import Principal

        return Principal(_user(), CredentialKind.SESSION, session_id="digest")


class FakeSocket:
    def __init__(self) -> None:
        self.accepted = False
        self.closed: int | None = None
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.sent: list[str] = []
        self.send_error: Exception | None = None

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        return await self.inbox.get()

    async def send_text(self, message: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(message)

    async def close(self, code: int = 1000) -> None:
        self.closed = code

    async def push(self, text: str) -> None:
        await self.inbox.put(text)


def _service(
    *,
    broadcast: TaskBroadcast | None = None,
    authenticator: FakeAuthenticator | None = None,
    allowed_origins: frozenset[str] = frozenset(),
    registry: ConnectionRegistry | None = None,
    limiter: RateLimiter | None = None,
    sleep=None,
) -> tuple[WebSocketTaskService, TaskBroadcast, FakeAuthenticator]:
    bus = broadcast or TaskBroadcast()
    auth = authenticator or FakeAuthenticator()
    service = WebSocketTaskService(
        authenticator=auth,
        broadcast=bus,
        registry=registry,
        allowed_origins=allowed_origins,
        limiter=limiter or RateLimiter(settings=SystemSettings, clock_ms=lambda: 0),
        sleep=sleep or asyncio.sleep,
        idle_timeout_seconds=0.2,
        revalidate_interval_seconds=0.05,
    )
    return service, bus, auth


def _handle(service, socket, *, session=SESSION, origin=None, ip="1.2.3.4"):
    return service.handle(socket, session_id=session, origin=origin, ip=ip)


async def test_unauthenticated_and_bad_origin_close_before_accept() -> None:
    service, _, _ = _service()
    no_cookie = FakeSocket()
    await _handle(service, no_cookie, session=None)
    assert no_cookie.closed == 4401 and not no_cookie.accepted

    service, _, _ = _service(allowed_origins=frozenset({"https://app.example"}))
    bad_origin = FakeSocket()
    await _handle(service, bad_origin, origin="https://evil.example")
    assert bad_origin.closed == 4403 and not bad_origin.accepted

    good_origin = FakeSocket()
    handle = asyncio.create_task(
        _handle(service, good_origin, origin="https://app.example")
    )
    await asyncio.wait_for(good_origin.inbox.put("ping"), timeout=1)
    await asyncio.wait_for(handle, timeout=1)
    assert good_origin.accepted
    assert good_origin.sent[0] == "pong"


async def test_connection_quotas_per_user_and_ip() -> None:
    registry = ConnectionRegistry()
    sockets = []
    for _ in range(5):
        service, _, _ = _service(registry=registry)
        socket = FakeSocket()
        task = asyncio.create_task(_handle(service, socket))
        for _ in range(100):
            if socket.accepted:
                break
            await asyncio.sleep(0.01)
        assert socket.accepted, "连接必须先完成接受"
        sockets.append((socket, task))
    # 第 6 条同用户连接被拒。
    service, _, _ = _service(registry=registry)
    sixth = FakeSocket()
    await _handle(service, sixth)
    assert sixth.closed == 4429 and not sixth.accepted

    for _socket, task in sockets:
        await asyncio.sleep(0.25)  # 空闲超时自然关闭。
        await asyncio.wait_for(task, timeout=2)
    assert registry._per_user == {}

    # 每 IP 50 条限额（不同用户）。
    for index in range(50):
        assert registry.try_acquire(1000 + index, "9.9.9.9") is True
    assert registry.try_acquire(2000, "9.9.9.9") is False
    registry.release(1000, "9.9.9.9")
    assert registry.try_acquire(2000, "9.9.9.9") is True


async def test_heartbeat_bad_messages_and_idle_timeout() -> None:
    service, _, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.02)
    await socket.inbox.put("garbage-not-ping")  # 坏消息忽略。
    await socket.inbox.put("  ping  ")
    await asyncio.sleep(0.05)
    assert "pong" in socket.sent
    # 空闲超过 idle_timeout → 连接关闭。
    await asyncio.wait_for(handle, timeout=1)
    assert socket.closed is not None


@pytest.mark.parametrize(
    ("text", "byte_size", "close_code", "expected_sent"),
    [
        ("界" * 1365 + "a", 4096, 1001, ["pong"]),
        ("界" * 1365 + "aa", 4097, 1009, []),
    ],
)
async def test_receive_loop_enforces_utf8_byte_limit_before_processing_ping(
    text: str, byte_size: int, close_code: int, expected_sent: list[str]
) -> None:
    assert len(text.encode("utf-8")) == byte_size
    service, _, _ = _service()
    socket = FakeSocket()
    await socket.inbox.put(text)
    if close_code != 1009:
        await socket.inbox.put("ping")

    result = await asyncio.wait_for(service._receive_loop(socket), timeout=1)

    assert result == close_code
    assert socket.sent == expected_sent


def test_uvicorn_transport_uses_the_same_ws_message_limit() -> None:
    root = Path(__file__).resolve().parents[4]
    makefile = (root / "Makefile").read_text()
    dockerfile = (root / "Dockerfile").read_text()
    assert makefile.count("--ws-max-size 4096") == 2
    assert dockerfile.count("--ws-max-size 4096") == 1


async def test_queue_overflow_closes_4408_without_partial_update() -> None:
    service, bus, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    for _ in range(100):
        if bus.subscriber_count(PRINCIPAL_USER_ID) == 1:
            break
        await asyncio.sleep(0.01)
    sink = next(iter(bus._subscribers[PRINCIPAL_USER_ID]))
    sink.capacity = 1

    bus.publish([PRINCIPAL_USER_ID], BroadcastMessage("task_update", 1, "active", {"id": 1}))
    bus.publish([PRINCIPAL_USER_ID], BroadcastMessage("task_update", 2, "completed", {"id": 2}))

    await asyncio.wait_for(handle, timeout=1)
    assert socket.closed == 4408
    assert [item for item in socket.sent if item.startswith("{")] == []
    assert bus.subscriber_count(PRINCIPAL_USER_ID) == 0


async def test_send_failure_closes_1011() -> None:
    service, bus, _ = _service()
    socket = FakeSocket()
    socket.send_error = RuntimeError("connection reset")
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.02)
    bus.publish([PRINCIPAL_USER_ID], BroadcastMessage("task_update", 1, "active", {"id": 1}))
    await asyncio.wait_for(handle, timeout=1)
    assert socket.closed == 1011


async def test_push_reaches_subscriber_and_filters_others() -> None:
    service, bus, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.02)
    bus.publish([PRINCIPAL_USER_ID], BroadcastMessage("task_update", 5, "active", {"id": 5, "name": "n"}))
    bus.publish([999], BroadcastMessage("task_update", 6, "active", {"id": 6}))
    await asyncio.sleep(0.05)
    frames = [json.loads(item) for item in socket.sent if item.startswith("{")]
    assert len(frames) == 1
    assert frames[0]["type"] == "task_update"
    assert frames[0]["task"]["id"] == 5
    await socket.inbox.put("ping")
    await asyncio.wait_for(handle, timeout=1)


async def test_revalidation_closes_on_revocation() -> None:
    service, _, auth = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.02)
    auth.valid = False  # 登出/改密/删用户都会让会话失效。
    await asyncio.wait_for(handle, timeout=1)
    assert socket.closed == 4401
    assert auth.calls >= 2, "连接后仍周期性复验"


async def test_origin_same_host_allowed_and_proxy_header() -> None:
    """P1-2：同源默认放行 + 代理协议头推导 + 归一化比对（容忍尾斜杠/默认端口）。"""
    from aria2deck.application.downloads.ws_service import origin_allowed

    # 同源：Host 与 Origin 推导一致。
    assert origin_allowed(
        "http://localhost:8001", host="localhost:8001", forwarded_proto=None,
        allowed_origins=frozenset(),
    )
    # https 反代：x-forwarded-proto=https，Host 不带端口 → 默认 443。
    assert origin_allowed(
        "https://app.example", host="app.example", forwarded_proto="https",
        allowed_origins=frozenset(),
    )
    assert origin_allowed(
        "https://app.example:443", host="app.example", forwarded_proto="https",
        allowed_origins=frozenset(),
    ) is True or origin_allowed(
        "https://app.example", host="app.example:443", forwarded_proto="https",
        allowed_origins=frozenset(),
    )
    # 尾斜杠容忍。
    assert origin_allowed(
        "http://localhost:8001/", host="localhost:8001", forwarded_proto=None,
        allowed_origins=frozenset(),
    )
    # 异源拒绝。
    assert not origin_allowed(
        "https://evil.example", host="localhost:8001", forwarded_proto=None,
        allowed_origins=frozenset(),
    )
    # 无 Origin（非浏览器客户端）放行。
    assert origin_allowed(
        None, host=None, forwarded_proto=None, allowed_origins=frozenset(),
    )
    # 白名单精确匹配仍有效。
    assert origin_allowed(
        "https://ariang.example", host="localhost:8001", forwarded_proto=None,
        allowed_origins=frozenset({"https://ariang.example"}),
    )
    assert not origin_allowed(
        "https://ariang.evil", host="localhost:8001", forwarded_proto=None,
        allowed_origins=frozenset({"https://ariang.example"}),
    )


@pytest.mark.parametrize(
    ("origin", "host", "forwarded_proto", "expected"),
    [
        # 自定义 HTTP 端口：Nginx 以 $http_host 透传带端口的 Host，与浏览器 Origin 同源
        ("http://nas:8080", "nas:8080", "http", True),
        # 外层 TLS 终止代理：Nginx 白名单透传 https，内层明文监听不影响判断
        ("https://nas:8443", "nas:8443", "https", True),
        ("https://nas", "nas", "https", True),
        ("https://nas:443", "nas", "https", True),
        # 逗号列表不合法：即便代理层漏掉回退，应用也不放行
        ("https://nas:8443", "nas:8443", "https, http", False),
        # 回退后的本层协议是 http，伪造的 https Origin 不是同源
        ("https://nas:8080", "nas:8080", "http", False),
        ("https://nas:8080", "nas:8080", None, False),
        # 端口不同不是同源
        ("http://nas", "nas:8080", "http", False),
        # IPv6 Host 原样透传
        ("http://[::1]:8080", "[::1]:8080", "http", True),
        # 无 Host 头（HTTP/1.0 客户端）：跳过同源推导，空白名单下有 Origin 即拒绝
        ("http://nas:8080", None, "http", False),
    ],
)
def test_origin_check_with_proxied_host_and_forwarded_proto(
    origin: str, host: str | None, forwarded_proto: str | None, expected: bool
) -> None:
    """B7：代理修复后应用收到的 Host 与 XFP 形状，固定同源判断的输入边界。"""
    from aria2deck.application.downloads.ws_service import origin_allowed

    assert (
        origin_allowed(origin, host=host, forwarded_proto=forwarded_proto, allowed_origins=frozenset())
        is expected
    )


async def test_same_origin_connection_accepted() -> None:
    service, _, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(
        service.handle(
            socket, session_id=SESSION, origin="http://1.2.3.4", ip="1.2.3.4", host="1.2.3.4"
        )
    )
    await asyncio.wait_for(socket.inbox.put("ping"), timeout=1)
    await asyncio.wait_for(handle, timeout=1)
    assert socket.accepted
    assert "pong" in socket.sent


async def test_revocation_closes_connection_immediately() -> None:
    """P2-7：撤销到达立即关闭（不等 30s 复验）。"""
    from aria2deck.application.ports import RevocationReason, SessionRevocation

    service, _, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.05)
    service.on_revocation(SessionRevocation(user_id=PRINCIPAL_USER_ID, reason=RevocationReason.LOGOUT))
    await asyncio.wait_for(handle, timeout=1)
    assert socket.closed == 4401


async def test_shutdown_closes_all_connections() -> None:
    service, _, _ = _service()
    sockets = []
    for _ in range(2):
        socket = FakeSocket()
        task = asyncio.create_task(_handle(service, socket))
        for _ in range(100):
            if socket.accepted:
                break
            await asyncio.sleep(0.01)
        sockets.append((socket, task))
    await service.shutdown()
    for socket, task in sockets:
        await asyncio.wait_for(task, timeout=2)
        assert socket.closed is not None


def _lifecycle_with_broadcast(rt: Runtime, bus: TaskBroadcast) -> DownloadLifecycleService:
    """真实 SQLite 仓储 + 真实投影 + 广播总线的生命周期服务。"""
    projector = TaskProjector(observations=rt.observations, clock_ms=lambda: 100)
    queries = DownloadQueryService(
        uow_factory=lambda: SQLiteUnitOfWork(rt.database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        pack_repository_factory=lambda uow: PackRepository(uow.connection),
        account_repository_factory=lambda uow: AccountRepository(uow.connection),
        projector=projector,
        machine_space=rt.store,
        settings=lambda: SystemSettings(min_free_disk=0),
    )
    return DownloadLifecycleService(
        uow_factory=lambda: SQLiteUnitOfWork(rt.database),
        read_factory=lambda: SQLiteReadSession(rt.database),
        repository_factory=lambda uow: DownloadRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        backend=rt.backend,
        content_store=rt.store,
        observations=rt.observations,
        connectivity=rt.connectivity,
        settings=lambda: SystemSettings(min_free_disk=0),
        clock_ms=lambda: 100,
        broadcast=bus,
        queries=queries,
    )


async def test_lifecycle_broadcast_to_ws_end_to_end(tmp_path):
    """P2-8：真实 lifecycle→broadcast→订阅者 端到端推送（状态转换即帧到达）。"""

    async with runtime(tmp_path, total=3) as rt:
        bus = TaskBroadcast()
        sink = bus.subscribe(rt.user_id)
        lifecycle = _lifecycle_with_broadcast(rt, bus)
        await lifecycle.reconcile(observation(gid=GID, status="error"))
        message = await asyncio.wait_for(sink.next(), timeout=2)
        assert message.type == "task_update"
        assert message.task_id == rt.task_id
        # 终态帧：error 快照 → 订阅 failed（RPC 投影映射为 error，REST 状态为 failed）。
        assert message.status in {"failed", "error"}


async def test_shared_download_terminal_frame_reaches_every_subscriber(tmp_path):
    """两个用户共享同一 attempt：终态后各自收到一次自己的帧。"""

    async with runtime(tmp_path, total=3) as rt:
        async with SQLiteUnitOfWork(rt.database) as uow:
            bob_id = await AccountRepository(uow.connection).create_user(
                username="bob",
                password_hash="cd" * 32,
                is_admin=False,
                quota_bytes=100,
                now_ms=1,
            )
            bob_task_id = await DownloadRepository(uow.connection).create_subscription(
                attempt_id=rt.attempt_id,
                user_id=bob_id,
                reserved_bytes=0,
                display_name="file.bin",
                display_uri=None,
                now_ms=2,
            )
        bus = TaskBroadcast()
        alice_sink = bus.subscribe(rt.user_id)
        bob_sink = bus.subscribe(bob_id)
        lifecycle = _lifecycle_with_broadcast(rt, bus)

        await lifecycle.reconcile(observation(gid=GID, status="error"))

        alice_frame = await asyncio.wait_for(alice_sink.next(), timeout=2)
        bob_frame = await asyncio.wait_for(bob_sink.next(), timeout=2)
        assert (alice_frame.task_id, alice_frame.status) == (rt.task_id, "failed")
        assert (bob_frame.task_id, bob_frame.status) == (bob_task_id, "failed")
        assert bob_frame.payload["id"] == bob_task_id
        assert bob_frame.payload["status"] == "failed"
        assert list(alice_sink.queue) == []
        assert list(bob_sink.queue) == []

        # 重复终态事件在去重窗口内不重复推送。
        await lifecycle.reconcile(observation(gid=GID, status="error"))
        assert list(alice_sink.queue) == []
        assert list(bob_sink.queue) == []


async def test_pack_frame_serialized_with_pack_envelope() -> None:
    """同一连接承载两种帧：pack_update 用 pack 键，task_update 仍用 task 键。"""
    from aria2deck.application.downloads.broadcast import task_message
    from aria2deck.application.downloads.ws_service import _dump

    from .test_rpc_projection import TASK

    service, bus, _ = _service()
    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.sleep(0.02)
    bus.publish_pack_update(
        PRINCIPAL_USER_ID,
        {
            "id": 7,
            "status": "done",
            "step": None,
            "step_progress": 100,
            "updated_at_ms": 99,
        },
    )
    bus.publish([PRINCIPAL_USER_ID], task_message(TASK))
    await asyncio.sleep(0.05)

    frames = [json.loads(item) for item in socket.sent if item.startswith("{")]
    pack_frame, task_frame = frames[0], frames[1]
    assert pack_frame == {
        "type": "pack_update",
        "pack": {
            "id": 7,
            "status": "done",
            "step": None,
            "step_progress": 100,
            "updated_at_ms": 99,
        },
    }
    assert task_frame["type"] == "task_update"
    assert task_frame["task"] == task_message(TASK).payload
    assert "pack" not in task_frame
    assert _dump(task_message(TASK)) == json.dumps(task_frame, ensure_ascii=False)

    await socket.inbox.put("ping")
    await asyncio.wait_for(handle, timeout=1)


def test_ws_service_cannot_be_built_without_limiter() -> None:
    """limiter 必填：忘传在构造时就报错，不会静默变成无限流。"""
    with pytest.raises(TypeError):
        WebSocketTaskService(authenticator=FakeAuthenticator(), broadcast=TaskBroadcast())


async def test_invalid_handshakes_are_rate_limited_per_ip_after_authentication() -> None:
    """同一 IP 连续 4 次随机 Cookie 握手：每次先查库识别再计入失败桶，前 3 次 4401、第 4 次 4429。"""
    limiter = RateLimiter(
        settings=lambda: SystemSettings(public_api_rate_limit=3), clock_ms=lambda: 0
    )
    service, _, auth = _service(limiter=limiter)
    sockets = [FakeSocket() for _ in range(4)]
    for index, socket in enumerate(sockets):
        await service.handle(socket, session_id=f"random-{index}", origin=None, ip="5.6.7.8")
    assert [socket.closed for socket in sockets] == [4401, 4401, 4401, 4429]
    assert not any(socket.accepted for socket in sockets)
    assert auth.calls == 4


async def test_valid_handshake_ignores_exhausted_public_ip_bucket() -> None:
    """同 IP 公共桶耗尽不影响有效会话握手；只有无效会话才消耗认证失败桶。"""
    limiter = RateLimiter(
        settings=lambda: SystemSettings(public_api_rate_limit=1), clock_ms=lambda: 0
    )
    service, _, _ = _service(limiter=limiter)
    limiter.check_public("1.2.3.4")  # 打满握手来源 IP 的公共桶（_handle 的默认 ip）

    socket = FakeSocket()
    handle = asyncio.create_task(_handle(service, socket))
    await asyncio.wait_for(socket.inbox.put("ping"), timeout=1)
    await asyncio.wait_for(handle, timeout=1)
    assert socket.accepted
    assert socket.sent[0] == "pong"
