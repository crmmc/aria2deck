from __future__ import annotations

import asyncio
import base64
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from aria2deck.application.downloads.models import DownloadObservation, ObservedFile, TaskProjection
from aria2deck.application.downloads.recovery import RecoveryReport
from aria2deck.bootstrap import create_app
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.torrents import parse_torrent
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import (
    OTHER_PASSWORD,
    THIRD_PASSWORD,
    create_admin,
    create_user,
    login,
)
from tests.download_fakes import FakeSubmissionBackend, make_torrent

WRONG_SECRET = "错误令牌"  # noqa: S105  # 测试夹具令牌，非凭据


class SimpleCors:
    def __init__(self, *, allow_all: bool, allowed_origins: frozenset[str]) -> None:
        self.allow_all = allow_all
        self.allowed_origins = allowed_origins


_CURRENT_SECRET: dict[str, str] = {}


def _enable_rpc(client: TestClient) -> None:
    """登录后开启 RPC 访问并取回原文 Secret（仅显示一次）。"""
    response = client.put("/api/v2/credentials/rpc", json={"enabled": True})
    assert response.status_code == 200, response.text
    secret = response.json()["secret"]
    assert secret
    _CURRENT_SECRET["value"] = secret


def _secret() -> str:
    return _CURRENT_SECRET["value"]


def _rpc(
    client: TestClient, method: str, params: list[object] | None = None, *, token: str | None = None
) -> object:
    effective = _secret() if token is None else token
    payload = {"jsonrpc": "2.0", "id": "1", "method": method, "params": [f"token:{effective}", *(params or [])]}
    return client.post("/aria2/jsonrpc", json=payload)


def _pause_workers(client: TestClient) -> None:
    """停掉后台 worker：由用例自己决定何时跑恢复循环，避免与 2 秒轮询抢同一批任务。"""
    assert client.portal is not None, "TestClient 必须处于上下文内"
    client.portal.call(client.app.state.supervisor.stop)


def _run_recovery(client: TestClient) -> RecoveryReport:
    """在应用自己的事件循环里跑一轮恢复：提交锁与数据库连接都属于那个循环。"""
    assert client.portal is not None, "TestClient 必须处于上下文内"
    report: RecoveryReport = client.portal.call(
        client.app.state.download_recovery.recover_pending
    )
    return report


def _seed_task(
    settings,
    user_id: int,
    *,
    status: str = "active",
    name: str = "demo.bin",
    gid: str = "feedface0123456789abcdef",
    display_uri: str | None = None,
) -> tuple[int, str]:
    now_ms = time.time_ns() // 1_000_000  # 当前时间基准：1970 时间戳会被历史保留 worker 过期（已知坑）。

    async def write() -> tuple[int, str]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = DownloadRepository(uow.connection)
                source_id = await repository.create_source(
                    kind="http",
                    resource_key=f"http:rpc-{user_id}-{name}",
                    payload_json="{}",
                    options_json="{}",
                    selected_file_indexes_json=None,
                    display_name=name,
                    display_uri="https://example.com/展示链接",
                    now_ms=now_ms,
                )
                attempt_id = await repository.create_attempt(
                    source_id=source_id,
                    resource_key=f"http:rpc-{user_id}-{name}",
                    gid=gid,
                    now_ms=now_ms,
                )
                task_id = await repository.create_subscription(
                    attempt_id=attempt_id,
                    user_id=user_id,
                    reserved_bytes=0,
                    display_name=name,
                    display_uri=display_uri,
                    now_ms=now_ms,
                )
                await uow.connection.execute(
                    text("UPDATE task_subscriptions SET status = :status WHERE id = :id"),
                    {"status": status, "id": task_id},
                )
                return task_id, gid
        finally:
            await database.close()

    return asyncio.run(write())


def _seed_completed_content(
    settings,
    user_id: int,
    *,
    name: str = "completed.bin",
    size: int = 577,
    kind: str = "file",
    entries: tuple[tuple[str, str, int], ...] = (),
) -> tuple[int, str]:
    now_ms = time.time_ns() // 1_000_000

    async def write() -> tuple[int, str]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                downloads = DownloadRepository(uow.connection)
                content = ContentRepository(uow.connection)
                content_id = await content.create_object(
                    kind=kind,
                    digest=("ab" if kind == "file" else "cd") * 32,
                    size=size,
                    storage_path=f"objects/completed-rpc-{kind}",
                    now_ms=now_ms,
                )
                for path, entry_kind, entry_size in entries:
                    parent_path, _, entry_name = path.rpartition("/")
                    await content.add_entry(
                        content_id=content_id,
                        parent_path=parent_path,
                        name=entry_name,
                        entry_kind=entry_kind,
                        size=entry_size,
                        now_ms=now_ms,
                    )
                source_id = await downloads.create_source(
                    kind="http",
                    resource_key=f"http:rpc-completed-{user_id}-{name}",
                    payload_json="{}",
                    options_json="{}",
                    selected_file_indexes_json=None,
                    display_name=name,
                    display_uri="https://example.com/completed.bin",
                    now_ms=now_ms,
                )
                gid = "feedface0123456789abcdef"
                attempt_id = await downloads.create_attempt(
                    source_id=source_id,
                    resource_key=f"http:rpc-completed-{user_id}-{name}",
                    gid=gid,
                    now_ms=now_ms,
                )
                task_id = await downloads.create_subscription(
                    attempt_id=attempt_id,
                    user_id=user_id,
                    reserved_bytes=0,
                    display_name=name,
                    display_uri="https://example.com/completed.bin",
                    now_ms=now_ms,
                )
                await downloads.begin_completion(
                    attempt_id,
                    expected_gid=gid,
                    content_id=content_id,
                    now_ms=now_ms + 1,
                )
                assert await downloads.finalize_completion(
                    attempt_id, expected_gid=gid, now_ms=now_ms + 2
                )
                return task_id, gid
        finally:
            await database.close()

    return asyncio.run(write())


@pytest.fixture
def rpc_client(client: TestClient) -> TestClient:
    _CURRENT_SECRET.clear()
    create_admin(client)
    login(client)
    _enable_rpc(client)
    # 真实 aria2 不在测试环境运行：换假提交后端，业务链路保持真实执行。
    backend = FakeSubmissionBackend()
    backend.mark_confirmed_on_submit = True
    client.app.state.download_commands.backend = backend
    client.app.state.download_recovery.backend = backend
    return client


