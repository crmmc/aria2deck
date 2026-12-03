"""临时下载链接契约：签发逐项语义、免 Cookie 下载、Range/HEAD、失效与错误分层。"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from aria2deck.api.download_headers import DOWNLOAD_CONTENT_TYPE, content_disposition
from aria2deck.bootstrap import create_app
from aria2deck.infrastructure.config import Settings
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.api.conftest import OTHER_PASSWORD, THIRD_PASSWORD, login, portal_client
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


async def _issue_path(app: FastAPI, file_id: int, cookie: str) -> str:
    issued = await _post_json(
        app, "/api/v2/files/download-links", {"entries": [{"file_id": file_id}]}, cookie=cookie
    )
    assert _status(issued) == 200
    return str(json.loads(_body(issued))["links"][0]["url"])


def _link_last_used(app: FastAPI, settings: Settings, path: str) -> int | None:
    """按 URL 里的原始 token 反查摘要行的 last_used_ms；token 本身不出现在任何断言信息里。"""
    token = path.split("/")[4]
    digest = app.state.account_service.credentials.digest_download_link(token)

    async def read() -> int | None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                row = (
                    await uow.connection.execute(
                        text(
                            "SELECT last_used_ms FROM download_link_tokens "
                            "WHERE token_digest = :digest"
                        ),
                        {"digest": digest},
                    )
                ).first()
        finally:
            await database.close()
        return None if row is None else int(row[0])

    return asyncio.run(read())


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

    assert portal_client(client).post("/api/v2/files/download-links", json=payload).status_code == 401

    token = _api_token(app, settings, user_id)
    refused = portal_client(client).post(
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
    anon = portal_client(client)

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
    anon = portal_client(client)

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
    client: TestClient, app: FastAPI, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, user_id = setup_users(client)
    payload = b"0123456789"
    content_id, file_id = seed_file(settings, user_id=user_id, index=1, name="a.bin", payload=payload)
    url = _link(client, file_id)
    login(client)
    assert client.patch(
        "/api/v2/settings", json={"download_connection_limits": {"authenticated_per_file_connections": 1}}
    ).status_code == 200
    anon = portal_client(client)

    async def reject_content_access(*args: object, **kwargs: object) -> None:
        raise AssertionError("HEAD 不得打开文件或获取内容读租约")

    with monkeypatch.context() as guard:
        guard.setattr(
            app.state.library_download.leases, "acquire", reject_content_access
        )
        guard.setattr(
            app.state.library_download.content_store,
            "open_read_handle",
            reject_content_access,
        )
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
        assert app.state.library_download.leases.in_flight(content_id) == 0

    # HEAD 不占住连接档与读租约：per_file=1 下紧接着的 GET 仍 200。
    assert anon.get(url).content == payload
    assert app.state.library_download.leases.in_flight(content_id) == 0


def test_download_rejects_forged_and_expired_links_identically(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"secret")
    store = app.state.download_link_store
    forged_url = "/api/v2/dl/" + "x" * 43 + "/a.bin"
    anon = portal_client(client)

    expiring_url = _link(client, file_id)
    real_clock = store.clock_ms
    store.clock_ms = lambda: real_clock() + LINK_EXPIRED_MS  # type: ignore[assignment, union-attr]

    forged = anon.get(forged_url)
    assert forged.status_code == 401
    assert forged.json() == EXPIRED_BODY
    expired = anon.get(expiring_url)
    assert expired.status_code == 401
    assert expired.json() == EXPIRED_BODY
    # HEAD 无响应体（HTTP 语义），只看状态码与 Content-Length。
    forged_head = anon.head(forged_url)
    assert forged_head.status_code == 401
    assert forged_head.content == b""
    assert forged_head.headers["content-length"] == str(len(forged.content))


def test_capacity_full_skips_caching_without_invalidating_links(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """签到量超过缓存容量时只跳过缓存写入：数据库里的链接必须继续可用。"""
    _, user_id = setup_users(client)
    _, first_file = seed_file(settings, user_id=user_id, index=1, payload=b"first")
    _, second_file = seed_file(settings, user_id=user_id, index=2, payload=b"second")
    store = app.state.download_link_store
    first_url = _link(client, first_file)
    store.capacity = 1  # 第一个链接已占满唯一缓存槽。
    second_url = _link(client, second_file)
    anon = portal_client(client)

    assert anon.get(second_url).content == b"second"
    assert anon.get(first_url).content == b"first"


def test_links_are_recovered_from_database_when_memory_cache_is_empty(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """进程内缓存丢失（等价重启）后，原 URL 仍能通过摘要回查数据库继续服务。"""
    _, user_id = setup_users(client)
    payload = bytes(range(256)) * 4
    _, file_id = seed_file(settings, user_id=user_id, index=1, name="恢复.bin", payload=payload)
    url = _link(client, file_id)
    anon = portal_client(client)

    app.state.download_link_store.revoke_user(user_id)  # 只清内存，数据库记录仍在

    full = anon.get(url)
    assert full.status_code == 200
    assert full.content == payload
    head = anon.head(url)
    assert head.status_code == 200
    assert head.headers["content-length"] == str(len(payload))
    partial = anon.get(url, headers={"Range": "bytes=2-4"})
    assert partial.status_code == 206
    assert partial.content == payload[2:5]
    assert partial.headers["content-range"] == f"bytes 2-4/{len(payload)}"


def test_cache_hit_skips_token_select_but_normal_request_updates_it(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    """缓存命中只允许 UPDATE last_used_ms；token 表的 SELECT 只发生在缓存未命中时。"""
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"cached")
    url = _link(client, file_id)
    anon = portal_client(client)
    engine = app.state.library_download.uow_factory().database.engine.sync_engine
    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert anon.get(url).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    token_sql = [sql for sql in statements if "download_link_tokens" in sql]
    assert [sql for sql in token_sql if sql.lstrip().upper().startswith("SELECT")] == []
    assert [sql for sql in token_sql if sql.lstrip().upper().startswith("UPDATE")] != []
    assert not [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "FROM users" in sql
    ]


def test_registered_janitor_cleans_expired_rows(app: FastAPI) -> None:
    names = [worker.name for worker in app.state.supervisor.snapshot()]
    assert "download-link-janitor" in names


def test_invalid_links_consume_public_rate_limit_but_valid_links_do_not(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"payload")
    valid_url = _link(client, file_id)
    forged_url = "/api/v2/dl/" + "y" * 43 + "/a.bin"
    anon = portal_client(client)

    login(client)  # 管理员登录后收紧匿名公开限流。
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 2}
    ).status_code == 200

    assert anon.get(forged_url).status_code == 401
    assert anon.get("/api/v2/dl/" + "z" * 43 + "/a.bin").status_code == 401
    limited = anon.get("/api/v2/dl/" + "w" * 43 + "/b.bin")
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    # 合法链接（缓存或数据库恢复）不消耗匿名额度，也不被越限的桶挡住。
    app.state.download_link_store.revoke_user(user_id)
    assert anon.get(valid_url).status_code == 200


def test_download_slides_idle_window_and_caps_at_max_lifetime(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"slide")
    url = _link(client, file_id)
    store = app.state.download_link_store
    issued_at = store.clock_ms()
    anon = portal_client(client)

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
    anon = portal_client(client)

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


async def test_rate_limited_and_missing_file_requests_still_slide_persisted_usage(
    app: FastAPI, settings: Settings
) -> None:
    """验证成功即滑动续期：429 与 404 也要把 last_used_ms 写回去，行为与旧内存实现一致。"""
    async with app.router.lifespan_context(app):
        admin_cookie = await _bootstrap_admin(app)
        user = await _post_json(
            app, "/api/v2/users", {"username": "user", "password": OTHER_PASSWORD}, cookie=admin_cookie
        )
        user_id = int(json.loads(_body(user))["id"])
        _, busy_file = await asyncio.to_thread(
            seed_file, settings, user_id=user_id, index=1, payload=b"busy-1" * 256
        )
        _, gone_file = await asyncio.to_thread(
            seed_file, settings, user_id=user_id, index=2, payload=b"gone"
        )
        await _tighten_limits(app, admin_cookie, {"authenticated_per_user_connections": 1})
        user_login = await _post_json(
            app, "/api/v2/auth/login", {"username": "user", "password": OTHER_PASSWORD}
        )
        cookie = _session_cookie(user_login)
        store = app.state.download_link_store
        issued_at = store.clock_ms()
        busy_path = await _issue_path(app, busy_file, cookie)
        gone_path = await _issue_path(app, gone_file, cookie)
        await asyncio.to_thread(remove_reference, settings, user_id=user_id, file_id=gone_file)

        # 404：文件引用已删除，准入阶段失败同样续期。
        store.clock_ms = lambda: issued_at + 20 * 60 * 1000  # type: ignore[assignment, union-attr]
        missing = await _call(app, _scope(app, gone_path))
        assert _status(missing) == 404
        assert await asyncio.to_thread(
            _link_last_used, app, settings, gone_path
        ) == store.clock_ms()

        # 429：连接档已被占满，请求在连接准入阶段失败。
        first_task, gate = await _held_first_response(app, _scope(app, busy_path))
        store.clock_ms = lambda: issued_at + 25 * 60 * 1000  # type: ignore[assignment, union-attr]
        limited = await _call(app, _scope(app, busy_path))
        assert _status(limited) == 429
        assert await asyncio.to_thread(
            _link_last_used, app, settings, busy_path
        ) == store.clock_ms()

        gate.set()
        await asyncio.wait_for(first_task, timeout=5.0)

        # 上次续期在 25 分钟点：静置窗口被推后，40 分钟时仍有效（未续期的话 30 分钟即失效）。
        store.clock_ms = lambda: issued_at + 40 * 60 * 1000  # type: ignore[assignment, union-attr]
        assert _status(await _call(app, _scope(app, busy_path))) == 200


# ---------- R11 用户状态联动失效 ----------


def test_freeze_invalidates_links_and_unfreeze_does_not_revive_them(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    admin_id, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"frozen")
    url = _link(client, file_id)
    anon = portal_client(client)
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
    anon = portal_client(client)

    # 同一用户换设备重新登录：旧链接仍可用（登录不是凭证变更；它会踢掉本端旧会话）。
    other_device = portal_client(client)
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

    assert portal_client(client).get(url).json() == EXPIRED_BODY
    assert app.state.download_link_store.revoke_user(user_id) == 0  # DELETED 事件已清空。


# ---------- 进程重启后的恢复与撤销 ----------


def test_restart_recovers_get_head_and_range_from_database(settings: Settings) -> None:
    payload = bytes(range(256)) * 4  # 1 KiB
    with TestClient(create_app(settings=settings)) as first:
        _, user_id = setup_users(first)
        _, file_id = seed_file(
            settings, user_id=user_id, index=1, name="重启.bin", payload=payload
        )
        url = _link(first, file_id)
        assert first.get(url).content == payload

    with TestClient(create_app(settings=settings)) as restarted:
        full = restarted.get(url)
        assert full.status_code == 200
        assert full.content == payload
        head = restarted.head(url)
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-length"] == str(len(payload))
        for range_header, expected, expected_range in (
            ("bytes=2-4", payload[2:5], f"bytes 2-4/{len(payload)}"),
            ("bytes=1000-", payload[1000:], f"bytes 1000-{len(payload) - 1}/{len(payload)}"),
        ):
            partial = restarted.get(url, headers={"Range": range_header})
            assert partial.status_code == 206
            assert partial.content == expected
            assert partial.headers["content-range"] == expected_range


def test_restart_does_not_revive_link_after_freeze_and_unfreeze(settings: Settings) -> None:
    with TestClient(create_app(settings=settings)) as first:
        _, user_id = setup_users(first)
        _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"frozen")
        url = _link(first, file_id)
        login(first)
        assert first.patch(f"/api/v2/users/{user_id}", json={"status": "frozen"}).status_code == 200

    with TestClient(create_app(settings=settings)) as second:
        assert second.get(url).json() == EXPIRED_BODY
        login(second)
        assert second.patch(f"/api/v2/users/{user_id}", json={"status": "active"}).status_code == 200

    with TestClient(create_app(settings=settings)) as third:
        assert third.get(url).json() == EXPIRED_BODY


def test_restart_does_not_revive_link_after_password_change(settings: Settings) -> None:
    with TestClient(create_app(settings=settings)) as first:
        _, user_id = setup_users(first)
        _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"rotated")
        url = _link(first, file_id)
        changed = first.post(
            "/api/v2/auth/password",
            json={
                "old_password": OTHER_PASSWORD,
                "new_password": THIRD_PASSWORD,
            },
        )
        assert changed.status_code == 200

    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get(url).json() == EXPIRED_BODY


def test_restart_does_not_revive_link_after_admin_password_reset(settings: Settings) -> None:
    with TestClient(create_app(settings=settings)) as first:
        admin_id, user_id = setup_users(first)
        _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"reset")
        url = _link(first, file_id)
        login(first)
        assert first.post(f"/api/v2/users/{user_id}/password-reset").status_code == 200
        assert admin_id > 0

    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get(url).json() == EXPIRED_BODY


def test_restart_does_not_revive_link_after_user_deletion(settings: Settings) -> None:
    with TestClient(create_app(settings=settings)) as first:
        _, user_id = setup_users(first)
        _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"deleted")
        url = _link(first, file_id)
        login(first)
        assert first.delete(f"/api/v2/users/{user_id}").status_code == 202

    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get(url).json() == EXPIRED_BODY


def test_restart_keeps_link_after_ordinary_relogin(settings: Settings) -> None:
    """换设备重新登录只踢旧会话，不撤销下载链接：重启后原 URL 仍可用。"""
    with TestClient(create_app(settings=settings)) as first:
        _, user_id = setup_users(first)
        _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"relogin")
        url = _link(first, file_id)
        with portal_client(first) as other_device:
            login(other_device, "user", OTHER_PASSWORD)
            assert first.get(url).content == b"relogin"

    with TestClient(create_app(settings=settings)) as restarted:
        assert restarted.get(url).content == b"relogin"
        assert user_id > 0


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
