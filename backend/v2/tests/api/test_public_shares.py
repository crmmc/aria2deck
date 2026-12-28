from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from urllib.parse import unquote

from fastapi.testclient import TestClient
from sqlalchemy import text

from aria2deck.bootstrap import create_app
from aria2deck.domain.shares import hash_share_password
from aria2deck.infrastructure.sqlite.bootstrap import initialize_database
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.shares import ShareRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from aria2deck.infrastructure.sqlite.upgrade import upgrade_to_current
from tests.api.conftest import OTHER_PASSWORD, create_admin, create_user, login, portal_client
from tests.api.test_files import seed_file

PASSWORD = "公开口令"  # noqa: S105  # 测试夹具口令，非凭据


def _setup(client: TestClient) -> int:
    create_admin(client)
    login(client)
    user = create_user(client)
    login(client, "user", OTHER_PASSWORD)
    return int(user["id"])


def _seed_directory(settings, user_id: int, index: int) -> int:
    root = settings.download_directory / "objects" / f"directory-{index}"
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "child.bin").write_bytes(b"abcd")

    async def write() -> int:
        from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository

        database = SQLiteDatabase(settings.database_path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                repository = ContentRepository(uow.connection)
                content_id = await repository.create_object(
                    kind="directory",
                    digest=f"{index:064x}",
                    size=4,
                    storage_path=f"objects/directory-{index}",
                    now_ms=1,
                )
                await repository.add_entry(
                    content_id=content_id, parent_path="", name="docs",
                    entry_kind="directory", size=0, now_ms=1,
                )
                await repository.add_entry(
                    content_id=content_id, parent_path="docs", name="child.bin",
                    entry_kind="file", size=4, now_ms=1,
                )
                return await repository.add_user_file(
                    user_id=user_id, content_id=content_id, display_name=f"dir-{index}", now_ms=1
                )
        finally:
            await database.close()

    return asyncio.run(write())


def _make_share(client: TestClient, file_id: int, **overrides: object) -> str:
    payload: dict[str, object] = {"user_file_id": file_id}
    payload.update(overrides)
    response = client.post("/api/v2/shares", json=payload)
    assert response.status_code == 201, response.text
    return str(response.json()["code"])


def test_public_info_no_auth_and_states(client: TestClient, settings) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=1, payload=b"payload")[1]
    code = _make_share(client, file_id, expires_in_seconds=3600, max_downloads=3, password=PASSWORD)

    anon = portal_client(client)
    info = anon.get(f"/api/s/{code}/info")
    assert info.status_code == 200
    body = info.json()
    assert (body["file_name"], body["file_size"], body["file_kind"]) == ("file-1", 7, "file")
    assert body["has_password"] is True
    assert "password_hash" not in body and PASSWORD not in info.text
    assert anon.get("/api/s/missing/info").status_code == 404

    share_id = client.get("/api/v2/shares").json()["items"][0]["id"]
    client.post("/api/v2/shares/revoke", json={"share_ids": [share_id]})
    assert anon.get(f"/api/s/{code}/info").status_code == 410
    assert anon.get(f"/api/s/{code}/info").json()["error"]["code"] == "share_revoked"


def test_verify_semantics_and_rate_limit(client: TestClient, settings) -> None:
    user_id = _setup(client)
    plain = seed_file(settings, user_id=user_id, index=1, payload=b"p")[1]
    guarded = seed_file(settings, user_id=user_id, index=2, payload=b"g")[1]
    plain_code = _make_share(client, plain)
    guarded_code = _make_share(client, guarded, expires_in_seconds=3600, password=PASSWORD)
    anon = portal_client(client)

    no_password = anon.post(f"/api/s/{plain_code}/verify", json={"password": "x"})
    assert no_password.status_code == 422
    assert no_password.json()["error"]["code"] == "invalid_input"
    wrong = anon.post(f"/api/s/{guarded_code}/verify", json={"password": "不对"})
    assert wrong.status_code == 403
    assert wrong.json()["error"]["code"] == "password_invalid"
    ok = anon.post(f"/api/s/{guarded_code}/verify", json={"password": PASSWORD})
    assert ok.status_code == 200
    assert ok.json()["access_token"]

    # 失效分享验密 410：直接把过期时间写到过去。
    async def expire() -> None:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as conn:
                await conn.execute(
                    text("UPDATE share_links SET expires_at_ms = 1 WHERE code = :c"),
                    {"c": guarded_code},
                )
                await conn.commit()
        finally:
            await database.close()

    asyncio.run(expire())
    assert anon.post(f"/api/s/{guarded_code}/verify", json={"password": PASSWORD}).status_code == 410

    fresh = _make_share(client, guarded, expires_in_seconds=3600, password=PASSWORD)
    login(client)
    client.patch("/api/v2/settings", json={"share_access_rate_limit": 1})
    login(client, "user", OTHER_PASSWORD)
    limited_client = portal_client(client, client=("203.0.113.9", 1234))  # 独立 IP 限流桶。
    assert limited_client.post(f"/api/s/{fresh}/verify", json={"password": PASSWORD}).status_code == 200
    second = limited_client.post(f"/api/s/{fresh}/verify", json={"password": PASSWORD})
    assert second.status_code == 429
    assert "Retry-After" in second.headers