def test_rpc_page_sql_reads_only_current_page(rpc_client: TestClient) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    database = rpc_client.app.state.download_queries.uow_factory().database

    async def seed() -> list[int]:
        task_ids: list[int] = []
        async with SQLiteUnitOfWork(database) as uow:
            repository = DownloadRepository(uow.connection)
            for index in range(400):
                key = f"http:rpc-page:{index}"
                source_id = await repository.create_source(
                    kind="http", resource_key=key, payload_json="{}", options_json="{}",
                    selected_file_indexes_json=None, display_name=f"page-{index:03d}",
                    display_uri=None, now_ms=index + 1,
                )
                attempt_id = await repository.create_attempt(
                    source_id=source_id, resource_key=key, gid=f"{index:016x}", now_ms=index + 1,
                )
                task_ids.append(
                    await repository.create_subscription(
                        attempt_id=attempt_id, user_id=user_id, reserved_bytes=0,
                        display_name=f"page-{index:03d}", display_uri=None,
                        now_ms=index + 1, status="waiting",
                    )
                )
        return task_ids

    if rpc_client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    task_ids = rpc_client.portal.call(seed)
    statements: list[str] = []

    def capture(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "task_subscriptions" in statement:
            statements.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response = _rpc(rpc_client, "aria2.tellWaiting", [0, 20])
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    result = response.json()["result"]
    gids = rpc_client.app.state.aria2_rpc_service.gids
    assert [item["gid"] for item in result] == [
        gids.virtual_gid(task_id) for task_id in task_ids[:20]
    ]
    assert len(statements) == 2, "单页只允许一次 COUNT 与一次当前页 SELECT"


def test_completed_single_file_is_projected_after_observation_is_empty(
    rpc_client: TestClient, settings
) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, _ = _seed_completed_content(settings, user_id)
    stopped = _rpc(rpc_client, "aria2.tellStopped", [0, 10]).json()["result"]
    gid = next(item["gid"] for item in stopped if item["status"] == "complete")
    expected = {
        "index": "1",
        "path": "./completed.bin",
        "length": "577",
        "completedLength": "577",
        "selected": "true",
        "uris": [{"uri": "https://example.com/completed.bin", "status": "used"}],
    }

    status = _rpc(rpc_client, "aria2.tellStatus", [gid])
    assert status.json()["result"]["files"] == [expected]
    files = _rpc(rpc_client, "aria2.getFiles", [gid])
    assert files.json()["result"] == [expected]
    async def load_projection() -> TaskProjection:
        return await rpc_client.app.state.download_queries.get_task(
            user_id=user_id, task_id=task_id
        )

    if rpc_client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    projection = rpc_client.portal.call(load_projection)
    assert projection.files == (
        ObservedFile(
            name="completed.bin",
            total_bytes=577,
            completed_bytes=577,
            selected=True,
            relpath="completed.bin",
            index=1,
        ),
    )


def test_completed_directory_projects_sorted_real_files_and_safe_rpc_basenames(
    rpc_client: TestClient, settings
) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, gid = _seed_completed_content(
        settings,
        user_id,
        name="bundle",
        size=11,
        kind="directory",
        entries=(
            ("z-last.bin", "file", 5),
            ("folder", "directory", 0),
            ("folder/nested/b.bin", "file", 2),
            ("folder/nested", "directory", 0),
            ("folder/a-first.bin", "file", 4),
        ),
    )
    expected = [
        {
            "index": "1",
            "path": "./a-first.bin",
            "length": "4",
            "completedLength": "4",
            "selected": "true",
            "uris": [{"uri": "https://example.com/completed.bin", "status": "used"}],
        },
        {
            "index": "2",
            "path": "./b.bin",
            "length": "2",
            "completedLength": "2",
            "selected": "true",
            "uris": [],
        },
        {
            "index": "3",
            "path": "./z-last.bin",
            "length": "5",
            "completedLength": "5",
            "selected": "true",
            "uris": [],
        },
    ]

    files = _rpc(rpc_client, "aria2.getFiles", [gid])
    assert files.json()["result"] == expected
    assert "folder/" not in files.text
    async def load_projection() -> TaskProjection:
        return await rpc_client.app.state.download_queries.get_task(
            user_id=user_id, task_id=task_id
        )

    if rpc_client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    projection = rpc_client.portal.call(load_projection)
    assert projection.files == (
        ObservedFile("folder/a-first.bin", 4, 4, True, "folder/a-first.bin", 1),
        ObservedFile("folder/nested/b.bin", 2, 2, True, "folder/nested/b.bin", 2),
        ObservedFile("z-last.bin", 5, 5, True, "z-last.bin", 3),
    )


def test_completed_files_prefer_nonempty_live_observation(
    rpc_client: TestClient, settings
) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, gid = _seed_completed_content(settings, user_id)
    rpc_client.app.state.download_observations.put(
        DownloadObservation(
            gid=gid,
            observed_at_ms=time.time_ns() // 1_000_000,
            status="complete",
            download_speed=0,
            upload_speed=0,
            peer_count=0,
            connection_count=0,
            files=(
                ObservedFile(
                    name="live/current.bin",
                    total_bytes=900,
                    completed_bytes=300,
                    selected=False,
                    relpath="live/current.bin",
                    index=1,
                ),
            ),
        )
    )

    status = _rpc(rpc_client, "aria2.tellStatus", [gid]).json()["result"]
    assert status["files"] == [
        {
            "index": "1",
            "path": "./current.bin",
            "length": "900",
            "completedLength": "300",
            "selected": "false",
            "uris": [{"uri": "https://example.com/completed.bin", "status": "used"}],
        }
    ]


def test_get_servers_indexes_match_get_files(rpc_client: TestClient, settings) -> None:
    """真机崩溃回归：getServers 缺条目 → 客户端 SparseArray.get(file.index) 为 null → NPE。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _, gid = _seed_completed_content(
        settings,
        user_id,
        name="bundle",
        size=11,
        kind="directory",
        entries=(
            ("folder/a.bin", "file", 4),
            ("folder/b.bin", "file", 2),
            ("c.bin", "file", 5),
        ),
    )

    files = _rpc(rpc_client, "aria2.getFiles", [gid]).json()["result"]
    servers = _rpc(rpc_client, "aria2.getServers", [gid]).json()["result"]
    assert [entry["index"] for entry in servers] == [entry["index"] for entry in files]
    assert all(entry["servers"] == [] for entry in servers)

    sparse = {int(entry["index"]): entry["servers"] for entry in servers}
    assert [sparse.get(int(entry["index"])) for entry in files] == [[] for _ in files]


def test_get_servers_covers_synthesized_file_entry(rpc_client: TestClient, settings) -> None:
    """无文件任务：getServers 也要覆盖 getFiles 的合成项 index（客户端不做空判断）。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id, status="failed", name="Big Buck Bunny")
    listed = _rpc(rpc_client, "aria2.tellStopped", [0, 10]).json()["result"]
    gid = listed[0]["gid"]

    files = _rpc(rpc_client, "aria2.getFiles", [gid]).json()["result"]
    servers = _rpc(rpc_client, "aria2.getServers", [gid]).json()["result"]
    assert [entry["index"] for entry in servers] == ["1"]
    assert [entry["index"] for entry in files] == ["1"]


def test_completed_files_remain_user_scoped(rpc_client: TestClient, settings) -> None:
    from tests.api.conftest import create_user

    owner_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, gid = _seed_completed_content(settings, owner_id)
    create_user(rpc_client, "intruder")
    login(rpc_client, "intruder", "cd" * 32)
    _enable_rpc(rpc_client)

    for method in ("aria2.tellStatus", "aria2.getFiles"):
        response = _rpc(rpc_client, method, [gid])
        assert response.json()["error"]["code"] == 1
        assert "completed.bin" not in response.text
    visible = rpc_client.get("/api/v2/tasks?page=1&page_size=100").json()["items"]
    assert task_id not in [item["id"] for item in visible]


def test_completed_files_survive_restart_with_empty_observations(settings) -> None:
    from tests.application.test_download_lifecycle import LifecycleBackend

    first_app = create_app(settings=settings)
    first_backend = LifecycleBackend()
    first_app.state.download_commands.backend = first_backend
    first_app.state.download_recovery.backend = first_backend
    first_app.state.download_lifecycle.backend = first_backend
    with TestClient(first_app) as first:
        create_admin(first)
        login(first)
        _enable_rpc(first)
        secret = _secret()
        user_id = int(first.get("/api/v2/auth/me").json()["id"])
        _, gid = _seed_completed_content(settings, user_id)

    restarted_app = create_app(settings=settings)
    restarted_backend = LifecycleBackend()
    restarted_app.state.download_commands.backend = restarted_backend
    restarted_app.state.download_recovery.backend = restarted_backend
    restarted_app.state.download_lifecycle.backend = restarted_backend
    with TestClient(restarted_app) as restarted:
        login(restarted)
        assert restarted.app.state.download_observations.get(gid) is None
        status = _rpc(restarted, "aria2.tellStatus", [gid], token=secret)
        assert status.json()["result"]["files"] == [
            {
                "index": "1",
                "path": "./completed.bin",
                "length": "577",
                "completedLength": "577",
                "selected": "true",
                "uris": [{"uri": "https://example.com/completed.bin", "status": "used"}],
            }
        ]


def test_bootstrap_reuses_content_repository_for_completed_files(app: FastAPI) -> None:
    assert (
        app.state.download_queries.content_repository_factory
        is app.state.library_queries.repository_factory
    )


def test_get_method_is_rejected(rpc_client: TestClient) -> None:
    assert rpc_client.get("/aria2/jsonrpc").status_code == 405


def test_parse_error_and_invalid_envelope(rpc_client: TestClient) -> None:
    raw = rpc_client.post("/aria2/jsonrpc", content=b"{not json", headers={"Content-Type": "application/json"})
    assert raw.status_code == 200
    assert raw.json()["error"]["code"] == -32700

    bad_envelope = rpc_client.post(
        "/aria2/jsonrpc", json={"jsonrpc": "1.0", "id": 1, "method": "aria2.getVersion"}
    )
    assert bad_envelope.json()["error"]["code"] == -32600
    missing_method = rpc_client.post(
        "/aria2/jsonrpc", json={"jsonrpc": "2.0", "id": 1}
    )
    assert missing_method.json()["error"]["code"] == -32600


def test_unknown_method_and_internal_error_shape(rpc_client: TestClient) -> None:
    response = _rpc(rpc_client, "aria2.changeOption", ["g", {}])
    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32601
    assert "不存在" in response.json()["error"]["message"]


