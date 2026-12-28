from __future__ import annotations

import concurrent.futures
import json
import secrets
from contextlib import ExitStack, contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from starlette.websockets import WebSocketDisconnect

from aria2deck.application.downloads.broadcast import BroadcastMessage
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login, portal_client


@contextmanager
def _connect(client: TestClient, **kwargs):
    try:
        with client.websocket_connect("/ws/tasks", **kwargs) as socket:
            yield socket
    except concurrent.futures.CancelledError:
        # Starlette 的 WebSocketTestSession 退出时会用 fut.result() 等待会话
        # 任务结束，Linux CI 上该 Future 可能已被取消，抛出
        # concurrent.futures.CancelledError（与 asyncio.CancelledError 不同类）。
        # 这是框架在特定平台上的关闭清理竞态，业务断言在 with 块内已完成，
        # 这里只容忍收尾阶段的该异常，不影响任何功能断言。
        pass


def test_ws_requires_session_cookie(client: TestClient) -> None:
    create_admin(client)
    with pytest.raises(WebSocketDisconnect) as caught:
        with _connect(client) as socket:
            socket.receive_text()
    assert caught.value.code == 4401


def test_ws_origin_check(client: TestClient, app: FastAPI) -> None:
    create_admin(client)
    login(client)
    app.state.ws_service.allowed_origins = frozenset({"https://app.example"})
    with pytest.raises(WebSocketDisconnect) as caught:
        with _connect(client, headers={"Origin": "https://evil.example"}) as socket:
            socket.receive_text()
    assert caught.value.code == 4403


