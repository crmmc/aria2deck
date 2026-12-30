from __future__ import annotations

import asyncio
import time
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from aria2deck.api.downloads import list_tasks as list_tasks_handler
from aria2deck.application.accounts.models import Principal
from aria2deck.application.downloads.models import (
    DownloadObservation,
    ObservedFile,
    TaskPage,
    TaskProjection,
)
from aria2deck.application.downloads.queries import DownloadQueryService
from aria2deck.domain.accounts import AccountStatus, CredentialKind, User
from aria2deck.domain.downloads import (
    SELECTION_PAUSED,
    AttemptStatus,
    FollowState,
    SubscriptionStatus,
)
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.schema import (
    download_attempts,
    quota_accounts,
    task_subscriptions,
    torrent_follows,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, fetch_task, login
from tests.api.test_download_writes import install_backend
from tests.download_fakes import make_torrent


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def seed_task(
    settings: Settings,
    *,
    user_id: int,
    name: str,
    subscription_status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    attempt_status: AttemptStatus = AttemptStatus.ACTIVE,
    display_uri: str | None = "https://example.com/public-name",
    total_bytes: int | None = 1000,
    completed_bytes: int = 100,
    reserved_bytes: int = 0,
    attempt_id: int | None = None,
    created_at_ms: int | None = None,
    error_code: str | None = None,
    completed_content_id: int | None = None,
) -> tuple[int, int]:
    async def write() -> tuple[int, int]:
        # 默认使用当前时间：1970 时间戳会被历史保留 worker 立即过期，与断言竞态（已知坑）。
        timestamp = _now_ms() if created_at_ms is None else created_at_ms
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = DownloadRepository(uow.connection)
                current_attempt_id = attempt_id
                if current_attempt_id is None:
                    gid = uuid.uuid4().hex[:16]
                    resource_key = f"http:{gid}"
                    source_id = await repository.create_source(
                        kind="http",
                        resource_key=resource_key,
                        payload_json='{"uri":"https://private.example/file?token=hidden"}',
                        options_json="{}",
                        selected_file_indexes_json=None,
                        display_name=name,
                        display_uri=display_uri,
                        now_ms=timestamp,
                    )
                    current_attempt_id = await repository.create_attempt(
                        source_id=source_id,
                        resource_key=resource_key,
                        gid=gid,
                        status=attempt_status,
                        total_length=total_bytes,
                        now_ms=timestamp,
                    )
                    await uow.connection.execute(
                        update(download_attempts)
                        .where(download_attempts.c.id == current_attempt_id)
                        .values(completed_length=completed_bytes, completed_content_id=completed_content_id)
                    )
                subscription_id = await repository.create_subscription(
                    attempt_id=current_attempt_id,
                    user_id=user_id,
                    status=subscription_status,
                    reserved_bytes=reserved_bytes,
                    display_name=name,
                    display_uri=display_uri,
                    now_ms=timestamp,
                )
                if error_code is not None:
                    await uow.connection.execute(
                        update(task_subscriptions)
                        .where(task_subscriptions.c.id == subscription_id)
                        .values(error_code=error_code)
                    )
                return current_attempt_id, subscription_id
        finally:
            await database.close()

    return asyncio.run(write())


def seed_follow(
    settings: Settings,
    *,
    source_attempt_id: int,
    user_id: int,
    bt_task_id: int,
    state: FollowState = FollowState.FOLLOWED,
) -> None:
    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await DownloadRepository(uow.connection).create_follow(
                    source_attempt_id=source_attempt_id,
                    user_id=user_id,
                    state=state,
                    info_hash="ab" * 20,
                    source_uri="https://example.com/source",
                    file_count=1,
                    bt_task_id=bt_task_id,
                    source_content_id=None,
                    requires_selection=False,
                    source_delivered=False,
                    error_code=None,
                    now_ms=1,
                )
        finally:
            await database.close()

    asyncio.run(write())


def observe(
    app: FastAPI,
    settings: Settings,
    *,
    user_id: int,
    name: str,
    observed_at_ms: int | None = None,
    status: str = "active",
    download_speed: int = 120,
    upload_speed: int = 12,
    relpath: str = "public-file.iso",
) -> int:
    _, task_id = seed_task(settings, user_id=user_id, name=name)
    attempt = asyncio.run(_attempt_gid(settings, user_id=user_id, task_id=task_id))
    app.state.download_observations.put(
        DownloadObservation(
            gid=attempt,
            observed_at_ms=_now_ms() if observed_at_ms is None else observed_at_ms,
            status=status,
            download_speed=download_speed,
            upload_speed=upload_speed,
            peer_count=3,
            connection_count=2,
            files=(
                ObservedFile(
                    name=relpath.rsplit("/", 1)[-1],
                    total_bytes=1000,
                    completed_bytes=100,
                    selected=True,
                    relpath=relpath,
                    index=1,
                ),
            ),
        )
    )
    return task_id


async def _attempt_gid(settings: Settings, *, user_id: int, task_id: int) -> str:
    database = SQLiteDatabase(settings.database_path)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            record = await DownloadRepository(uow.connection).get_task(
                user_id=user_id, task_id=task_id
            )
            return record.gid
    finally:
        await database.close()


def authenticated_admin(client: TestClient) -> dict[str, object]:
    admin = create_admin(client)
    login(client)
    return admin


def test_follow_field_rest_contains_both_directions(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    source_attempt, source_task = seed_task(settings, user_id=user_id, name="source")
    _bt_attempt, bt_task = seed_task(settings, user_id=user_id, name="bt")
    _plain_attempt, plain_task = seed_task(settings, user_id=user_id, name="plain")
    seed_follow(
        settings, source_attempt_id=source_attempt, user_id=user_id, bt_task_id=bt_task
    )

    items = {
        item["id"]: item
        for item in client.get("/api/v2/tasks", params={"page_size": 100}).json()["items"]
    }

    assert items[source_task]["follow"] == {
        "state": "followed",
        "info_hash": "ab" * 20,
        "bt_task_id": bt_task,
        "source_task_id": None,
        "source_uri": "https://example.com/source",
    }
    assert items[bt_task]["follow"]["state"] == "followed"
    assert items[bt_task]["follow"]["source_task_id"] == source_task
    assert items[plain_task]["follow"] is None


def test_follow_field_rest_reports_pending_selection_for_bt_task(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    source_attempt, source_task = seed_task(settings, user_id=user_id, name="pending-origin")
    _bt_attempt, bt_task = seed_task(
        settings,
        user_id=user_id,
        name="bt-pending",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
    )
    seed_follow(
        settings,
        source_attempt_id=source_attempt,
        user_id=user_id,
        bt_task_id=bt_task,
        state=FollowState.PENDING_SELECTION,
    )

    items = {
        item["id"]: item
        for item in client.get("/api/v2/tasks", params={"page_size": 100}).json()["items"]
    }

    assert items[bt_task]["follow"]["state"] == "pending_selection"
    assert items[bt_task]["follow"]["source_task_id"] == source_task
    assert items[source_task]["follow"]["state"] == "pending_selection"
    assert items[source_task]["follow"]["bt_task_id"] == bt_task


def test_follow_field_history_contains_links(client: TestClient, settings: Settings) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    source_attempt, source_task = seed_task(
        settings, user_id=user_id, name="source",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    _bt_attempt, bt_task = seed_task(
        settings, user_id=user_id, name="bt",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    seed_follow(
        settings, source_attempt_id=source_attempt, user_id=user_id, bt_task_id=bt_task
    )

    items = {
        item["id"]: item for item in client.get("/api/v2/history").json()["items"]
    }

    assert items[source_task]["follow"]["bt_task_id"] == bt_task
    assert items[bt_task]["follow"]["source_task_id"] == source_task


def test_task_list_is_user_scoped_paginated_searchable_and_filterable(
    app: FastAPI, client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    other = create_user(client)
    admin_id = int(admin["id"])
    other_id = int(other["id"])
    alpha_id = observe(app, settings, user_id=admin_id, name="Alpha ISO")
    seed_task(
        settings,
        user_id=admin_id,
        name="Paused backup",
        display_uri="https://example.com/ARCHIVE",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
    )
    seed_task(settings, user_id=other_id, name="Other user secret")

    first = client.get("/api/v2/tasks", params={"page": 1, "page_size": 1})
    assert first.status_code == 200
    assert first.json()["total"] == 2
    assert first.json()["page"] == 1
    assert first.json()["page_size"] == 1
    assert len(first.json()["items"]) == 1

    beyond = client.get("/api/v2/tasks", params={"page": 999, "page_size": 100})
    assert beyond.status_code == 200
    assert beyond.json() == {
        "items": [],
        "total": 2,
        "page": 999,
        "page_size": 100,
        "next_cursor": None,
    }

    by_name = client.get("/api/v2/tasks", params={"q": "  alpha  "})
    assert [item["id"] for item in by_name.json()["items"]] == [alpha_id]
    by_uri = client.get("/api/v2/tasks", params={"q": "archive"})
    assert [item["name"] for item in by_uri.json()["items"]] == ["Paused backup"]
    assert client.get("/api/v2/tasks", params={"q": "missing"}).json()["total"] == 0

    paused = client.get("/api/v2/tasks", params={"status": "paused"})
    assert paused.json()["total"] == 1
    assert paused.json()["items"][0]["status_label"] == "已暂停"
    assert client.get("/api/v2/tasks").text.find("Other user secret") == -1


def test_task_list_combines_repeated_status_filters_with_or(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    other_id = int(create_user(client)["id"])
    for name, status in (
        ("Failed", SubscriptionStatus.FAILED),
        ("Cancelled", SubscriptionStatus.CANCELLED),
        ("Expired", SubscriptionStatus.EXPIRED),
    ):
        seed_task(
            settings,
            user_id=user_id,
            name=name,
            subscription_status=status,
            attempt_status=AttemptStatus.FAILED,
        )
    seed_task(
        settings,
        user_id=user_id,
        name="Completed",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    seed_task(
        settings,
        user_id=other_id,
        name="Other failed",
        subscription_status=SubscriptionStatus.FAILED,
        attempt_status=AttemptStatus.FAILED,
    )

    response = client.get(
        "/api/v2/tasks",
        params=(("status", "failed"), ("status", "cancelled"), ("status", "expired")),
    )
    assert response.status_code == 200
    assert {item["name"] for item in response.json()["items"]} == {
        "Failed",
        "Cancelled",
        "Expired",
    }
    assert response.json()["total"] == 3

    for name, status in (
        ("Queued", SubscriptionStatus.QUEUED),
        ("Active", SubscriptionStatus.ACTIVE),
        ("Waiting", SubscriptionStatus.WAITING),
        ("Paused", SubscriptionStatus.PAUSED),
    ):
        seed_task(
            settings,
            user_id=user_id,
            name=name,
            subscription_status=status,
            attempt_status=AttemptStatus.ACTIVE,
        )
    current = client.get(
        "/api/v2/tasks",
        params=[
            ("status", "queued"),
            ("status", "active"),
            ("status", "waiting"),
            ("status", "paused"),
        ],
    )
    assert current.status_code == 200
    assert {item["name"] for item in current.json()["items"]} == {
        "Queued",
        "Active",
        "Waiting",
        "Paused",
    }
    assert client.get("/api/v2/tasks", params={"status": "invalid"}).status_code == 422

    parameters = client.app.openapi()["paths"]["/api/v2/tasks"]["get"]["parameters"]
    status_parameter = next(item for item in parameters if item["name"] == "status")
    status_array = status_parameter["schema"]["anyOf"][0]
    assert status_array["type"] == "array"
    assert status_array["items"]["$ref"] == "#/components/schemas/SubscriptionStatus"


def test_task_list_sorts_by_whitelisted_keys_in_both_directions(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, beta = seed_task(
        settings, user_id=user_id, name="beta", created_at_ms=base, total_bytes=300
    )
    _, alpha = seed_task(
        settings, user_id=user_id, name="alpha", created_at_ms=base + 1, total_bytes=100
    )
    _, gamma = seed_task(
        settings, user_id=user_id, name="gamma", created_at_ms=base + 2, total_bytes=200
    )

    def names(**params: object) -> list[str]:
        response = client.get("/api/v2/tasks", params=params)
        assert response.status_code == 200
        return [item["name"] for item in response.json()["items"]]

    # 默认：sort=created_at、order=desc。
    assert names() == ["gamma", "alpha", "beta"]
    assert names(sort="created_at", order="asc") == ["beta", "alpha", "gamma"]
    assert names(sort="created_at", order="desc") == ["gamma", "alpha", "beta"]
    assert names(sort="name", order="asc") == ["alpha", "beta", "gamma"]
    assert names(sort="name", order="desc") == ["gamma", "beta", "alpha"]
    assert names(sort="size", order="asc") == ["alpha", "gamma", "beta"]
    assert names(sort="size", order="desc") == ["beta", "gamma", "alpha"]
    # 排序与分页叠加时投影与分页结构不变。
    paged = client.get(
        "/api/v2/tasks", params={"sort": "name", "order": "asc", "page": 1, "page_size": 2}
    ).json()
    assert paged["total"] == 3
    assert paged["page"] == 1
    assert paged["page_size"] == 2
    assert [item["id"] for item in paged["items"]] == [alpha, beta]

    # 非法排序值：枚举外一律 422，不落入 SQL。
    assert client.get(
        "/api/v2/tasks", params={"sort": "updated_at_ms; DROP TABLE x"}
    ).status_code == 422
    assert client.get("/api/v2/tasks", params={"order": "ascending"}).status_code == 422
    # 注入尝试后列表仍可用，证明没有字符串拼接进 SQL。
    assert names(sort="name", order="asc") == ["alpha", "beta", "gamma"]


def test_task_cursor_reads_250_tasks_without_duplicates_or_gaps(client: TestClient, settings: Settings) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    base = _now_ms()
    expected = set()
    for index in range(250):
        _, task_id = seed_task(
            settings,
            user_id=user_id,
            name=f"task-{index:03d}",
            created_at_ms=base + index,
        )
        expected.add(task_id)

    collected: set[int] = set()
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, str | int] = {"page_size": 100}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/api/v2/tasks", params=params)
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 250
        collected.update(item["id"] for item in body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert len(collected) == 250
    assert collected == expected


def test_task_cursor_excludes_new_head_and_deleted_neighbors(client: TestClient, settings: Settings) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    base = _now_ms()
    task_ids: dict[str, int] = {}
    for index, name in enumerate(["A", "B", "C", "D", "E"]):
        _, task_id = seed_task(
            settings, user_id=user_id, name=name, created_at_ms=base + index
        )
        task_ids[name] = task_id

    first = client.get("/api/v2/tasks", params={"page_size": 2}).json()
    assert [item["name"] for item in first["items"]] == ["E", "D"]
    assert first["next_cursor"] == f"{base + 3}:{task_ids['D']}"

    _, head_id = seed_task(
        settings, user_id=user_id, name="F", created_at_ms=base + 100
    )

    async def remove_tasks(ids: list[int]) -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    delete(task_subscriptions).where(task_subscriptions.c.id.in_(ids))
                )
        finally:
            await database.close()

    asyncio.run(
        remove_tasks([task_ids["E"], task_ids["D"], task_ids["C"]])
    )

    second = client.get(
        "/api/v2/tasks",
        params={"page_size": 2, "cursor": first["next_cursor"]},
    ).json()
    assert second["total"] == 3
    assert [item["name"] for item in second["items"]] == ["B", "A"]
    assert second["next_cursor"] is None
    assert head_id not in {item["id"] for item in second["items"]}


def test_task_cursor_breaks_created_at_ties_by_id(client: TestClient, settings: Settings) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    task_ids = [
        seed_task(settings, user_id=user_id, name=f"T{index}", created_at_ms=500)[1]
        for index in range(1, 5)
    ]

    first = client.get("/api/v2/tasks", params={"page_size": 2}).json()
    assert [item["id"] for item in first["items"]] == task_ids[::-1][:2]
    second = client.get(
        "/api/v2/tasks",
        params={"page_size": 2, "cursor": first["next_cursor"]},
    ).json()
    assert [item["id"] for item in second["items"]] == task_ids[::-1][2:]
    assert second["next_cursor"] is None


def test_task_search_cursor_applies_same_boundary(client: TestClient, settings: Settings) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    base = _now_ms()
    for index in range(1, 4):
        seed_task(
            settings,
            user_id=user_id,
            name=f"alpha-{index}",
            created_at_ms=base + index,
        )
    seed_task(settings, user_id=user_id, name="beta", created_at_ms=base)

    first = client.get("/api/v2/tasks", params={"q": "alpha", "page_size": 2}).json()
    assert [item["name"] for item in first["items"]] == ["alpha-3", "alpha-2"]
    assert first["total"] == 3
    seed_task(
        settings, user_id=user_id, name="alpha-4", created_at_ms=base + 10
    )
    second = client.get(
        "/api/v2/tasks",
        params={"q": "alpha", "page_size": 2, "cursor": first["next_cursor"]},
    ).json()
    assert [item["name"] for item in second["items"]] == ["alpha-1"]
    assert second["total"] == 4
    assert second["next_cursor"] is None


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "invalid"},
        {"cursor": "1:0"},
        {"cursor": "1:1", "sort": "name"},
        {"cursor": "1:1", "order": "asc"},
    ],
)
def test_task_cursor_rejects_invalid_cursor_and_sort_combinations(
    client: TestClient, params: dict[str, str]
) -> None:
    authenticated_admin(client)
    response = client.get("/api/v2/tasks", params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert response.json()["error"]["message"] == "任务游标无效"


def test_projection_uses_database_state_and_only_fresh_observation_details(
    app: FastAPI, client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    task_id = observe(
        app,
        settings,
        user_id=user_id,
        name="Finishing",
        status="complete",
        download_speed=500,
        upload_speed=50,
        relpath="bundle/public-file.iso",
    )

    task = fetch_task(client, task_id)
    assert task["status"] == "active"
    assert task["status_label"] == "入库中"
    assert task["total_bytes"] == 1000
    assert task["completed_bytes"] == 100
    assert task["download_speed"] == 500
    assert task["upload_speed"] == 50
    assert task["peer_count"] == 3
    assert task["connection_count"] == 2
    assert task["observation_fresh"] is True
    assert task["files"] == [
        {
            "name": "public-file.iso",
            "path": "bundle/public-file.iso",
            "index": 1,
            "total_bytes": 1000,
            "completed_bytes": 100,
            "selected": True,
        }
    ]
    assert task["retryable"] is False
    assert "gid" not in task
    assert "attempt_id" not in task
    assert "private.example" not in str(task)


@pytest.mark.parametrize("observed_at", [None, 0])
def test_missing_or_expired_observation_never_changes_authoritative_task(
    app: FastAPI,
    client: TestClient,
    settings: Settings,
    observed_at: int | None,
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    if observed_at is None:
        _, task_id = seed_task(settings, user_id=user_id, name="Offline")
    else:
        task_id = observe(
            app,
            settings,
            user_id=user_id,
            name="Stale",
            observed_at_ms=observed_at,
            status="complete",
        )

    task = fetch_task(client, task_id)
    assert task["status"] == "active"
    assert task["status_label"] == "下载中"
    assert task["download_speed"] == 0
    assert task["upload_speed"] == 0
    assert task["peer_count"] == 0
    assert task["connection_count"] == 0
    assert task["files"] == []
    assert task["observation_fresh"] is False


def test_future_observation_is_not_fresh_and_paused_tasks_have_zero_speed(
    app: FastAPI, client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    user_id = int(admin["id"])
    future_id = observe(
        app,
        settings,
        user_id=user_id,
        name="Future",
        observed_at_ms=_now_ms() + 60_000,
    )
    paused_id, _ = seed_task(
        settings,
        user_id=user_id,
        name="Paused",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
    )
    paused_gid = asyncio.run(_attempt_gid(settings, user_id=user_id, task_id=paused_id))
    app.state.download_observations.put(
        DownloadObservation(
            gid=paused_gid,
            observed_at_ms=_now_ms(),
            status="paused",
            download_speed=900,
            upload_speed=90,
            peer_count=1,
            connection_count=1,
            files=(),
        )
    )

    future = fetch_task(client, future_id)
    paused = fetch_task(client, paused_id)
    assert future["observation_fresh"] is False
    assert future["download_speed"] == 0
    assert paused["observation_fresh"] is True
    assert paused["download_speed"] == 0
    assert paused["upload_speed"] == 0
    assert paused["peer_count"] == 1


def test_terminal_user_state_wins_without_mutating_shared_attempt(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    other = create_user(client)
    admin_id = int(admin["id"])
    other_id = int(other["id"])
    attempt_id, admin_task = seed_task(settings, user_id=admin_id, name="Shared")
    _, other_task = seed_task(
        settings,
        user_id=other_id,
        name="Shared by other",
        subscription_status=SubscriptionStatus.CANCELLED,
        attempt_id=attempt_id,
    )

    visible = client.get("/api/v2/tasks?page=1&page_size=100").json()["items"]
    assert other_task not in [item["id"] for item in visible]
    login(client, "user", OTHER_PASSWORD)
    cancelled = fetch_task(client, other_task)
    assert cancelled["status"] == "cancelled"
    assert cancelled["status_label"] == "已取消"
    assert cancelled["retryable"] is True

    login(client)
    active = fetch_task(client, admin_task)
    assert active["status"] == "active"
    assert active["status_label"] == "下载中"


def test_attempt_terminal_state_is_projected_for_a_live_subscription(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    _, task_id = seed_task(
        settings,
        user_id=int(admin["id"]),
        name="Failed attempt",
        subscription_status=SubscriptionStatus.ACTIVE,
        attempt_status=AttemptStatus.FAILED,
    )

    task = fetch_task(client, task_id)
    assert task["status"] == "failed"
    assert task["status_label"] == "已失败"
    assert task["retryable"] is True
    filtered = client.get("/api/v2/tasks", params={"status": "failed"}).json()
    assert [item["id"] for item in filtered["items"]] == [task_id]


@pytest.mark.parametrize(
    "error_code,public_code,expected",
    [
        ("submission_timeout", "submission_timeout", "提交超时，结果无法确认"),
        ("aria2_error", "backend_failure", "服务器后端失败"),
        ("aria2_native_7", "backend_failure", "服务器后端失败"),
        ("manifest_unavailable", "manifest_unavailable", "下载完成后无法核对文件清单，文件已保留在下载目录中，请联系管理员处理"),
        ("metadata_admission_paused", "metadata_admission_paused", "系统暂停期间元数据未提交"),
        # 未收录的码也要出中文：内部代号不得成为用户可见文案。
        ("some_unknown_code", "some_unknown_code", "下载失败"),
    ],
)
def test_failed_task_exposes_localized_error_message(
    client: TestClient, settings: Settings, error_code: str, public_code: str, expected: str
) -> None:
    admin = authenticated_admin(client)
    _, task_id = seed_task(
        settings,
        user_id=int(admin["id"]),
        name=f"Raw {error_code}",
        subscription_status=SubscriptionStatus.FAILED,
        attempt_status=AttemptStatus.FAILED,
        error_code=error_code,
    )

    task = fetch_task(client, task_id)
    assert task["error_code"] == public_code, "对外只暴露泛化码，真实码留在数据库与后端日志"
    assert task["error_message"] == expected
    assert task["error_message"] != error_code

    history = client.get("/api/v2/history").json()
    item = next(entry for entry in history["items"] if entry["id"] == task_id)
    assert item["error_code"] == public_code
    assert item["error_message"] == expected


def test_native_failure_does_not_echo_raw_backend_message(client: TestClient, settings: Settings) -> None:
    """原始 errorMessage 只进后端日志：任务详情与历史列表都不得出现它。"""
    raw_message = "Stop downloading torrent. URI=https://tracker.internal/announce"
    admin = authenticated_admin(client)
    _, task_id = seed_task(
        settings,
        user_id=int(admin["id"]),
        name="native-failure.bin",
        subscription_status=SubscriptionStatus.FAILED,
        attempt_status=AttemptStatus.FAILED,
        error_code="aria2_native_7",
    )

    detail = client.get("/api/v2/tasks", params={"page": 1, "page_size": 100})
    history = client.get("/api/v2/history")
    for response in (detail, history):
        assert response.status_code == 200
        assert raw_message not in response.text
        assert "tracker.internal" not in response.text
        assert "aria2" not in response.text, "后端产品名不得出现在用户响应里"
    item = next(entry for entry in history.json()["items"] if entry["id"] == task_id)
    assert item["error_code"] == "backend_failure"
    assert item["error_message"] == "服务器后端失败"


@pytest.mark.parametrize("error_code", ["admission_paused", "metadata_admission_paused"])
def test_admission_window_hides_pipeline_marker_from_user_fields(
    client: TestClient, settings: Settings, error_code: str
) -> None:
    """添加任务的窗口期：任务暂停在 aria2 里等放行，用户只能看到排队，看不到任何内部标记。"""
    admin = authenticated_admin(client)
    _, task_id = seed_task(
        settings,
        user_id=int(admin["id"]),
        name=f"Admission {error_code}",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        error_code=error_code,
    )

    task = fetch_task(client, task_id)
    assert task["status"] == "queued"
    assert task["status_label"] == "排队中"
    assert task["error_code"] is None
    assert task["error_message"] == ""


def test_external_pause_stays_visible_as_a_real_pause(
    client: TestClient, settings: Settings
) -> None:
    """真暂停（aria2 外部暂停）不是管道阶段：状态与原因照常展示。"""
    admin = authenticated_admin(client)
    _, task_id = seed_task(
        settings,
        user_id=int(admin["id"]),
        name="External pause",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        error_code="external_paused",
    )

    task = fetch_task(client, task_id)
    assert task["status"] == "paused"
    assert task["status_label"] == "已暂停"
    assert task["error_code"] == "external_paused"
    assert task["error_message"] == "任务被外部暂停"


def test_live_task_without_error_code_has_empty_error_message(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    _, task_id = seed_task(settings, user_id=int(admin["id"]), name="No error")
    task = fetch_task(client, task_id)
    assert task["error_code"] is None
    assert task["error_message"] == ""


def test_stats_share_projection_and_expose_quota(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    other = create_user(client)
    user_id = int(admin["id"])
    observe(
        app=client.app,
        settings=settings,
        user_id=int(other["id"]),
        name="Other user",
        download_speed=999,
        upload_speed=99,
    )
    observe(app=client.app, settings=settings, user_id=user_id, name="Active", download_speed=100, upload_speed=10)
    observe(app=client.app, settings=settings, user_id=user_id, name="Waiting", download_speed=900, upload_speed=90)
    waiting_id = client.get("/api/v2/tasks", params={"q": "Waiting"}).json()["items"][0]["id"]
    asyncio.run(_set_waiting(settings, user_id=user_id, task_id=waiting_id))
    seed_task(
        settings,
        user_id=user_id,
        name="Done",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )

    async def set_quota() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    update(quota_accounts)
                    .where(quota_accounts.c.user_id == user_id)
                    .values(used_bytes=300, reserved_bytes=150)
                )
        finally:
            await database.close()

    asyncio.run(set_quota())
    stats = client.get("/api/v2/tasks/stats").json()
    assert stats["download_speed"] == 100
    assert stats["upload_speed"] == 10
    assert stats["counts"]["active"] == 1
    assert stats["counts"]["waiting"] == 1
    assert stats["counts"]["completed"] == 1
    assert stats["counts"]["failed"] == 0
    assert stats["total"] == 3
    assert stats["quota"]["used_bytes"] == 300
    assert stats["quota"]["reserved_bytes"] == 150
    assert stats["quota"]["available_bytes"] == stats["quota"]["quota_bytes"] - 450


async def _set_waiting(settings: Settings, *, user_id: int, task_id: int) -> None:
    database = SQLiteDatabase(settings.database_path)
    try:
        async with SQLiteUnitOfWork(database) as uow:
            record = await DownloadRepository(uow.connection).get_task(user_id=user_id, task_id=task_id)
            assert record.subscription_status is SubscriptionStatus.ACTIVE
            await uow.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == task_id)
                .values(status=SubscriptionStatus.WAITING)
            )
    finally:
        await database.close()


@pytest.mark.parametrize(
    ("path", "params", "expected"),
    [
        ("/api/v2/tasks", {"status": "unknown"}, "status[0] 取值或类型无效，当前为字符串"),
        ("/api/v2/tasks", {"page": 0}, "page 必须大于等于 1，当前 0"),
        ("/api/v2/tasks", {"page_size": 0}, "page_size 必须大于等于 1，当前 0"),
        ("/api/v2/tasks", {"page_size": 101}, "page_size 必须小于等于 100，当前 101"),
        ("/api/v2/tasks", {"q": "x" * 201}, "q 长度不能超过 200，当前 201 字符"),
    ],
)
def test_invalid_task_read_parameters_have_stable_validation_errors(
    client: TestClient, path: str, params: dict[str, object], expected: str
) -> None:
    authenticated_admin(client)
    response = client.get(path, params=params)
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid_input", "message": expected}
    }


def test_task_reads_require_authentication_and_hide_missing_tasks(client: TestClient) -> None:
    assert client.get("/api/v2/tasks").status_code == 401
    assert client.get("/api/v2/tasks/stats").status_code == 401
    authenticated_admin(client)
    missing = client.get("/api/v2/tasks/999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_download_read_openapi_matches_response_and_query_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    for path in ("/api/v2/tasks", "/api/v2/tasks/stats"):
        assert paths[path]["get"]["security"] == [{"ApiToken": []}, {"SessionCookie": []}]

    list_operation = paths["/api/v2/tasks"]["get"]
    assert set(list_operation["responses"]) == {"200", "401", "422", "429", "500"}
    assert list_operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/TaskListResponse"
    )
    parameters = {parameter["name"]: parameter for parameter in list_operation["parameters"]}
    assert parameters["page"]["schema"]["minimum"] == 1
    assert parameters["page_size"]["schema"]["maximum"] == 100
    assert parameters["q"]["schema"]["maxLength"] == 200
    assert parameters["cursor"]["schema"]["anyOf"][0]["type"] == "string"
    task_list_schema = schema["components"]["schemas"]["TaskListResponse"]
    assert "next_cursor" in task_list_schema["required"]
    status_array = parameters["status"]["schema"]["anyOf"][0]
    assert status_array["type"] == "array"
    status_ref = status_array["items"]["$ref"]
    status_schema = schema["components"]["schemas"][status_ref.rsplit("/", 1)[-1]]
    assert set(status_schema["enum"]) == {
        "queued",
        "active",
        "waiting",
        "paused",
        "completed",
        "failed",
        "cancelled",
        "expired",
    }
    stats_operation = paths["/api/v2/tasks/stats"]["get"]
    assert stats_operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/TaskStatsResponse"
    )


async def test_list_api_adapter_maps_query_arguments_and_typed_response() -> None:
    projection = TaskProjection(
        id=9,
        status=SubscriptionStatus.ACTIVE,
        status_label="下载中",
        name="Alpha",
        display_uri="https://example.com/alpha",
        total_bytes=100,
        completed_bytes=25,
        download_speed=10,
        upload_speed=1,
        peer_count=0,
        connection_count=1,
        files=(),
        observation_fresh=True,
        reserved_bytes=75,
        error_code=None,
        retryable=False,
        created_at_ms=1,
        updated_at_ms=2,
        finished_at_ms=None,
    )
    service = AsyncMock(spec=DownloadQueryService)
    service.list_tasks.return_value = TaskPage(
        items=[projection], total=20, page=3, page_size=1, next_cursor=None
    )
    principal = Principal(
        User(
            id=7,
            username="user",
            username_key="user",
            password_hash="ab" * 32,
            status=AccountStatus.ACTIVE,
            is_admin=False,
            quota_bytes=1000,
            is_initial_password=False,
            pending_delete=False,
            credential_generation=1,
            created_at_ms=1,
            updated_at_ms=1,
        ),
        CredentialKind.SESSION,
    )

    response = await list_tasks_handler(
        page=3,
        page_size=1,
        status=SubscriptionStatus.ACTIVE,
        q="alpha",
        sort="name",
        order="asc",
        cursor=None,
        principal=principal,
        service=service,
    )

    service.list_tasks.assert_awaited_once_with(
        user_id=7,
        status=SubscriptionStatus.ACTIVE,
        search="alpha",
        page=3,
        page_size=1,
        sort="name",
        order="asc",
        cursor=None,
    )
    assert response.total == 20
    assert response.page == 3
    assert response.items[0].id == 9
    assert response.items[0].uri == "https://example.com/alpha"
    assert response.items[0].completed_bytes == 25


def test_preferences_default_values(client: TestClient) -> None:
    authenticated_admin(client)

    response = client.get("/api/v2/tasks/preferences")

    assert response.status_code == 200
    assert response.json() == {
        "auto_follow_bt": True,
        "select_files_before_follow": False,
        "keep_follow_source_torrent": False,
    }


def test_preferences_update_round_trip(client: TestClient) -> None:
    authenticated_admin(client)
    payload = {
        "auto_follow_bt": False,
        "select_files_before_follow": True,
        "keep_follow_source_torrent": True,
    }

    updated = client.put("/api/v2/tasks/preferences", json=payload)

    assert updated.status_code == 200
    assert updated.json() == payload
    assert client.get("/api/v2/tasks/preferences").json() == payload


def test_preferences_reject_missing_field(client: TestClient) -> None:
    authenticated_admin(client)

    response = client.put("/api/v2/tasks/preferences", json={"auto_follow_bt": True})

    assert response.status_code == 422


def test_preferences_reject_non_boolean(client: TestClient) -> None:
    authenticated_admin(client)

    response = client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": "false",
            "select_files_before_follow": False,
            "keep_follow_source_torrent": False,
        },
    )

    assert response.status_code == 422


def test_preferences_are_isolated_per_user(client: TestClient) -> None:
    authenticated_admin(client)
    create_user(client)
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": False,
            "select_files_before_follow": True,
            "keep_follow_source_torrent": True,
        },
    ).status_code == 200

    login(client, "user", OTHER_PASSWORD)

    assert client.get("/api/v2/tasks/preferences").json() == {
        "auto_follow_bt": True,
        "select_files_before_follow": False,
        "keep_follow_source_torrent": False,
    }


def test_selection_paused_stats_count_paused_not_queued(
    client: TestClient, settings: Settings
) -> None:
    admin = authenticated_admin(client)
    seed_task(
        settings,
        user_id=int(admin["id"]),
        name="Pending selection",
        subscription_status=SubscriptionStatus.PAUSED,
        attempt_status=AttemptStatus.PAUSED,
        error_code=SELECTION_PAUSED,
    )

    stats = client.get("/api/v2/tasks/stats").json()

    assert stats["counts"]["paused"] == 1
    assert stats["counts"]["queued"] == 0


def _upload_torrent(client: TestClient) -> dict[str, object]:
    response = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("a.bin", 3), ("b.bin", 5)], name="bundle")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_torrent_upload_with_selection_preference_creates_pending_task(
    client: TestClient, settings: Settings
) -> None:
    """开启「跟随前选择文件」的用户上传种子：拿到待选择的 BT 任务，aria2 报告暂停后任务显示已暂停。"""
    admin = authenticated_admin(client)
    install_backend(client)
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": True,
            "select_files_before_follow": True,
            "keep_follow_source_torrent": False,
        },
    ).status_code == 200

    body = _upload_torrent(client)

    assert body["accepted"] is True
    task = body["task"]
    assert task["status"] == "queued"
    assert task["follow"]["state"] == "pending_selection"
    assert task["follow"]["info_hash"] is not None
    assert task["follow"]["source_task_id"] is None
    assert task["follow"]["source_uri"] is None

    gid = asyncio.run(_attempt_gid(settings, user_id=int(admin["id"]), task_id=task["id"]))
    asyncio.run(
        client.app.state.download_lifecycle.reconcile(
            DownloadObservation(
                gid=gid,
                observed_at_ms=_now_ms(),
                status="paused",
                download_speed=0,
                upload_speed=0,
                peer_count=0,
                connection_count=0,
            )
        )
    )

    shown = fetch_task(client, task["id"])
    assert shown["status"] == "paused"
    assert shown["follow"]["state"] == "pending_selection"