def test_token_three_states(rpc_client: TestClient) -> None:
    ok = _rpc(rpc_client, "system.listMethods")
    assert ok.status_code == 200
    assert len(ok.json()["result"]) == 30

    wrong = _rpc(rpc_client, "system.listMethods", token=WRONG_SECRET)
    assert wrong.status_code == 200
    assert wrong.json()["error"]["code"] == 1

    missing = rpc_client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": 7, "method": "system.listMethods", "params": []},
    )
    assert missing.status_code == 200
    assert missing.json()["error"]["code"] == 1
    assert missing.json()["id"] == 7


def test_lone_surrogate_token_is_rejected_like_a_wrong_token(rpc_client: TestClient) -> None:
    # httpx 的 json= 用 ensure_ascii=False 序列化，lone surrogate 在客户端就编不了码；
    # 标准库 json.dumps 默认转义成 \ud800 字面量，服务端 json.loads 才会解出 lone surrogate。
    body = json.dumps(
        {"jsonrpc": "2.0", "id": "1", "method": "system.listMethods", "params": ["token:\ud800"]}
    )
    response = rpc_client.post(
        "/aria2/jsonrpc", content=body, headers={"content-type": "application/json"}
    )
    assert response.status_code == 200
    assert response.json()["error"] == {"code": 1, "message": "RPC 访问令牌无效"}


def test_notification_without_id_returns_204(rpc_client: TestClient) -> None:
    notification = rpc_client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "method": "system.listMethods", "params": [f"token:{_secret()}"]},
    )
    assert notification.status_code == 204

    # 缺 token 的通知同样 204；带 id 的错误请求才有响应体。
    broken_notification = rpc_client.post(
        "/aria2/jsonrpc", json={"jsonrpc": "2.0", "method": "system.listMethods"}
    )
    assert broken_notification.status_code == 204


def test_rate_limited_single_notification_returns_204(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    token = f"token:{_secret()}"
    payload = {"jsonrpc": "2.0", "method": "system.listMethods", "params": [token]}

    first = rpc_client.post("/aria2/jsonrpc", json=payload)
    assert first.status_code == 204  # 未限流：通知执行后无响应

    limited = rpc_client.post("/aria2/jsonrpc", json=payload)
    assert limited.status_code == 204  # 修复前此处为 200 + -32000 错误对象
    assert limited.content == b""


def test_rate_limited_pure_notification_batch_returns_204(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    token = f"token:{_secret()}"

    consume = rpc_client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": "consume", "method": "system.listMethods", "params": [token]},
    )
    assert consume.status_code == 200  # 用带 id 请求消耗本窗口唯一配额

    limited_batch = rpc_client.post(
        "/aria2/jsonrpc",
        json=[
            {"jsonrpc": "2.0", "method": "system.listMethods", "params": [token]},
            {"jsonrpc": "2.0", "method": "aria2.tellActive", "params": [token]},
        ],
    )
    assert limited_batch.status_code == 204  # 修复前此处为 200 + -32000 错误对象
    assert limited_batch.content == b""


def test_rate_limited_mixed_batch_keeps_batch_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    token = f"token:{_secret()}"

    consume = rpc_client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": "consume", "method": "system.listMethods", "params": [token]},
    )
    assert consume.status_code == 200

    limited_mixed = rpc_client.post(
        "/aria2/jsonrpc",
        json=[
            {"jsonrpc": "2.0", "id": "m1", "method": "system.listMethods", "params": [token]},
            {"jsonrpc": "2.0", "method": "aria2.tellActive", "params": [token]},
        ],
    )
    # 带 id 请求的批次维持批次级 -32000 错误结构（与修复前一致）。
    assert limited_mixed.status_code == 200
    assert limited_mixed.json()["error"]["code"] == -32000
    assert "Retry-After" in limited_mixed.headers


def _consume_only_rpc_auth_failure_quota(rpc_client: TestClient) -> None:
    """用非法信封消耗 rpc_rate_limit=1 的认证失败 IP 桶，不触碰合法用户桶。"""
    consumed = rpc_client.post("/aria2/jsonrpc", json=42)
    assert consumed.json()["error"]["code"] == -32600


def test_rate_limited_invalid_envelope_without_id_keeps_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_auth_failure_quota(rpc_client)

    limited_invalid = rpc_client.post("/aria2/jsonrpc", json={"jsonrpc": "2.0"})
    # 非法信封（无 method）不是合法通知：维持明确的 -32000 协议错误。
    assert limited_invalid.status_code == 200
    assert limited_invalid.json()["error"]["code"] == -32000


def _consume_only_rpc_quota(rpc_client: TestClient) -> None:
    """用带 id 请求消耗 rpc_rate_limit=1 的本窗口唯一配额。"""
    consume = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": "consume",
            "method": "system.listMethods",
            "params": [f"token:{_secret()}"],
        },
    )
    assert consume.status_code == 200


def test_rate_limited_multicall_notification_returns_204(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_quota(rpc_client)

    limited_multicall = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "method": "system.multicall",
            "params": [[{"methodName": "system.listMethods", "params": []}]],
        },
    )
    assert limited_multicall.status_code == 204
    assert limited_multicall.content == b""


def test_rate_limited_oversized_notification_batch_keeps_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_quota(rpc_client)
    token = f"token:{_secret()}"

    oversized_notifications = [
        {"jsonrpc": "2.0", "method": "system.listMethods", "params": [token]} for _ in range(21)
    ]
    limited_oversized = rpc_client.post("/aria2/jsonrpc", json=oversized_notifications)
    # 超 20 项的批次维持限流错误：边界检查的既有优先级高于通知语义。
    assert limited_oversized.status_code == 200
    assert limited_oversized.json()["error"]["code"] == -32000


def test_rate_limited_batch_with_invalid_item_keeps_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_quota(rpc_client)
    token = f"token:{_secret()}"

    limited_batch = rpc_client.post(
        "/aria2/jsonrpc",
        json=[
            {"jsonrpc": "2.0"},  # 非法信封项：批次不算纯合法通知
            {"jsonrpc": "2.0", "method": "system.listMethods", "params": [token]},
        ],
    )
    assert limited_batch.status_code == 200
    assert limited_batch.json()["error"]["code"] == -32000


def test_rate_limited_empty_batch_keeps_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_auth_failure_quota(rpc_client)

    limited_empty = rpc_client.post("/aria2/jsonrpc", json=[])
    # 空批不是合法通知：维持限流错误（非限流路径仍由既有 -32600 处理）。
    assert limited_empty.status_code == 200
    assert limited_empty.json()["error"]["code"] == -32000


def test_rate_limited_non_object_body_keeps_error(rpc_client: TestClient) -> None:
    rpc_client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    _consume_only_rpc_auth_failure_quota(rpc_client)

    limited_scalar = rpc_client.post("/aria2/jsonrpc", json=42)
    assert limited_scalar.status_code == 200
    assert limited_scalar.json()["error"]["code"] == -32000


def test_batch_semantics(rpc_client: TestClient) -> None:
    token = f"token:{_secret()}"
    batch = rpc_client.post(
        "/aria2/jsonrpc",
        json=[
            {"jsonrpc": "2.0", "id": 1, "method": "system.listMethods", "params": [token]},
            {"jsonrpc": "2.0", "method": "aria2.tellActive", "params": [token]},  # 通知被过滤
            {"jsonrpc": "2.0", "id": 2, "method": "nope.method", "params": [token]},
            {"jsonrpc": "2.0", "id": 3, "method": "aria2.getVersion"},  # 缺 token：code 1
        ],
    )
    assert batch.status_code == 200
    body = batch.json()
    assert [item["id"] for item in body] == [1, 2, 3]
    assert len(body[0]["result"]) == 30
    assert body[1]["error"]["code"] == -32601
    assert body[2]["error"]["code"] == 1

    empty = rpc_client.post("/aria2/jsonrpc", json=[])
    assert empty.json()["error"]["code"] == -32600

    oversized = [
        {"jsonrpc": "2.0", "id": index, "method": "system.listMethods", "params": [token]}
        for index in range(21)
    ]
    assert rpc_client.post("/aria2/jsonrpc", json=oversized).json()["error"]["code"] == -32600

    all_notifications = rpc_client.post(
        "/aria2/jsonrpc",
        json=[{"jsonrpc": "2.0", "method": "aria2.tellActive", "params": [token]}] * 3,
    )
    assert all_notifications.status_code == 204


def test_multicall_wrapper_and_nesting_rejection(rpc_client: TestClient) -> None:
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "system.multicall",
            "params": [
                token,
                [
                    {"methodName": "aria2.getVersion", "params": []},
                    {"methodName": "aria2.pause", "params": ["g"]},
                ],
            ],
        },
    )
    assert response.status_code == 200
    results = response.json()["result"]
    assert isinstance(results[0], list) and results[0][0]["version"]
    assert results[1]["faultCode"] == 1

    nested = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "system.multicall",
            "params": [token, [{"methodName": "system.multicall", "params": []}]],
        },
    )
    body = nested.json()["result"][0]
    assert body["faultCode"] == -32602

    oversized = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "system.multicall",
            "params": [token, [{"methodName": "aria2.getVersion"}] * 21],
        },
    )
    assert oversized.json()["error"]["code"] == -32602


