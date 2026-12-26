from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aria2deck.bootstrap import create_app
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login
from tests.api.test_files import seed_file


def _wait_pack_status_in_db(
    settings: Settings, pack_id: int, statuses: tuple[str, ...], timeout: float = 30.0
) -> str:
    """后台 pack-dispatcher 每 0.2s 推进一轮：只读库等待真实 worker 收敛。

    不轮询 HTTP 列表：每 20ms 一次请求会撞上 authenticated API 限流（600 次/分钟），
    429 响应体只有 error 字段，盲取 items 会退化成 KeyError，掩盖真实的收敛超时。
    """
    deadline = time.monotonic() + timeout
    last: str | None = None
    with closing(sqlite3.connect(settings.database_path)) as conn:
        while time.monotonic() < deadline:
            row = conn.execute("SELECT status FROM pack_jobs WHERE id = ?", (pack_id,)).fetchone()
            last = None if row is None else str(row[0])
            if last in statuses:
                return last
            time.sleep(0.02)
    raise AssertionError(f"pack {pack_id} 未在 {timeout}s 内进入 {statuses}（当前 {last}）")


def _list_packs(client: TestClient) -> list[dict[str, object]]:
    """列表接口只调用一次，显式校验 HTTP 契约：200 + 含 items 的字典。"""
    response = client.get("/api/v2/packs", params={"limit": 50})
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict) and isinstance(body.get("items"), list)
    return list(body["items"])


def _wait_pack_then_verify_api(
    client: TestClient,
    settings: Settings,
    pack_id: int,
    statuses: tuple[str, ...],
    timeout: float = 30.0,
) -> dict[str, object]:
    """库内状态收敛到目标后，用一次列表请求校验 API 投影。"""
    status = _wait_pack_status_in_db(settings, pack_id, statuses, timeout)
    view = next((item for item in _list_packs(client) if item["id"] == pack_id), None)
    assert view is not None, f"pack {pack_id} 不在列表投影中"
    assert view["status"] == status
    return dict(view)


def _wait_sources_cleanup_in_db(settings: Settings, pack_id: int, timeout: float = 15.0) -> None:
    """等后台 source-cleanup worker 清完来源；清记录接口的 409 门只看是否仍有 pending 来源。"""
    deadline = time.monotonic() + timeout
    with closing(sqlite3.connect(settings.database_path)) as conn:
        while time.monotonic() < deadline:
            row = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pack_sources"
                " WHERE pack_id = ? AND cleanup_status = 'pending')",
                (pack_id,),
            ).fetchone()
            if row is not None and not row[0]:
                return
            time.sleep(0.02)
    raise AssertionError(f"pack {pack_id} 来源清理未在 {timeout}s 内收敛")


def _delay_pack_claim(settings: Settings, pack_id: int, *, delay_ms: int = 5000) -> None:
    """推迟领取：消除「创建→改名」与调度器 1s 轮次之间在全量负载下的竞态窗口。"""
    with sqlite3.connect(settings.database_path) as conn:
        conn.execute(
            "UPDATE pack_jobs SET next_attempt_at_ms = ? WHERE id = ?",
            (int(time.time() * 1000) + delay_ms, pack_id),
        )


def _setup_two_users(client: TestClient) -> tuple[int, int]:
    admin = create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    return int(admin["id"]), int(user["id"])


def test_precompute_contract(client: TestClient, settings) -> None:
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a" * 10)
    second = seed_file(settings, user_id=user_id, index=2, payload=b"b" * 5)

    response = client.post("/api/v2/packs/precompute", json={"items": [first[1], first[1], 999, second[1]]})
    assert response.status_code == 200
    body = response.json()
    # 预算 = 15 来源 + 2*(512+2*6) 元数据 + 65536 冗余。
    assert body["total_size"] == 66_599
    accepted = [item for item in body["items"] if item["accepted"]]
    rejected = {item["user_file_id"]: item for item in body["items"] if not item["accepted"]}
    assert len(accepted) == 2
    assert rejected[999]["error"]["code"] == "not_found"
    assert 0 < body["available_bytes"]

    assert client.post("/api/v2/packs/precompute", json={"items": []}).status_code == 422
    assert client.post("/api/v2/packs/precompute", json={"items": [1] * 1001}).status_code == 422