def test_torrent_upload_without_selection_preference_downloads_all_files(
    client: TestClient, settings: Settings
) -> None:
    """关闭偏好的用户上传种子：直接按全部文件创建 BT 任务，不产生 follow 行。"""
    authenticated_admin(client)
    backend = install_backend(client)

    body = _upload_torrent(client)

    assert body["accepted"] is True
    assert body["outcome"] == "created"
    assert body["task"]["status"] == "queued"
    assert body["task"]["follow"] is None
    assert body["task"]["total_bytes"] == 8
    assert backend.submit_calls[0][0].source.selected_file_indexes is None


@pytest.mark.parametrize(
    "select_files_before_follow, expected_status, expected_follow_state",
    [(True, "paused", "pending_selection"), (False, "queued", None)],
)
def test_torrent_upload_ignores_auto_follow_preference(
    client: TestClient,
    settings: Settings,
    select_files_before_follow: bool,
    expected_status: str,
    expected_follow_state: str | None,
) -> None:
    """auto_follow_bt 只约束 HTTP 下到种子文件时是否跟随；主动上传种子是明确的 BT 请求，该偏好对它不生效。"""
    admin = authenticated_admin(client)
    install_backend(client)
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": False,
            "select_files_before_follow": select_files_before_follow,
            "keep_follow_source_torrent": False,
        },
    ).status_code == 200

    body = _upload_torrent(client)

    assert body["accepted"] is True
    task = body["task"]
    if expected_follow_state is None:
        assert body["outcome"] == "created"
    if expected_follow_state == "pending_selection":
        gid = asyncio.run(_attempt_gid(settings, user_id=int(admin["id"]), task_id=task["id"]))
        asyncio.run(
            client.app.state.download_lifecycle.reconcile(
                DownloadObservation(
                    gid=gid,
                    observed_at_ms=_now_ms(),
                    status="paused",
                    download_speed=0,
                    upload_speed=0,
                    peer_count=0,
                    connection_count=0,
                )
            )
        )
        task = fetch_task(client, task["id"])
    assert task["status"] == expected_status
    assert (task["follow"] or {}).get("state") == expected_follow_state