def test_browse_and_query_token_ignored(client: TestClient, settings) -> None:
    user_id = _setup(client)
    dir_file = _seed_directory(settings, user_id, 2)
    file_id = seed_file(settings, user_id=user_id, index=1, payload=b"z")[1]
    dir_code = _make_share(client, dir_file)  # 无密码：凭分享码直接访问（V1 语义）。
    guarded_file = seed_file(settings, user_id=user_id, index=2, payload=b"y")[1]
    guarded_code = _make_share(client, guarded_file, password=PASSWORD)
    anon = portal_client(client)

    # 无密码分享：无 token 200；对 Bearer 内容不敏感（token 仅对有密码分享有意义）。
    entries = anon.get(f"/api/s/{dir_code}/entries")
    assert entries.status_code == 200, entries.text
    body = entries.json()
    assert body["total"] == 1
    assert [(item["name"], item["kind"]) for item in body["items"]] == [("docs", "directory")]
    nested = anon.get(f"/api/s/{dir_code}/entries", params={"path": "docs"})
    assert nested.json()["items"][0]["path"] == "docs/child.bin"
    # page 算出的 offset 超出 SQLite int64：返回空页，不能 500。
    huge = anon.get(f"/api/s/{dir_code}/entries", params={"page": 10**30})
    assert huge.status_code == 200, huge.text
    assert huge.json()["items"] == []
    assert huge.json()["total"] == 1
    assert huge.json()["page"] == 10**30
    junk = anon.get(f"/api/s/{dir_code}/entries", headers={"Authorization": "Bearer junk"})
    assert junk.status_code == 200, "无密码分享不校验 token"

    # 有密码分享：无 token 401；query token 一律忽略（含真实值）；正确 Bearer 过门后按业务语义 422（单文件）。
    assert anon.get(f"/api/s/{guarded_code}/entries").status_code == 401
    token = anon.post(f"/api/s/{guarded_code}/verify", json={"password": PASSWORD}).json()[
        "access_token"
    ]
    query = anon.get(f"/api/s/{guarded_code}/entries", params={"token": token})
    assert query.status_code == 401, "query token 必须被忽略"
    through = anon.get(
        f"/api/s/{guarded_code}/entries", headers={"Authorization": f"Bearer {token}"}
    )
    assert through.status_code == 422, "过门后单文件分享按业务语义拒绝浏览"

    # 令牌绑定单一分享码：用于其他有密码分享无效。
    other_guard = _make_share(client, file_id, password=PASSWORD)
    cross = anon.get(f"/api/s/{other_guard}/entries", headers={"Authorization": f"Bearer {token}"})
    assert cross.status_code == 401, "令牌绑定单一分享码"