def test_create_contract_success_and_failures(client: TestClient, settings) -> None:
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a" * 10)
    second = seed_file(settings, user_id=user_id, index=2, payload=b"b" * 5)

    created = client.post(
        "/api/v2/packs",
        json={"items": [first[1], second[1]], "output_name": "bundle.zip", "delete_source": False},
    )
    assert created.status_code == 201
    view = created.json()
    assert view["status"] == "pending"
    assert view["delete_source"] is False
    assert view["output"] is None
    assert view["error_code"] is None and view["error_message"] == ""

    assert client.post("/api/v2/packs", json={"items": [999], "output_name": "x.zip", "delete_source": False}).status_code == 404
    assert client.post("/api/v2/packs", json={"items": [first[1]], "output_name": "a/b", "delete_source": False}).status_code == 422
    assert client.post("/api/v2/packs", json={"items": [first[1]], "output_name": "x" * 201, "delete_source": False}).status_code == 422
    assert client.post("/api/v2/packs", json={"items": [first[1]] * 101, "output_name": "many.zip", "delete_source": False}).status_code == 422
    assert client.post("/api/v2/packs", json={"items": [], "output_name": "none.zip", "delete_source": False}).status_code == 422


@pytest.mark.background_workers
def test_pack_execution_progress_and_output(client: TestClient, app: FastAPI, settings) -> None:
    _, user_id = _setup_two_users(client)
    payload_a, payload_b = b"a" * 10, b"b" * 25
    first = seed_file(settings, user_id=user_id, index=1, payload=payload_a)
    second = seed_file(settings, user_id=user_id, index=2, payload=payload_b)
    pack_id = client.post(
        "/api/v2/packs",
        json={"items": [first[1], second[1]], "output_name": "bundle.zip", "delete_source": False},
    ).json()["id"]

    view = _wait_pack_then_verify_api(client, settings, pack_id, ("done",))
    assert view["output"] is not None
    assert view["step"] is None and view["step_progress"] == 100
    assert view["output"] is not None and view["output"]["display_name"] == "bundle.zip"

    import zipfile

    archives = [
        candidate
        for candidate in (settings.download_directory / "objects").glob("file-*")
        if zipfile.is_zipfile(candidate)
    ]
    assert len(archives) == 1
    with zipfile.ZipFile(archives[0]) as archive:
        assert archive.read("file-1") == payload_a
        assert archive.read("file-2") == payload_b


@pytest.mark.background_workers
def test_pack_failure_progress_and_lifecycle(client: TestClient, app: FastAPI, settings) -> None:
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a" * 10)
    # 确定性失败：领取前改名使快照失配。
    # 持有真实步进锁，覆盖创建到改名的完整窗口；worker 只能在快照变更后领取。
    dispatcher = app.state.pack_dispatcher
    client.portal.call(dispatcher._step_lock.acquire)

    async def release_step_lock() -> None:
        dispatcher._step_lock.release()

    try:
        pack_id = client.post(
            "/api/v2/packs",
            json={"items": [first[1]], "output_name": "renamed.zip", "delete_source": False},
        ).json()["id"]
        client.patch(f"/api/v2/files/{first[1]}", json={"name": "moved.bin"})
    finally:
        client.portal.call(release_step_lock)
    view = _wait_pack_then_verify_api(client, settings, pack_id, ("failed",))
    assert view["error_code"] == "invalid_state"
    # 失败原因必须是中文文案，内部代号只留在 error_code 字段供排障。
    assert view["error_message"] == "打包来源或任务状态已变化"
    assert "invalid_state" not in str(view["error_message"])

    # 取消语义：pending → cancelled；重复取消 409；终态删除成功。
    other = seed_file(settings, user_id=user_id, index=3, payload=b"c" * 4)
    pending = client.post(
        "/api/v2/packs",
        json={"items": [other[1]], "output_name": "cancelme.zip", "delete_source": False},
    ).json()["id"]
    assert client.post(f"/api/v2/packs/{pending}/cancel").status_code == 200
    assert client.post(f"/api/v2/packs/{pending}/cancel").status_code == 409

    # 清记录语义：不删源的完成任务立即可清；删源任务等待来源清理收敛后可清
    # （409 门语义在 tests/application/test_pack_cleanup.py 有确定性证据）。
    third = seed_file(settings, user_id=user_id, index=4, payload=b"d" * 6)
    done = client.post(
        "/api/v2/packs",
        json={"items": [third[1]], "output_name": "cleanup.zip", "delete_source": True},
    ).json()["id"]
    _wait_pack_then_verify_api(client, settings, done, ("done",))
    _wait_sources_cleanup_in_db(settings, done)
    assert client.delete(f"/api/v2/packs/{done}/record").status_code == 200
    assert done not in {item["id"] for item in _list_packs(client)}