@pytest.mark.parametrize("select_files_before_follow", [True, False])
def test_torrent_upload_is_rate_limited_regardless_of_preference(
    client: TestClient, select_files_before_follow: bool
) -> None:
    """用户主动上传是用户发起的创建：偏好开关都受 create_torrent 限流，超限返回 429；HTTP 跟随才免限流。"""
    authenticated_admin(client)
    install_backend(client)
    assert (
        client.patch("/api/v2/settings", json={"create_torrent_rate_limit": 1}).status_code
        == 200
    )
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": True,
            "select_files_before_follow": select_files_before_follow,
            "keep_follow_source_torrent": False,
        },
    ).status_code == 200

    first = _upload_torrent(client)
    limited = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("other.bin", 4)], name="other")},
    )

    assert first["accepted"] is True
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"


def test_torrent_upload_twice_creates_two_follows(client: TestClient, settings: Settings) -> None:
    """同一用户先后上传两个不同种子：每次各建一条无源 follow 与自己的 BT 任务，不会复用上一次的 follow。"""
    authenticated_admin(client)
    install_backend(client)
    assert client.put(
        "/api/v2/tasks/preferences",
        json={
            "auto_follow_bt": True,
            "select_files_before_follow": True,
            "keep_follow_source_torrent": False,
        },
    ).status_code == 200

    first = _upload_torrent(client)
    second = client.post(
        "/api/v2/tasks/torrent",
        json={"torrent": make_torrent([("a.bin", 3), ("b.bin", 5)], name="second")},
    ).json()

    assert first["accepted"] is True and second["accepted"] is True
    assert first["task"]["id"] != second["task"]["id"]

    async def follows() -> list[tuple[object, ...]]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                rows = await uow.connection.execute(
                    select(torrent_follows.c.bt_task_id, torrent_follows.c.info_hash).where(
                        torrent_follows.c.source_attempt_id.is_(None)
                    )
                )
                return [tuple(row) for row in rows.all()]
        finally:
            await database.close()

    rows = asyncio.run(follows())
    assert {row[0] for row in rows} == {first["task"]["id"], second["task"]["id"]}
    assert len({row[1] for row in rows}) == 2