@pytest.mark.parametrize("failure_kind", ["wrong-token", "missing-token"])
def test_rpc_authentication_failures_use_a_separate_ip_bucket_from_user_execution(
    client: TestClient, failure_kind: str
) -> None:
    create_admin(client)
    login(client)
    create_user(client)
    create_user(client, "other", password=THIRD_PASSWORD)
    assert client.patch("/api/v2/settings", json={"rpc_rate_limit": 1}).status_code == 200

    secrets: dict[str, str] = {}
    for username, password in (("user", OTHER_PASSWORD), ("other", THIRD_PASSWORD)):
        login(client, username, password)
        response = client.put("/api/v2/credentials/rpc", json={"enabled": True})
        secrets[username] = response.json()["secret"]
    client.cookies.clear()

    def call(payload_id: str, username: str | None = None) -> object:
        params = [] if username is None else [f"token:{secrets[username]}"]
        if failure_kind == "wrong-token" and payload_id.startswith("invalid"):
            params = ["token:wrong-secret"]
        return client.post(
            "/aria2/jsonrpc",
            json={
                "jsonrpc": "2.0",
                "id": payload_id,
                "method": "system.listMethods",
                "params": params,
            },
        )

    assert call("invalid-1").json()["error"]["code"] == 1
    invalid_limited = call("invalid-2")
    assert invalid_limited.json()["error"]["code"] == -32000
    assert "Retry-After" in invalid_limited.headers

    assert "result" in call("user-1", "user").json()
    user_limited = call("user-2", "user")
    assert user_limited.json()["error"]["code"] == -32000
    assert "result" in call("other-1", "other").json()


def test_rate_limit_returns_200_with_error_and_retry_after(client: TestClient) -> None:
    create_admin(client)
    login(client)
    response = client.patch("/api/v2/settings", json={"rpc_rate_limit": 1})
    assert response.status_code == 200
    first = client.post(
        "/aria2/jsonrpc", json={"jsonrpc": "2.0", "id": 1, "method": "system.listMethods"}
    )
    assert first.status_code == 200
    assert first.json()["error"]["code"] in {1, -32601} or "result" in first.json()
    second = client.post(
        "/aria2/jsonrpc", json={"jsonrpc": "2.0", "id": 2, "method": "system.listMethods"}
    )
    assert second.status_code == 200
    assert second.json()["error"]["code"] == -32000
    assert "Retry-After" in second.headers


def test_cors_whitelist_and_reject(client: TestClient, app: FastAPI) -> None:
    app.state.rpc_cors = SimpleCors(allow_all=False, allowed_origins=frozenset({"https://ariang.example"}))
    preflight = client.options(
        "/aria2/jsonrpc", headers={"Origin": "https://ariang.example"}
    )
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == "https://ariang.example"
    assert preflight.headers["access-control-allow-credentials"] == "true"

    foreign = client.options("/aria2/jsonrpc", headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403

    unknown = client.options("/aria2/jsonrpc")
    assert unknown.status_code == 403


def test_cors_allow_all_mode_has_no_credentials(client: TestClient, app: FastAPI) -> None:
    app.state.rpc_cors = SimpleCors(allow_all=True, allowed_origins=frozenset())
    preflight = client.options("/aria2/jsonrpc", headers={"Origin": "https://anywhere.example"})
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in preflight.headers
    post = client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": 1, "method": "system.listMethods"},
        headers={"Origin": "https://anywhere.example"},
    )
    assert post.headers.get("access-control-allow-origin") == "*"


def test_projection_safety_full_scan(rpc_client: TestClient, settings) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id)

    payloads: list[str] = []
    for method, params in [
        ("aria2.tellActive", []),
        ("aria2.tellWaiting", [0, 10]),
        ("aria2.tellStopped", [0, 10]),
        ("aria2.getGlobalStat", []),
        ("aria2.getOption", ["0000000000000000"]),
        ("aria2.getGlobalOption", []),
    ]:
        response = _rpc(rpc_client, method, params)
        payloads.append(response.text)
    status = _rpc(rpc_client, "aria2.tellStatus", ["0000000000000000"])
    payloads.append(status.text)
    blob = "\n".join(payloads)

    assert "feedface" not in blob, "真实 aria2 GID 不得出现"
    assert "objects/" not in blob and "/downloads" not in blob, "内部路径不得出现"
    assert "capability" not in blob.lower(), "签名 capability 不得出现"
    assert "X-Mjiz" not in blob, "capability 头名不得出现"
    # 展示 URI 是用户提交的公开形态，允许出现；内部签名 URI 绝不出现。


def test_raw_gid_query_echoes_request_string(rpc_client: TestClient, settings) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id)
    response = _rpc(rpc_client, "aria2.tellStatus", ["feedface0123456789abcdef"])
    assert response.status_code == 200
    body = response.json()
    assert "result" in body
    assert body["result"]["gid"] == "feedface0123456789abcdef"


def test_adduri_rejects_ftp_and_path_out(rpc_client: TestClient) -> None:
    ftp = _rpc(rpc_client, "aria2.addUri", [["ftp://example.com/file.bin"]])
    assert ftp.json()["error"]["code"] == 1
    out = _rpc(
        rpc_client, "aria2.addUri", [["https://example.com/file.bin"], {"out": "/etc/passwd"}]
    )
    assert out.json()["error"]["code"] == 1


def test_adduri_accepts_standard_aria2_client_options(rpc_client: TestClient) -> None:
    """回归：AriaNg/Motrix 附带 pause/dir/split/user-agent/bt-tracker 时创建成功。"""
    response = _rpc(
        rpc_client,
        "aria2.addUri",
        [
            ["https://example.com/rpc-compat.bin"],
            {
                "pause": "true",
                "dir": "/data/downloads",
                "split": "8",
                "user-agent": "Motrix",
                "continue": "true",
                "bt-tracker": "http://t/announce",
                "out": "compat.bin",
            },
        ],
    )
    body = response.json()
    assert "result" in body, response.text
    assert len(body["result"]) == 16


def test_adduri_accepts_trailing_position_param(rpc_client: TestClient) -> None:
    """官方签名 addUri(uris, [options], [position])：多传 position 不得报错。"""
    response = _rpc(
        rpc_client,
        "aria2.addUri",
        [["https://example.com/rpc-position.bin"], {"dir": "/data/downloads"}, 0],
    )
    body = response.json()
    assert "result" in body, response.text
    assert len(body["result"]) == 16


def test_control_methods_accept_string_numbers(rpc_client: TestClient, settings) -> None:
    """客户端常把整数序列化成字符串：offset/num/pos/how 均不得报错。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id, status="active", name="string-numbers.bin")
    gid = _rpc(rpc_client, "aria2.tellActive", []).json()["result"][0]["gid"]

    waiting = _rpc(rpc_client, "aria2.tellWaiting", ["0", "10", ["gid", "status"]]).json()
    assert "result" in waiting, waiting
    assert all(set(item) == {"gid", "status"} for item in waiting["result"])

    moved = _rpc(rpc_client, "aria2.changePosition", [gid, "0", "POS_SET"]).json()
    assert moved.get("result") == 0, moved


def test_adduri_maps_header_option_into_stored_source(rpc_client: TestClient, settings) -> None:
    """规范 header（"Name: Value" 数组）落进 source options，下载仍创建成功。"""
    import json as json_module

    response = _rpc(
        rpc_client,
        "aria2.addUri",
        [
            ["https://example.com/rpc-header.bin"],
            {"header": ["Referer: https://a", "X-Test: 1"]},
        ],
    )
    assert "result" in response.json(), response.text

    async def read_options() -> dict[str, object]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                row = (
                    await uow.connection.execute(
                        text("SELECT options_json FROM download_sources ORDER BY id DESC LIMIT 1")
                    )
                ).scalar_one()
        finally:
            await database.close()
        return json_module.loads(row)

    options = asyncio.run(read_options())
    assert options["headers"] == {"referer": "https://a", "x-test": "1"}, options  # 领域层小写归一


def test_tell_waiting_reports_waiting_and_reverses_negative_offset(
    rpc_client: TestClient, settings
) -> None:
    """排队任务在 RPC 里映射为 waiting（aria2 无 queued 枚举）；负 offset 按 man 倒序。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    for index, name in enumerate(("queue-a.bin", "queue-b.bin", "queue-c.bin")):
        _seed_task(settings, user_id, status="queued", name=name, gid=f"feedface0123456789012{index}")

    waiting = _rpc(rpc_client, "aria2.tellWaiting", [0, 10]).json()["result"]
    assert [item["status"] for item in waiting] == ["waiting", "waiting", "waiting"], waiting

    reversed_window = _rpc(rpc_client, "aria2.tellWaiting", [-1, 2]).json()["result"]
    assert [item["gid"] for item in reversed_window] == [
        waiting[-1]["gid"],
        waiting[-2]["gid"],
    ], reversed_window