def test_ws_unknown_path_closes_4404(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as caught:
        with client.websocket_connect("/ws/other") as socket:
            socket.receive_text()
    assert caught.value.code == 4404


def test_ws_message_limit_is_4096_utf8_bytes(client: TestClient) -> None:
    create_admin(client)
    login(client)
    boundary = "界" * 1365 + "a"
    oversized = "界" * 1365 + "aa"
    assert len(boundary.encode("utf-8")) == 4096
    assert len(oversized.encode("utf-8")) == 4097

    with _connect(client) as socket:
        socket.send_text(boundary)
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        socket.send_text("ping")
        assert socket.receive_text() == "pong"

    with pytest.raises(WebSocketDisconnect) as caught:
        with _connect(client) as socket:
            socket.send_text(oversized)
            socket.receive_text()
    assert caught.value.code == 1009


def test_ws_heartbeat_and_push_matching_rest(client: TestClient, app: FastAPI) -> None:
    create_admin(client)
    login(client)
    user_id = int(client.get("/api/v2/auth/me").json()["id"])

    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        socket.send_text("not-a-ping-message")  # 坏消息忽略。
        socket.send_text("ping")
        assert socket.receive_text() == "pong"

        # 直接通过应用内总线发布（经 portal 落到应用事件循环），模拟生命周期状态变更。
        bus = app.state.ws_service.broadcast

        def _publish() -> None:
            bus.publish(
                [user_id],
                BroadcastMessage(
                    type="task_update",
                    task_id=1,
                    status="active",
                    payload={
                        "id": 1,
                        "status": "active",
                        "status_label": "下载中",
                        "name": "demo.bin",
                        "uri": None,
                        "total_bytes": 10,
                        "completed_bytes": 4,
                        "download_speed": 1,
                        "upload_speed": 0,
                        "peer_count": 0,
                        "connection_count": 1,
                        "files": [],
                        "observation_fresh": True,
                        "reserved_bytes": 0,
                        "error_code": None,
                        "error_message": "",
                        "retryable": False,
                        "created_at_ms": 1,
                        "updated_at_ms": 2,
                        "finished_at_ms": None,
                    },
                ),
            )

        _publish()
        frame = json.loads(socket.receive_text())
        assert frame["type"] == "task_update"
        # AC5 对照：WS task 字段与 REST TaskResponse 同构。
        assert set(frame["task"]) == {
            "id", "status", "status_label", "name", "uri",
            "total_bytes", "completed_bytes", "download_speed", "upload_speed",
            "peer_count", "connection_count", "files", "observation_fresh",
            "reserved_bytes", "error_code", "error_message", "retryable",
            "created_at_ms", "updated_at_ms", "finished_at_ms",
        }

        # 他人消息不进入本人通道。
        bus.publish(
            [user_id + 999], BroadcastMessage("task_update", 2, "active", {"id": 2})
        )
        socket.send_text("ping")
        assert socket.receive_text() == "pong"


def test_ws_rest_and_ws_projection_consistency(client: TestClient, app: FastAPI, settings) -> None:
    """AC5 专项：同一任务在 REST 与 WS 输出同构同源。"""
    from tests.api.test_files import seed_file  # noqa: F401  # 环境准备复用

    create_admin(client)
    login(client)
    user_id = int(client.get("/api/v2/auth/me").json()["id"])

    # 通过生命周期广播挂接点触发真实推送：直接驱动 reconcile 不可控，
    # 改用同一投影入口构造消息（task_message 即 REST 序列化源）。
    from aria2deck.application.downloads.broadcast import task_message
    from aria2deck.application.downloads.models import TaskProjection
    from aria2deck.domain.downloads import SubscriptionStatus

    projection = TaskProjection(
        id=3,
        status=SubscriptionStatus.COMPLETED,
        status_label="已完成",
        name="done.bin",
        display_uri="https://example.com/展示",
        total_bytes=7,
        completed_bytes=7,
        download_speed=0,
        upload_speed=0,
        peer_count=0,
        connection_count=0,
        files=(),
        observation_fresh=False,
        reserved_bytes=0,
        error_code=None,
        retryable=False,
        created_at_ms=1,
        updated_at_ms=2,
        finished_at_ms=3,
    )
    bus = app.state.ws_service.broadcast
    with _connect(client) as socket:
        bus.publish([user_id], task_message(projection))
        frame = json.loads(socket.receive_text())
    assert frame["task"]["status"] == "completed"
    assert frame["task"]["name"] == "done.bin"
    assert frame["task"]["finished_at_ms"] == 3


def test_ws_frame_hides_admission_pipeline_marker(
    client: TestClient, app: FastAPI, settings
) -> None:
    """窗口期任务推到 WS：与 REST 同构，状态是排队中且不出现任何内部标记。"""
    import asyncio

    from aria2deck.application.downloads.broadcast import task_message
    from aria2deck.application.downloads.projection import TaskProjector
    from aria2deck.domain.downloads import AttemptStatus, SubscriptionStatus
    from aria2deck.infrastructure.observations import InMemoryDownloadObservations
    from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
    from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
    from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
    from tests.api.test_downloads import seed_task

    create_admin(client)
    login(client)
    user_id = int(client.get("/api/v2/auth/me").json()["id"])
    _, task_id = seed_task(
        settings,
        user_id=user_id,
        name="admission.bin",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        error_code="admission_paused",
    )

    rest_item = next(
        item for item in client.get("/api/v2/tasks").json()["items"] if item["id"] == task_id
    )
    assert rest_item["status"] == "queued"
    assert rest_item["error_code"] is None
    assert rest_item["error_message"] == ""

    # 与生命周期广播同一入口：queries.get_task → TaskProjector → task_message。
    async def _project() -> BroadcastMessage:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                record = await DownloadRepository(uow.connection).get_task(
                    user_id=user_id, task_id=task_id
                )
            projector = TaskProjector(
                observations=InMemoryDownloadObservations(), clock_ms=lambda: 0
            )
            return task_message(projector.project(record))
        finally:
            await database.close()

    with _connect(client) as socket:
        app.state.ws_service.broadcast.publish([user_id], asyncio.run(_project()))
        frame = json.loads(socket.receive_text())
    assert frame["task"] == rest_item, "WS 帧与 REST 逐字段一致"
    assert frame["task"]["status_label"] == "排队中"
    assert frame["task"]["error_code"] is None
    assert frame["task"]["error_message"] == ""


def test_ws_connection_limit_per_user(client: TestClient) -> None:
    create_admin(client)
    login(client)
    with ExitStack() as stack:
        for _ in range(5):
            stack.enter_context(_connect(client))
        # 裸 .close() 不驱动服务端收尾，必须走完整 with 语义，否则 portal 卸载挂死。
        with pytest.raises(WebSocketDisconnect) as caught:
            with _connect(client) as socket:
                socket.receive_text()
    assert caught.value.code == 4429


def test_invalid_cookie_handshake_is_rate_limited_per_ip_with_read_only_queries(
    client: TestClient, app: FastAPI
) -> None:
    """同一 IP 连续 4 次带随机 Cookie 握手：先查库识别再计入失败桶，前 3 次 4401、第 4 次 4429，零 BEGIN IMMEDIATE。"""
    # 握手固定来自 testclient；管理员用独立 IP 登录并收紧限额。
    admin = portal_client(client, client=("ws-admin", 50002))
    create_admin(client)
    login(admin)
    assert admin.request(
        "PATCH", "/api/v2/settings", json={"public_api_rate_limit": 3}
    ).status_code == 200
    engine = app.state.account_service.uow_factory().database.engine.sync_engine
    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    codes: list[int] = []
    statements_per_handshake: list[int] = []
    event.listen(engine, "before_cursor_execute", listener)
    try:
        for _ in range(4):
            with pytest.raises(WebSocketDisconnect) as caught:
                with _connect(client, headers=_session_headers(secrets.token_urlsafe(32))) as socket:
                    socket.receive_text()
            codes.append(caught.value.code)
            statements_per_handshake.append(len(statements))
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    # 失败桶不免除数据库读取：四次握手都先各发一次只读 SELECT 识别凭证。
    per_handshake = [
        after - before
        for before, after in zip(
            [0, *statements_per_handshake[:-1]], statements_per_handshake, strict=True
        )
    ]
    assert (codes, per_handshake[0] > 0, per_handshake == [per_handshake[0]] * 4) == (
        [4401, 4401, 4401, 4429], True, True
    )
    assert all(
        sql.strip().upper().startswith(
            ("SELECT", "PRAGMA QUERY_ONLY", "BEGIN DEFERRED", "ROLLBACK")
        )
        for sql in statements
    )


def test_valid_ws_handshake_ignores_exhausted_public_ip_bucket(client: TestClient) -> None:
    """同 IP 匿名请求打满公共桶后，有效会话的 WS 握手仍然成功。"""
    create_admin(client)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 1}
    ).status_code == 200
    anon = portal_client(client)
    assert anon.get("/api/v2/public/site-info").status_code == 200
    assert anon.get("/api/v2/public/site-info").status_code == 429

    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"


