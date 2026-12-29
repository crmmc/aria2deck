from __future__ import annotations

import asyncio
import base64
import socket
import time
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from aria2deck.application.downloads.models import (
    BackendSubmissionResult,
    DownloadObservation,
    ObservedFile,
)
from aria2deck.domain.downloads import AttemptStatus, FollowState
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.torrents import _Parser, parse_torrent
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.schema import (
    download_attempts,
    download_sources,
    torrent_follows,
    user_files,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import (
    OTHER_PASSWORD,
    create_admin,
    create_user,
    fetch_task,
    login,
)
from tests.application.test_download_lifecycle import LifecycleBackend
from tests.download_fakes import FakePreflightClient, FakeSubmissionBackend, bencode, make_torrent


def install_backend(client: TestClient) -> FakeSubmissionBackend:
    backend = FakeSubmissionBackend()
    client.app.state.download_commands.backend = backend
    client.app.state.download_recovery.backend = backend
    return backend


async def _reserved_bytes(settings: Settings, user_id: int) -> int:
    database = SQLiteDatabase(settings.database_path)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            return (await QuotaRepository(uow.connection).get(user_id)).reserved_bytes
    finally:
        await database.close()


async def _table_count(settings: Settings, table: object) -> int:
    database = SQLiteDatabase(settings.database_path)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            return len((await uow.connection.execute(select(table))).all())
    finally:
        await database.close()


def record_terminal_broadcasts(client: TestClient) -> list[int]:
    """包装命令服务的广播端口，记录取消结算后扇出终态的 attempt_id（仍转发给真实入口）。"""
    commands = client.app.state.download_commands
    original = commands.attempt_broadcast.broadcast_attempt
    attempts: list[int] = []

    async def record(attempt_id: int) -> None:
        attempts.append(attempt_id)
        await original(attempt_id)

    commands.attempt_broadcast = SimpleNamespace(broadcast_attempt=record)
    return attempts


def _frames(sink) -> list[tuple[int, str]]:
    return [(message.task_id, message.status) for message in sink.queue]


def test_batch_create_deduplicates_http_and_magnet_but_rejects_ftp_per_item(
    client: TestClient, settings: Settings
) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)

    response = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {"uri": " https://example.com/file.iso?token=private "},
                {"uri": "https://example.com/file.iso?token=private"},
                {"uri": "magnet:?xt=urn:btih:" + "ab" * 20},
                {"uri": "ftp://example.com/not-supported"},
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["accepted_count"], body["rejected_count"]) == (3, 1)
    assert [item["outcome"] for item in body["items"]] == [
        "created",
        "duplicate",
        "created",
        None,
    ]
    assert body["items"][0]["task"]["id"] == body["items"][1]["task"]["id"]
    assert body["items"][0]["task"]["uri"] == "https://example.com/file.iso"
    assert "private" not in response.text
    assert body["items"][3]["error"]["code"] == "invalid_input"
    assert len(backend.submit_calls) == 1
    assert len(backend.submit_calls[0]) == 2
    assert len(backend.confirm_calls) == 2

    async def check() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                states = (
                    await uow.connection.execute(select(download_attempts.c.submission_state))
                ).scalars().all()
                assert states == ["submitted", "submitted"]
        finally:
            await database.close()

    asyncio.run(check())


def test_http_identity_separates_credentials_and_mirrors(client: TestClient) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    response = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {"uri": "https://example.com/a", "options": {"headers": {"X-Auth": "one"}}},
                {"uri": "https://example.com/a", "options": {"headers": {"X-Auth": "two"}}},
                {"uri": "https://example.com/a", "options": {"mirrors": ["https://mirror.example/a"]}},
            ]
        },
    )
    assert response.status_code == 200
    assert [item["outcome"] for item in response.json()["items"]] == ["created"] * 3
    assert len(backend.submit_calls[0]) == 3


def test_aria2_definite_rejection_is_partial_not_whole_batch_failure(client: TestClient) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    backend.reject_indexes = {1}

    response = client.post(
        "/api/v2/tasks",
        json={"tasks": [{"uri": "https://example.com/a"}, {"uri": "https://example.com/b"}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["accepted_count"], body["rejected_count"]) == (1, 1)
    assert body["items"][1]["task"]["status"] == "failed"
    assert body["items"][1]["error"] == {
        "code": "backend_failure",
        "message": "下载后端拒绝了下载提交",
    }
    assert "aria2" not in response.text, "后端产品名不得出现在用户响应里"


@pytest.mark.parametrize("failure", ["submit", "confirm"])
def test_uncertain_submission_returns_502_and_keeps_recovery_state(
    client: TestClient, settings: Settings, failure: str
) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    if failure == "submit":
        backend.submit_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "network detail")
        # 恢复 worker 对 uncertain 先向 aria2 核对，核对得到 True 会立刻推进为 submitted。
        # 让核对也失败，断言的是稳定的恢复态，而不是与后台节拍赛跑的瞬时值（慢机器上必败）。
        backend.confirm_default = False
    else:
        backend.confirm_default = False

    response = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/a"}]}
    )

    assert response.status_code == 502
    assert response.json() == {
        "error": {
            "code": "submission_uncertain",
            "message": "下载结果暂无法确认，将在恢复时核对",
        }
    }
    assert "network detail" not in response.text

    async def check() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                attempt = (
                    await uow.connection.execute(select(download_attempts))
                ).one()
                assert attempt.status == AttemptStatus.QUEUED
                assert attempt.submission_state == "uncertain"
        finally:
            await database.close()

    asyncio.run(check())