def test_fileless_task_name_matches_rest_in_all_three_views(
    rpc_client: TestClient, settings
) -> None:
    """失败且无文件的任务：RPC 三个视图的 files[0].path 必须等于 REST 那份名字（不再是 ???）。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(
        settings,
        user_id,
        status="failed",
        name="Big Buck Bunny",
        display_uri="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
    )

    listed = _rpc(rpc_client, "aria2.tellStopped", [0, 10]).json()["result"]
    assert len(listed) == 1
    gid = listed[0]["gid"]
    assert listed[0]["files"][0]["path"] == "./Big Buck Bunny"

    single = _rpc(rpc_client, "aria2.tellStatus", [gid]).json()["result"]
    files = _rpc(rpc_client, "aria2.getFiles", [gid]).json()["result"]
    assert single["files"][0]["path"] == "./Big Buck Bunny"
    assert files[0]["path"] == "./Big Buck Bunny"
    assert files[0]["uris"] == [
        {
            "uri": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            "status": "used",
        }
    ]

    rest = rpc_client.get("/api/v2/tasks").json()
    assert [item["name"] for item in rest["items"]] == ["Big Buck Bunny"]


def test_addtorrent_tell_status_exposes_real_info_hash(rpc_client: TestClient) -> None:
    """种子任务：Aria2App BigUpdate 硬读顶层 infoHash，必须是真实种子的 info-hash。"""
    payload = make_torrent(files=[("a.bin", 3)])
    created = _rpc(rpc_client, "aria2.addTorrent", [payload])
    assert "result" in created.json(), created.text

    status = _rpc(rpc_client, "aria2.tellStatus", [created.json()["result"]]).json()["result"]
    expected = parse_torrent(payload).info_hash
    assert status["infoHash"] == expected
    assert status["bittorrent"]["infoHash"] == expected
    assert status["numSeeders"] == "0" and status["seeder"] == "false"


def test_adduri_magnet_tell_status_exposes_info_hash(rpc_client: TestClient) -> None:
    """磁力任务同样按 BT 投影：带 bittorrent/infoHash，客户端才会走种子分支。"""
    info_hash = "0123456789abcdef0123456789abcdef01234567"
    created = _rpc(rpc_client, "aria2.addUri", [[f"magnet:?xt=urn:btih:{info_hash}&dn=movie"]])
    assert "result" in created.json(), created.text

    status = _rpc(rpc_client, "aria2.tellStatus", [created.json()["result"]]).json()["result"]
    assert status["infoHash"] == info_hash
    assert status["bittorrent"]["infoHash"] == info_hash


def test_tell_active_matches_client_key_list(rpc_client: TestClient, settings) -> None:
    """抓包回归：active 任务即使带 admission 标记，errorCode 恒 "0" 且客户端点名键齐全。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, _raw_gid = _seed_task(settings, user_id, status="active", name="meta-magnet.bin")

    async def mark_admission_paused() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    text("UPDATE task_subscriptions SET error_code = :code WHERE id = :id"),
                    {"code": "metadata_admission_paused", "id": task_id},
                )
        finally:
            await database.close()

    asyncio.run(mark_admission_paused())

    # Aria2App `AriaRequests.SMALL_KEYS` 的 HTTP 子集（bittorrent/numSeeders 是 BT 专属，不下发）。
    keys = [
        "totalLength", "gid", "status", "pieceLength", "numPieces", "dir",
        "completedLength", "downloadSpeed", "uploadSpeed", "connections", "uploadLength",
        "files", "errorCode", "errorMessage",
    ]
    listed = _rpc(rpc_client, "aria2.tellActive", [keys]).json()["result"]
    assert len(listed) == 1
    item = listed[0]
    assert [key for key in keys if key not in item] == [], item
    assert item["errorCode"] == "0"
    assert item["errorMessage"] == ""
    assert "bittorrent" not in item and "infoHash" not in item, "HTTP 任务不得伪装成种子任务"