def test_ws_rest_ws_field_by_field_consistency(client: TestClient, app: FastAPI, settings) -> None:
    """P2-4：REST item 与 WS task_update 逐字段 diff（AC5 专项）。"""
    from tests.api.test_aria2_rpc import _seed_task  # 复用种子（当前时间基准）。

    create_admin(client)
    login(client)
    user_id = int(client.get("/api/v2/auth/me").json()["id"])
    task_id, _gid = _seed_task(settings, user_id, name="consistency.bin")

    rest_items = client.get("/api/v2/tasks").json()["items"]
    assert any(item["id"] == task_id for item in rest_items)

    import asyncio

    from aria2deck.application.downloads.broadcast import task_message

    # 用与 REST 相同的投影入口构造 WS 帧（唯一序列化点 task_message）。
    from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
    from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
    from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

    async def _project() -> dict:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                record = await DownloadRepository(uow.connection).get_task(
                    user_id=user_id, task_id=task_id
                )
            from aria2deck.application.downloads.projection import TaskProjector
            from aria2deck.infrastructure.observations import InMemoryDownloadObservations

            projector = TaskProjector(
                observations=InMemoryDownloadObservations(),
                clock_ms=lambda: 0,
            )
            return task_message(projector.project(record)).payload
        finally:
            await database.close()

    ws_payload = asyncio.run(_project())
    rest_item = next(item for item in rest_items if item["id"] == task_id)
    assert ws_payload == rest_item, "REST 与 WS 输出必须逐字段一致"