def test_download_matrix_authorization_and_token_semantics(client: TestClient, settings) -> None:
    user_id = _setup(client)
    payload = b"0123456789"
    file_id = seed_file(settings, user_id=user_id, index=1, payload=payload)[1]
    dir_file = _seed_directory(settings, user_id, 3)
    code = _make_share(client, file_id, max_downloads=4)
    dir_code = _make_share(client, dir_file)
    anon = portal_client(client)

    invalid = anon.get(f"/api/s/{code}/download", headers={"Range": "bytes=99-"})
    assert invalid.status_code == 416
    assert invalid.json()["error"]["code"] == "range_not_satisfiable"
    assert _download_count(settings, code) == 0

    # 每次授权请求各计一次：四段任意 Range 后恰好用尽 max_downloads=4。
    for range_header in (None, "bytes=2-4", "bytes=-3", "items=0-1"):
        response = anon.get(
            f"/api/s/{code}/download",
            headers={} if range_header is None else {"Range": range_header},
        )
        assert response.status_code == 200
        assert response.content == b""
        assert response.headers["x-accel-redirect"] == "/_aria2deck_content/objects/file-1"
        assert "content-length" not in response.headers
        assert "content-range" not in response.headers
        assert response.headers["content-disposition"].startswith("attachment;")
    assert _download_count(settings, code) == 4

    guarded_id = seed_file(settings, user_id=user_id, index=4, payload=b"g")[1]
    guarded = _make_share(client, guarded_id, password=PASSWORD, max_downloads=3)
    assert anon.get(f"/api/s/{guarded}/download").status_code == 401
    token = anon.post(f"/api/s/{guarded}/verify", json={"password": PASSWORD}).json()[
        "access_token"
    ]
    assert anon.get(f"/api/s/{guarded}/download", params={"token": token}).status_code == 401
    guarded_get = anon.get(
        f"/api/s/{guarded}/download", headers={"Authorization": f"Bearer {token}"}
    )
    assert guarded_get.status_code == 200
    assert guarded_get.headers["x-accel-redirect"] == "/_aria2deck_content/objects/file-4"

    entry = anon.get(
        f"/api/s/{dir_code}/download",
        params={"path": "docs/child.bin"},
        headers={"Range": "bytes=1-2"},
    )
    assert entry.status_code == 200
    assert entry.headers["x-accel-redirect"] == "/_aria2deck_content/objects/directory-3/docs/child.bin"
    assert anon.get(f"/api/s/{dir_code}/download").status_code == 422

    whole = anon.get(f"/api/s/{code}/download", headers={"Range": "bytes=0-"})
    assert whole.status_code == 410
    assert whole.json()["error"]["code"] == "share_exhausted"
    exhausted = anon.get(f"/api/s/{code}/download")
    assert exhausted.status_code == 410
    assert exhausted.json()["error"]["code"] == "share_exhausted"


def test_download_rejects_malformed_ranges_with_416(client: TestClient, settings) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=31, payload=b"0123456789")[1]
    code = _make_share(client, file_id, max_downloads=2)
    anon = portal_client(client)

    for range_header in (b"bytes=abc-5", b"bytes=1.5-3", b"bytes=\xb2-5"):
        rejected = anon.get(f"/api/s/{code}/download", headers={"Range": range_header})
        assert rejected.status_code == 416, (range_header, rejected.text)
        assert rejected.json()["error"]["code"] == "range_not_satisfiable"
    assert _download_count(settings, code) == 0

    valid = anon.get(f"/api/s/{code}/download", headers={"Range": "bytes=0-3"})
    assert valid.status_code == 200
    assert valid.headers["x-accel-redirect"] == "/_aria2deck_content/objects/file-31"
    assert _download_count(settings, code) == 1


def test_form_download_uses_form_token_and_counts_download(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=10, payload=b"0123456789")[1]
    code = _make_share(client, file_id, password=PASSWORD)
    anon = portal_client(client)
    token = anon.post(f"/api/s/{code}/verify", json={"password": PASSWORD}).json()["access_token"]

    bearer = anon.get(
        f"/api/s/{code}/download", headers={"Authorization": f"Bearer {token}"}
    )
    assert bearer.status_code == 200
    form = anon.post(f"/api/s/{code}/download", data={"token": token})
    assert form.status_code == 200, form.text
    assert form.content == b""
    for header in ("x-accel-redirect", "content-disposition", "content-type"):
        assert form.headers[header] == bearer.headers[header]
    assert anon.get(f"/api/s/{code}/info").json()["download_count"] == 2

    # Range 头与 GET 同义透传，由 Nginx 结算范围。
    unsatisfiable = anon.post(
        f"/api/s/{code}/download", data={"token": token}, headers={"Range": "bytes=99-"}
    )
    assert unsatisfiable.status_code == 416
    assert unsatisfiable.json()["error"]["code"] == "range_not_satisfiable"


def test_form_download_rejects_bad_content_type_size_and_encoding(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=11, payload=b"0123456789")[1]
    code = _make_share(client, file_id)  # 无密码：被拒的请求若能穿透会直接计数
    anon = portal_client(client)
    urlencoded = {"Content-Type": "application/x-www-form-urlencoded"}
    oversized = b"token=" + b"a" * (64 * 1024)

    rejected = (
        (b"token=x", {"Content-Type": "text/plain"}, 422, "invalid_input"),
        (oversized, urlencoded, 413, "task_too_large"),
        # 判定顺序：content-type 先于体积，超限的 text/plain 仍报 422。
        (oversized, {"Content-Type": "text/plain"}, 422, "invalid_input"),
        (b"token=\xff\xfe", urlencoded, 422, "invalid_input"),
    )
    for body, headers, status, error_code in rejected:
        response = anon.post(f"/api/s/{code}/download", content=body, headers=headers)
        assert response.status_code == status, (body[:16], response.text)
        assert response.json()["error"]["code"] == error_code
        assert anon.get(f"/api/s/{code}/info").json()["download_count"] == 0