def test_torrent_preview_create_rejects_selection_and_rejection_releases_quota(
    client: TestClient, settings: Settings
) -> None:
    """选文件改由待选择流程完成：创建接口拒绝携带选择集的请求，不产生提交、记录或配额预留。"""
    admin = create_admin(client)
    login(client)
    backend = install_backend(client)
    payload = make_torrent([("a.bin", 3), ("folder/b.bin", 5)])

    preview = client.post("/api/v2/tasks/torrent/preview", json={"torrent": payload})
    assert preview.status_code == 200
    assert preview.json()["total_size"] == 8
    assert preview.json()["default_selection"] == [1, 2]

    rejected = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": payload, "selected_file_indexes": [2]},
    )
    assert rejected.status_code == 422
    assert rejected.json() == {
        "error": {
            "code": "invalid_input",
            "message": "selected_file_indexes 取值或类型无效，当前为数组",
        }
    }
    assert backend.submit_calls == []
    assert asyncio.run(_table_count(settings, download_attempts)) == 0
    assert asyncio.run(_table_count(settings, torrent_follows)) == 0
    assert asyncio.run(_reserved_bytes(settings, int(admin["id"]))) == 0

    created = client.post("/api/v2/tasks/torrent", json={"torrent": payload})
    assert created.status_code == 200
    result = created.json()
    assert result["accepted"] is True
    assert result["task"]["reserved_bytes"] == 8
    assert result["task"]["total_bytes"] == 8
    assert backend.submit_calls[0][0].source.selected_file_indexes is None

    failed_backend = FakeSubmissionBackend()
    failed_backend.replies = [BackendSubmissionResult(False, error_code="aria2_2")]
    client.app.state.download_commands.backend = failed_backend
    failed = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("other.bin", 4)], name="other")},
    )
    assert failed.json()["accepted"] is False

    assert asyncio.run(_reserved_bytes(settings, int(admin["id"]))) == 8


def test_torrent_create_rejects_selection_field_with_pending_selection_preference(
    client: TestClient, settings: Settings
) -> None:
    """开启「跟随前选择文件」也不改变拒绝语义：请求中的选择集不会替代待选择流程。"""
    admin = create_admin(client)
    login(client)
    backend = install_backend(client)
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": True,
            "select_files_before_follow": True,
            "keep_follow_source_torrent": False,
        },
    ).status_code == 200

    response = client.post(
        "/api/v2/tasks/torrent",
        json={
            "torrent": make_torrent([("a.bin", 3), ("folder/b.bin", 5)]),
            "selected_file_indexes": [2],
        },
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert backend.submit_calls == []
    assert asyncio.run(_table_count(settings, download_attempts)) == 0
    assert asyncio.run(_table_count(settings, torrent_follows)) == 0
    assert asyncio.run(_reserved_bytes(settings, int(admin["id"]))) == 0


def test_multi_user_join_and_cancel_only_stops_after_last_subscription(
    client: TestClient,
) -> None:
    admin = create_admin(client)
    login(client)
    create_user(client)
    backend = install_backend(client)
    broadcasts = record_terminal_broadcasts(client)
    first = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/shared"}]}
    ).json()["items"][0]
    first_id = first["task"]["id"]
    # 管理员的另一个标签页：只订阅任务总线，不发起任何请求。
    admin_frames = client.app.state.ws_service.broadcast.subscribe(int(admin["id"]))

    login(client, "user", OTHER_PASSWORD)
    joined = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/shared"}]}
    ).json()["items"][0]
    assert joined["outcome"] == "joined_live"
    assert joined["task"]["id"] != first_id
    cancelled_other = client.post("/api/v2/tasks/cancel", json={"task_ids": [joined["task"]["id"]]})
    assert cancelled_other.json()["items"][0]["accepted"] is True
    assert backend.stop_calls == []
    assert broadcasts == []  # 还有订阅者，attempt 未停止，没有终态可扇出

    login(client)
    cancelled_admin = client.post("/api/v2/tasks/cancel", json={"task_ids": [first_id]})
    assert cancelled_admin.json()["items"][0]["stop_confirmed"] is True
    assert len(backend.stop_calls) == 1
    assert len(broadcasts) == 1  # 最后一个订阅者取消后经公开广播端口扇出终态
    assert _frames(admin_frames) == [(first_id, "cancelled")]
    repeated = client.post("/api/v2/tasks/cancel", json={"task_ids": [first_id]})
    assert repeated.json()["items"][0]["accepted"] is False
    assert len(broadcasts) == 1
    assert _frames(admin_frames) == [(first_id, "cancelled")]

    retry = client.post(f"/api/v2/tasks/{first_id}/retry")
    assert retry.status_code == 200
    assert retry.json()["outcome"] == "created"
    assert retry.json()["task"]["id"] != first_id


