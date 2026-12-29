from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from aria2deck.domain.packs import PackSourceSnapshot
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import (
    OTHER_PASSWORD,
    THIRD_PASSWORD,
    create_admin,
    create_user,
    login,
    portal_client,
)
from tests.api.test_space_consistency import FixedMachineSpace


def _digest(index: int) -> str:
    return f"{index:064x}"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def setup_users(client: TestClient) -> tuple[int, int]:
    admin = create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    return int(admin["id"]), int(user["id"])


def remove_reference(settings: Settings, *, user_id: int, file_id: int) -> None:
    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await ContentRepository(uow.connection).remove_user_file(
                    user_id=user_id, file_id=file_id
                )
                from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

                await QuotaRepository(uow.connection).rebuild(user_id)
        finally:
            await database.close()

    asyncio.run(write())


def seed_file(
    settings: Settings,
    *,
    user_id: int,
    index: int,
    name: str | None = None,
    payload: bytes | None = None,
    recorded_size: int = 10,
    created_at_ms: int | None = None,
) -> tuple[int, int]:
    size = len(payload) if payload is not None else recorded_size
    if payload is not None:
        target = settings.download_directory / "objects" / f"file-{index}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    async def write() -> tuple[int, int]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = ContentRepository(uow.connection)
                content_id = await repository.create_object(
                    kind="file",
                    digest=_digest(index),
                    size=size,
                    storage_path=f"objects/file-{index}",
                    now_ms=_now_ms(),
                )
                file_id = await repository.add_user_file(
                    user_id=user_id,
                    content_id=content_id,
                    display_name=name or f"file-{index}",
                    now_ms=created_at_ms if created_at_ms is not None else _now_ms(),
                )
                from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

                await QuotaRepository(uow.connection).rebuild(user_id)
                return content_id, file_id
        finally:
            await database.close()

    return asyncio.run(write())