def test_tell_status_projects_admission_window_as_waiting(
    rpc_client: TestClient, settings
) -> None:
    """抓包回归：admission 窗口期任务实质在排队，投影 waiting（不是 paused）。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    task_id, gid = _seed_task(settings, user_id, status="paused", name="queued.bin")

    async def mark_admission_paused() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    text("UPDATE task_subscriptions SET error_code = :code WHERE id = :id"),
                    {"code": "admission_paused", "id": task_id},
                )
        finally:
            await database.close()

    asyncio.run(mark_admission_paused())

    # 队列归属跟随同一投影：既不在 active，也不因 paused 被当成用户暂停。
    assert _rpc(rpc_client, "aria2.tellActive", [["gid"]]).json()["result"] == []
    waiting = _rpc(rpc_client, "aria2.tellWaiting", [0, 10, ["gid", "status"]]).json()["result"]
    assert [item["status"] for item in waiting] == ["waiting"]
    virtual_gid = waiting[0]["gid"]
    assert virtual_gid != gid and len(virtual_gid) == 16, "响应侧只给虚拟 GID"

    status = _rpc(rpc_client, "aria2.tellStatus", [virtual_gid]).json()["result"]
    assert status["gid"] == virtual_gid
    assert status["status"] == "waiting"
    assert status["errorCode"] == "0"
    assert status["errorMessage"] == ""


def test_multicall_nested_adduri_filters_client_options(rpc_client: TestClient) -> None:
    """嵌套子调用走同一处理器：子调用里的 pause/dir/split 同样被过滤而非报错。"""
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [
                f"token:{_secret()}",
                [
                    {
                        "methodName": "aria2.addUri",
                        "params": [
                            ["https://example.com/rpc-nested.bin"],
                            {"pause": "true", "dir": "/data/downloads", "split": "8", "user-agent": "Motrix"},
                            0,
                        ],
                    }
                ],
            ],
        },
    )
    body = response.json()
    assert "result" in body, response.text
    nested = body["result"][0]
    assert isinstance(nested, list), body
    assert len(nested[0]) == 16


def test_adduri_preflight_user_uses_authenticated_rpc_user(
    rpc_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pause_workers(rpc_client)
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    preflight = rpc_client.app.state.download_commands.preflight
    recording = AsyncMock(wraps=preflight.payload)
    monkeypatch.setattr(preflight, "payload", recording)

    created = _rpc(
        rpc_client, "aria2.addUri", [["https://example.com/rpc-preflight-user.bin"]]
    )

    assert "result" in created.json(), created.text
    backend = rpc_client.app.state.download_commands.backend
    assert isinstance(backend, FakeSubmissionBackend)
    assert backend.submit_calls == [], "RPC 的 aria2 提交仍由恢复循环处理"
    assert [call.kwargs["user_id"] for call in recording.await_args_list] == [user_id]


def test_adduri_creates_and_is_idempotent(rpc_client: TestClient, settings) -> None:
    created = _rpc(rpc_client, "aria2.addUri", [["https://example.com/rpc-create.bin"]])
    assert "result" in created.json(), created.text
    gid = created.json()["result"]
    assert len(gid) == 16
    duplicate = _rpc(rpc_client, "aria2.addUri", [["https://example.com/rpc-create.bin"]])
    assert duplicate.json()["result"] == gid
    status = _rpc(rpc_client, "aria2.tellStatus", [gid])
    assert status.json()["result"]["gid"] == gid


def test_remove_cancels_and_rejects_terminal(rpc_client: TestClient, settings) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id, status="active", name="cancel-me.bin")
    listed = _rpc(rpc_client, "aria2.tellActive", [])
    gid = listed.json()["result"][0]["gid"]
    removed = _rpc(rpc_client, "aria2.remove", [gid])
    assert removed.json()["result"] == gid
    after = _rpc(rpc_client, "aria2.tellStopped", [0, 10])
    statuses = {item["status"] for item in after.json()["result"]}
    assert statuses <= {"complete", "error", "removed"}

    terminal = _rpc(rpc_client, "aria2.remove", [gid])
    assert terminal.json()["error"]["code"] == 1
    unknown = _rpc(rpc_client, "aria2.remove", ["aaaaaaaaaaaaaaaa"])
    assert unknown.json()["error"]["code"] == 1


@pytest.mark.parametrize("mode", ["batch", "multicall"])
def test_mixed_remove_results_keep_per_item_errors(
    rpc_client: TestClient, mode: str
) -> None:
    _pause_workers(rpc_client)  # 后台轮询会抢先提交，本用例需要确定性的提交时机
    confirmed = _rpc(
        rpc_client, "aria2.addUri", [["https://example.com/rpc-confirmed.bin"]]
    )
    unconfirmed = _rpc(
        rpc_client, "aria2.addUri", [["https://example.com/rpc-unconfirmed.bin"]]
    )
    assert "result" in confirmed.json(), confirmed.text
    assert "result" in unconfirmed.json(), unconfirmed.text
    confirmed_gid = confirmed.json()["result"]
    unconfirmed_gid = unconfirmed.json()["result"]

    backend = rpc_client.app.state.download_commands.backend
    assert isinstance(backend, FakeSubmissionBackend)
    # RPC 只登记不提交（异步语义），提交由恢复循环承接：这里手动跑一轮拿 raw GID。
    backend.confirm_default = False  # 否则恢复循环只确认、不提交
    _run_recovery(rpc_client)
    assert [call[0].source.display_name for call in backend.submit_calls] == [
        "rpc-confirmed.bin",
        "rpc-unconfirmed.bin",
    ], "恢复循环按登记顺序逐个提交"
    confirmed_raw_gid, unconfirmed_raw_gid = (call[0].gid for call in backend.submit_calls)

    async def stop(*, gid: str) -> None:
        backend.stop_calls.append(gid)
        if gid == unconfirmed_raw_gid:
            raise DomainError(ErrorCode.RPC_UNAVAILABLE, "停止超时")

    backend.stop = stop
    token = f"token:{_secret()}"
    if mode == "batch":
        response = rpc_client.post(
            "/aria2/jsonrpc",
            json=[
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "aria2.remove",
                    "params": [token, confirmed_gid],
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "aria2.forceRemove",
                    "params": [token, unconfirmed_gid],
                },
            ],
        )
        body = response.json()
        assert body[0]["result"] == confirmed_gid
        assert "error" in body[1]
        assert body[1]["error"]["code"] == 1
        assert "停止结果无法确认" in body[1]["error"]["message"]
    else:
        response = rpc_client.post(
            "/aria2/jsonrpc",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "system.multicall",
                "params": [
                    token,
                    [
                        {"methodName": "aria2.remove", "params": [confirmed_gid]},
                        {
                            "methodName": "aria2.forceRemove",
                            "params": [unconfirmed_gid],
                        },
                    ],
                ],
            },
        )
        results = response.json()["result"]
        assert results[0] == [confirmed_gid]
        assert "faultCode" in results[1]
        assert results[1]["faultCode"] == 1
        assert "停止结果无法确认" in results[1]["faultString"]

    assert set(backend.stop_calls) == {confirmed_raw_gid, unconfirmed_raw_gid}


def test_addtorrent_ignores_unknown_options(rpc_client: TestClient) -> None:
    """未知种子选项只记键名后丢弃；剩余错误必须来自种子本身，而非选项校验。"""
    payload = base64.b64encode(b"not-a-torrent").decode()
    webseed = _rpc(
        rpc_client,
        "aria2.addTorrent",
        [payload, {"follow-web-seed": "http://mirror/", "pause": "true"}],
    )
    assert webseed.json()["error"]["code"] == 1
    assert "选项" not in webseed.json()["error"]["message"], webseed.text
    tracker = _rpc(
        rpc_client,
        "aria2.addTorrent",
        [payload, {"bt-tracker": "http://t/a", "dir": "/data/downloads"}],
    )
    assert tracker.json()["error"]["code"] == 1
    assert tracker.json()["error"]["message"] == webseed.json()["error"]["message"]
    invalid = _rpc(rpc_client, "aria2.addTorrent", [payload])
    assert invalid.json()["error"]["code"] == 1
    assert invalid.json()["error"]["message"] == webseed.json()["error"]["message"]


def test_removed_projection_for_cancelled_tasks(rpc_client: TestClient, settings) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id, status="cancelled", name="removed-check.bin")
    stopped = _rpc(rpc_client, "aria2.tellStopped", [0, 50])
    names = {item["status"] for item in stopped.json()["result"]}
    assert "removed" in names


def test_multicall_token_in_subcall_ariang_form(rpc_client: TestClient) -> None:
    """P1-1：AriaNg 标准形态——外层无 token，token 在每个子调用的 params[0]。"""
    secret = _secret()
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": "mc1",
            "method": "system.multicall",
            "params": [
                [
                    {
                        "methodName": "aria2.getVersion",
                        "params": [f"token:{secret}"],
                    },
                    {
                        "methodName": "system.listMethods",
                        "params": [f"token:{secret}"],
                    },
                ]
            ],
        },
    )
    assert response.status_code == 200
    results = response.json()["result"]
    assert isinstance(results[0], list) and results[0][0]["version"]
    assert len(results[1][0]) == 30

    # 多子调用 token 不一致：以第一个为准（版本查询成功，同用户执行）。
    mixed = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": "mc2",
            "method": "system.multicall",
            "params": [
                [
                    {"methodName": "aria2.getVersion", "params": [f"token:{secret}"]},
                    {"methodName": "aria2.getVersion", "params": ["token:wrong-secret"]},
                ]
            ],
        },
    )
    assert mixed.status_code == 200
    assert isinstance(mixed.json()["result"][0], list)


def test_rate_limit_charges_per_execution_count(client: TestClient) -> None:
    """P2-6：multicall 按子调用数计费。"""
    create_admin(client)
    login(client)
    client.patch("/api/v2/settings", json={"rpc_rate_limit": 20})
    secret_response = client.put("/api/v2/credentials/rpc", json={"enabled": True})
    secret = secret_response.json()["secret"]

    calls = [{"methodName": "aria2.getVersion", "params": [f"token:{secret}"]} for _ in range(20)]
    burst = client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": 1, "method": "system.multicall", "params": [calls]},
    )
    assert burst.status_code == 200
    assert "result" in burst.json()

    throttled = client.post(
        "/aria2/jsonrpc",
        json={"jsonrpc": "2.0", "id": 2, "method": "aria2.getVersion", "params": [f"token:{secret}"]},
    )
    assert throttled.json()["error"]["code"] == -32000
    assert "Retry-After" in throttled.headers


def test_internal_error_returns_32603_in_single_and_batch(client: TestClient, app: FastAPI) -> None:
    """P2-5：非 DomainError 异常 → -32603 中文且不泄露原文（单请求与 batch 内两处）。"""
    create_admin(client)
    login(client)
    secret = client.put("/api/v2/credentials/rpc", json={"enabled": True}).json()["secret"]

    class ExplodingService:
        async def dispatch(self, method: str, params: list, *, user_id: int) -> object:
            raise RuntimeError("数据库连接池耗尽 /d/internal/secret/path")

    original = app.state.aria2_rpc_service
    app.state.aria2_rpc_service = ExplodingService()
    try:
        single = client.post(
            "/aria2/jsonrpc",
            json={
                "jsonrpc": "2.0", "id": 1, "method": "aria2.getVersion",
                "params": [f"token:{secret}"],
            },
        )
        assert single.status_code == 200
        error = single.json()["error"]
        assert error["code"] == -32603
        assert error["message"] == "服务器内部错误"
        assert "数据库" not in error["message"] and "/d/" not in single.text

        batch = client.post(
            "/aria2/jsonrpc",
            json=[
                {
                    "jsonrpc": "2.0", "id": 1, "method": "aria2.getVersion",
                    "params": [f"token:{secret}"],
                },
                {"jsonrpc": "2.0", "method": "aria2.getVersion", "params": [f"token:{secret}"]},
            ],
        )
        assert batch.status_code == 200
        body = batch.json()
        assert len(body) == 1  # 通知不产生响应。
        assert body[0]["error"]["code"] == -32603
        assert "RuntimeError" not in batch.text
    finally:
        app.state.aria2_rpc_service = original


def test_addtorrent_canonical_param_positions(rpc_client: TestClient) -> None:
    """P2-3：规范形态 [b64, uris[], options{}]；非空 uris（webseed）拒绝。"""
    payload = base64.b64encode(b"not-a-torrent").decode()
    webseed = _rpc(
        rpc_client,
        "aria2.addTorrent",
        [payload, ["http://mirror/file.bin"], {"select-file": "1"}],
    )
    assert webseed.json()["error"]["code"] == 1
    assert "webseed" in webseed.json()["error"]["message"]

    # 空 uris 列表 + options 在 params[2] 是合法形态（种子本身无效但参数解析通过）。
    empty_uris = _rpc(rpc_client, "aria2.addTorrent", [payload, [], {"select-file": "1"}])
    assert "不支持通过种子 URI 列表提供 webseed" not in empty_uris.text
    assert empty_uris.json()["error"]["code"] == 1  # 种子无效，code 1。


@pytest.mark.parametrize("select_file", ["abc", "1,abc", [1, "2"], [True]])
def test_addtorrent_invalid_select_file_returns_parameter_error(
    rpc_client: TestClient, select_file: object
) -> None:
    payload = make_torrent(files=[("a.bin", 3), ("b.bin", 4)])
    response = _rpc(rpc_client, "aria2.addTorrent", [payload, {"select-file": select_file}])

    assert response.status_code == 200
    assert response.json()["error"] == {"code": 1, "message": "select-file 参数无效"}
    assert rpc_client.get("/api/v2/tasks").json()["total"] == 0


@pytest.mark.parametrize("select_file", ["1,2", [1, 2]])
def test_addtorrent_valid_select_file_preserves_selection(
    rpc_client: TestClient, select_file: object
) -> None:
    payload = make_torrent(files=[("a.bin", 3), ("b.bin", 4), ("c.bin", 5)])
    response = _rpc(rpc_client, "aria2.addTorrent", [payload, {"select-file": select_file}])

    assert "result" in response.json(), response.text
    tasks = rpc_client.get("/api/v2/tasks").json()
    assert tasks["total"] == 1
    assert tasks["items"][0]["total_bytes"] == 7


@pytest.mark.parametrize(
    ("cors", "origin", "expected_headers"),
    [
        pytest.param(
            SimpleCors(allow_all=False, allowed_origins=frozenset({"https://ariang.example"})),
            "https://ariang.example",
            {
                "access-control-allow-origin": "https://ariang.example",
                "access-control-allow-credentials": "true",
                "vary": "Origin",
            },
            id="whitelist",
        ),
        pytest.param(
            SimpleCors(allow_all=True, allowed_origins=frozenset()),
            "https://anywhere.example",
            {"access-control-allow-origin": "*"},
            id="allow-all",
        ),
        pytest.param(
            SimpleCors(allow_all=False, allowed_origins=frozenset({"https://ariang.example"})),
            "https://evil.example",
            {},
            id="foreign-origin",
        ),
    ],
)
def test_get_405_carries_the_same_cors_headers_as_other_responses(
    client: TestClient, app: FastAPI, cors: SimpleCors, origin: str, expected_headers: dict[str, str]
) -> None:
    """白名单浏览器要能读到 405：Allow 保留，CORS 头与 OPTIONS/JSON 响应一致，非白名单仍不放行。"""
    app.state.rpc_cors = cors

    response = client.get("/aria2/jsonrpc", headers={"Origin": origin})

    assert response.status_code == 405
    assert response.headers.get("allow") == "POST, OPTIONS"
    for name, value in expected_headers.items():
        assert response.headers.get(name) == value
    if "access-control-allow-origin" not in expected_headers:
        assert "access-control-allow-origin" not in response.headers
    if expected_headers.get("access-control-allow-origin") == "*":
        assert "access-control-allow-credentials" not in response.headers


def test_rpc_isolation_from_other_users(rpc_client: TestClient, settings) -> None:
    """P3 #14：他人任务在任何响应中零出现（双用户数据专项）。"""
    from tests.api.conftest import OTHER_PASSWORD, create_user

    owner_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, owner_id, name="owner-secret-file.bin")

    create_user(rpc_client, "intruder")
    login(rpc_client, "intruder", OTHER_PASSWORD)
    secret = rpc_client.put("/api/v2/credentials/rpc", json={"enabled": True}).json()["secret"]

    blob_parts = []
    for method, params in [
        ("aria2.tellActive", []),
        ("aria2.tellWaiting", [0, 50]),
        ("aria2.tellStopped", [0, 50]),
        ("aria2.getGlobalStat", []),
    ]:
        blob_parts.append(
            rpc_client.post(
                "/aria2/jsonrpc",
                json={
                    "jsonrpc": "2.0", "id": 1, "method": method,
                    "params": [f"token:{secret}", *params],
                },
            ).text
        )
    blob_parts.append(
        rpc_client.post(
            "/aria2/jsonrpc",
            json={
                "jsonrpc": "2.0", "id": 2, "method": "aria2.tellStatus",
                "params": [f"token:{secret}", "feedface0123456789abcdef"],
            },
        ).text
    )
    blob = "\n".join(blob_parts)
    assert "owner-secret-file" not in blob, "他人任务名不得出现"
    assert blob_parts[-1].find('"error"') != -1, "他人 GID 查询必须报错"