def test_cancel_stop_failure_is_reported_unconfirmed_and_recoverable(client: TestClient) -> None:
    admin = create_admin(client)
    login(client)
    backend = install_backend(client)
    broadcasts = record_terminal_broadcasts(client)
    task_id = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/a"}]}
    ).json()["items"][0]["task"]["id"]
    frames = client.app.state.ws_service.broadcast.subscribe(int(admin["id"]))
    backend.stop_error = DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "offline")

    result = client.post("/api/v2/tasks/cancel", json={"task_ids": [task_id]}).json()["items"][0]
    assert result["accepted"] is True
    assert result["stop_confirmed"] is False
    assert result["task"]["status"] == "cancelled"
    assert len(broadcasts) == 1  # 停止失败也广播库里的取消终态
    assert _frames(frames) == [(task_id, "cancelled")]

    repeated = client.post("/api/v2/tasks/cancel", json={"task_ids": [task_id]})
    assert repeated.json()["items"][0]["accepted"] is False
    assert len(broadcasts) == 1  # 重复终态不重复发帧
    assert _frames(frames) == [(task_id, "cancelled")]


def test_batch_response_skips_deleted_detail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    created = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {"uri": f"https://example.com/deleted-detail-{index}"} for index in range(3)
            ]
        },
    ).json()["items"]
    task_ids = [item["task"]["id"] for item in created]
    original_get_task = client.app.state.download_queries.get_task
    deleted: list[int] = []

    async def delete_before_detail(*, user_id: int, task_id: int):
        if task_id == task_ids[1] and not deleted:
            deletion = await client.app.state.download_history.delete(
                user_id=user_id, task_ids=[task_id]
            )
            assert deletion[0].accepted is True
            deleted.append(task_id)
        return await original_get_task(user_id=user_id, task_id=task_id)

    monkeypatch.setattr(client.app.state.download_queries, "get_task", delete_before_detail)
    response = client.post("/api/v2/tasks/cancel", json={"task_ids": task_ids})

    assert response.status_code == 200
    body = response.json()
    assert deleted == [task_ids[1]]
    assert (body["accepted_count"], body["rejected_count"]) == (3, 0)
    assert len(body["items"]) == len(task_ids)
    assert [item["accepted"] for item in body["items"]] == [True, True, True]
    assert [item["task_id"] for item in body["items"]] == task_ids
    assert [item["task"]["id"] if item["task"] is not None else None for item in body["items"]] == [
        task_ids[0],
        None,
        task_ids[2],
    ]
    assert body["items"][0]["task_id"] == body["items"][0]["task"]["id"]
    assert body["items"][2]["task_id"] == body["items"][2]["task"]["id"]
    assert body["items"][1]["stop_confirmed"] is True
    assert len(backend.stop_calls) == 3


def test_cancel_batch_response_preserves_other_detail_errors(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    install_backend(client)
    task_id = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/detail-error"}]}
    ).json()["items"][0]["task"]["id"]

    async def fail_detail(*, user_id: int, task_id: int) -> None:
        raise DomainError(ErrorCode.INVALID_STATE, "详情读取失败")

    monkeypatch.setattr(client.app.state.download_queries, "get_task", fail_detail)
    response = client.post("/api/v2/tasks/cancel", json={"task_ids": [task_id]})

    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "invalid_state", "message": "详情读取失败"}
    }


def test_magnet_duplicates_across_hex_and_base32(client: TestClient) -> None:
    """磁力内部的归一：hex 与 Base32 写法是同一个 bt:v1:<hash>:metadata 元数据任务。"""
    create_admin(client)
    login(client)
    backend = install_backend(client)
    torrent = make_torrent([("Movie.mkv", 3)], name="Movie.mkv")
    info_hash = parse_torrent(torrent).info_hash

    first = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": f"magnet:?xt=urn:btih:{info_hash.upper()}"}]}
    ).json()["items"][0]
    base32 = base64.b32encode(bytes.fromhex(info_hash)).decode("ascii")
    duplicate = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": f"magnet:?xt=urn:btih:{base32}"}]}
    ).json()["items"][0]

    assert first["outcome"] == "created"
    assert duplicate["outcome"] == "duplicate"
    assert duplicate["task"]["id"] == first["task"]["id"]
    assert len(backend.submit_calls) == 1