def seed_directory(
    settings: Settings,
    *,
    user_id: int,
    index: int,
    entries: list[tuple[str, str, str, int]],
    payload_path: str | None = None,
    payload: bytes | None = None,
) -> tuple[int, int]:
    if payload_path is not None and payload is not None:
        target = settings.download_directory.joinpath(*payload_path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    async def write() -> tuple[int, int]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = ContentRepository(uow.connection)
                content_id = await repository.create_object(
                    kind="directory",
                    digest=_digest(index),
                    size=sum(size for *_, size in entries),
                    storage_path=f"objects/directory-{index}",
                    now_ms=_now_ms(),
                )
                for parent, name, kind, size in entries:
                    await repository.add_entry(
                        content_id=content_id,
                        parent_path=parent,
                        name=name,
                        entry_kind=kind,
                        size=size,
                        now_ms=_now_ms(),
                    )
                file_id = await repository.add_user_file(
                    user_id=user_id,
                    content_id=content_id,
                    display_name=f"dir-{index}",
                    now_ms=_now_ms(),
                )
                from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository

                await QuotaRepository(uow.connection).rebuild(user_id)
                return content_id, file_id
        finally:
            await database.close()

    return asyncio.run(write())


def seed_pack_source(settings: Settings, *, user_id: int, file_id: int, content_id: int) -> None:
    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                pack_id = await PackRepository(uow.connection).create_job(
                    owner_id=user_id,
                    output_name="a.zip",
                    pack_format="zip",
                    source_size=10,
                    reserved_bytes=0,
                    physical_reserved_bytes=0,
                    delete_source=True,
                    now_ms=_now_ms(),
                )
                await PackRepository(uow.connection).add_source(
                    pack_id,
                    PackSourceSnapshot(file_id, content_id, "file:" + _digest(1), "a", 1, 10),
                )
        finally:
            await database.close()

    asyncio.run(write())


def read_row(settings: Settings, query: str, params: dict[str, object]) -> object:
    async def read() -> object:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as connection:
                result = await connection.execute(text(query), params)
                return result.first()
        finally:
            await database.close()

    return asyncio.run(read())


def test_root_files_list_contract(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    admin_id, user_id = setup_users(client)
    seed_file(settings, user_id=user_id, index=1, name="Report.pdf", payload=b"0123456789")
    seed_file(settings, user_id=user_id, index=2, name="archive.zip")
    seed_file(settings, user_id=admin_id, index=3, name="admin-only.bin")

    response = client.get("/api/v2/files?page=1&page_size=2")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["page"] == 1
    assert body["page_size"] == 2
    assert [item["display_name"] for item in body["items"]] == ["Report.pdf", "archive.zip"]
    assert body["items"][0]["kind"] == "file"
    assert body["items"][0]["size"] == 10
    assert body["space"]["used_bytes"] == 20
    # S1：space 块与 /tasks/stats 的 disk 块共用同一可见空间口径。
    # 两次请求比较必须基于固定机器余量：真实磁盘在请求间漂移会让相等断言偶发失败。
    client.app.state.download_queries.machine_space = FixedMachineSpace(50 * 1024**3)
    body = client.get("/api/v2/files?page=1&page_size=2").json()
    disk = client.get("/api/v2/tasks/stats").json()["disk"]
    assert body["space"]["quota_bytes"] == disk["total_bytes"]
    assert body["space"]["available_bytes"] == disk["available_bytes"]
    assert body["space"]["limited"] == disk["limited"]

    beyond = client.get("/api/v2/files?page=9&page_size=2")
    assert beyond.status_code == 200
    assert beyond.json()["items"] == []
    assert beyond.json()["total"] == 2

    # 分页参数上下界：与 /storage/files（le=100）、/files/{id}/entries（le=200）同一约定。
    for params in (
        {"page_size": 101},
        {"page_size": 0},
        {"page": 0},
    ):
        invalid = client.get("/api/v2/files", params=params)
        assert invalid.status_code == 422, params
        assert invalid.json()["error"]["code"] == "invalid_input", params

    anonymous = portal_client(client).get("/api/v2/files")
    assert anonymous.status_code == 401


def test_root_files_sort_filter_and_locate_use_the_same_owned_collection(
    client: TestClient, settings: Settings,
) -> None:
    admin, user = setup_users(client)
    now = _now_ms()
    threshold = 10 * 1024**2
    _, alpha = seed_file(
        settings, user_id=user, index=1, name="alpha.ZIP",
        recorded_size=threshold, created_at_ms=now - 10,
    )
    _, beta = seed_file(
        settings, user_id=user, index=2, name="Beta.tar.ZST",
        recorded_size=2 * threshold, created_at_ms=now - 30,
    )
    _, gamma = seed_file(
        settings, user_id=user, index=3, name="Gamma.zip",
        recorded_size=threshold, created_at_ms=now - 10,
    )
    _, lower = seed_file(
        settings, user_id=user, index=4, name=".gitignore", created_at_ms=now,
    )
    _, directory = seed_directory(settings, user_id=user, index=5, entries=[])
    _, private = seed_file(settings, user_id=admin, index=6, name="admin-only.secret")

    for field, ascending, descending in (
        ("name", [lower, alpha, beta, gamma], [gamma, beta, alpha, lower]),
        ("type", [lower, beta, alpha, gamma], [gamma, alpha, beta, lower]),
        ("size", [lower, alpha, gamma, beta], [beta, alpha, gamma, lower]),
        ("created_at", [beta, alpha, gamma, lower], [lower, alpha, gamma, beta]),
    ):
        for order, ids in (("asc", ascending), ("desc", descending)):
            observed = []
            for page in (1, 2, 3):
                response = client.get("/api/v2/files", params={
                    "sort": field, "order": order, "page_size": 2, "page": page,
                })
                assert response.status_code == 200
                payload = response.json()
                assert payload["total"] == 5
                assert payload["type_options"] == ["文件夹", "-", "tar.zst", "zip"]
                observed.extend(item["id"] for item in payload["items"])
            assert observed == [directory, *ids]

    filters = {"type_eq": "zip", "size_gte": threshold, "size_lt": threshold + 1}
    filtered = client.get("/api/v2/files", params={**filters, "page_size": 1}).json()
    assert filtered["total"] == 2
    assert [(item["id"], item["file_type"]) for item in filtered["items"]] == [(gamma, "zip")]
    located = client.get("/api/v2/files", params={
        **filters, "sort": "name", "page_size": 1, "locate_id": gamma,
    }).json()
    assert located["page"] == 2
    assert [item["id"] for item in located["items"]] == [gamma]
    assert located["type_options"] == filtered["type_options"]
    rejected = []
    for file_id in (beta, private, 99_999):
        response = client.get("/api/v2/files", params={**filters, "locate_id": file_id})
        assert response.status_code == 404
        rejected.append(response.json())
    assert rejected[0] == rejected[1] == rejected[2]

    excluded = client.get("/api/v2/files", params=[
        ("type_ne", "zip"), ("type_ne", "-"), ("size_lt", str(3 * threshold)),
    ]).json()
    assert [item["id"] for item in excluded["items"]] == [beta]
    empty = client.get("/api/v2/files", params={"type_eq": "文件夹", "size_gte": 0}).json()
    assert empty["items"] == [] and empty["total"] == 0
    huge = client.get("/api/v2/files", params={"page": 2**70}).json()
    assert huge["items"] == [] and huge["total"] == 5


@pytest.mark.parametrize("params", [
    {"sort": "storage_path"}, {"order": "random"}, {"type_eq": ""},
    {"type_ne": ""}, {"type_ne": "x" * 401}, {"size_gte": -1},
    {"size_lt": 2**63}, {"locate_id": 0}, {"locate_id": 2**63},
    {"locate_history_id": 0}, {"locate_history_id": 2**63},
    {"locate_history_id": 1},
    {"locate_history_id": 1, "locate_id": 1, "search": "x"},
    {"locate_history_id": 1, "locate_id": 1, "scope": 1},
])
def test_root_files_rejects_invalid_read_parameters(
    client: TestClient, params: dict[str, str | int],
) -> None:
    setup_users(client)
    response = client.get("/api/v2/files", params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


def test_search_contract_scope_and_rate_limit(
    client: TestClient, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    seed_file(settings, user_id=user_id, index=1, name="Report.pdf")
    _, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[("", "docs", "directory", 0), ("docs", "REPORT-q1.txt", "file", 2)],
    )
    _, plain_file = seed_file(settings, user_id=user_id, index=3, name="notes.txt")

    response = client.get("/api/v2/files", params={"search": "report"})
    assert response.status_code == 200
    body = response.json()
    assert body["truncated"] is False
    assert [(hit["display_name"], hit["path"]) for hit in body["hits"]] == [
        ("Report.pdf", ""),
        ("dir-2", "docs/REPORT-q1.txt"),
    ]

    scoped = client.get("/api/v2/files", params={"search": "report", "scope": dir_file})
    assert scoped.status_code == 200
    assert [hit["path"] for hit in scoped.json()["hits"]] == ["docs/REPORT-q1.txt"]

    blank = client.get("/api/v2/files", params={"search": "   "})
    assert blank.status_code == 422
    assert blank.json()["error"]["code"] == "invalid_input"

    missing_scope = client.get("/api/v2/files", params={"search": "x", "scope": 999})
    assert missing_scope.status_code == 422
    non_directory_scope = client.get(
        "/api/v2/files", params={"search": "x", "scope": plain_file}
    )
    assert non_directory_scope.status_code == 422

    login(client)  # 限流阈值调整需要管理员。
    patched = client.patch("/api/v2/settings", json={"file_search_rate_limit": 1})
    assert patched.status_code == 200
    searcher = create_user(client, "searcher", password=THIRD_PASSWORD)
    login(client, "searcher", THIRD_PASSWORD)  # 新用户使用干净的搜索限流桶。
    assert int(searcher["id"]) > 0
    first = client.get("/api/v2/files", params={"search": "report"})
    assert first.status_code == 200
    second = client.get("/api/v2/files", params={"search": "report"})
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in second.headers


def test_directory_entries_contract(client: TestClient, settings: Settings) -> None:
    _, user_id = setup_users(client)
    _, file_entry = seed_file(settings, user_id=user_id, index=1)
    _, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[
            ("", "z-dir", "directory", 0),
            ("", "a-file.bin", "file", 3),
            ("z-dir", "deep.bin", "file", 4),
        ],
    )

    response = client.get(f"/api/v2/files/{dir_file}/entries", params={"path": "", "page_size": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [item["name"] for item in body["items"]] == ["z-dir"]
    assert body["items"][0]["kind"] == "directory"

    nested = client.get(f"/api/v2/files/{dir_file}/entries", params={"path": "z-dir"})
    assert nested.status_code == 200
    nested_body = nested.json()
    assert nested_body["total"] == 1
    assert nested_body["items"][0]["path"] == "z-dir/deep.bin"

    beyond = client.get(f"/api/v2/files/{dir_file}/entries", params={"path": "", "page": 9})
    assert beyond.status_code == 200
    assert beyond.json()["items"] == []
    assert beyond.json()["total"] == 2

    # page 算出的 offset 超出 SQLite int64：返回空页，不能 500。
    huge = client.get(f"/api/v2/files/{dir_file}/entries", params={"page": 10**30})
    assert huge.status_code == 200
    assert huge.json()["items"] == []
    assert huge.json()["total"] == 2
    assert huge.json()["page"] == 10**30

    oversized = client.get(f"/api/v2/files/{dir_file}/entries", params={"page_size": 201})
    assert oversized.status_code == 422
    # 非目录属于输入语义错误：全局映射 INVALID_INPUT -> 422（矩阵 §3.1）。
    assert client.get(f"/api/v2/files/{file_entry}/entries").status_code == 422
    assert client.get("/api/v2/files/999/entries").status_code == 404
    assert (
        client.get(f"/api/v2/files/{dir_file}/entries", params={"path": "a-file.bin"}).status_code
        == 404
    )
    assert (
        client.get(f"/api/v2/files/{dir_file}/entries", params={"path": "../escape"}).status_code
        == 422
    )


def set_entry_modified_at(
    settings: Settings,
    *,
    content_id: int,
    name: str,
    modified_at_ms: int | None,
) -> None:
    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    text(
                        "UPDATE content_entries SET modified_at_ms = :ms "
                        "WHERE content_id = :cid AND parent_path = '' AND name = :name"
                    ),
                    {"ms": modified_at_ms, "cid": content_id, "name": name},
                )
        finally:
            await database.close()

    asyncio.run(write())


def test_directory_entries_sort_globally_before_paging(
    client: TestClient, settings: Settings
) -> None:
    """F4：排序发生在分页前。201 个文件按大小降序，名称顺序第 2 页的全局最大文件进入第 1 页首位。"""
    _, user_id = setup_users(client)
    content_id, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[("", f"f{index:03d}.bin", "file", index) for index in range(201)],
    )
    assert content_id > 0

    first = client.get(
        f"/api/v2/files/{dir_file}/entries",
        params={"path": "", "page": 1, "page_size": 200, "sort": "size", "order": "desc"},
    )
    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 201
    assert body["items"][0]["name"] == "f200.bin", "全局最大文件必须进入第 1 页首位"

    second = client.get(
        f"/api/v2/files/{dir_file}/entries",
        params={"path": "", "page": 2, "page_size": 200, "sort": "size", "order": "desc"},
    )
    assert second.status_code == 200
    names = [item["name"] for item in body["items"]] + [
        item["name"] for item in second.json()["items"]
    ]
    assert len(names) == len(set(names)) == 201, "跨页无重复、无遗漏"


def test_directory_entries_modified_at_sort_uses_real_time_and_nulls_last(
    client: TestClient, settings: Settings
) -> None:
    """F4：时间排序用真实 modified_at_ms（名称序与时间序相反），NULL 在两种方向都固定最后。"""
    _, user_id = setup_users(client)
    content_id, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[
            ("", "a.bin", "file", 3),
            ("", "b.bin", "file", 1),
            ("", "c.bin", "file", 2),
            ("", "子目录", "directory", 0),
        ],
    )
    # b 最早、c 居中、a 无时间：目录仍优先，NULL 的 a 在升降序中都位于有时间条目之后。
    set_entry_modified_at(settings, content_id=content_id, name="b.bin", modified_at_ms=100)
    set_entry_modified_at(settings, content_id=content_id, name="c.bin", modified_at_ms=200)
    set_entry_modified_at(settings, content_id=content_id, name="a.bin", modified_at_ms=None)

    newest = client.get(
        f"/api/v2/files/{dir_file}/entries",
        params={"sort": "modified_at_ms", "order": "desc"},
    )
    oldest = client.get(
        f"/api/v2/files/{dir_file}/entries",
        params={"sort": "modified_at_ms", "order": "asc"},
    )
    assert newest.status_code == oldest.status_code == 200
    assert [item["name"] for item in newest.json()["items"]] == ["子目录", "c.bin", "b.bin", "a.bin"]
    assert [item["name"] for item in oldest.json()["items"]] == ["子目录", "b.bin", "c.bin", "a.bin"]


def test_directory_entries_default_order_matches_legacy_name_sort(
    client: TestClient, settings: Settings
) -> None:
    """F4：不传排序参数保持旧顺序（目录优先、名称升序），与显式 name/asc 一致。"""
    _, user_id = setup_users(client)
    _, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[
            ("", "b-bin", "directory", 0),
            ("", "c.bin", "file", 2),
            ("", "a-bin", "directory", 0),
            ("", "b.bin", "file", 3),
        ],
    )

    legacy = client.get(f"/api/v2/files/{dir_file}/entries", params={"path": ""})
    explicit = client.get(
        f"/api/v2/files/{dir_file}/entries", params={"path": "", "sort": "name", "order": "asc"}
    )
    reversed_page = client.get(
        f"/api/v2/files/{dir_file}/entries", params={"path": "", "sort": "name", "order": "desc"}
    )
    assert legacy.status_code == explicit.status_code == reversed_page.status_code == 200
    expected = ["a-bin", "b-bin", "b.bin", "c.bin"]
    assert [item["name"] for item in legacy.json()["items"]] == expected
    assert [item["name"] for item in explicit.json()["items"]] == expected
    assert [item["name"] for item in reversed_page.json()["items"]] == [
        "b-bin",
        "a-bin",
        "c.bin",
        "b.bin",
    ]