def test_create_rate_limit(client: TestClient, settings) -> None:
    _, user_id = _setup_two_users(client)
    login(client)
    client.patch("/api/v2/settings", json={"create_pack_rate_limit": 1})
    login(client, "user", OTHER_PASSWORD)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a")
    assert client.post("/api/v2/packs", json={"items": [first[1]], "output_name": "one.zip", "delete_source": False}).status_code == 201
    limited = client.post("/api/v2/packs", json={"items": [first[1]], "output_name": "two.zip", "delete_source": False})
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_openapi_contains_pack_and_share_paths(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    for expected in (
        "/api/v2/packs/precompute",
        "/api/v2/packs",
        "/api/v2/packs/{pack_id}/cancel",
        "/api/v2/packs/{pack_id}/record",
        "/api/v2/shares",
        "/api/v2/shares/revoke",
        "/api/v2/shares/all",
        "/api/s/{code}/info",
        "/api/s/{code}/verify",
        "/api/s/{code}/entries",
        "/api/s/{code}/download",
    ):
        assert expected in paths, expected
    assert not any(path.startswith("/api/packs") or path.startswith("/api/shares") for path in paths)
    verify_responses = paths["/api/s/{code}/verify"]["post"]["responses"]
    assert "410" in verify_responses and "403" in verify_responses


def test_list_recent_packs_scopes_to_owner_and_orders_newest_first(
    client: TestClient, settings
) -> None:
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a" * 10)
    second = seed_file(settings, user_id=user_id, index=2, payload=b"b" * 5)

    created_a = client.post(
        "/api/v2/packs",
        json={"items": [first[1]], "output_name": "a.zip", "delete_source": False},
    ).json()["id"]
    created_b = client.post(
        "/api/v2/packs",
        json={"items": [second[1]], "output_name": "b.zip", "delete_source": False},
    ).json()["id"]

    listing = client.get("/api/v2/packs")
    assert listing.status_code == 200
    body = listing.json()
    ids = [item["id"] for item in body["items"]]
    assert ids == [created_b, created_a]  # 新任务在前。
    assert body["items"][0]["output_name"] == "b.zip"
    assert {item["id"] for item in body["items"]} <= {created_a, created_b}

    # limit 生效。
    assert [item["id"] for item in client.get("/api/v2/packs", params={"limit": 1}).json()["items"]] == [
        created_b
    ]
    assert client.get("/api/v2/packs", params={"limit": 0}).status_code == 422
    assert client.get("/api/v2/packs", params={"limit": 51}).status_code == 422

    # 管理员视角看不到他人任务。
    login(client)
    assert client.get("/api/v2/packs").json()["items"] == []
    # 未登录不可见。
    client.cookies.clear()
    assert client.get("/api/v2/packs").status_code == 401


@pytest.mark.background_workers
def test_clear_pack_records_endpoint_removes_terminal_and_keeps_outputs(
    client: TestClient, settings
) -> None:
    """A3：DELETE /api/v2/packs/records 清全部终态记录，保留输出文件。"""
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=31, payload=b"a" * 16)
    second = seed_file(settings, user_id=user_id, index=32, payload=b"b" * 8)
    third = seed_file(settings, user_id=user_id, index=33, payload=b"c" * 4)

    done = client.post(
        "/api/v2/packs",
        json={"items": [first[1]], "output_name": "clear-done.zip", "delete_source": False},
    ).json()["id"]
    _wait_pack_then_verify_api(client, settings, done, ("done",))
    # 唤醒后 dispatcher 不再等满节拍，创建响应返回时它就可能已经认领；
    # 用真实步进锁覆盖「创建 → 推迟认领」的整个窗口，让「活动」确定化。
    dispatcher = client.app.state.pack_dispatcher
    client.portal.call(dispatcher._step_lock.acquire)

    async def release_step_lock() -> None:
        dispatcher._step_lock.release()

    try:
        live_id = client.post(
            "/api/v2/packs",
            json={"items": [second[1]], "output_name": "clear-live.zip", "delete_source": False},
        ).json()["id"]
        _delay_pack_claim(settings, live_id)
        # 用不同来源：同来源会被 B8 的活跃复用并回 live_id，取消就分不清两个任务了。
        cancelled_view = client.post(
            "/api/v2/packs",
            json={"items": [third[1]], "output_name": "clear-cancel.zip", "delete_source": False},
        ).json()["id"]
        _delay_pack_claim(settings, cancelled_view)
        client.post(f"/api/v2/packs/{cancelled_view}/cancel")
    finally:
        client.portal.call(release_step_lock)

    response = client.delete("/api/v2/packs/records")

    assert response.status_code == 200
    cleared = response.json()["cleared_count"]
    # done 与 cancelled 都是终态，live 被推迟认领保持活动：确定清 2 条。
    assert cleared == 2
    assert client.get(f"/api/v2/packs/{done}").status_code == 404
    remaining = {item["id"] for item in client.get("/api/v2/packs", params={"limit": 50}).json()["items"]}
    assert done not in remaining
    assert live_id in remaining, "活动任务不得被记录清理移除"
    # 输出文件保留：文件列表里仍有 clear-done.zip。
    names = {item["display_name"] for item in client.get("/api/v2/files").json()["items"]}
    assert "clear-done.zip" in names
    # 重复清理为 0。
    assert client.delete("/api/v2/packs/records").json()["cleared_count"] == 0