@pytest.mark.parametrize("first_kind", ["magnet", "torrent"])
def test_torrent_and_magnet_metadata_do_not_share_attempts(
    client: TestClient, first_kind: str
) -> None:
    """磁力只下元数据，键 bt:v1:<hash>:metadata；种子是 BT 内容，键 all。两者是不同的资源，不互相加入；

    磁力完成后由 plan() 经 create_torrent 的 all 查找决定加入。
    """
    create_admin(client)
    login(client)
    create_user(client, "second", password=OTHER_PASSWORD)
    backend = install_backend(client)
    torrent = make_torrent([("Movie.mkv", 3)], name="Movie.mkv")
    magnet = f"magnet:?xt=urn:btih:{parse_torrent(torrent).info_hash.upper()}"

    def create(kind: str) -> dict[str, object]:
        if kind == "magnet":
            return client.post("/api/v2/tasks", json={"tasks": [{"uri": magnet}]}).json()["items"][0]
        return client.post("/api/v2/tasks/torrent", json={"torrent": torrent}).json()

    first = create(first_kind)
    other_kind = "torrent" if first_kind == "magnet" else "magnet"
    login(client, "second", OTHER_PASSWORD)
    second = create(other_kind)

    assert first["outcome"] == "created"
    assert second["outcome"] == "created"
    assert second["task"]["id"] != first["task"]["id"]
    assert len(backend.submit_calls) == 2


def test_magnet_plan_joins_live_torrent_of_same_info_hash(
    client: TestClient, settings: Settings
) -> None:
    """admin 的种子任务在跑时 second 提交同 hash 磁力：元数据任务 complete 入库后 plan() 经 all 查找加入 admin 的

    BT attempt（second 在该 attempt 上多一行订阅），follow 记下元数据 attempt → 该订阅；plan() 的 JOINED_LIVE 不提交。
    """
    admin = create_admin(client)
    login(client)
    second_user = create_user(client, "second", password=OTHER_PASSWORD)
    # 要驱动 lifecycle 走到 _cleanup_terminal，三个服务共用 lifecycle 测试里带 remove_result 的完整替身。
    backend = LifecycleBackend()
    client.app.state.download_commands.backend = backend
    client.app.state.download_recovery.backend = backend
    client.app.state.download_lifecycle.backend = backend
    torrent = make_torrent([("Movie.mkv", 3)], name="Movie.mkv")
    info_hash = parse_torrent(torrent).info_hash
    content = base64.b64decode(torrent)
    created = client.post("/api/v2/tasks/torrent", json={"torrent": torrent}).json()
    assert created["outcome"] == "created"
    login(client, "second", OTHER_PASSWORD)
    magnet_task = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": f"magnet:?xt=urn:btih:{info_hash}"}]}
    ).json()["items"][0]
    assert magnet_task["outcome"] == "created"
    assert len(backend.submit_calls) == 2

    async def read_records() -> tuple[object, object]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                downloads = DownloadRepository(uow.connection)
                admin_bt = await downloads.get_task(
                    user_id=int(admin["id"]), task_id=int(cast(int, created["task"]["id"]))
                )
                magnet = await downloads.get_task(
                    user_id=int(second_user["id"]), task_id=int(cast(int, magnet_task["task"]["id"]))
                )
                return admin_bt, magnet
        finally:
            await database.close()

    admin_bt, magnet = asyncio.run(read_records())
    directory = settings.download_directory / str(magnet.attempt_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "Movie.torrent").write_bytes(content)
    asyncio.run(
        client.app.state.download_lifecycle.reconcile(
            DownloadObservation(
                gid=magnet.gid,
                observed_at_ms=time.time_ns() // 1_000_000,
                status="complete",
                download_speed=0,
                upload_speed=0,
                peer_count=0,
                connection_count=0,
                total_length=len(content),
                completed_length=len(content),
                files=(ObservedFile("Movie.torrent", len(content), len(content), True, "Movie.torrent", 1),),
            )
        )
    )

    async def read_follow() -> tuple[object, object]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                row = (
                    await uow.connection.execute(
                        select(torrent_follows).where(
                            torrent_follows.c.source_attempt_id == magnet.attempt_id
                        )
                    )
                ).one()
                bt_task = await DownloadRepository(uow.connection).get_task(
                    user_id=int(second_user["id"]), task_id=int(row.bt_task_id)
                )
                return row, bt_task
        finally:
            await database.close()

    row, bt_task = asyncio.run(read_follow())
    assert row.user_id == int(second_user["id"])
    assert row.state == FollowState.FOLLOWED
    assert bt_task.attempt_id == admin_bt.attempt_id
    assert bt_task.id != int(created["task"]["id"])
    assert len(backend.submit_calls) == 2
    shown = fetch_task(client, bt_task.id)
    assert shown["follow"]["state"] == "followed"
    assert shown["follow"]["source_task_id"] == magnet_task["task"]["id"]