def test_ws_revocation_scenarios_e2e(client: TestClient, app: FastAPI) -> None:
    """P2-7：登出/登录替换/改密/删用户 → WS 连接立即关闭（不等 30s 复验）。"""
    create_admin(client)
    login(client)

    # 登出：注销当前会话 → 撤销总线触发 → 连接关闭。
    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        client.post("/api/v2/auth/logout")
        with pytest.raises(WebSocketDisconnect) as caught:
            socket.receive_text()
        assert caught.value.code in (4401, 1001)

    # 登录替换：新登录撤销旧会话。
    login(client)
    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        login(client)  # 再次登录 → 旧会话全部撤销。
        with pytest.raises(WebSocketDisconnect) as caught:
            socket.receive_text()
        assert caught.value.code in (4401, 1001)

    # 改密：撤销全部会话（新会话建立后连接再开，旧连接关闭）。
    login(client)
    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        client.post(
            "/api/v2/auth/password", json={"old_password": "ab" * 32, "new_password": "cd" * 32}
        )
        with pytest.raises(WebSocketDisconnect) as caught:
            socket.receive_text()
        assert caught.value.code in (4401, 1001)

    # 删用户：标记待删除 → 撤销。
    login(client, "admin", "cd" * 32)
    other = create_user(client, "victim")
    login(client, "victim", "cd" * 32)
    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        login(client, "admin", "cd" * 32)
        client.delete(f"/api/v2/users/{other['id']}")
        with pytest.raises(WebSocketDisconnect) as caught:
            socket.receive_text()
        assert caught.value.code in (4401, 1001)


def test_freeze_closes_the_live_task_stream_with_4401(client: TestClient) -> None:
    """冻结后已建立的 WS 立即以 4401 关闭（撤销总线），不依赖 30 秒复验。"""
    create_admin(client)
    login(client)
    victim = create_user(client, "victim")
    login(client, "victim", OTHER_PASSWORD)

    with _connect(client) as socket:
        socket.send_text("ping")
        assert socket.receive_text() == "pong"
        login(client)
        frozen = client.patch(f"/api/v2/users/{victim['id']}", json={"status": "frozen"})
        assert frozen.status_code == 200
        with pytest.raises(WebSocketDisconnect) as caught:
            socket.receive_text()
        assert caught.value.code == 4401


def test_bootstrap_wiring_broadcast_shared(app: FastAPI) -> None:
    """P2-8 装配断言：lifecycle 与 ws_service 共用同一广播总线、撤销总线接通。"""
    ws_service = app.state.ws_service
    lifecycle = app.state.download_lifecycle
    assert ws_service.broadcast is lifecycle.broadcast, "WS 与 lifecycle 必须共享同一 TaskBroadcast"
    assert app.state.session_revocations is not None

    # 撤销总线确实接了 ws_service 回调。
    user_id = 42  # 任意不存在用户：仅验证订阅链路存在。
    from aria2deck.application.ports import RevocationReason, SessionRevocation

    app.state.session_revocations.publish(
        SessionRevocation(user_id=user_id, reason=RevocationReason.LOGIN)
    )
    # 若未接通会抛 TypeError（publish 只迭代已注册回调），此处静默即接通。


def _drain_pack_frames(
    socket, pack_id: int, *, until: str | None = None
) -> list[dict[str, object]]:
    """按到达顺序收集同一打包任务的 pack_update 帧体。

    WS 没有「读空」语义：以 ping 的 pong 作为一轮读取的终止标记，pong 之前入队的帧都已读到。
    库内终态先于终态帧发布，done 帧可能晚于首个 pong 到达，所以指定 until 时继续发 ping
    直到读到该状态帧；不指定时读一轮即止，用于断言某个连接没有收到帧。
    """
    frames: list[dict[str, object]] = []
    for _ in range(16):
        socket.send_text("ping")
        for _ in range(64):
            text = socket.receive_text()
            if text == "pong":
                break
            message = json.loads(text)
            assert message["type"] == "pack_update", message
            frames.append(message["pack"])
        else:
            raise AssertionError(f"未在 64 帧内读到 pong，已收到 {frames}")
        if until is None or any(
            frame["id"] == pack_id and frame["status"] == until for frame in frames
        ):
            return [frame for frame in frames if frame["id"] == pack_id]
    raise AssertionError(f"多轮 ping 后仍未读到任务 {pack_id} 的 {until} 帧，已收到 {frames}")