def test_form_download_takes_first_token_and_passes_path(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=12, payload=b"0123456789")[1]
    code = _make_share(client, file_id, password=PASSWORD)
    dir_file = _seed_directory(settings, user_id, 13)
    dir_code = _make_share(client, dir_file)
    anon = portal_client(client)
    urlencoded = {"Content-Type": "application/x-www-form-urlencoded"}
    token = anon.post(f"/api/s/{code}/verify", json={"password": PASSWORD}).json()["access_token"]

    missing = anon.post(f"/api/s/{code}/download", data={"path": ""})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthenticated"

    first = anon.post(
        f"/api/s/{code}/download",
        content=b"token=" + token.encode() + b"&token=bogus",
        headers=urlencoded,
    )
    assert first.status_code == 200, "重复 token 取第一个"
    reversed_order = anon.post(
        f"/api/s/{code}/download",
        content=b"token=bogus&token=" + token.encode(),
        headers=urlencoded,
    )
    assert reversed_order.status_code == 401, "重复 token 不是取任意一个"

    entry = anon.post(f"/api/s/{dir_code}/download", data={"path": "docs/child.bin"})
    assert entry.status_code == 200, entry.text
    assert (
        entry.headers["x-accel-redirect"]
        == "/_aria2deck_content/objects/directory-13/docs/child.bin"
    )


def _download_count(settings, code: str) -> int:
    async def read() -> int:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as conn:
                return int(
                    (
                        await conn.execute(
                            text("SELECT download_count FROM share_links WHERE code = :code"),
                            {"code": code},
                        )
                    ).scalar_one()
                )
        finally:
            await database.close()

    return asyncio.run(read())


def test_range_segments_each_consume_a_download(client: TestClient, settings) -> None:
    user_id = _setup(client)
    payload = b"0123456789"
    file_id = seed_file(settings, user_id=user_id, index=30, payload=payload)[1]
    code = _make_share(client, file_id, max_downloads=1)
    anon = portal_client(client)
    size = len(payload)

    first = anon.get(f"/api/s/{code}/download", headers={"Range": f"bytes=0-{size - 2}"})
    second = anon.get(f"/api/s/{code}/download", headers={"Range": f"bytes={size - 1}-"})

    assert first.status_code == 200
    assert second.status_code == 410
    assert second.json()["error"]["code"] == "share_exhausted"
    assert _download_count(settings, code) == 1


def test_head_and_rejections_do_not_count(client: TestClient, settings) -> None:
    user_id = _setup(client)
    payload = b"0123456789"
    file_id = seed_file(settings, user_id=user_id, index=31, payload=payload)[1]
    dir_file = _seed_directory(settings, user_id, 32)
    code = _make_share(client, file_id, max_downloads=1)
    dir_code = _make_share(client, dir_file, max_downloads=1)
    anon = portal_client(client)

    head = anon.head(
        f"/api/s/{code}/download", headers={"Range": f"bytes=0-{len(payload) - 2}"}
    )
    assert head.status_code == 200
    assert _download_count(settings, code) == 0

    out_of_range = anon.get(f"/api/s/{code}/download", headers={"Range": "bytes=99-"})
    assert out_of_range.status_code == 416
    assert _download_count(settings, code) == 0

    directory_whole = anon.get(f"/api/s/{dir_code}/download")
    assert directory_whole.status_code == 422
    assert _download_count(settings, dir_code) == 0

    bad_form = anon.post(
        f"/api/s/{code}/download",
        content=b"token=x",
        headers={"Content-Type": "text/plain"},
    )
    assert bad_form.status_code == 422
    assert _download_count(settings, code) == 0

    full = anon.get(f"/api/s/{code}/download")
    assert full.status_code == 200
    assert _download_count(settings, code) == 1

    partial_entry = anon.get(
        f"/api/s/{dir_code}/download",
        params={"path": "docs/child.bin"},
        headers={"Range": "bytes=0-1"},
    )
    assert partial_entry.status_code == 200
    assert _download_count(settings, dir_code) == 1