def test_completed_content_attaches_to_another_user_and_same_user_is_idempotent(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    other = create_user(client)
    install_backend(client)
    created = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/file.iso"}]}
    ).json()["items"][0]
    attempt_id = created["task"]["id"]

    async def complete() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                downloads = DownloadRepository(uow.connection)
                record = await downloads.get_task(user_id=int(admin["id"]), task_id=attempt_id)
                # 当前时间基准：1970 时间戳会被历史保留 worker 立即软过期，与断言竞态（已知坑）。
                now_ms = time.time_ns() // 1_000_000
                content_id = await ContentRepository(uow.connection).create_object(
                    kind="file", digest="ab" * 32, size=10, storage_path="objects/file", now_ms=now_ms
                )
                # 走真实入库路径：finalize 同一事务内完成订阅、挂引用、结算配额。
                await downloads.begin_completion(
                    record.attempt_id, expected_gid=record.gid, content_id=content_id, now_ms=now_ms
                )
                await downloads.finalize_completion(
                    record.attempt_id, expected_gid=record.gid, now_ms=now_ms
                )
        finally:
            await database.close()

    asyncio.run(complete())
    login(client, "user", OTHER_PASSWORD)
    attached = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/file.iso"}]}
    ).json()["items"][0]
    assert attached["outcome"] == "attached_completed"
    assert attached["task"]["status"] == "completed"

    login(client)
    duplicate = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/file.iso"}]}
    ).json()["items"][0]
    assert duplicate["outcome"] == "duplicate"
    assert duplicate["task"]["id"] == attempt_id

    async def check() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                assert (
                    await QuotaRepository(uow.connection).get(int(other["id"]))
                ).used_bytes == 10
                assert (
                    await uow.connection.execute(
                        select(user_files).where(user_files.c.user_id == int(other["id"]))
                    )
                ).one()
        finally:
            await database.close()

    asyncio.run(check())


def test_concurrent_torrent_admission_never_exceeds_quota(app: FastAPI) -> None:
    async def exercise() -> None:
        async with app.router.lifespan_context(app):
            backend = FakeSubmissionBackend()
            app.state.download_commands.backend = backend
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                created = await client.post(
                    "/api/v2/users",
                    json={"username": "admin", "password": "ab" * 32, "is_admin": True, "quota_bytes": 4},
                )
                user_id = created.json()["id"]
                await client.post(
                    "/api/v2/auth/login", json={"username": "admin", "password": "ab" * 32}
                )
                responses = await asyncio.gather(
                    client.post(
                        "/api/v2/tasks/torrent",
                        json={"torrent": make_torrent([("a", 3)], name="a")},
                    ),
                    client.post(
                        "/api/v2/tasks/torrent",
                        json={"torrent": make_torrent([("b", 3)], name="b")},
                    ),
                )
                assert sorted(response.status_code for response in responses) == [200, 409]
                async with app.state.download_commands.uow_factory() as uow:
                    quota = await QuotaRepository(uow.connection).get(user_id)
                    assert quota.reserved_bytes == 3

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "payload",
    [
        {"tasks": []},
        {"tasks": [{"uri": "https://example.com", "extra": True}]},
        {"tasks": [{"uri": "https://example.com", "options": {"unknown": 1}}]},
    ],
)
def test_invalid_write_requests_use_uniform_validation(client: TestClient, payload: object) -> None:
    create_admin(client)
    login(client)
    response = client.post("/api/v2/tasks", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


@pytest.mark.parametrize(
    ("method", "path", "payload", "expected"),
    [
        (
            "POST",
            "/api/v2/tasks",
            {"tasks": []},
            "tasks 数量不能少于 1，当前 0 条",
        ),
        (
            "POST",
            "/api/v2/tasks",
            {"tasks": [{"uri": f"https://example.com/{index}"} for index in range(31)]},
            "tasks 数量不能超过 30，当前 31 条",
        ),
        (
            "POST",
            "/api/v2/tasks",
            {"tasks": [{"uri": ""}]},
            "tasks[0].uri 长度不能少于 1，当前 0 字符",
        ),
        (
            "DELETE",
            "/api/v2/history",
            {"task_ids": list(range(1, 1002))},
            "task_ids 数量不能超过 1000，当前 1001 条",
        ),
    ],
    ids=["array-empty", "tasks-limit", "string-empty", "history-limit"],
)
def test_detailed_error_array_and_string_lengths(
    client: TestClient,
    method: str,
    path: str,
    payload: object,
    expected: str,
) -> None:
    create_admin(client)
    login(client)

    response = client.request(method, path, json=payload)

    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid_input", "message": expected}
    }


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"page": 0}, "page 必须大于等于 1，当前 0"),
        ({"page_size": 101}, "page_size 必须小于等于 100，当前 101"),
        ({"q": "x" * 201}, "q 长度不能超过 200，当前 201 字符"),
    ],
    ids=["number-minimum", "number-maximum", "string-maximum"],
)
def test_detailed_error_number_ranges_and_string_maximum(
    client: TestClient, params: dict[str, object], expected: str
) -> None:
    create_admin(client)
    login(client)

    response = client.get("/api/v2/history", params=params)

    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid_input", "message": expected}
    }