def test_rpc_full_scan_includes_getfiles_and_geturis(rpc_client: TestClient, settings) -> None:
    """P3 #15：getFiles/getUris 纳入 API 级全文扫描。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id)
    listed = _rpc(rpc_client, "aria2.tellActive", [])
    gid = listed.json()["result"][0]["gid"]
    files = _rpc(rpc_client, "aria2.getFiles", [gid])
    uris = _rpc(rpc_client, "aria2.getUris", [gid])
    blob = files.text + uris.text
    assert "feedface" not in blob
    assert "capability" not in blob.lower() and "X-Mjiz" not in blob
    assert "objects/" not in blob


# --- 回归（D7）：RPC allow_rename 按 aria2 习惯解析字符串布尔并按本次调用生效 ---
def test_adduri_allow_rename_policy_string_booleans(rpc_client: TestClient, settings) -> None:
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])
    _seed_task(settings, user_id, name="occupied.bin")

    strict = _rpc(
        rpc_client,
        "aria2.addUri",
        [["https://example.com/rpc-strict.bin"], {"out": "occupied.bin", "allow_rename": "false"}],
    )
    body = strict.json()
    assert "error" in body, body
    assert "同名" in body["error"]["message"], body  # 修复前：错误原因是“下载选项包含未知字段”

    auto = _rpc(
        rpc_client,
        "aria2.addUri",
        [["https://example.com/rpc-auto.bin"], {"out": "occupied.bin", "allow_rename": "true"}],
    )
    assert "result" in auto.json(), auto.text

    async def allocated_name() -> str:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                return (
                    await uow.connection.execute(
                        text(
                            "SELECT display_name FROM task_subscriptions"
                            " WHERE display_name LIKE 'occupied%' ORDER BY id DESC LIMIT 1"
                        )
                    )
                ).scalar_one()
        finally:
            await database.close()

    assert asyncio.run(allocated_name()) == "occupied (2).bin"


def test_envelope_rejects_non_object_payload(rpc_client: TestClient) -> None:
    """非对象信封按 JSON-RPC 规范回 -32600，传输层仍是 200（不改成 HTTP 4xx）。"""
    for payload in ([], "not-an-object", 42):
        response = rpc_client.post("/aria2/jsonrpc", json=payload)
        assert response.status_code == 200, payload
        assert response.json()["error"]["code"] == -32600, payload
    # 空数组是「批量请求为空」，语义区别于非法信封。
    empty = rpc_client.post("/aria2/jsonrpc", json=[])
    assert empty.json()["error"]["code"] == -32600


def test_envelope_rejects_non_container_params(rpc_client: TestClient) -> None:
    """params 只接受 list 或 dict；标量必须被拒而不是静默丢弃。"""
    for invalid in ("string", 123, True):
        response = rpc_client.post(
            "/aria2/jsonrpc",
            json={"jsonrpc": "2.0", "id": 1, "method": "aria2.getVersion", "params": invalid},
        )
        assert response.status_code == 200, invalid
        assert response.json()["error"]["code"] == -32600, invalid


def test_params_dict_form_is_accepted(rpc_client: TestClient) -> None:
    """params 允许写成对象形式（JSON-RPC 规范允许），会被包成单元素列表。"""
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "aria2.changeGlobalOption",
            "params": {token: ""},
        },
    )
    # 具体业务结果不重要，关键是不能因信封形态报 -32600。
    assert response.status_code == 200
    assert response.json()["error"]["code"] != -32600


def test_multicall_rejects_invalid_and_empty_param_shapes(rpc_client: TestClient) -> None:
    """system.multicall 的第一参数必须是子调用数组，且不能为空。"""
    token = f"token:{_secret()}"
    for params, expected in (
        ([token, "not-a-list"], "multicall 参数无效"),
        ([token, []], "multicall 不能为空"),
    ):
        response = rpc_client.post(
            "/aria2/jsonrpc",
            json={"jsonrpc": "2.0", "id": 1, "method": "system.multicall", "params": params},
        )
        assert response.status_code == 200
        error = response.json()["error"]
        assert error["code"] == -32602, params
        assert error["message"] == expected, params


def test_multicall_child_without_method_name_reports_fault(rpc_client: TestClient) -> None:
    """子调用缺少合法 methodName 时返回该子项 fault，不影响其它子调用。"""
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [
                token,
                [
                    {"params": []},
                    {"methodName": 123},
                    {"methodName": "aria2.getVersion", "params": []},
                ],
            ],
        },
    )
    assert response.status_code == 200
    results = response.json()["result"]
    assert results[0] == {"faultCode": -32602, "faultString": "子调用信封无效"}
    assert results[1] == {"faultCode": -32602, "faultString": "子调用信封无效"}
    # 第三个子调用正常执行，说明单个坏信封不会带崩整批。
    assert isinstance(results[2], list)


def test_multicall_child_domain_error_maps_to_fault_code_one(rpc_client: TestClient) -> None:
    """子调用抛 DomainError 时映射为 faultCode=1，且保留中文消息。"""
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [
                token,
                [{"methodName": "aria2.pause", "params": ["nonexistent-gid"]}],
            ],
        },
    )
    assert response.status_code == 200
    fault = response.json()["result"][0]
    assert fault["faultCode"] == 1
    assert fault["faultString"]


def test_multicall_child_unexpected_exception_is_masked(
    rpc_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子调用抛非预期异常时不得泄漏内部细节，统一 -32603。"""

    async def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("内部实现细节不应外泄")

    monkeypatch.setattr(rpc_client.app.state.aria2_rpc_service, "dispatch", boom)
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [token, [{"methodName": "aria2.getVersion", "params": []}]],
        },
    )
    assert response.status_code == 200
    fault = response.json()["result"][0]
    assert fault == {"faultCode": -32603, "faultString": "服务器内部错误"}
    assert "内部实现细节" not in response.text