def test_same_password_on_ten_shares_stores_ten_distinct_hashes(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=33, payload=b"same")[1]
    codes = [_make_share(client, file_id, password=PASSWORD) for _ in range(10)]

    async def read_hashes() -> dict[str, str]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as conn:
                rows = (
                    await conn.execute(text("SELECT code, password_hash FROM share_links"))
                ).all()
                return {str(code): str(stored) for code, stored in rows}
        finally:
            await database.close()

    hashes = asyncio.run(read_hashes())
    assert set(hashes) == set(codes)
    assert all(
        stored.startswith("pbkdf2_sha256$120000$") and PASSWORD not in stored
        for stored in hashes.values()
    )
    assert all(
        hashes[code] != hashlib.sha256(f"{code}\0{PASSWORD}".encode()).hexdigest()
        for code in codes
    )
    assert len(set(hashes.values())) == 10


def test_upgrade_revokes_legacy_password_shares_public_routes(settings, tmp_path) -> None:
    db_path = tmp_path / "legacy-v2.db"
    legacy_code = "legacy01"
    new_code = "fresh001"

    async def seed_and_upgrade() -> None:
        database = SQLiteDatabase(db_path)
        try:
            await initialize_database(database)
            async with SQLiteUnitOfWork(database) as uow:
                user_id = await AccountRepository(uow.connection).create_user(
                    username="owner",
                    password_hash="ab" * 32,
                    is_admin=True,
                    quota_bytes=1_000_000,
                    now_ms=1,
                )
                content = ContentRepository(uow.connection)
                content_id = await content.create_object(
                    kind="file",
                    digest="cd" * 32,
                    size=10,
                    storage_path="objects/legacy-test",
                    now_ms=1,
                )
                file_id = await content.add_user_file(
                    user_id=user_id,
                    content_id=content_id,
                    display_name="a.bin",
                    now_ms=1,
                )
                shares = ShareRepository(uow.connection)
                legacy_sha = hashlib.sha256(f"{legacy_code}\0{PASSWORD}".encode()).hexdigest()
                await shares.create_share(
                    user_id=user_id, user_file_id=file_id, code=legacy_code,
                    password_hash=legacy_sha, expires_at_ms=None, max_downloads=None, now_ms=1,
                )
                await shares.create_share(
                    user_id=user_id, user_file_id=file_id, code=new_code,
                    password_hash=hash_share_password(new_code, PASSWORD),
                    expires_at_ms=None, max_downloads=None, now_ms=1,
                )
                await uow.connection.execute(
                    # 回到 (8,1) 触发 (8,2) 撤销步骤重跑；当前结构已是程序版本，后续步骤靠幂等性通过
                    text("UPDATE schema_meta SET schema_version = 8, schema_minor = 1 WHERE id = 1")
                )
        finally:
            await database.close()
        await upgrade_to_current(db_path)

    asyncio.run(seed_and_upgrade())

    app = create_app(settings=replace(settings, database_path=db_path))
    with TestClient(app) as anon:
        for response in (
            anon.get(f"/api/s/{legacy_code}/info"),
            anon.post(f"/api/s/{legacy_code}/verify", json={"password": PASSWORD}),
            anon.get(f"/api/s/{legacy_code}/download"),
        ):
            assert response.status_code == 410, response.text
            assert response.json()["error"]["code"] == "share_revoked"

        fresh_verify = anon.post(f"/api/s/{new_code}/verify", json={"password": PASSWORD})
        assert fresh_verify.status_code == 200
        assert fresh_verify.json()["access_token"]


def test_public_head_has_the_same_authorization_without_counting_download(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=5, payload=b"head")[1]
    code = _make_share(client, file_id, max_downloads=1)
    anon = portal_client(client)

    head = anon.head(f"/api/s/{code}/download", headers={"Range": "bytes=1-2"})
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["x-accel-redirect"] == "/_aria2deck_content/objects/file-5"
    assert anon.get(f"/api/s/{code}/info").json()["download_count"] == 0
    assert anon.get(f"/api/s/{code}/download").status_code == 200
    assert anon.get(f"/api/s/{code}/download").status_code == 410