def test_detailed_error_type_identifies_field_without_echoing_sensitive_input(
    client: TestClient,
) -> None:
    create_admin(client)
    login(client)
    marker = "sensitive-input-marker"
    sensitive = "https://user:password@example.invalid/private?token=" + marker

    response = client.request(
        "DELETE", "/api/v2/history", json={"task_ids": sensitive}
    )

    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_input",
            "message": "task_ids 必须是数组，当前为字符串",
        }
    }
    assert sensitive not in response.text
    assert marker not in response.text


def test_write_openapi_includes_partial_and_whole_failure_contracts(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    assert paths["/api/v2/tasks"]["post"]["responses"]["502"]["content"]["application/json"]["schema"]["$ref"].endswith("ErrorResponse")
    assert paths["/api/v2/tasks/torrent/preview"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("TorrentPreviewResponse")
    assert paths["/api/v2/tasks/cancel"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("TaskBatchResponse")
    assert paths["/api/v2/history"]["delete"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("HistoryDeleteResponse")
    assert "/api/v2/internal/fetch/{attempt_id}/{source_index}" not in paths


def test_create_task_accepts_new_option_whitelist_without_echoing_credentials(
    client: TestClient, settings: Settings
) -> None:
    """A9：REST 侧接受 aria2 键名选项；凭据不回显到任何响应。"""
    create_admin(client)
    login(client)
    backend = install_backend(client)

    response = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {
                    "uri": "https://example.com/authed.iso",
                    "options": {
                        "out": "renamed.iso",
                        "http-user": "alice",
                        "http-passwd": "s3cret-passwd",
                        "max-connection-per-server": 4,
                    },
                },
                # 路径形 out 拒绝（防逃逸），逐项失败不阻断其余。
                {
                    "uri": "https://example.com/escape.iso",
                    "options": {"out": "../escape.iso"},
                },
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["accepted_count"], body["rejected_count"]) == (1, 1)
    rejected = body["items"][1]
    assert rejected["accepted"] is False
    assert rejected["error"]["code"] == "invalid_input"
    assert "out" in rejected["error"]["message"]
    accepted_task = body["items"][0]["task"]
    assert accepted_task["name"] == "renamed.iso"
    # 凭据零回显：全文不得出现用户名/密码字面量。
    assert "alice" not in response.text
    assert "s3cret-passwd" not in response.text

    detail = str(fetch_task(client, accepted_task["id"]))
    assert "alice" not in detail and "s3cret-passwd" not in detail

    # aria2 提交载荷保留凭据：A3 后 HTTP 直连原站，认证随 aria2 发出，不再经应用网关。
    assert backend.submit_calls
    submission = backend.submit_calls[-1][-1]
    call = submission  # Submission 数据类
    assert call.source.options["http-user"] == "alice"
    assert call.source.payload["preflighted"] is True


# --- 回归（D1/D7）：批内同名分配用户级名称，共享 source 不保存最终名与策略 ---
def test_same_name_batch_allocates_user_names_without_polluting_sources(
    client: TestClient, settings: Settings
) -> None:
    import json as json_module

    create_admin(client)
    login(client)
    backend = install_backend(client)

    response = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {"uri": "https://example.com/one.bin", "options": {"out": "same.bin"}},
                {
                    "uri": "https://example.com/two.bin",
                    "options": {"out": "same.bin", "allow_rename": True},
                },
            ]
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["accepted_count"], body["rejected_count"]) == (2, 0)
    assert [item["task"]["name"] for item in body["items"]] == ["same.bin", "same (2).bin"]
    assert len(backend.submit_calls[0]) == 2

    async def check_sources() -> list[dict[str, object]]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                rows = (
                    await uow.connection.execute(select(download_sources.c.options_json))
                ).scalars().all()
        finally:
            await database.close()
        return [json_module.loads(row) for row in rows]

    options_rows = asyncio.run(check_sources())
    assert len(options_rows) == 2
    for options in options_rows:
        assert options["out"] == "same.bin"  # source 保留资源派生名/请求名
        assert "allow_rename" not in options  # 策略不进入共享 source（D1）


# --- 回归（D7）：REST 严格冲突逐项 duplicate_resource，且不提交 aria2 ---
def test_strict_allow_rename_false_rejects_occupied_name_per_item(client: TestClient) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)

    first = client.post(
        "/api/v2/tasks",
        json={"tasks": [{"uri": "https://example.com/a.bin", "options": {"out": "busy.bin"}}]},
    )
    assert first.status_code == 200

    strict = client.post(
        "/api/v2/tasks",
        json={
            "tasks": [
                {
                    "uri": "https://example.com/b.bin",
                    "options": {"out": "busy.bin", "allow_rename": False},
                }
            ]
        },
    )
    assert strict.status_code == 200
    item = strict.json()["items"][0]
    assert item["accepted"] is False
    assert item["error"]["code"] == "duplicate_resource"
    assert len(backend.submit_calls) == 1  # 严格冲突不提交 aria2

    auto = client.post(
        "/api/v2/tasks",
        json={"tasks": [{"uri": "https://example.com/b.bin", "options": {"out": "busy.bin"}}]},
    )
    auto_item = auto.json()["items"][0]
    assert auto_item["accepted"] is True
    assert auto_item["task"]["name"] == "busy (2).bin"