@pytest.mark.parametrize(
    "params,field",
    [
        ({"sort": "created_at"}, "sort"),
        ({"sort": "type"}, "sort"),
        ({"sort": "storage_path"}, "sort"),
        ({"order": "random"}, "order"),
        ({"sort": "size", "order": "sideways"}, "order"),
    ],
)
def test_directory_entries_reject_invalid_sort_params(
    client: TestClient, settings: Settings, params: dict[str, str], field: str
) -> None:
    """F4：排序字段与方向只接受白名单，非法值返回中文参数错误。"""
    _, user_id = setup_users(client)
    _, dir_file = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[("", "a.bin", "file", 3)],
    )

    response = client.get(f"/api/v2/files/{dir_file}/entries", params=params)
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "invalid_input"
    assert body["error"]["message"].startswith(f"{field} 取值或类型无效")


def test_rename_contract(client: TestClient, settings: Settings) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, name="one.bin")
    _, other_file = seed_file(settings, user_id=user_id, index=2, name="two.bin")

    response = client.patch(f"/api/v2/files/{file_id}", json={"name": "renamed.bin"})
    assert response.status_code == 200
    assert response.json()["display_name"] == "renamed.bin"

    conflict = client.patch(f"/api/v2/files/{file_id}", json={"name": "two.bin"})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "duplicate_resource"

    invalid = client.patch(f"/api/v2/files/{file_id}", json={"name": "a/b"})
    assert invalid.status_code == 422
    too_long = client.patch(f"/api/v2/files/{file_id}", json={"name": "a" * 201})
    assert too_long.status_code == 422
    assert client.patch("/api/v2/files/999", json={"name": "x"}).status_code == 404
    assert other_file > 0