def test_public_rate_limit_covers_every_share_route(client: TestClient, settings) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=1, payload=b"payload")[1]
    directory_id = _seed_directory(settings, user_id, 20)
    file_code = _make_share(client, file_id)
    guarded_code = _make_share(client, file_id, password=PASSWORD)
    directory_code = _make_share(client, directory_id)
    login(client)
    assert (
        client.patch("/api/v2/settings", json={"public_api_rate_limit": 1}).status_code
        == 200
    )

    requests = (
        lambda anon: anon.get(f"/api/s/{file_code}/info"),
        lambda anon: anon.post(f"/api/s/{guarded_code}/verify", json={"password": PASSWORD}),
        lambda anon: anon.get(f"/api/s/{directory_code}/entries"),
        lambda anon: anon.get(f"/api/s/{file_code}/download"),
        lambda anon: anon.post(f"/api/s/{file_code}/download", data={"token": ""}),
    )
    for index, request in enumerate(requests):
        anon = portal_client(client, client=(f"198.51.100.{30 + index}", 4321))
        first = request(anon)
        assert first.status_code == 200, first.text
        limited = request(anon)
        assert limited.status_code == 429, limited.text
        assert limited.json()["error"]["code"] == "rate_limited"
        assert "Retry-After" in limited.headers


def test_info_and_entries_are_rate_limited_by_ip(client: TestClient, settings) -> None:
    user_id = _setup(client)
    dir_file = _seed_directory(settings, user_id, 9)
    code = _make_share(client, dir_file)
    login(client)
    client.patch("/api/v2/settings", json={"share_access_rate_limit": 1})
    login(client, "user", OTHER_PASSWORD)
    limited = portal_client(client, client=("198.51.100.8", 3333))

    assert limited.get(f"/api/s/{code}/info").status_code == 200
    assert limited.get(f"/api/s/{code}/info").status_code == 429

    entries_client = portal_client(client, client=("198.51.100.9", 3334))
    assert entries_client.get(f"/api/s/{code}/entries").status_code == 200
    assert entries_client.get(f"/api/s/{code}/entries").status_code == 429


def _filename_star(disposition: str) -> str:
    marker = "filename*=UTF-8''"
    assert marker in disposition, disposition
    return unquote(disposition.split(marker, 1)[1].strip().strip('"'))