def test_params_list_normalizes_all_container_shapes() -> None:
    """`_params_list` 是内部归一化函数：list 原样、dict 包成单元素、其它给空列表。

    这三条分支在 HTTP 层被 `_valid_envelope` 提前拦住，只能直接测函数。
    它们是「信封合法但 params 形态多样」时的统一入口，回归价值在于保证
    下游 dispatch 永远拿到 list。
    """
    from aria2deck.api.aria2_rpc import _params_list

    assert _params_list([1, 2]) == [1, 2]
    assert _params_list({"a": 1}) == [{"a": 1}]
    assert _params_list("scalar") == []
    assert _params_list(None) == []


def test_extract_secret_handles_degenerate_multicall_shapes() -> None:
    """`_extract_secret` 在 multicall 形态异常时不得抛错，退回「无密钥」。

    HTTP 层正常请求走不到这些分支；它们防御的是畸形/半截请求，
    一旦抛异常会让整个 RPC 端点 500 而不是回 -32600。
    """
    from aria2deck.api.aria2_rpc import _extract_secret

    # 外层 params 不是 list（不是合法 multicall 形态）
    assert _extract_secret({"method": "system.multicall", "params": "x"}) == ("x", None)
    # 外层 params 为空 list
    assert _extract_secret({"method": "system.multicall", "params": []}) == ([], None)
    # 第一个参数不是子调用数组
    assert _extract_secret({"method": "system.multicall", "params": ["x"]}) == (["x"], None)
    # 子调用不是 dict，或 dict 里没有 token
    params = [[{"params": "no-token"}, "not-a-dict", {"x": 1}]]
    assert _extract_secret({"method": "system.multicall", "params": params}) == (params, None)
    # 非 multicall 方法直接返回外层解析结果
    assert _extract_secret({"method": "aria2.getVersion", "params": ["token:abc"]}) == (
        [],
        "abc",
    )


def test_multicall_child_domain_error_is_masked_to_fault_code_one(
    rpc_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子调用抛 DomainError 时映射 faultCode=1，不得当成内部错误（-32603）。

    与 -32603 的区别在于：DomainError 是业务可预期失败（参数不合法、资源不存在等），
    外部客户端需要据此提示用户；-32603 只用于真正的意外。
    """
    from aria2deck.domain.errors import DomainError, ErrorCode

    async def reject(*_args: object, **_kwargs: object) -> object:
        raise DomainError(ErrorCode.INVALID_INPUT, "URI 不能为空")

    monkeypatch.setattr(rpc_client.app.state.aria2_rpc_service, "dispatch", reject)
    token = f"token:{_secret()}"
    response = rpc_client.post(
        "/aria2/jsonrpc",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [token, [{"methodName": "aria2.addUri", "params": [[]]}]],
        },
    )
    assert response.status_code == 200
    flag = response.json()["result"][0]
    assert flag["faultCode"] == 1
    assert flag["faultString"] == "URI 不能为空"


# --- 回归（RPC-10/11 异步语义）：登记即返回，提交交给恢复循环 ---
def _attempt_states(settings) -> list[str]:
    """按登记顺序读出所有 attempt 的提交状态，用来证明任务是否真的入队。"""

    async def read() -> list[str]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                rows = await uow.connection.execute(
                    text("SELECT submission_state FROM download_attempts ORDER BY id")
                )
                return [str(state) for state in rows.scalars().all()]
        finally:
            await database.close()

    return asyncio.run(read())


def test_adduri_returns_gid_without_waiting_for_submission(
    rpc_client: TestClient, settings
) -> None:
    """aria2 不可达只影响提交，不影响添加动作的返回结果。

    修复前：提交在请求路径内同步跑，异常直接甩给客户端，而任务其实已经入队。
    """
    _pause_workers(rpc_client)
    backend = rpc_client.app.state.download_commands.backend
    assert isinstance(backend, FakeSubmissionBackend)
    backend.confirm_default = False
    backend.submit_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "aria2 不可达")

    created = _rpc(rpc_client, "aria2.addUri", [["https://example.com/rpc-async.bin"]])

    body = created.json()
    assert "result" in body, body
    gid = body["result"]
    assert isinstance(gid, str) and len(gid) == 16
    assert backend.submit_calls == [], "请求路径内不得提交，提交推迟到恢复循环"
    assert _attempt_states(settings) == ["planned"], "添加成功即已入队"

    # 提交归属：恢复循环拾取；异常落在 attempt 上（uncertain），不裸奔、不留孤儿。
    report = _run_recovery(rpc_client)
    assert report.uncertain == 1
    assert _attempt_states(settings) == ["uncertain"]


def test_addtorrent_returns_gid_without_waiting_for_submission(
    rpc_client: TestClient, settings
) -> None:
    """种子下载同款异步语义：登记成功即回 GID，提交失败不影响添加结果。"""
    _pause_workers(rpc_client)
    backend = rpc_client.app.state.download_commands.backend
    assert isinstance(backend, FakeSubmissionBackend)
    backend.confirm_default = False
    backend.submit_error = DomainError(ErrorCode.RPC_UNAVAILABLE, "aria2 不可达")

    created = _rpc(rpc_client, "aria2.addTorrent", [make_torrent(files=[("a.bin", 3)])])

    body = created.json()
    assert "result" in body, body
    assert len(body["result"]) == 16
    assert backend.submit_calls == []
    assert _attempt_states(settings) == ["planned"]

    report = _run_recovery(rpc_client)
    assert report.uncertain == 1
    assert _attempt_states(settings) == ["uncertain"]


def test_registration_failures_stay_synchronous(rpc_client: TestClient, settings) -> None:
    """登记级失败（配额超限）照旧同步报错，且不留下半个任务。"""
    user_id = int(rpc_client.get("/api/v2/auth/me").json()["id"])

    async def exhaust_quota() -> None:
        async with rpc_client.app.state.download_commands.uow_factory() as uow:
            quota_bytes = (
                await uow.connection.execute(
                    text("SELECT quota_bytes FROM users WHERE id = :user_id"),
                    {"user_id": user_id},
                )
            ).scalar_one()
            await uow.connection.execute(
                text("UPDATE quota_accounts SET used_bytes = :used WHERE user_id = :user_id"),
                {"used": int(quota_bytes), "user_id": user_id},
            )

    if rpc_client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    rpc_client.portal.call(exhaust_quota)

    rejected = _rpc(rpc_client, "aria2.addTorrent", [make_torrent(files=[("big.iso", 3)])])

    body = rejected.json()
    assert "error" in body, body
    assert body["error"]["code"] == 1
    assert "配额不足" in body["error"]["message"]
    backend = rpc_client.app.state.download_commands.backend
    assert backend.submit_calls == []
    assert _attempt_states(settings) == [], "登记被拒不得留下任务"
