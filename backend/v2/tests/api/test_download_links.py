"""临时下载链接契约：签发逐项语义、免 Cookie 下载、Range/HEAD、失效与错误分层。"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from aria2deck.api.download_headers import DOWNLOAD_CONTENT_TYPE, content_disposition
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import OTHER_PASSWORD, THIRD_PASSWORD, login
from tests.api.test_download_limit import (
    _body,
    _bootstrap_admin,
    _call,
    _held_first_response,
    _post_json,
    _scope,
    _session_cookie,
    _status,
    _tighten_limits,
)
from tests.api.test_files import remove_reference, seed_directory, seed_file, setup_users

EXPIRED_BODY = {"error": {"code": "unauthenticated", "message": "链接已失效"}}
LINK_EXPIRED_MS = 13 * 3600 * 1000
SESSION_COOKIE = "aria2deck_v2_session"


def _issue(client: TestClient, entries: list[dict[str, Any]]) -> dict[str, Any]:
    response = client.post("/api/v2/files/download-links", json={"entries": entries})
    assert response.status_code == 200, response.text
    return response.json()


def _link(client: TestClient, file_id: int, path: str | None = None) -> str:
    entry: dict[str, Any] = {"file_id": file_id}
    if path is not None:
        entry["path"] = path
    [item] = _issue(client, [entry])["links"]
    assert item["error"] is None, item
    return str(item["url"])


def _filename_star(disposition: str) -> str:
    marker = "filename*=UTF-8''"
    assert marker in disposition, disposition
    return unquote(disposition.split(marker, 1)[1])


def _api_token(app: FastAPI, settings: Settings, user_id: int) -> str:
    credentials = app.state.account_service.credentials
    raw = credentials.new_api_token()

    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await AccountRepository(uow.connection).create_api_token(
                    user_id=user_id,
                    name="cli",
                    token_digest=credentials.digest_api_token(raw),
                    prefix=raw[:12],
                    now_ms=1,
                )
        finally:
            await database.close()

    asyncio.run(write())
    return raw


def _set_deletion_state(settings: Settings, content_id: int, state: str) -> None:
    async def write() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                await uow.connection.execute(
                    text("UPDATE content_objects SET deletion_state = :state WHERE id = :id"),
                    {"state": state, "id": content_id},
                )
        finally:
            await database.close()

    asyncio.run(write())


# ---------- 签发契约 ----------


def test_issue_returns_relative_urls_named_after_library_entries(
    client: TestClient, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, report = seed_file(settings, user_id=user_id, index=1, name="Report.pdf", payload=b"pdf")
    _, data = seed_file(settings, user_id=user_id, index=2, name="数据 文件.bin", payload=b"bin")
    _, folder = seed_directory(
        settings,
        user_id=user_id,
        index=3,
        entries=[("", "docs", "directory", 0), ("docs", "child.bin", "file", 4)],
        payload_path="objects/directory-3/docs/child.bin",
        payload=b"abcd",
    )

    body = _issue(client, [{"file_id": report}, {"file_id": data}, {"file_id": folder, "path": "docs/child.bin"}])

    assert [item["index"] for item in body["links"]] == [0, 1, 2]
    assert [item["error"] for item in body["links"]] == [None, None, None]
    assert [item["filename"] for item in body["links"]] == [
        "Report.pdf",
        "数据 文件.bin",
        "child.bin",
    ]
    urls = [item["url"] for item in body["links"]]
    assert all(url.startswith("/api/v2/dl/") for url in urls)
    assert urls[0].endswith("/Report.pdf")
    assert urls[1].endswith("/" + quote("数据 文件.bin", safe=""))
    assert urls[2].endswith("/child.bin")
    assert len(set(urls)) == 3

    # 再次签发得到新 token：弹窗关闭后重开即换一批链接。
    assert _link(client, report) != urls[0]


def test_issue_reports_per_item_failures_without_aborting(
    client: TestClient, settings: Settings
) -> None:
    admin_id, user_id = setup_users(client)
    _, mine = seed_file(settings, user_id=user_id, index=1, payload=b"mine")
    _, theirs = seed_file(settings, user_id=admin_id, index=2, payload=b"theirs")
    _, folder = seed_directory(
        settings, user_id=user_id, index=3, entries=[("", "docs", "directory", 0), ("docs", "a.bin", "file", 1)]
    )

    body = _issue(
        client,
        [
            {"file_id": 999999},
            {"file_id": theirs},
            {"file_id": folder},
            {"file_id": mine, "path": "nested/x"},
            {"file_id": folder, "path": "../escape"},
            {"file_id": folder, "path": "docs"},
            {"file_id": folder, "path": "missing.bin"},
            {"file_id": mine},
        ],
    )
    items = body["links"]

    assert [item["index"] for item in items] == list(range(8))
    assert [(item["error"]["code"], item["error"]["message"]) for item in items[:7]] == [
        ("not_found", "用户文件不存在"),
        ("not_found", "用户文件不存在"),  # 他人文件按不存在处理，不泄露归属。
        ("invalid_input", "目录不能整体下载"),
        ("invalid_input", "文件不包含子路径"),
        ("invalid_input", "内容路径包含非法层级"),
        ("invalid_input", "目录条目不能整体下载"),
        ("not_found", "目录条目不存在"),
    ]
    assert all(item["url"] is None and item["filename"] is None for item in items[:7])
    assert items[7] == {"index": 7, "url": items[7]["url"], "filename": "file-1", "error": None}
    assert items[7]["url"].startswith("/api/v2/dl/")


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [{"file_id": 1}] * 201,
        [{"file_id": 0}],
        [{"file_id": 1, "path": "x" * 1025}],
        [{"file_id": 1, "extra": True}],
    ],
)
def test_issue_validates_request_shape(client: TestClient, entries: list[dict[str, Any]]) -> None:
    setup_users(client)
    response = client.post("/api/v2/files/download-links", json={"entries": entries})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"


def test_issue_requires_browser_session(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    admin_id, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"secret")
    payload = {"entries": [{"file_id": file_id}]}

    assert TestClient(app).post("/api/v2/files/download-links", json=payload).status_code == 401

    token = _api_token(app, settings, user_id)
    refused = TestClient(app).post(
        "/api/v2/files/download-links", json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "permission_denied"

    user_cookie = client.cookies.get(SESSION_COOKIE)
    login(client)  # 管理员冻结用户：会话被撤销，旧会话再签发整个请求 401。
    assert client.patch(f"/api/v2/users/{user_id}", json={"status": "frozen"}).status_code == 200
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, user_cookie)
    frozen = client.post("/api/v2/files/download-links", json=payload)
    assert frozen.status_code == 401
    assert admin_id > 0


# ---------- 下载契约 ----------


def test_download_by_link_needs_no_cookie_and_sets_headers(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    payload = bytes(range(256)) * 4  # 1 KiB
    _, file_id = seed_file(settings, user_id=user_id, index=1, name="数据 文件.bin", payload=payload)
    url = _link(client, file_id)
    anon = TestClient(app)

    full = anon.get(url)
    assert full.status_code == 200
    assert full.content == payload
    assert full.headers["content-length"] == str(len(payload))
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-type"] == DOWNLOAD_CONTENT_TYPE
    disposition = full.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert 'filename="file.bin"' in disposition  # 非 ASCII 名的回退保留扩展名。
    assert _filename_star(disposition) == "数据 文件.bin"

    # filename 段只用于下载器命名，不参与查找：改名后旧链接仍可下载。
    renamed = url.rsplit("/", 1)[0] + "/whatever-name.txt"
    assert anon.get(renamed).content == payload


def test_download_by_link_supports_full_range_matrix(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    payload = bytes(range(256)) * 4  # 1 KiB
    _, file_id = seed_file(settings, user_id=user_id, index=1, name="report.bin", payload=payload)
    _, folder = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[("", "docs", "directory", 0), ("docs", "child.bin", "file", 4)],
        payload_path="objects/directory-2/docs/child.bin",
        payload=b"abcd",
    )
    url = _link(client, file_id)
    entry_url = _link(client, folder, "docs/child.bin")
    anon = TestClient(app)

    partial = anon.get(url, headers={"Range": "bytes=2-5"})
    assert partial.status_code == 206
    assert partial.content == payload[2:6]
    assert partial.headers["content-range"] == f"bytes 2-5/{len(payload)}"
    assert partial.headers["content-length"] == "4"
    assert partial.headers["content-type"] == DOWNLOAD_CONTENT_TYPE

    open_end = anon.get(url, headers={"Range": "bytes=1000-"})
    assert open_end.status_code == 206
    assert open_end.content == payload[1000:]
    assert open_end.headers["content-range"] == f"bytes 1000-{len(payload) - 1}/{len(payload)}"

    suffix = anon.get(url, headers={"Range": "bytes=-3"})
    assert suffix.status_code == 206 and suffix.content == payload[-3:]

    whole = anon.get(url, headers={"Range": "bytes=0-"})
    assert whole.status_code == 206 and whole.content == payload
    assert whole.headers["content-length"] == str(len(payload))

    truncated_end = anon.get(url, headers={"Range": f"bytes=0-{len(payload) + 50}"})
    assert truncated_end.status_code == 206 and truncated_end.content == payload

    for fallback_header in ("items=0-1", "bytes=0-1,5-6"):
        fallback = anon.get(url, headers={"Range": fallback_header})
        assert fallback.status_code == 200
        assert fallback.content == payload

    invalid = anon.get(url, headers={"Range": "bytes=99999-"})
    assert invalid.status_code == 416
    assert invalid.json()["error"]["code"] == "range_not_satisfiable"
    assert "content-range" not in invalid.headers

    entry = anon.get(entry_url)
    assert entry.status_code == 200
    assert entry.content == b"abcd"
    assert _filename_star(entry.headers["content-disposition"]) == "child.bin"


def test_head_by_link_returns_headers_without_body_and_releases_leases(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    payload = b"0123456789"
    content_id, file_id = seed_file(settings, user_id=user_id, index=1, name="a.bin", payload=payload)
    url = _link(client, file_id)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"download_connection_limits": {"authenticated_per_file_connections": 1}}
    ).status_code == 200
    anon = TestClient(app)

    head = anon.head(url)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == "10"
    assert head.headers["content-type"] == DOWNLOAD_CONTENT_TYPE
    assert head.headers["accept-ranges"] == "bytes"
    assert _filename_star(head.headers["content-disposition"]) == "a.bin"

    partial = anon.head(url, headers={"Range": "bytes=2-4"})
    assert partial.status_code == 206
    assert partial.content == b""
    assert partial.headers["content-range"] == "bytes 2-4/10"

    # HEAD 不占住连接档与读租约：per_file=1 下紧接着的 GET 仍 200。
    assert anon.get(url).content == payload
    assert app.state.library_download.leases.in_flight(content_id) == 0


def test_download_rejects_forged_expired_and_evicted_links_identically(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"secret")
    store = app.state.download_link_store
    forged_url = "/api/v2/dl/" + "x" * 43 + "/a.bin"
    anon = TestClient(app)

    expiring_url = _link(client, file_id)
    real_clock = store.clock_ms
    store.clock_ms = lambda: real_clock() + LINK_EXPIRED_MS  # type: ignore[assignment, union-attr]

    evicted_url = _link(client, file_id)  # 在未来时刻签发，本身未过期。
    store.capacity = 1
    assert _link(client, file_id)  # 容量 1：上一条被 LRU 淘汰。

    forged = anon.get(forged_url)
    assert forged.status_code == 401
    assert forged.json() == EXPIRED_BODY
    expired = anon.get(expiring_url)
    assert expired.status_code == 401
    assert expired.json() == EXPIRED_BODY
    evicted = anon.get(evicted_url)
    assert evicted.status_code == 401
    assert evicted.json() == EXPIRED_BODY
    # HEAD 无响应体（HTTP 语义），只看状态码与 Content-Length。
    forged_head = anon.head(forged_url)
    assert forged_head.status_code == 401
    assert forged_head.content == b""
    assert forged_head.headers["content-length"] == str(len(forged.content))


def test_download_slides_idle_window_and_caps_at_max_lifetime(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"slide")
    url = _link(client, file_id)
    store = app.state.download_link_store
    issued_at = store.clock_ms()
    anon = TestClient(app)

    store.clock_ms = lambda: issued_at + 29 * 60 * 1000  # type: ignore[assignment, union-attr]
    assert anon.get(url).status_code == 200
    # 命中即滑动：29 + 29 = 58 分钟仍有效（不滑动的话 30 分钟就失效了）。
    store.clock_ms = lambda: issued_at + 58 * 60 * 1000  # type: ignore[assignment, union-attr]
    assert anon.get(url).status_code == 200
    # 持续使用最晚 12 小时必然失效。
    store.clock_ms = lambda: issued_at + 12 * 3600 * 1000  # type: ignore[assignment, union-attr]
    assert anon.get(url).json() == EXPIRED_BODY


def test_download_returns_404_for_deleted_file_and_409_while_deleting(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    removed_content, removed = seed_file(settings, user_id=user_id, index=1, payload=b"gone")
    deleting_content, deleting = seed_file(settings, user_id=user_id, index=2, payload=b"busy")
    removed_url = _link(client, removed)
    deleting_url = _link(client, deleting)
    anon = TestClient(app)

    remove_reference(settings, user_id=user_id, file_id=removed)
    missing = anon.get(removed_url)
    assert missing.status_code == 404
    assert missing.json() == {"error": {"code": "not_found", "message": "用户文件不存在"}}

    _set_deletion_state(settings, deleting_content, "pending_delete")
    busy = anon.get(deleting_url)
    assert busy.status_code == 409
    assert busy.json() == {"error": {"code": "content_pending_delete", "message": "内容正在删除，不能下载"}}
    assert removed_content != deleting_content


async def test_download_by_link_counts_against_authenticated_user_and_file_limits(
    app: FastAPI, settings: Settings
) -> None:
    async with app.router.lifespan_context(app):
        admin_cookie = await _bootstrap_admin(app)
        user = await _post_json(
            app, "/api/v2/users", {"username": "user", "password": OTHER_PASSWORD}, cookie=admin_cookie
        )
        assert _status(user) == 201
        user_id = int(json.loads(_body(user))["id"])
        _, file_id = await asyncio.to_thread(
            seed_file, settings, user_id=user_id, index=1, payload=b"payload-1" * 512
        )
        await _tighten_limits(app, admin_cookie, {"authenticated_per_user_connections": 1})
        user_login = await _post_json(
            app, "/api/v2/auth/login", {"username": "user", "password": OTHER_PASSWORD}
        )
        issued = await _post_json(
            app,
            "/api/v2/files/download-links",
            {"entries": [{"file_id": file_id}]},
            cookie=_session_cookie(user_login),
        )
        assert _status(issued) == 200
        path = str(json.loads(_body(issued))["links"][0]["url"])

        first_task, gate = await _held_first_response(app, _scope(app, path))

        second = await _call(app, _scope(app, path))
        assert _status(second) == 429
        assert "当前账号的下载连接数已达上限" in _body(second)  # 认证档，不是匿名池。

        gate.set()
        await asyncio.wait_for(first_task, timeout=5.0)

        third = await _call(app, _scope(app, path))
        assert _status(third) == 200


# ---------- R11 用户状态联动失效 ----------


def test_freeze_invalidates_links_and_unfreeze_does_not_revive_them(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    admin_id, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"frozen")
    url = _link(client, file_id)
    anon = TestClient(app)
    assert anon.get(url).status_code == 200

    login(client)  # 管理员冻结：旧链接立即 401。
    assert client.patch(f"/api/v2/users/{user_id}", json={"status": "frozen"}).status_code == 200
    assert anon.get(url).json() == EXPIRED_BODY

    # 解冻后旧链接仍 401：冻结时已被清空，不是只靠准入校验拦状态。
    assert client.patch(f"/api/v2/users/{user_id}", json={"status": "active"}).status_code == 200
    assert anon.get(url).json() == EXPIRED_BODY
    assert app.state.download_link_store.revoke_user(user_id) == 0

    login(client, "user", OTHER_PASSWORD)  # 重新登录后重新签发即可恢复。
    assert anon.get(_link(client, file_id)).status_code == 200
    assert admin_id > 0


def test_password_change_and_reset_invalidate_links_but_relogin_does_not(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"rotated")
    url = _link(client, file_id)
    anon = TestClient(app)

    # 同一用户换设备重新登录：旧链接仍可用（登录不是凭证变更；它会踢掉本端旧会话）。
    other_device = TestClient(app)
    login(other_device, "user", OTHER_PASSWORD)
    assert anon.get(url).status_code == 200

    changed = other_device.post(
        "/api/v2/auth/password",
        json={"old_password": OTHER_PASSWORD, "new_password": THIRD_PASSWORD},
    )
    assert changed.status_code == 200
    assert anon.get(url).json() == EXPIRED_BODY

    reset_url = _link(other_device, file_id)  # 改密后的新会话签发。
    login(client)  # 管理员随机重置密码同样递增凭证代数。
    assert client.post(f"/api/v2/users/{user_id}/password-reset").status_code == 200
    assert anon.get(reset_url).json() == EXPIRED_BODY


def test_deleting_user_invalidates_links(client: TestClient, app: FastAPI, settings: Settings) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"deleted")
    url = _link(client, file_id)

    login(client)
    assert client.delete(f"/api/v2/users/{user_id}").status_code == 202

    assert TestClient(app).get(url).json() == EXPIRED_BODY
    assert app.state.download_link_store.revoke_user(user_id) == 0  # DELETED 事件已清空。


# ---------- 响应头 ----------


@pytest.mark.parametrize(
    "name, expected_fallback",
    [
        ("Report.pdf", "Report.pdf"),
        ("report (1).pdf", "report (1).pdf"),
        ("数据 文件.bin", "file.bin"),
        ("v2 报告.pdf", "v2.pdf"),
        ("报告", "file-7"),
        (".报告", "file-7"),
        ('a"b\\c.bin', "a_b_c.bin"),
    ],
)
def test_content_disposition_ascii_fallback_keeps_extension(name: str, expected_fallback: str) -> None:
    disposition = content_disposition(name, fallback_id=7)
    assert disposition == (
        f"attachment; filename=\"{expected_fallback}\"; filename*=UTF-8''{quote(name, safe='')}"
    )