@pytest.mark.parametrize(
    "pack_format,output_name,expected",
    [
        ("zip", "", "archive.zip"),
        ("tar.zst", "", "archive.tar.zst"),
        ("tar.zst", "自定义.tar.zst", "自定义.tar.zst"),
    ],
)
def test_output_name_defaults_to_the_pack_format(
    client: TestClient, settings: Settings, pack_format: str, output_name: str, expected: str
) -> None:
    """AC5：空名由后端按当前格式生成；后缀匹配的原样保存。"""
    admin = create_admin(client)
    login(client)
    assert client.patch("/api/v2/settings", json={"pack_format": pack_format}).status_code == 200
    first = seed_file(settings, user_id=int(admin["id"]), index=41)

    response = client.post(
        "/api/v2/packs", json={"items": [first[1]], "output_name": output_name}
    )

    assert response.status_code == 201, response.text
    assert response.json()["output_name"] == expected
    assert response.json()["error_message"] == ""


@pytest.mark.background_workers
def test_admission_wakes_the_dispatcher_within_the_poll_interval(
    settings: Settings,
) -> None:
    """AC9：轮询节拍被拉到 10 秒时，任务仍能在 1 秒内进入终态，证明 wake 生效。"""
    slow = Settings(
        database_path=settings.database_path,
        download_directory=settings.download_directory,
        static_directory=settings.static_directory,
        debug=True,
        background_poll_interval_seconds=10.0,
    )
    app = create_app(settings=slow)
    with TestClient(app) as client:
        admin = create_admin(client)
        login(client)
        first = seed_file(slow, user_id=int(admin["id"]), index=43, payload=b"wake" * 4)

        created = client.post(
            "/api/v2/packs", json={"items": [first[1]], "output_name": "wake.zip"}
        )
        assert created.status_code == 201
        pack_id = int(created.json()["id"])

        started = time.monotonic()
        _wait_pack_status_in_db(slow, pack_id, ("done",), timeout=1.0)
        elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"唤醒未生效：等待 {elapsed:.2f}s"


def test_output_name_suffix_mismatch_is_rejected(
    client: TestClient, settings: Settings
) -> None:
    """AC5：后缀与格式不符返回 422，错误信息带期望后缀。"""
    admin = create_admin(client)
    login(client)
    assert client.patch("/api/v2/settings", json={"pack_format": "tar.zst"}).status_code == 200
    first = seed_file(settings, user_id=int(admin["id"]), index=42)

    rejected = client.post(
        "/api/v2/packs", json={"items": [first[1]], "output_name": "x.zip"}
    )

    assert rejected.status_code == 422
    error = rejected.json()["error"]
    assert error["code"] == "invalid_input"
    assert ".tar.zst" in error["message"]
    assert client.get("/api/v2/packs").json()["items"] == [], "被拒绝的创建不得落任务"


def _reference_existing_content(
    settings: Settings, *, user_id: int, content_id: int, display_name: str
) -> int:
    """让另一个用户以相同的包内路径引用既有内容：签名因此与首个打包一致。"""

    async def write() -> int:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = ContentRepository(uow.connection)
                file_id = await repository.add_user_file(
                    user_id=user_id,
                    content_id=content_id,
                    display_name=display_name,
                    now_ms=1,
                )
                from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

                await QuotaRepository(uow.connection).rebuild(user_id)
                return file_id
        finally:
            await database.close()

    return asyncio.run(write())