# --- 回归（D7）：单任务重试携带本次 allow_rename，严格冲突 409 ---
def test_retry_carries_allow_rename_policy_with_strict_409(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    install_backend(client)
    created = client.post(
        "/api/v2/tasks",
        json={"tasks": [{"uri": "https://example.com/retry.bin", "options": {"out": "busy.bin"}}]},
    ).json()["items"][0]
    task_id = created["task"]["id"]
    cancelled = client.post("/api/v2/tasks/cancel", json={"task_ids": [task_id]})
    assert cancelled.json()["items"][0]["accepted"] is True

    async def seed_user_file() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                content = ContentRepository(uow.connection)
                content_id = await content.create_object(
                    kind="file", digest="cd" * 32, size=7, storage_path="objects/retry-keep", now_ms=1
                )
                await content.add_user_file(
                    user_id=int(admin["id"]),
                    content_id=content_id,
                    display_name="busy.bin",
                    now_ms=1,
                )
        finally:
            await database.close()

    asyncio.run(seed_user_file())

    strict = client.post(f"/api/v2/tasks/{task_id}/retry", json={"allow_rename": False})
    assert strict.status_code == 409
    assert strict.json()["error"]["code"] == "duplicate_resource"

    auto = client.post(f"/api/v2/tasks/{task_id}/retry")
    assert auto.status_code == 200
    assert auto.json()["task"]["name"] == "busy (2).bin"


# --- 回归（D7）：Torrent 顶层 allow_rename 严格冲突 409 且不提交 aria2 ---
def test_torrent_strict_conflict_returns_409_without_submission(client: TestClient) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    occupied = client.post(
        "/api/v2/tasks",
        json={"tasks": [{"uri": "https://example.com/x.bin", "options": {"out": "busy.bin"}}]},
    )
    assert occupied.status_code == 200

    strict = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("busy.bin", 3)], name="busy.bin"), "allow_rename": False},
    )
    assert strict.status_code == 409
    assert strict.json()["error"]["code"] == "duplicate_resource"
    assert len(backend.submit_calls) == 1  # 只有占用名的 HTTP 任务提交过，种子未提交

    auto = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("busy.bin", 3)], name="busy.bin"), "allow_rename": True},
    )
    assert auto.status_code == 200
    assert auto.json()["task"]["name"] == "busy (2).bin"


def test_full_quota_user_is_blocked_by_known_size_and_keeps_read_access(
    app: FastAPI,
) -> None:
    """AC7：用量已达上限的用户无法新建任务，已存在文件仍可浏览。

    已知大小的任务（种子）在建任务时按声明大小预留 → 立刻被 quota_exceeded 拒绝；
    未知大小的任务（HTTP URI）可以入队，但在观测到大小后由准入规则判失败，
    不会真的占用超出配额的磁盘。
    """
    from sqlalchemy import update

    from aria2deck.infrastructure.sqlite.schema import quota_accounts

    async def exercise() -> None:
        async with app.router.lifespan_context(app):
            backend = FakeSubmissionBackend()
            app.state.download_commands.backend = backend
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                created = await client.post(
                    "/api/v2/users",
                    json={
                        "username": "admin",
                        "password": "ab" * 32,
                        "is_admin": True,
                        "quota_bytes": 10,
                    },
                )
                user_id = int(created.json()["id"])
                await client.post(
                    "/api/v2/auth/login", json={"username": "admin", "password": "ab" * 32}
                )
                async with app.state.download_commands.uow_factory() as uow:
                    await uow.connection.execute(
                        update(quota_accounts)
                        .where(quota_accounts.c.user_id == user_id)
                        .values(used_bytes=10)
                    )
                # 已知大小：创建阶段即被拒
                torrent = await client.post(
                    "/api/v2/tasks/torrent",
                    json={"torrent": make_torrent([("a.iso", 3)], name="a")},
                )
                assert torrent.status_code == 409
                assert torrent.json()["error"]["code"] == "quota_exceeded"
                assert torrent.json()["error"]["message"] == "用户配额不足"

                # 已存在文件与统计仍可读取（读路径不受配额影响）
                assert (await client.get("/api/v2/files")).status_code == 200
                stats = await client.get("/api/v2/tasks/stats")
                assert stats.status_code == 200
                assert stats.json()["quota"]["available_bytes"] == 0

    asyncio.run(exercise())