def test_storage_admin_endpoints(client: TestClient, app: FastAPI, settings: Settings) -> None:
    admin_id, user_id = setup_users(client)
    referenced, _ = seed_file(settings, user_id=user_id, index=1)  # 无物理文件：on_disk False。
    orphan, orphan_file = seed_file(settings, user_id=admin_id, index=2, payload=b"orphan")
    remove_reference(settings, user_id=admin_id, file_id=orphan_file)  # 直接制造活跃孤儿，绕开删除 worker。

    login(client)
    listing = client.get("/api/v2/storage/files", params={"page": 1, "page_size": 10})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 2
    by_id = {item["content_id"]: item for item in body["items"]}
    assert by_id[referenced]["reference_count"] == 1
    assert by_id[referenced]["on_disk"] is False
    assert by_id[orphan]["reference_count"] == 0
    assert by_id[orphan]["on_disk"] is True
    oversized_page = client.get("/api/v2/storage/files", params={"page_size": 101})
    assert oversized_page.status_code == 422

    huge = client.get("/api/v2/storage/files", params={"page": 10**30})
    assert huge.status_code == 200
    assert huge.json()["items"] == []
    assert huge.json()["total"] == 2
    assert huge.json()["page"] == 10**30

    orphans = client.get(
        "/api/v2/storage/files", params={"orphans_only": True, "search": "2"}
    )
    assert orphans.status_code == 200
    assert [item["content_id"] for item in orphans.json()["items"]] == [orphan]

    users = client.get(f"/api/v2/storage/files/{referenced}/users")
    assert users.status_code == 200
    assert [row["username"] for row in users.json()["items"]] == ["user"]
    empty = client.get(f"/api/v2/storage/files/{orphan}/users")
    assert empty.status_code == 200
    assert empty.json()["items"] == []
    assert client.get("/api/v2/storage/files/999/users").status_code == 404

    accepted = client.post(
        "/api/v2/storage/files/delete",
        json={"content_ids": [orphan, referenced, 999, orphan]},
    )
    assert accepted.status_code == 202
    result = accepted.json()
    assert result["accepted_count"] == 1
    assert result["rejected_count"] == 2  # 重复 ID 已去重。
    assert [(item["content_id"], item["accepted"]) for item in result["results"]] == [
        (orphan, True),
        (referenced, False),
        (999, False),
    ]
    assert result["results"][1]["error"]["code"] == "content_busy"
    assert result["results"][2]["error"]["code"] == "not_found"

    for empty_ids, expected in (([], 422), ([1] * 1001, 422)):
        response = client.post("/api/v2/storage/files/delete", json={"content_ids": empty_ids})
        assert response.status_code == expected

    login(client, "user", OTHER_PASSWORD)
    assert client.get("/api/v2/storage/files").status_code == 403
    assert portal_client(client).get("/api/v2/storage/files").status_code == 401