def test_share_info_and_download_name_follow_rename(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    payload = b"0123456789"
    file_id = seed_file(settings, user_id=user_id, index=7, name="old-name.bin", payload=payload)[1]
    code = _make_share(client, file_id)

    anon = portal_client(client)
    info_before = anon.get(f"/api/s/{code}/info")
    assert info_before.status_code == 200
    assert info_before.json()["file_name"] == "old-name.bin"

    renamed = client.patch(f"/api/v2/files/{file_id}", json={"name": "mid-name.bin"})
    assert renamed.status_code == 200
    renamed_again = client.patch(f"/api/v2/files/{file_id}", json={"name": "new-name.bin"})
    assert renamed_again.status_code == 200

    info = anon.get(f"/api/s/{code}/info")
    assert info.status_code == 200
    # 修复前此处返回创建时快照 "old-name.bin"，与下载响应头的新名矛盾。
    assert info.json()["file_name"] == "new-name.bin"

    download = anon.get(f"/api/s/{code}/download")
    assert download.status_code == 200
    assert _filename_star(download.headers["content-disposition"]) == info.json()["file_name"]


def test_directory_share_breadcrumb_root_follows_rename(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    dir_file = _seed_directory(settings, user_id, 8)
    code = _make_share(client, dir_file)
    anon = portal_client(client)

    response = client.patch(f"/api/v2/files/{dir_file}", json={"name": "bundle-v2"})
    assert response.status_code == 200

    info = anon.get(f"/api/s/{code}/info")
    assert info.status_code == 200
    assert info.json()["file_name"] == "bundle-v2"  # 修复前为 "dir-8"

    entries = anon.get(f"/api/s/{code}/entries")
    assert entries.status_code == 200
    body = entries.json()
    # 目录条目名来自内容层，不受目录改名影响。
    assert [item["name"] for item in body["items"]] == ["docs"]


def test_deleted_file_share_keeps_snapshot_shell_and_blocks_access(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=9, name="gone.bin", payload=b"x")[1]
    code = _make_share(client, file_id)

    deleted = client.request("DELETE", "/api/v2/files", json={"file_ids": [file_id]})
    assert deleted.status_code == 200

    anon = portal_client(client)
    info = anon.get(f"/api/s/{code}/info")
    assert info.status_code == 410
    assert info.json()["error"]["code"] == "share_unavailable"
    download = anon.get(f"/api/s/{code}/download")
    assert download.status_code == 410

    listing = client.get("/api/v2/shares")
    assert listing.status_code == 200
    item = next(share for share in listing.json()["items"] if share["code"] == code)
    # 拥有者列表保留创建时快照外壳与失效状态。
    assert item["file_name"] == "gone.bin"
    assert item["status"] == "unavailable"


def test_bearer_header_with_non_bearer_scheme_is_ignored(client: TestClient, settings) -> None:
    """非 Bearer 认证方案一律视为「无令牌」，不得被当作 token 解析。

    覆盖 `_bearer_token` 的两个空返回分支：`authorization is None` 与
    scheme 不是 bearer（或缺少分隔空格）。查询参数里的 token 同样从不读取。
    """
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=90, payload=b"x")[1]
    guarded = _make_share(client, file_id, password=PASSWORD)
    anon = portal_client(client)
    token = anon.post(f"/api/s/{guarded}/verify", json={"password": PASSWORD}).json()[
        "access_token"
    ]

    # 无 Authorization 头：视为无令牌。
    assert anon.get(f"/api/s/{guarded}/entries").status_code == 401

    for header in (
        f"Basic {token}",  # 方案不对
        token,  # 缺方案前缀与空格
        "",  # 空串
    ):
        response = anon.get(
            f"/api/s/{guarded}/entries", headers={"Authorization": header}
        )
        assert response.status_code == 401, header

    # 同一 token 用正确的 Bearer 形式则通过（证明上面的拒绝确实来自方案判定）。
    ok = anon.get(
        f"/api/s/{guarded}/entries", headers={"Authorization": f"Bearer {token}"}
    )
    assert ok.status_code != 401




def test_group_share_password_member_download_and_removal(client: TestClient, settings) -> None:
    user_id = _setup(client)
    first = seed_file(settings, user_id=user_id, index=1, payload=b"first")[1]
    second = seed_file(settings, user_id=user_id, index=2, payload=b"second")[1]
    created = client.post("/api/v2/shares", json={"user_file_ids": [second, first], "password": PASSWORD})
    assert created.status_code == 201, created.text
    share = created.json()
    assert (share["file_kind"], share["member_count"], share["file_size"]) == ("group", 2, 11)
    assert client.get("/api/v2/shares").json()["items"] == [share]

    anon = portal_client(client)
    base = f"/api/s/{share['code']}"
    assert anon.get(f"{base}/info").json() == {
        "file_name": "文件组", "file_size": 0, "file_kind": "group", "has_password": True,
        "expires_at_ms": None, "max_downloads": None, "download_count": 0,
    }
    assert anon.post(f"{base}/verify", json={"password": "错误"}).status_code == 403
    assert anon.get(f"{base}/members").status_code == 401
    assert anon.get(f"{base}/download?member_id=1").status_code == 401
    token = anon.post(f"{base}/verify", json={"password": PASSWORD}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert anon.get(f"{base}/members", params={"token": token}).status_code == 401
    members = anon.get(f"{base}/members", headers=headers)
    assert members.headers["cache-control"] == "no-store"
    assert members.json() == {"items": [
        {"member_id": 1, "name": "file-2", "size": 6},
        {"member_id": 2, "name": "file-1", "size": 5},
    ]}
    assert anon.get(f"{base}/entries", headers=headers).status_code == 422
    for query in ("", "?member_id=0", "?member_id=abc", "?member_id=1&path=elsewhere", "?member_id=1000"):
        assert anon.get(f"{base}/download{query}", headers=headers).status_code == 422
    assert anon.get(f"{base}/download?member_id=3", headers=headers).status_code == 404
    downloaded = anon.post(f"{base}/download", data={"token": token, "member_id": 1})
    assert downloaded.status_code == 200
    assert "file-2" in downloaded.headers["content-disposition"]
    assert downloaded.headers["x-accel-redirect"].endswith("/objects/file-2")
    head = anon.head(f"{base}/download?member_id=2", headers=headers)
    assert head.status_code == 200
    assert head.headers["x-accel-redirect"].endswith("/objects/file-1")
    assert anon.get(f"{base}/download?member_id=1", headers={**headers, "Range": "bytes=1-2"}).status_code == 200
    assert anon.get(f"{base}/download?member_id=1", headers={**headers, "Range": "bytes=99-"}).status_code == 416
    assert client.get("/api/v2/shares").json()["items"][0]["download_count"] == 0

    assert client.request("DELETE", "/api/v2/files", json={"file_ids": [second]}).json()["accepted_count"] == 1
    seed_file(settings, user_id=user_id, index=3, name="file-2", payload=b"second")
    assert anon.get(f"{base}/members", headers=headers).json()["items"] == [
        {"member_id": 2, "name": "file-1", "size": 5},
    ]
    assert anon.get(f"{base}/download?member_id=1", headers=headers).status_code == 404
    assert anon.get(f"{base}/download?member_id=2", headers=headers).status_code == 200
    assert client.request("DELETE", "/api/v2/files", json={"file_ids": [first]}).json()["accepted_count"] == 1
    dead = anon.get(f"{base}/members", headers=headers)
    assert dead.status_code == 410 and dead.json()["error"]["code"] == "share_unavailable"


def test_group_share_revoke_delete_and_legacy_member_route(client: TestClient, settings) -> None:
    user_id = _setup(client)
    first = seed_file(settings, user_id=user_id, index=1)[1]
    second = seed_file(settings, user_id=user_id, index=2)[1]
    legacy = _make_share(client, first)
    share = client.post("/api/v2/shares", json={"user_file_ids": [first, second]}).json()
    anon = portal_client(client)
    base = f"/api/s/{share['code']}"
    assert anon.get(f"{base}/members").status_code == 200
    assert anon.get(f"/api/s/{legacy}/members").status_code == 422
    assert anon.get(f"/api/s/{legacy}/download?member_id=1").status_code == 422
    assert client.post("/api/v2/shares/revoke", json={"share_ids": [share["id"]]}).status_code == 200
    assert anon.get(f"{base}/info").status_code == 410
    assert anon.get(f"{base}/members").status_code == 410
    assert anon.head(f"{base}/download?member_id=1").status_code == 410
    assert client.request("DELETE", "/api/v2/shares", json={"share_ids": [share["id"]]}).status_code == 200
    assert anon.get(f"{base}/members").status_code == 404
    assert anon.get(f"/api/s/{legacy}/info").status_code == 200
    assert client.get("/api/v2/files").json()["total"] == 2


def test_share_lockout_cross_ip_failures_auto_revoke_with_generic_errors(
    client: TestClient, settings
) -> None:
    user_id = _setup(client)
    file_id = seed_file(settings, user_id=user_id, index=40, payload=b"payload")[1]
    auto_code = _make_share(client, file_id, expires_in_seconds=3600, password=PASSWORD)
    manual_code = _make_share(client, file_id, expires_in_seconds=3600, password=PASSWORD)
    manual_id = next(
        item["id"] for item in client.get("/api/v2/shares").json()["items"] if item["code"] == manual_code
    )
    assert client.post("/api/v2/shares/revoke", json={"share_ids": [manual_id]}).status_code == 200

    anon_a = portal_client(client, client=("203.0.113.10", 1234))
    anon_b = portal_client(client, client=("203.0.113.11", 1234))
    for index in range(49):
        portal = anon_a if index % 2 == 0 else anon_b
        wrong = portal.post(f"/api/s/{auto_code}/verify", json={"password": "猜测"})
        assert wrong.status_code == 403, wrong.text
        assert wrong.json()["error"]["code"] == "password_invalid"
    observer = portal_client(client, client=("203.0.113.12", 1234))
    assert observer.get(f"/api/s/{auto_code}/info").status_code == 200

    # 第 50 次失败来自另一个来源 IP，与前 49 次合并累计触发永久取消。
    wrong = anon_b.post(f"/api/s/{auto_code}/verify", json={"password": "猜测"})
    assert wrong.status_code == 403
    assert wrong.json()["error"]["code"] == "password_invalid"

    async def read_share(code: str) -> tuple[object, object]:
        database = SQLiteDatabase(settings.database_path)
        try:
            async with database.connection() as conn:
                row = (
                    await conn.execute(
                        text("SELECT revoked_at_ms, revoke_reason FROM share_links WHERE code = :code"),
                        {"code": code},
                    )
                ).one()
                return row[0], row[1]
        finally:
            await database.close()

    revoked_at, reason = asyncio.run(read_share(auto_code))
    assert revoked_at is not None
    assert reason == "password_attempts_exhausted"

    checks = (
        lambda portal, code: portal.get(f"/api/s/{code}/info"),
        lambda portal, code: portal.post(f"/api/s/{code}/verify", json={"password": PASSWORD}),
        lambda portal, code: portal.get(f"/api/s/{code}/entries"),
        lambda portal, code: portal.get(f"/api/s/{code}/download"),
    )
    for call in checks:
        auto_response = call(observer, auto_code)
        manual_response = call(observer, manual_code)
        assert auto_response.status_code == manual_response.status_code == 410
        assert auto_response.json() == manual_response.json() == {
            "error": {"code": "share_revoked", "message": "分享已撤销"}
        }
        assert "revoke_reason" not in auto_response.text
        assert "password_attempts_exhausted" not in auto_response.text
        assert "领取次数耗尽" not in auto_response.text
