from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import (
    OTHER_PASSWORD,
    THIRD_PASSWORD,
    create_admin,
    create_user,
    login,
    portal_client,
)
from tests.api.test_files import seed_file
from tests.api.test_public_shares import _seed_directory

SHARE_PASSWORD = "测试口令"  # noqa: S105  # 测试夹具口令，非凭据


def _setup(client: TestClient) -> tuple[int, int]:
    admin = create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    return int(admin["id"]), int(user["id"])


def _user_id_by_name(client: TestClient) -> int:
    return int(client.get("/api/v2/auth/me").json()["id"])


def _create(client: TestClient, file_id: int, **overrides: object) -> object:
    payload: dict[str, object] = {"user_file_id": file_id}
    payload.update(overrides)
    return client.post("/api/v2/shares", json=payload)


def test_share_create_contract(client: TestClient, settings) -> None:
    admin_id, user_id = _setup(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"data")

    created = _create(client, file_id, expires_in_seconds=3600, max_downloads=5, password=SHARE_PASSWORD)
    assert created.status_code == 201
    body = created.json()
    assert body["code"] and body["status"] == "active"
    assert body["has_password"] is True
    assert body["file_name"] == "file-1"
    assert body["download_count"] == 0
    assert "member_count" not in body

    assert _create(client, 999).status_code == 404
    foreign = seed_file(settings, user_id=admin_id, index=2, payload=b"x")
    assert _create(client, foreign[1]).status_code == 404
    assert _create(client, file_id, expires_in_seconds=0).status_code == 422
    assert _create(client, file_id, max_downloads=10001).status_code == 422
    assert _create(client, file_id, password="").status_code == 422