def test_openapi_contains_library_paths_and_no_legacy_alias(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    for expected in (
        "/api/v2/files",
        "/api/v2/files/{file_id}",
        "/api/v2/files/{file_id}/entries",
        "/api/v2/files/download-links",
        "/api/v2/dl/{token}/{filename}",
        "/api/v2/storage/files",
        "/api/v2/storage/files/delete",
        "/api/v2/storage/files/{content_id}/users",
    ):
        assert expected in paths, expected
    assert not any(path.startswith("/api/files") for path in paths)


def test_storage_listing_exposes_created_at_and_file_names(client: TestClient, settings) -> None:
    admin = create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    shared_content, _ = seed_file(settings, user_id=int(user["id"]), index=10, name="shared.bin")
    own_content, _ = seed_file(settings, user_id=int(admin["id"]), index=11, name="admin.bin")

    login(client)
    listing = client.get("/api/v2/storage/files", params={"page": 1, "page_size": 10})
    assert listing.status_code == 200
    by_id = {item["content_id"]: item for item in listing.json()["items"]}
    assert by_id[shared_content]["file_names"] == ["shared.bin"]
    assert by_id[own_content]["file_names"] == ["admin.bin"]
    assert by_id[shared_content]["created_at_ms"] > 0


def test_batch_delete_files_accepts_per_item_results(
    client: TestClient, settings: Settings
) -> None:
    """A1：批量删除与单条删除同一引用语义，逐项受理，失败不阻断其余。"""
    _, user_id = setup_users(client)
    _, first = seed_file(settings, user_id=user_id, index=21, payload=b"a")
    _, second = seed_file(settings, user_id=user_id, index=22, payload=b"b")

    response = client.request(
        "DELETE", "/api/v2/files", json={"file_ids": [first, 999999, second, first]}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["accepted_count"] == 2
    assert body["rejected_count"] == 1
    by_id = {item["file_id"]: item for item in body["results"]}
    assert by_id[first]["accepted"] is True
    assert by_id[second]["accepted"] is True
    assert by_id[999999]["accepted"] is False
    assert by_id[999999]["error"]["code"] == "not_found"
    # 删除后列表不再包含已删条目。
    listing = client.get("/api/v2/files")
    remaining = {item["id"] for item in listing.json()["items"]}
    assert first not in remaining and second not in remaining


def test_batch_delete_files_validates_size_boundaries(client: TestClient) -> None:
    setup_users(client)

    def _delete(payload: dict) -> object:
        return client.request("DELETE", "/api/v2/files", json=payload)

    assert _delete({"file_ids": []}).status_code == 422
    assert _delete({"file_ids": list(range(1, 1002))}).status_code == 422


def test_storage_reclaim_previews_and_rechecks_selected_objects(client, settings, monkeypatch) -> None:
    from aria2deck.infrastructure.content_store import DownloadContentStore
    from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
    from aria2deck.infrastructure.sqlite.schema import content_objects

    admin, user = setup_users(client)
    root = settings.download_directory / "objects"
    root.mkdir(parents=True, exist_ok=True)
    ids = {}
    for index, (name, size) in enumerate([
        ("free", 2 << 30), ("referenced", 3 << 30), ("missing_on_disk", 1 << 30),
        ("deleting", 90), ("pack", 91), ("download", 92), ("unknown", 93), ("changed", 94),
    ], 1):
        content_id, file_id = seed_file(settings, user_id=user, index=index, recorded_size=size)
        ids[name] = content_id
        if name != "missing_on_disk":
            (root / f"file-{index}").touch()
        if name == "pack":
            seed_pack_source(settings, user_id=user, file_id=file_id, content_id=content_id)
        if name != "referenced":
            remove_reference(settings, user_id=user, file_id=file_id)

    async def add_blockers_and_change(*, during_confirm: bool = False) -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repo = ContentRepository(uow.connection)
                if during_confirm:
                    await repo.add_user_file(user_id=user, content_id=ids["free"], display_name="new", now_ms=2)
                    await uow.connection.execute(
                        content_objects.update().where(content_objects.c.id == ids["changed"])
                        .values(content_key=f"file:{_digest(800)}", created_at_ms=2)
                    )
                    return
                downloads = DownloadRepository(uow.connection)
                source = await downloads.create_source(
                    kind="http", resource_key="http:preview", payload_json="{}", options_json="{}",
                    selected_file_indexes_json=None, display_name="used", display_uri=None, now_ms=1,
                )
                attempt = await downloads.create_attempt(source_id=source, resource_key="http:preview", gid="0123456789abcdef", now_ms=1)
                await downloads.complete_attempt(attempt, content_id=ids["download"], now_ms=2)
                assert await repo.claim_orphan_delete(ids["deleting"], now_ms=1, lease_owner="test", lease_ttl_ms=1)
        finally:
            await database.close()

    asyncio.run(add_blockers_and_change())
    login(client)
    listed = {row["content_id"]: row for row in client.get("/api/v2/storage/files").json()["items"]}
    targets = {name: {key: listed[cid][key] for key in ("content_id", "content_key", "created_at_ms")} for name, cid in ids.items()}
    targets["missing"] = {**targets["free"], "content_id": 999}
    real_disk_check = DownloadContentStore.on_disk

    def disk_check(store, storage_path):
        if storage_path == "objects/file-7":
            raise PermissionError
        return real_disk_check(store, storage_path)

    monkeypatch.setattr(DownloadContentStore, "on_disk", disk_check)
    preview_url = "/api/v2/storage/files/delete/preview"
    delete_url = "/api/v2/storage/files/delete"
    observed = ["free", "referenced", "missing_on_disk", "deleting", "pack", "download", "unknown", "missing"]
    payload = {"targets": [targets[name] for name in observed] + [targets["free"]]}
    initial = read_row(settings, "SELECT * FROM content_objects WHERE id=:id", {"id": ids["free"]})
    for _ in range(2):
        response = client.post(preview_url, json=payload)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "estimated_reclaimable_bytes": 2 << 30,
            "items": [
                {"content_id": targets[name]["content_id"], "status": status, "estimated_bytes": size}
                for name, status, size in zip(observed, [
                    "reclaimable", "referenced", "missing_on_disk", "deleting", "in_use", "in_use", "unknown", "missing"
                ], [2 << 30, 0, 0, 0, 0, 0, 0, 0], strict=True)
            ],
        }
    assert read_row(settings, "SELECT * FROM content_objects WHERE id=:id", {"id": ids["free"]}) == initial
    assert (root / "file-1").is_file()
    invalid = {"targets": [targets["free"], {**targets["free"], "created_at_ms": -1}]}
    for endpoint in (preview_url, delete_url):
        assert client.post(endpoint, json=invalid).status_code == 422
        assert client.post(endpoint, json={"targets": []}).status_code == 422

    asyncio.run(add_blockers_and_change(during_confirm=True))
    zero = {"targets": [targets[name] for name in ("free", "changed", "missing_on_disk")]}
    response = client.post(preview_url, json=zero)
    assert response.json()["estimated_reclaimable_bytes"] == 0
    assert [row["status"] for row in response.json()["items"]] == ["referenced", "changed", "missing_on_disk"]
    confirm = {"targets": [targets[name] for name in ("free", "changed", "missing_on_disk", "pack", "deleting")]}
    response = client.post(delete_url, json=confirm)
    assert response.status_code == 202
    assert [result["error"]["code"] if result["error"] else "accepted" for result in response.json()["results"]] == [
        "content_busy", "invalid_state", "accepted", "content_busy", "content_pending_delete",
    ]
    assert response.json()["results"][3]["error"]["message"] == "内容正在使用"
    assert read_row(settings, "SELECT deletion_state FROM content_objects WHERE id=:id", {"id": ids["changed"]}) == ("active",)
    for endpoint in (preview_url, delete_url):
        assert portal_client(client).post(endpoint, json=zero).status_code == 401
    login(client, "user", OTHER_PASSWORD)
    for endpoint in (preview_url, delete_url):
        assert client.post(endpoint, json=zero).status_code == 403