def test_create_returns_the_existing_active_job_for_the_same_sources(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """B8：同用户重复提交同签名活动任务返回同一 id，不新建任务。"""
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=61, payload=b"a" * 10)
    dispatcher = app.state.pack_dispatcher
    client.portal.call(dispatcher._step_lock.acquire)

    async def release_step_lock() -> None:
        dispatcher._step_lock.release()

    try:
        created = client.post(
            "/api/v2/packs",
            json={"items": [first[1]], "output_name": "once.zip", "delete_source": False},
        )
        repeated = client.post(
            "/api/v2/packs",
            json={"items": [first[1], first[1]], "output_name": "twice.zip", "delete_source": True},
        )
    finally:
        client.portal.call(release_step_lock)

    assert created.status_code == 201 and repeated.status_code == 201, repeated.text
    assert repeated.json()["id"] == created.json()["id"]
    assert repeated.json()["status"] == "pending"
    assert repeated.json()["output_name"] == "once.zip", "以首次请求为准"
    assert [item["id"] for item in _list_packs(client)] == [created.json()["id"]]


@pytest.mark.background_workers
def test_create_returns_done_when_a_completed_output_is_reused(
    client: TestClient, settings: Settings
) -> None:
    """B8：另一用户对同内容同路径的打包直接挂接已完成产物，响应 status=done 且不重新压缩。"""
    admin, user_id = _setup_two_users(client)
    payload = b"shared payload"
    source = seed_file(settings, user_id=admin, index=62, payload=payload)
    login(client)
    first = client.post(
        "/api/v2/packs",
        json={"items": [source[1]], "output_name": "admin.zip", "delete_source": False},
    )
    assert first.status_code == 201, first.text
    _wait_pack_then_verify_api(client, settings, first.json()["id"], ("done",))
    archives = sorted((settings.download_directory / "objects").glob("file-*"))
    assert len(archives) == 2, "来源 + 一个归档"
    own_file = _reference_existing_content(
        settings, user_id=user_id, content_id=source[0], display_name="file-62"
    )

    login(client, "user", OTHER_PASSWORD)
    reused = client.post(
        "/api/v2/packs",
        json={"items": [own_file], "output_name": "user.zip", "delete_source": False},
    )

    assert reused.status_code == 201, reused.text
    view = reused.json()
    assert view["status"] == "done"
    assert view["step"] is None and view["step_progress"] == 100
    assert view["error_code"] is None and view["error_message"] == ""
    assert view["output"] is not None and view["output"]["display_name"] == "user.zip"
    assert view["output"]["user_file_id"] != source[1], "每个用户独立获得输出引用"
    assert sorted((settings.download_directory / "objects").glob("file-*")) == archives
    listing = client.get("/api/v2/packs").json()["items"]
    assert [item["id"] for item in listing] == [view["id"]]
    names = {item["display_name"] for item in client.get("/api/v2/files").json()["items"]}
    assert names == {"file-62", "user.zip"}


@pytest.mark.background_workers
def test_consecutive_default_pack_creates_increase_output_names(
    client: TestClient, app: FastAPI, settings
) -> None:
    """B4：连续默认打包（不同来源）——第一次 archive.zip，第二次 archive (2).zip，均完成且内容可读。"""
    _, user_id = _setup_two_users(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a" * 10)
    second = seed_file(settings, user_id=user_id, index=2, payload=b"b" * 5)
    pack1 = client.post(
        "/api/v2/packs",
        json={"items": [first[1]], "output_name": "", "delete_source": False},
    ).json()["id"]
    view1 = _wait_pack_then_verify_api(client, settings, pack1, ("done",))
    assert view1["output_name"] == "archive.zip"

    pack2 = client.post(
        "/api/v2/packs",
        json={"items": [second[1]], "output_name": "", "delete_source": False},
    ).json()["id"]
    view2 = _wait_pack_then_verify_api(client, settings, pack2, ("done",))
    assert view2["output_name"] == "archive (2).zip"

    import zipfile

    archives = sorted(
        candidate
        for candidate in (settings.download_directory / "objects").glob("file-*")
        if zipfile.is_zipfile(candidate)
    )
    assert len(archives) == 2
    with zipfile.ZipFile(archives[0]) as archive:
        assert archive.read("file-1") == b"a" * 10
    with zipfile.ZipFile(archives[1]) as archive:
        assert archive.read("file-2") == b"b" * 5