def test_torrent_with_idna_label_too_long_tracker_is_accepted_unchanged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交链不解析 tracker：含超长 IDNA 标签 tracker 的种子 POST /tasks/torrent 返回 200，提交字节与上传字节一致。"""
    create_admin(client)
    login(client)
    # 保留真实 Aria2SubmissionClient：它是唯一会组装 aria2.addTorrent 参数的提交后端。
    backend = client.app.state.download_commands.backend
    calls: list[dict[str, object]] = []

    async def fake_call(
        settings: object, method: str, params: list[object], *, authenticate: bool = True
    ) -> object:
        calls.append({"method": method, "params": params})
        if method == "aria2.tellStatus":
            return {"gid": params[0], "status": "active"}
        return [[item["params"][-1]["gid"]] for item in params[0]]

    monkeypatch.setattr(backend, "_call", fake_call)

    def fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("提交链不应解析 tracker 或其他端点")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    long_label = "a" * 64
    good = "udp://tracker.example:6969/announce"
    bad = f"udp://{long_label}.com:80/announce"
    payload = base64.b64encode(
        bencode(
            {
                "announce": bad,
                "announce-list": [[good, bad]],
                "info": {"name": "idna.bin", "length": 3},
            }
        )
    ).decode()

    response = client.post("/api/v2/tasks/torrent", json={"torrent": payload})

    assert response.status_code == 200
    assert response.json()["accepted"] is True
    # 端点原样交付：超长标签的 announce 与 announce-list 条目都保留，不做任何剔除。
    submitted = base64.b64decode(calls[0]["params"][0][0]["params"][0])
    assert calls[0]["params"][0][0]["params"][0] == payload
    root = _Parser(submitted).parse()
    assert root[b"announce"] == bad.encode()
    assert root[b"announce-list"] == [[good.encode(), bad.encode()]]
    assert long_label.encode() in submitted


# --- A3：添加前 GET 预检的风控拒绝走逐项业务失败契约 ---


def test_preflight_user_uses_current_rest_principal(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_admin(client)
    login(client)
    install_backend(client)
    user_id = int(client.get("/api/v2/auth/me").json()["id"])
    preflight = client.app.state.download_commands.preflight
    recording = AsyncMock(wraps=preflight.payload)
    monkeypatch.setattr(preflight, "payload", recording)

    response = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": "https://example.com/rest-preflight-user.bin"}]}
    )

    assert response.status_code == 200, response.text
    assert [call.kwargs["user_id"] for call in recording.await_args_list] == [user_id]


@pytest.mark.parametrize(
    ("uri", "code", "message"),
    [
        (
            "http://127.0.0.1/private",
            "permission_denied",
            "被风控拒绝添加的任务：目标地址不是公网地址（主地址）",
        ),
        (
            "https://example.com/toolarge.bin",
            "task_too_large",
            "被风控拒绝添加的任务：下载超过系统单任务大小上限（主地址）",
        ),
    ],
)
def test_preflight_rejection_is_per_item_failure_without_history(
    client: TestClient, settings: Settings, uri: str, code: str, message: str
) -> None:
    """预检拒绝：HTTP 200、逐项 accepted=false、无任务、无 aria2 提交、无来源/尝试/订阅行。"""
    from sqlalchemy import func, select

    from aria2deck.infrastructure.sqlite.schema import (
        download_attempts,
        download_sources,
        task_subscriptions,
    )

    create_admin(client)
    login(client)
    backend = install_backend(client)
    preflight = client.app.state.download_commands.preflight.client
    assert isinstance(preflight, FakePreflightClient)
    preflight.errors = {
        uri: DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址")
        if code == "permission_denied"
        else DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限")
    }

    response = client.post("/api/v2/tasks", json={"tasks": [{"uri": uri}]})

    assert response.status_code == 200
    body = response.json()
    assert (body["accepted_count"], body["rejected_count"]) == (0, 1)
    item = body["items"][0]
    assert item["accepted"] is False
    assert item["task"] is None
    assert item["error"]["code"] == code
    assert item["error"]["message"] == message
    assert backend.submit_calls == []

    async def counts() -> tuple[int, int, int]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as connection:
                return (
                    int((await connection.execute(select(func.count()).select_from(download_sources))).scalar()),
                    int((await connection.execute(select(func.count()).select_from(download_attempts))).scalar()),
                    int((await connection.execute(select(func.count()).select_from(task_subscriptions))).scalar()),
                )
        finally:
            await database.close()

    assert client.portal.call(counts) == (0, 0, 0)


# --- A4：预览规模在构造响应前受条目上限约束 ---


@pytest.mark.parametrize("offset", [0, 1])
def test_preview_file_limit(client: TestClient, offset: int) -> None:
    """条目数恰好上限返回完整列表；上限加一在构造响应前拒绝为 422，文案含实际限制。"""
    from aria2deck.domain.torrents import MAX_TORRENT_FILES

    create_admin(client)
    login(client)
    entries = MAX_TORRENT_FILES + offset
    payload = make_torrent([(f"f{index}.bin", 1) for index in range(entries)])

    response = client.post("/api/v2/tasks/torrent/preview", json={"torrent": payload})

    if offset == 0:
        assert response.status_code == 200
        body = response.json()
        assert len(body["files"]) == MAX_TORRENT_FILES
        assert body["default_selection"] == list(range(1, MAX_TORRENT_FILES + 1))
        assert body["total_size"] == MAX_TORRENT_FILES
        return
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert response.json()["error"]["message"] == f"种子文件条目超过上限（最多 {MAX_TORRENT_FILES} 个）"