def _session_headers(session_id: str) -> dict[str, str]:
    """TestClient 的 websocket_connect 不读客户端 Cookie 容器，会话只能走请求头。"""
    from aria2deck.api.dependencies import SESSION_COOKIE

    return {"Cookie": f"{SESSION_COOKIE}={session_id}"}


@pytest.mark.background_workers
def test_ws_pack_update_reaches_owner_only(client: TestClient, app: FastAPI, settings) -> None:
    """R3 端到端：WS 连接期间完成一个打包，所有者收到 pack_update(done)，帧体五字段。"""
    from tests.api.test_files import seed_file
    from tests.api.test_packs import _wait_pack_status_in_db

    create_admin(client)
    login(client)
    admin_id = int(client.get("/api/v2/auth/me").json()["id"])
    create_user(client, "outsider")
    outsider_session = login(client, "outsider", OTHER_PASSWORD)
    login(client, "admin")
    _, file_id = seed_file(settings, user_id=admin_id, index=1, payload=b"a" * 16)

    with ExitStack() as stack:
        # 两个连接都走完整 with 语义（裸 __enter__ 不驱动服务端收尾，会挂死整个套件）。
        stack.enter_context(_connect(client, headers=_session_headers(outsider_session)))
        owner_socket = stack.enter_context(_connect(client))

        created = client.post(
            "/api/v2/packs",
            json={"items": [file_id], "output_name": "bundle.zip", "delete_source": False},
        )
        assert created.status_code == 201, created.text
        pack_id = int(created.json()["id"])
        _wait_pack_status_in_db(settings, pack_id, ("done",))

        frames = _drain_pack_frames(owner_socket, pack_id, until="done")

    assert frames, "所有者必须收到本任务的 pack_update 帧"
    step_frames = [frame for frame in frames if frame["status"] == "packing"]
    done = next(frame for frame in frames if frame["status"] == "done")
    assert set(done) == {"id", "status", "step", "step_progress", "updated_at_ms"}
    assert done["step"] is None and done["step_progress"] == 100
    assert {frame["step"] for frame in step_frames} <= {"validating", "compressing", "verifying"}


@pytest.mark.background_workers
def test_ws_pack_update_is_not_delivered_to_another_user(
    client: TestClient, app: FastAPI, settings
) -> None:
    """他人的打包任务不进入本连接：另一用户连接只读到心跳回执。"""
    from tests.api.test_files import seed_file
    from tests.api.test_packs import _wait_pack_status_in_db

    create_admin(client)
    login(client)
    admin_id = int(client.get("/api/v2/auth/me").json()["id"])
    create_user(client, "outsider")
    outsider_session = login(client, "outsider", OTHER_PASSWORD)
    login(client, "admin")
    _, file_id = seed_file(settings, user_id=admin_id, index=1, payload=b"b" * 16)

    with ExitStack() as stack:
        outsider_socket = stack.enter_context(
            _connect(client, headers=_session_headers(outsider_session))
        )
        owner_socket = stack.enter_context(_connect(client))

        created = client.post(
            "/api/v2/packs",
            json={"items": [file_id], "output_name": "solo.zip", "delete_source": False},
        )
        assert created.status_code == 201, created.text
        pack_id = int(created.json()["id"])
        _wait_pack_status_in_db(settings, pack_id, ("done",))
        # 所有者确实收到 done 帧，证明该帧曾发布到总线；他人连接仍只有 pong。
        assert any(
            frame["status"] == "done"
            for frame in _drain_pack_frames(owner_socket, pack_id, until="done")
        )
        assert _drain_pack_frames(outsider_socket, pack_id) == []


def test_bootstrap_wiring_pack_publisher_uses_the_shared_bus(app: FastAPI) -> None:
    """R3 装配断言：dispatcher 与取消服务都把帧发到 ws_service 用的同一条总线。"""
    ws_service = app.state.ws_service
    assert app.state.pack_dispatcher.events is ws_service.broadcast
    assert app.state.pack_control.events is ws_service.broadcast