@pytest.mark.parametrize("value", [0, -1, 2**63])
def test_share_identifier_outside_int64_returns_422(client: TestClient, value: int) -> None:
    _setup(client)

    single = client.post("/api/v2/shares", json={"user_file_id": value})
    batch = client.post("/api/v2/shares/revoke", json={"share_ids": [value]})

    assert single.status_code == 422
    assert batch.status_code == 422
    assert single.json()["error"]["code"] == "invalid_input"
    assert batch.json()["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("value", [1, 2**63 - 1])
def test_share_identifier_int64_boundaries_reach_business_validation(
    client: TestClient, value: int
) -> None:
    _setup(client)

    single = client.post("/api/v2/shares", json={"user_file_id": value})
    batch = client.post("/api/v2/shares/revoke", json={"share_ids": [value]})

    assert single.status_code == 404
    assert batch.status_code == 200
    assert batch.json()["results"][0]["error"]["code"] == "not_found"


def test_share_capacity_and_rate_limit(client: TestClient, settings) -> None:
    _, user_id = _setup(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"data")
    for _ in range(10):
        assert _create(client, file_id, expires_in_seconds=3600).status_code == 201
    overflow = _create(client, file_id, expires_in_seconds=3600)
    assert overflow.status_code == 409
    assert overflow.json()["error"]["code"] == "share_limit_exceeded"

    login(client)
    create_user(client, "searcher", password=THIRD_PASSWORD)
    client.patch("/api/v2/settings", json={"create_share_rate_limit": 1})
    login(client, "searcher", THIRD_PASSWORD)  # 新用户使用干净的创建限流桶。
    searcher_file = seed_file(settings, user_id=_user_id_by_name(client), index=3, payload=b"more")[1]
    assert _create(client, searcher_file).status_code == 201
    limited = _create(client, searcher_file)
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_share_list_filter_and_isolation(client: TestClient, settings) -> None:
    admin_id, user_id = _setup(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"data")
    _, foreign_file = seed_file(settings, user_id=admin_id, index=2, payload=b" theirs")
    active = _create(client, file_id, expires_in_seconds=3600).json()
    short = _create(client, file_id, expires_in_seconds=3600).json()

    listing = client.get("/api/v2/shares", params={"page": 1, "page_size": 10})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 2
    assert {item["id"] for item in body["items"]} == {active["id"], short["id"]}
    assert all(item["status"] == "active" for item in body["items"])

    revoked = client.post("/api/v2/shares/revoke", json={"share_ids": [short["id"]]})
    assert revoked.status_code == 200
    assert revoked.json()["results"] == [
        {"share_id": short["id"], "ok": True, "already_revoked": False, "error": None}
    ]
    filtered = client.get("/api/v2/shares", params={"status": "revoked"})
    assert [item["id"] for item in filtered.json()["items"]] == [short["id"]]
    assert client.get("/api/v2/shares", params={"status": "active"}).json()["total"] == 1

    # 服务端搜索（q）：按文件名忽略大小写过滤，可与状态筛选组合。
    _, other_file = seed_file(settings, user_id=user_id, index=3, payload=b"other")
    _create(client, other_file)
    needle = client.get("/api/v2/shares", params={"q": "FILE-3"})
    assert needle.status_code == 200
    assert needle.json()["total"] == 1
    assert needle.json()["items"][0]["file_name"] == "file-3"
    assert client.get("/api/v2/shares", params={"q": "不存在"}).json()["total"] == 0
    combined = client.get("/api/v2/shares", params={"q": "file", "status": "revoked"})
    assert combined.json()["total"] == 1


def test_share_revoke_delete_and_revoke_all(client: TestClient, settings) -> None:
    _setup(client)
    login(client)
    create_user(client, "searcher", password=THIRD_PASSWORD)
    login(client, "user", OTHER_PASSWORD)
    user_id = _user_id_by_name(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"a")[1]
    second = seed_file(settings, user_id=user_id, index=2, payload=b"bb")[1]
    one = _create(client, first).json()
    two = _create(client, second).json()

    repeat = client.post("/api/v2/shares/revoke", json={"share_ids": [one["id"], one["id"], 999]})
    assert repeat.status_code == 200
    results = repeat.json()["results"]
    assert [(r["ok"], r["already_revoked"], r["error"]["code"] if r["error"] else None) for r in results] == [
        (True, False, None),
        (True, True, None),
        (False, False, "not_found"),
    ]

    deleted = client.request(
        "DELETE", "/api/v2/shares", json={"share_ids": [one["id"], one["id"]]}
    )
    assert deleted.status_code == 200
    assert [r["ok"] for r in deleted.json()["results"]] == [True, False]
    assert client.get(f"/api/s/{one['code']}/info").status_code == 404

    all_revoked = client.delete("/api/v2/shares/all")
    assert all_revoked.status_code == 200
    assert all_revoked.json()["revoked_count"] == 1  # two 仍在，one 行已删。
    assert client.get(f"/api/s/{two['code']}/info").status_code == 410

    assert client.post("/api/v2/shares/revoke", json={"share_ids": []}).status_code == 422
    assert client.request("DELETE", "/api/v2/shares", json={"share_ids": [1] * 1001}).status_code == 422
    login(client, "searcher", THIRD_PASSWORD)  # searcher 由管理员在本测试开头创建。
    foreign_view = client.get("/api/v2/shares")
    assert foreign_view.json()["total"] == 0



def test_group_creation_is_atomic_and_shares_the_file_limit(client: TestClient, settings) -> None:
    admin, user_id = _setup(client)
    first = seed_file(settings, user_id=user_id, index=1)[1]
    second = seed_file(settings, user_id=user_id, index=2)[1]
    foreign = seed_file(settings, user_id=admin, index=3)[1]
    folder = _seed_directory(settings, user_id, 4)
    assert client.post("/api/v2/shares", json={"user_file_ids": [first, foreign]}).status_code == 404
    assert client.post("/api/v2/shares", json={"user_file_ids": [first, second + 1000]}).status_code == 404
    assert client.post("/api/v2/shares", json={"user_file_ids": [first, folder]}).status_code == 422
    for payload in (
        {}, {"user_file_ids": [first]}, {"user_file_ids": [first] * 101},
        {"user_file_ids": [first, first]}, {"user_file_ids": [first, str(second)]},
        {"user_file_ids": [first, second], "user_file_id": first},
        {"user_file_ids": [first, second], "max_downloads": 1},
    ):
        assert client.post("/api/v2/shares", json=payload).status_code == 422
    assert client.get("/api/v2/shares").json()["total"] == 0

    for _ in range(9):
        assert _create(client, first).status_code == 201
    payload = {"user_file_ids": [first, second]}
    group = client.post("/api/v2/shares", json=payload)
    assert group.status_code == 201
    assert _create(client, first).status_code == 409
    overflow = client.post("/api/v2/shares", json=payload)
    assert overflow.status_code == 409
    assert overflow.json()["error"]["code"] == "share_limit_exceeded"
    assert client.get("/api/v2/shares").json()["total"] == 10

    assert client.post("/api/v2/shares/revoke", json={"share_ids": [group.json()["id"]]}).status_code == 200
    assert client.post("/api/v2/shares", json=payload).status_code == 201


def test_group_create_accepts_exactly_one_full_page(client: TestClient, settings) -> None:
    _, user_id = _setup(client)
    file_ids = [seed_file(settings, user_id=user_id, index=index)[1] for index in range(1, 101)]
    response = client.post("/api/v2/shares", json={"user_file_ids": file_ids})
    assert response.status_code == 201
    share = response.json()
    assert share["member_count"] == 100
    members = client.get(f"/api/s/{share['code']}/members").json()["items"]
    assert [row["member_id"] for row in members] == list(range(1, 101))
    assert [row["name"] for row in members] == [f"file-{index}" for index in range(1, 101)]


async def _mark_attempts_exhausted(settings, share_id: int) -> None:
    database = SQLiteDatabase(settings.database_path)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            await ShareRepository(uow.connection).revoke_share_for_attempts(
                share_id,
                reason="password_attempts_exhausted",
                now_ms=123,
            )
    finally:
        await database.close()


def test_share_lockout_owner_list_exposes_revoke_reason_for_non_admin_owner(
    client: TestClient, settings
) -> None:
    _, user_id = _setup(client)
    assert client.get("/api/v2/auth/me").json()["is_admin"] is False
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"data")
    exhausted = _create(client, file_id, expires_in_seconds=3600, password=SHARE_PASSWORD).json()
    manual = _create(client, file_id, expires_in_seconds=3600).json()
    active = _create(client, file_id, expires_in_seconds=3600, password=SHARE_PASSWORD).json()
    assert client.post("/api/v2/shares/revoke", json={"share_ids": [manual["id"]]}).status_code == 200

    early = {item["id"]: item for item in client.get("/api/v2/shares").json()["items"]}
    assert early[manual["id"]]["revoke_reason"] is None
    assert early[active["id"]]["revoke_reason"] is None

    asyncio.run(_mark_attempts_exhausted(settings, int(exhausted["id"])))
    items = {item["id"]: item for item in client.get("/api/v2/shares").json()["items"]}
    assert items[exhausted["id"]]["status"] == "revoked"
    assert items[exhausted["id"]]["revoke_reason"] == "password_attempts_exhausted"
    assert items[manual["id"]]["status"] == "revoked"
    assert items[manual["id"]]["revoke_reason"] is None
    assert items[active["id"]]["status"] == "active"
    assert items[active["id"]]["revoke_reason"] is None
    assert set(items[exhausted["id"]]) == {
        "id",
        "code",
        "file_name",
        "file_size",
        "file_kind",
        "status",
        "expires_at_ms",
        "max_downloads",
        "download_count",
        "created_at_ms",
        "has_password",
        "revoke_reason",
    }

    filtered = client.get("/api/v2/shares", params={"status": "revoked"}).json()["items"]
    assert {item["id"] for item in filtered} == {exhausted["id"], manual["id"]}

    anon = portal_client(client, client=("203.0.113.20", 1234))
    auto_info = anon.get(f"/api/s/{exhausted['code']}/info")
    manual_info = anon.get(f"/api/s/{manual['code']}/info")
    assert auto_info.status_code == manual_info.status_code == 410
    assert auto_info.json() == manual_info.json() == {
        "error": {"code": "share_revoked", "message": "分享已撤销"}
    }
    assert "revoke_reason" not in auto_info.json()
