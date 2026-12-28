from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from aria2deck.domain.downloads import AttemptStatus, FollowState, SubscriptionStatus
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.downloads import DownloadRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.schema import (
    download_attempts,
    download_sources,
    task_subscriptions,
)
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login
from tests.api.test_download_writes import install_backend
from tests.api.test_downloads import _now_ms, seed_follow, seed_task
from tests.api.test_files import seed_directory, seed_file


def test_follow_history_delete_single_clears_bt_link(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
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

    response = client.request(
        "DELETE", "/api/v2/history", json={"task_ids": [bt_task]}
    )

    assert response.json()["accepted_count"] == 1
    source = client.get("/api/v2/history").json()["items"][0]
    assert source["id"] == source_task
    assert source["follow"]["state"] == "followed"
    assert source["follow"]["bt_task_id"] is None

    async def read_follow():
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                return await DownloadRepository(uow.connection).get_follow(
                    source_attempt_id=source_attempt, user_id=user_id
                )
        finally:
            await database.close()

    record = asyncio.run(read_follow())
    assert record.state is FollowState.FOLLOWED
    assert record.bt_task_id is None


def test_follow_history_delete_clear_all_preserves_state(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    source_attempt, _source_task = seed_task(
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

    async def clear():
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = DownloadRepository(uow.connection)
                assert await repository.clear_history(user_id=user_id, now_ms=2) == 2
                return await repository.get_follow(
                    source_attempt_id=source_attempt, user_id=user_id
                )
        finally:
            await database.close()

    record = asyncio.run(clear())
    assert record.state is FollowState.FOLLOWED
    assert record.bt_task_id is None


def test_completed_history_links_only_current_owned_files(
    client: TestClient, settings: Settings
) -> None:
    create_admin(client)
    login(client)
    owner = int(create_user(client, "owner")["id"])
    peer = int(create_user(client, "peer")["id"])
    base = _now_ms()
    directory, folder_id = seed_directory(settings, user_id=owner, index=2, entries=[])

    # 让 owner 的共享引用成为最大 ID，以便实际观察 SQLite 重用该编号。
    content, peer_file = seed_file(settings, user_id=peer, index=3, name="peer.bin")

    async def link_owner() -> int:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                file_id = await ContentRepository(uow.connection).add_user_file(
                    user_id=owner, content_id=content, display_name="old.bin", now_ms=base,
                )
                await QuotaRepository(uow.connection).rebuild(owner)
                return file_id
        finally:
            await database.close()

    owner_file = asyncio.run(link_owner())

    def completed(user_id: int, name: str, content_id: int | None, offset: int) -> tuple[int, int]:
        return seed_task(
            settings, user_id=user_id, name=name, subscription_status=SubscriptionStatus.COMPLETED,
            attempt_status=AttemptStatus.COMPLETED, completed_content_id=content_id,
            created_at_ms=base + offset, display_uri=None,
        )

    attempt, history_id = completed(owner, "old.bin", content, 1)
    _, peer_history = seed_task(
        settings, user_id=peer, name="peer.bin", subscription_status=SubscriptionStatus.COMPLETED,
        attempt_id=attempt, created_at_ms=base + 1,
    )
    _, cancelled = seed_task(
        settings, user_id=owner, name="cancelled", subscription_status=SubscriptionStatus.CANCELLED,
        attempt_id=attempt, created_at_ms=base + 2, display_uri=None,
    )
    _, folder_history = completed(owner, "Directory", directory, 3)
    _, legacy_history = completed(owner, "Legacy", None, 4)

    login(client, "owner", OTHER_PASSWORD)
    history = client.get("/api/v2/history")
    assert history.status_code == 200
    items = {item["id"]: item for item in history.json()["items"]}
    assert {key: item["user_file_id"] for key, item in items.items()} == {
        legacy_history: None, folder_history: folder_id, cancelled: None, history_id: owner_file,
    }
    assert items[history_id].keys() == {
        "id", "status", "status_label", "name", "uri", "total_bytes", "completed_bytes",
        "download_speed", "upload_speed", "reserved_bytes", "error_code", "error_message",
        "retryable", "created_at_ms", "updated_at_ms", "finished_at_ms", "user_file_id", "follow",
    }
    result = client.get("/api/v2/history", params={"status": "completed", "q": " OLD "})
    assert [(item["id"], item["user_file_id"]) for item in result.json()["items"]] == [(history_id, owner_file)]

    assert client.patch(f"/api/v2/files/{owner_file}", json={"name": "renamed.bin"}).status_code == 200
    loc = {"locate_id": owner_file, "locate_history_id": history_id}
    located = client.get("/api/v2/files", params={**loc, "page_size": 1})
    assert located.status_code == 200
    assert located.json()["page"] == 2
    assert [(item["id"], item["display_name"]) for item in located.json()["items"]] == [
        (owner_file, "renamed.bin"),
    ]
    root_folder = client.get("/api/v2/files", params={"locate_id": folder_id, "locate_history_id": folder_history})
    assert root_folder.status_code == 200
    assert root_folder.json()["items"][0]["kind"] == "directory"
    filtered_out = client.get("/api/v2/files", params={**loc, "type_eq": "txt"})
    assert filtered_out.status_code == 404

    deleted = client.request("DELETE", "/api/v2/files", json={"file_ids": [owner_file]})
    assert deleted.json()["accepted_count"] == 1
    _, replacement = seed_file(settings, user_id=owner, index=4, name="old.bin")
    assert replacement == owner_file
    assert client.get("/api/v2/files", params={"locate_id": replacement}).status_code == 200
    removed = client.get("/api/v2/history", params={"q": "old.bin"}).json()["items"]
    assert [(item["id"], item["user_file_id"]) for item in removed] == [(history_id, None)]

    for candidate in (loc, {**loc, "locate_history_id": cancelled}, {**loc, "locate_history_id": legacy_history},
                      {**loc, "locate_history_id": peer_history}):
        rejected = client.get("/api/v2/files", params=candidate)
        assert (rejected.status_code, rejected.json()) == (404, filtered_out.json())

    login(client, "peer", OTHER_PASSWORD)
    other_history = client.get("/api/v2/history").json()["items"]
    assert [(item["id"], item["user_file_id"]) for item in other_history] == [(peer_history, peer_file)]
    assert client.get("/api/v2/files", params={"locate_id": peer_file, "locate_history_id": peer_history}).status_code == 200
    assert client.get("/api/v2/files", params=loc).status_code == 404


def test_history_filters_paginates_and_deletes_only_terminal_tasks(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    install_backend(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, completed = seed_task(settings, user_id=user_id, name="Alpha complete", subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED, created_at_ms=base)
    _, failed = seed_task(settings, user_id=user_id, name="Beta failed", subscription_status=SubscriptionStatus.FAILED, attempt_status=AttemptStatus.FAILED, created_at_ms=base + 1)
    _, active = seed_task(settings, user_id=user_id, name="Live", created_at_ms=base + 2)

    response = client.get("/api/v2/history", params={"page_size": 1})
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert response.json()["items"][0]["id"] == failed
    second = client.get("/api/v2/history", params={"page": 2, "page_size": 1})
    assert second.json()["items"][0]["id"] == completed
    assert client.get("/api/v2/history", params={"status": "failed"}).json()["total"] == 1
    assert client.get("/api/v2/history", params={"q": " alpha "}).json()["total"] == 1
    assert client.get("/api/v2/history", params={"status": "active"}).status_code == 422

    deleted = client.request("DELETE", "/api/v2/history", json={"task_ids": [completed, active, 999]})
    assert deleted.status_code == 200
    assert [item["accepted"] for item in deleted.json()["items"]] == [True, False, False]
    assert client.get("/api/v2/history").json()["total"] == 1
    assert client.get("/api/v2/tasks", params={"status": "active"}).json()["total"] == 1
    retry = client.post(f"/api/v2/tasks/{failed}/retry")
    assert retry.status_code == 200, retry.text


def test_history_delete_summary_preserves_success_and_item_details(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    _, completed = seed_task(
        settings,
        user_id=user_id,
        name="complete",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED,
    )
    _, active = seed_task(settings, user_id=user_id, name="active")

    response = client.request(
        "DELETE", "/api/v2/history", json={"task_ids": [completed, active, 999]}
    )

    assert response.status_code == 200
    body = response.json()
    assert {
        key: body[key]
        for key in ("processed_count", "accepted_count", "rejected_count", "remaining_count")
    } == {
        "processed_count": 3,
        "accepted_count": 1,
        "rejected_count": 2,
        "remaining_count": 2,
    }
    assert [item["task_id"] for item in body["items"]] == [completed, active, 999]
    assert [item["accepted"] for item in body["items"]] == [True, False, False]
    assert body["items"][0]["error"] is None
    assert body["items"][1]["error"]["message"] == "进行中的任务不能作为历史删除"
    assert body["items"][2]["error"]["message"] == "任务不存在"
    assert client.get("/api/v2/history").json()["total"] == 0
    assert client.get("/api/v2/tasks", params={"status": "active"}).json()["total"] == 1


def test_history_created_at_sort_across_pages_and_search(client: TestClient, settings: Settings) -> None:
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, alpha = seed_task(
        settings, user_id=user_id, name="Item A", created_at_ms=base,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, beta = seed_task(
        settings, user_id=user_id, name="Item B", created_at_ms=base + 30,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, gamma = seed_task(
        settings, user_id=user_id, name="Item C", created_at_ms=base + 30,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, delta = seed_task(
        settings, user_id=user_id, name="Item D", created_at_ms=base + 20,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, other = seed_task(
        settings, user_id=user_id, name="other", created_at_ms=base - 1,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    updated = {alpha: base + 40, beta: base + 20, gamma: base + 30, delta: base + 10}

    async def write_updated() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                for task_id, timestamp in updated.items():
                    await uow.connection.execute(
                        update(task_subscriptions)
                        .where(task_subscriptions.c.id == task_id)
                        .values(updated_at_ms=timestamp)
                    )
        finally:
            await database.close()

    asyncio.run(write_updated())

    default = client.get("/api/v2/history", params={"page_size": 2}).json()
    assert [item["id"] for item in default["items"]] == [alpha, gamma]
    assert default["total"] == 5
    first = client.get(
        "/api/v2/history", params={"sort": "created_at", "order": "desc", "page_size": 2}
    ).json()
    assert [item["id"] for item in first["items"]] == [gamma, beta]
    second = client.get(
        "/api/v2/history",
        params={"sort": "created_at", "order": "desc", "page": 2, "page_size": 2},
    ).json()
    assert [item["id"] for item in second["items"]] == [delta, alpha]
    ascending = client.get(
        "/api/v2/history", params={"sort": "created_at", "order": "asc", "page_size": 20}
    ).json()
    assert [item["id"] for item in ascending["items"]] == [other, alpha, delta, beta, gamma]
    searched = client.get(
        "/api/v2/history",
        params={"q": " ITEM ", "sort": "created_at", "order": "desc", "page_size": 2},
    ).json()
    assert [item["id"] for item in searched["items"]] == [gamma, beta]
    assert searched["total"] == 4


def test_history_name_size_sort_and_rejects_unknown_values(client: TestClient, settings: Settings) -> None:
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, beta = seed_task(
        settings, user_id=user_id, name="beta", created_at_ms=base, total_bytes=100,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, alpha = seed_task(
        settings, user_id=user_id, name="alpha", created_at_ms=base + 1, total_bytes=300,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )
    _, gamma = seed_task(
        settings, user_id=user_id, name="gamma", created_at_ms=base + 2, total_bytes=200,
        subscription_status=SubscriptionStatus.COMPLETED, attempt_status=AttemptStatus.COMPLETED,
    )

    def ids(**params: str) -> list[int]:
        response = client.get("/api/v2/history", params=params)
        assert response.status_code == 200
        return [item["id"] for item in response.json()["items"]]

    assert ids(sort="name", order="asc") == [alpha, beta, gamma]
    assert ids(sort="name", order="desc") == [gamma, beta, alpha]
    assert ids(sort="size", order="asc") == [beta, gamma, alpha]
    assert ids(sort="size", order="desc") == [alpha, gamma, beta]
    assert client.get("/api/v2/history", params={"sort": "finished_at"}).status_code == 422
    assert client.get("/api/v2/history", params={"order": "descending"}).status_code == 422
    parameters = {
        parameter["name"]: parameter
        for parameter in client.app.openapi()["paths"]["/api/v2/history"]["get"]["parameters"]
    }
    assert parameters["sort"]["schema"]["default"] == "updated_at"
    assert parameters["sort"]["schema"]["enum"] == ["created_at", "updated_at", "name", "size"]
    assert parameters["order"]["schema"]["default"] == "desc"


def test_history_failed_filter_includes_expired_tasks(
    client: TestClient, settings: Settings
) -> None:
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, completed = seed_task(
        settings, user_id=user_id, name="Alpha done",
        subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED, created_at_ms=base,
    )
    _, failed = seed_task(
        settings, user_id=user_id, name="Broken failed",
        subscription_status=SubscriptionStatus.FAILED,
        attempt_status=AttemptStatus.FAILED, created_at_ms=base + 1,
    )
    _, cancelled = seed_task(
        settings, user_id=user_id, name="Gamma cancelled",
        subscription_status=SubscriptionStatus.CANCELLED,
        attempt_status=AttemptStatus.CANCELLED, created_at_ms=base + 2,
    )
    _, expired = seed_task(
        settings, user_id=user_id, name="Broken expired",
        subscription_status=SubscriptionStatus.EXPIRED,
        attempt_status=AttemptStatus.FAILED, created_at_ms=base + 3,
    )

    all_page = client.get("/api/v2/history").json()
    failed_page = client.get("/api/v2/history", params={"status": "failed"}).json()
    expired_page = client.get("/api/v2/history", params={"status": "expired"}).json()
    completed_page = client.get("/api/v2/history", params={"status": "completed"}).json()
    cancelled_page = client.get("/api/v2/history", params={"status": "cancelled"}).json()

    assert all_page["total"] == 4
    assert failed_page["total"] == 2
    assert {item["id"]: item["status"] for item in failed_page["items"]} == {
        failed: "failed",
        expired: "expired",
    }
    assert [item["id"] for item in expired_page["items"]] == [expired]
    assert [item["id"] for item in completed_page["items"]] == [completed]
    assert [item["id"] for item in cancelled_page["items"]] == [cancelled]
    assert all_page["total"] == (
        completed_page["total"] + cancelled_page["total"] + failed_page["total"]
    )

    searched = client.get(
        "/api/v2/history", params={"status": "failed", "q": " BROKEN "}
    ).json()
    assert searched["total"] == 2
    assert {item["id"] for item in searched["items"]} == {failed, expired}
    only_expired = client.get(
        "/api/v2/history", params={"status": "failed", "q": "expired"}
    ).json()
    assert [item["id"] for item in only_expired["items"]] == [expired]
    only_failed = client.get(
        "/api/v2/history", params={"status": "failed", "q": "failed"}
    ).json()
    assert [item["id"] for item in only_failed["items"]] == [failed]


@pytest.mark.parametrize("detached_marker", [True, False], ids=["purged", "empty-payload"])
def test_recreating_empty_source_rebuilds_payload_and_supports_new_retry(
    client: TestClient, settings: Settings, detached_marker: bool
) -> None:
    create_admin(client)
    login(client)
    backend = install_backend(client)
    uri = "https://example.com/file"
    mirror = "https://mirror.example/file"
    options = {"headers": {"X-Test": "one"}, "mirrors": [mirror]}
    created = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": uri, "options": options}]}
    ).json()["items"][0]
    old_task_id = created["task"]["id"]
    assert client.post(
        "/api/v2/tasks/cancel", json={"task_ids": [old_task_id]}
    ).json()["items"][0]["accepted"] is True
    async def expire_history() -> None:
        await client.app.state.download_history.expire(cutoff_ms=2**63 - 1)

    if client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    client.portal.call(expire_history)

    if not detached_marker:
        async def clear_marker() -> None:
            database = SQLiteDatabase(settings.database_path)
            try:
                async with database.connection() as connection:
                    await connection.execute(update(download_sources).values(detached_at_ms=None))
                    await connection.commit()
            finally:
                await database.close()

        asyncio.run(clear_marker())

    recreated = client.post(
        "/api/v2/tasks", json={"tasks": [{"uri": uri, "options": options}]}
    )
    assert recreated.status_code == 200, recreated.text
    new_task = recreated.json()["items"][0]
    assert new_task["accepted"] is True
    new_task_id = new_task["task"]["id"]
    expected_payload = {
        "uris": [uri, mirror],
        "original_uris": [uri, mirror],
        "declared_size": None,
        "preflighted": True,
    }
    expected_options = {"headers": {"x-test": "one"}, "mirrors": [mirror]}
    assert backend.submit_calls[-1][0].source.payload == expected_payload
    assert backend.submit_calls[-1][0].source.options == expected_options
    assert backend.submit_calls[-1][0].source.detached_at_ms is None
    assert client.post(f"/api/v2/tasks/{old_task_id}/retry").status_code == 409

    assert client.post(
        "/api/v2/tasks/cancel", json={"task_ids": [new_task_id]}
    ).json()["items"][0]["accepted"] is True
    retried = client.post(f"/api/v2/tasks/{new_task_id}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["outcome"] == "created"
    assert backend.submit_calls[-1][0].source.payload == expected_payload

    history = client.get("/api/v2/history", params={"status": "expired"}).json()["items"]
    assert [(item["id"], item["status"]) for item in history] == [
        (old_task_id, "expired")
    ]

    async def check() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as connection:
                source = (await connection.execute(select(download_sources))).one()
                assert source.payload_json != "{}"
                assert source.detached_at_ms is None
                old_subscription = (
                    await connection.execute(
                        select(task_subscriptions).where(task_subscriptions.c.id == old_task_id)
                    )
                ).one()
                assert old_subscription.status == SubscriptionStatus.EXPIRED
                assert old_subscription.display_name == "file"
        finally:
            await database.close()

    asyncio.run(check())


def test_history_delete_scrubs_source_credentials(
    client: TestClient, settings: Settings
) -> None:
    # V22：删除历史后，不再被引用的来源 options 必须清空，明文 http-passwd 不得随库长期留存。
    admin = create_admin(client)
    login(client)
    user_id = int(admin["id"])
    base = _now_ms()
    _, secret = seed_task(
        settings, user_id=user_id, name="secret", subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED, created_at_ms=base,
    )
    _, kept = seed_task(
        settings, user_id=user_id, name="kept", subscription_status=SubscriptionStatus.COMPLETED,
        attempt_status=AttemptStatus.COMPLETED, created_at_ms=base + 1,
    )
    options = '{"http-user":"alice","http-passwd":"hunter2"}'

    async def plant() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as connection:
                await connection.execute(update(download_sources).values(options_json=options))
                await connection.commit()
        finally:
            await database.close()

    asyncio.run(plant())
    assert client.get("/api/v2/history").json()["total"] == 2
    deleted = client.request("DELETE", "/api/v2/history", json={"task_ids": [secret]})
    assert deleted.status_code == 200
    assert [item["accepted"] for item in deleted.json()["items"]] == [True]
    history = client.get("/api/v2/history").json()
    assert history["total"] == 1
    assert [(item["id"], item["name"]) for item in history["items"]] == [(kept, "kept")]

    async def check() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as connection:
                scrubbed, untouched = (
                    await connection.execute(
                        select(download_sources.c.options_json, download_sources.c.detached_at_ms)
                        .join(
                            download_attempts,
                            download_attempts.c.source_id == download_sources.c.id,
                        )
                        .order_by(download_attempts.c.id)
                    )
                ).all()
                assert scrubbed.options_json == "{}"
                assert scrubbed.detached_at_ms is not None
                assert untouched.options_json == options
                assert untouched.detached_at_ms is None
        finally:
            await database.close()

    asyncio.run(check())

