# ruff: noqa: S101 -- 运行级验收驱动必须让失败断言中止并保留证据。
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import websockets

REPO_ROOT = Path(__file__).resolve().parents[3]
DOWNLOAD_ROOT = REPO_ROOT / "data" / "downloads"
# 与 compose 里 app 的数据卷保持一致；用 override 换掉 ./data/app 时必须同步指定，否则暂存机制找不到标记文件。
APP_DATA_DIR = Path(os.environ.get("NGINX_SMOKE_APP_DATA_DIR", REPO_ROOT / "data" / "app"))
COMPOSE_ARGS = shlex.split(os.environ.get("NGINX_SMOKE_COMPOSE_ARGS", ""))
BASE_URL = os.environ.get("ARIA2DECK_NGINX_SMOKE_URL", "http://127.0.0.1:18081")


def compose(*arguments: str) -> str:
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("docker CLI 不可用")
    result = subprocess.run(  # noqa: S603 -- 固定 Docker CLI 参数，不使用 shell。
        [executable, "compose", *COMPOSE_ARGS, *arguments],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker compose {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def expect(response: httpx.Response, status: int) -> httpx.Response:
    assert response.status_code == status, (response.status_code, response.text[:500])
    return response


def login(client: httpx.Client) -> int:
    password = os.environ.get("ARIA2DECK_INITIAL_ADMIN_PASSWORD")
    assert password, "ARIA2DECK_INITIAL_ADMIN_PASSWORD is required for the smoke user"
    salt = hashlib.sha256(b"admin").hexdigest().encode()
    wire_password = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt, 10_000
    ).hex()
    expect(
        client.post(
            "/api/v2/auth/login",
            json={"username": "admin", "password": wire_password},
        ),
        200,
    )
    return int(expect(client.get("/api/v2/auth/me"), 200).json()["id"])


def seed(user_id: int, run_id: str) -> dict[str, Any]:
    program = r'''
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

async def write():
    store = DownloadContentStore(Path(os.environ["ARIA2DECK_DOWNLOAD_DIR"]))
    small = ("小文件:" + os.environ["SEED_RUN_ID"]).encode()
    directory = ("目录:" + os.environ["SEED_RUN_ID"]).encode()
    unused = ("未使用:" + os.environ["SEED_RUN_ID"]).encode()
    race = ("竞态:" + os.environ["SEED_RUN_ID"]).encode()
    large_size = 256 * 1024 * 1024
    large = None
    database = SQLiteDatabase(Path(os.environ["ARIA2DECK_DATABASE_PATH"]))
    try:
        async with SQLiteUnitOfWork(database) as uow:
            repository = ContentRepository(uow.connection)
            result = {"small_payload": small.decode(), "directory_payload": directory.decode()}
            for name, payload in (("small", small), ("large", large), ("unused", unused), ("race", race)):
                if payload is None:
                    prefix = os.environ["SEED_RUN_ID"].encode()
                    digest_hasher = hashlib.sha256(prefix)
                    zero_chunk = b"\0" * (1024 * 1024)
                    for _ in range((large_size - len(prefix)) // len(zero_chunk)):
                        digest_hasher.update(zero_chunk)
                    remainder = (large_size - len(prefix)) % len(zero_chunk)
                    digest_hasher.update(zero_chunk[:remainder])
                    digest = digest_hasher.hexdigest()
                    payload_size = large_size
                else:
                    digest = hashlib.sha256(payload).hexdigest()
                    payload_size = len(payload)
                storage_path = f"objects/file-{digest}"
                path = store.physical_path(storage_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                if payload is None:
                    with path.open("wb") as handle:
                        handle.write(prefix)
                        handle.truncate(large_size)
                else:
                    path.write_bytes(payload)
                content_id = await repository.create_object(
                    kind="file", digest=digest, size=payload_size, storage_path=storage_path,
                    now_ms=time.time_ns() // 1_000_000,
                )
                file_id = await repository.add_user_file(
                    user_id=int(os.environ["SEED_USER_ID"]), content_id=content_id,
                    display_name=(f"数据 {os.environ['SEED_RUN_ID']}.bin" if name == "small" else f"{name}-{os.environ['SEED_RUN_ID']}.bin"),
                    now_ms=time.time_ns() // 1_000_000,
                )
                result[f"{name}_content_id"] = content_id
                result[f"{name}_file_id"] = file_id
                result[f"{name}_storage"] = storage_path
            directory_digest = hashlib.sha256(directory).hexdigest()
            directory_storage = f"objects/directory-{directory_digest}"
            directory_entry = "目录 一/子 文件.bin"
            directory_path = store.physical_path(directory_storage, directory_entry)
            directory_path.parent.mkdir(parents=True, exist_ok=True)
            directory_path.write_bytes(directory)
            large_directory_entry = "目录 一/大 文件.bin"
            os.link(
                store.physical_path(result["large_storage"]),
                store.physical_path(directory_storage, large_directory_entry),
            )
            directory_content_id = await repository.create_object(
                kind="directory", digest=directory_digest, size=len(directory) + large_size,
                storage_path=directory_storage, now_ms=time.time_ns() // 1_000_000,
            )
            await repository.add_entry(
                content_id=directory_content_id, parent_path="", name="目录 一",
                entry_kind="directory", size=0, now_ms=time.time_ns() // 1_000_000,
            )
            await repository.add_entry(
                content_id=directory_content_id, parent_path="目录 一", name="子 文件.bin",
                entry_kind="file", size=len(directory), now_ms=time.time_ns() // 1_000_000,
            )
            await repository.add_entry(
                content_id=directory_content_id, parent_path="目录 一", name="大 文件.bin",
                entry_kind="file", size=large_size, now_ms=time.time_ns() // 1_000_000,
            )
            result["directory_content_id"] = directory_content_id
            result["directory_file_id"] = await repository.add_user_file(
                user_id=int(os.environ["SEED_USER_ID"]), content_id=directory_content_id,
                display_name=f"目录包-{os.environ['SEED_RUN_ID']}", now_ms=time.time_ns() // 1_000_000,
            )
            result["directory_storage"] = directory_storage
            result["directory_entry"] = directory_entry
            await QuotaRepository(uow.connection).rebuild(int(os.environ["SEED_USER_ID"]))
            return result
    finally:
        await database.close()

print(json.dumps(asyncio.run(write()), ensure_ascii=False))
'''
    output = compose(
        "exec",
        "-T",
        "-e",
        f"SEED_USER_ID={user_id}",
        "-e",
        f"SEED_RUN_ID={run_id}",
        "app",
        "uv",
        "run",
        "--no-sync",
        "python",
        "-c",
        program,
    )
    result = json.loads(output)
    result["small_payload"] = result["small_payload"].encode()
    result["directory_payload"] = result["directory_payload"].encode()
    for key in ("small", "large", "unused", "race", "directory"):
        result[f"{key}_path"] = DOWNLOAD_ROOT / result.pop(f"{key}_storage")
    return result


def issue_link(client: httpx.Client, file_id: int, path: str | None = None) -> str:
    entry: dict[str, Any] = {"file_id": file_id}
    if path is not None:
        entry["path"] = path
    response = expect(
        client.post("/api/v2/files/download-links", json={"entries": [entry]}), 200
    )
    item = response.json()["links"][0]
    assert item["error"] is None, (item["error"], file_id)
    return str(item["url"])


def worker_pids() -> frozenset[int]:
    program = """
import json
import os
from pathlib import Path
result = []
for name in os.listdir('/proc'):
    if not name.isdigit():
        continue
    try:
        status = Path('/proc', name, 'status').read_text()
    except OSError:
        continue
    fields = dict(line.split(':', 1) for line in status.splitlines() if ':' in line)
    if fields.get('Name', '').strip() == 'nginx' and fields.get('PPid', '').strip() == '1':
        result.append(int(name))
print(json.dumps(sorted(result)))
"""
    output = compose("exec", "-T", "app", "python", "-c", program)
    return frozenset(json.loads(output))


def read_nginx_locations() -> str:
    return compose(
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        "from pathlib import Path; print(Path('/etc/nginx/aria2deck/download-locations.conf').read_text())",
    )


def write_nginx_main_config(content: str) -> None:
    compose(
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        "from pathlib import Path; import sys; Path('/etc/nginx/nginx.conf').write_text(sys.argv[1])",
        content,
    )


def patch_limits(client: httpx.Client, limits: dict[str, int]) -> None:
    expect(
        client.patch("/api/v2/settings", json={"download_connection_limits": limits}),
        200,
    )


def start_request(path: str) -> tuple[socket.socket, int, bytes]:
    parsed = urlsplit(BASE_URL)
    connection = socket.socket()
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    connection.settimeout(60)
    connection.connect((parsed.hostname or "127.0.0.1", parsed.port or 443))
    if parsed.scheme == "https":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = context.wrap_socket(connection, server_hostname=parsed.hostname)
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n\r\n"
    ).encode()
    connection.sendall(request)
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            raise RuntimeError("connection closed before response headers")
        data.extend(chunk)
    status = int(bytes(data).split(b" ", 2)[1])
    initial_body = bytes(data).split(b"\r\n\r\n", 1)[1]
    return connection, status, initial_body


def drain_connection(connection: socket.socket) -> None:
    while connection.recv(65536):
        pass


def assert_rate_limit_json(
    status: int, connection: socket.socket, initial_body: bytes
) -> None:
    if status != 429:
        return
    body = bytearray(initial_body)
    while chunk := connection.recv(65536):
        body.extend(chunk)
    payload = json.loads(body)
    assert payload == {
        "error": {
            "code": "rate_limited",
            "message": "下载连接数已达上限，请稍后再试",
        }
    }, payload


def assert_connection_statuses(paths: list[str], expected: list[int]) -> None:
    connections: list[socket.socket] = []
    statuses: list[int] = []
    initial_bodies: list[bytes] = []
    try:
        for path in paths:
            connection, status, initial_body = start_request(path)
            connections.append(connection)
            statuses.append(status)
            initial_bodies.append(initial_body)
        assert statuses == expected, statuses
        for connection, status, initial_body in zip(
            connections, statuses, initial_bodies, strict=True
        ):
            assert_rate_limit_json(status, connection, initial_body)
    finally:
        for connection in connections:
            drain_connection(connection)
            connection.close()


def delayed_connection_statuses(first_path: str, second_path: str, _attempt: int = 0) -> list[int]:
    hold_file = APP_DATA_DIR / "hold-download"
    active_file = APP_DATA_DIR / "hold-download.active"
    active_file.unlink(missing_ok=True)
    hold_file.write_text("hold")
    pool = ThreadPoolExecutor(max_workers=1)
    first_future = pool.submit(start_request, first_path)
    try:
        deadline = time.monotonic() + 15
        while not active_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not active_file.exists() and first_future.done():
            first_connection, first_status, _ = first_future.result()
            drain_connection(first_connection)
            first_connection.close()
            if first_status == 429 and _attempt < 4:
                hold_file.unlink(missing_ok=True)
                active_file.unlink(missing_ok=True)
                pool.shutdown(wait=True, cancel_futures=True)
                time.sleep(0.1)
                return delayed_connection_statuses(first_path, second_path, _attempt + 1)
            raise AssertionError(f"第一条请求未进入暂存，status={first_status}")
        assert active_file.exists(), "代理尚未确认第一条授权响应"
        second_connection, second_status, second_initial_body = start_request(second_path)
        assert_rate_limit_json(second_status, second_connection, second_initial_body)
        drain_connection(second_connection)
        second_connection.close()
        hold_file.unlink()
        first_connection, first_status, _ = first_future.result(timeout=30)
        drain_connection(first_connection)
        first_connection.close()
        return [first_status, second_status]
    finally:
        hold_file.unlink(missing_ok=True)
        active_file.unlink(missing_ok=True)
        pool.shutdown(wait=True, cancel_futures=True)


def verify_websocket(client: httpx.Client) -> bool:
    parsed = urlsplit(BASE_URL)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    url = f"{scheme}://{parsed.netloc}/ws/tasks"
    cookie = client.cookies.get("aria2deck_v2_session")
    assert cookie, "WebSocket 验收缺少会话 Cookie"
    options: dict[str, Any] = {
        "additional_headers": {"Cookie": "aria2deck_v2_session=" + cookie},
        "proxy": None,
        "open_timeout": 10,
    }
    if scheme == "wss":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        options["ssl"] = context

    async def connect() -> None:
        async with websockets.connect(url, **options) as connection:
            assert connection.state.name == "OPEN"

    asyncio.run(connect())
    return True


def verify_task_api_request_body(client: httpx.Client) -> dict[str, int]:
    torrent = base64.b64encode(bytes(2 * 1024 * 1024)).decode()
    rejected = expect(
        client.post("/api/v2/tasks/torrent/preview", json={"torrent": torrent}),
        422,
    )
    assert rejected.json()["error"]["code"] == "invalid_input"

    oversized = expect(
        client.post(
            "/api/v2/tasks/torrent/preview",
            json={"torrent": "A" * (17 * 1024 * 1024)},
        ),
        413,
    )
    assert oversized.json() == {
        "error": {"code": "task_too_large", "message": "请求体过大，最大支持 16 MiB"}
    }
    return {"two_mib_torrent": 422, "over_sixteen_mib": 413}


def verify_download_contract(client: httpx.Client, fixtures: dict[str, Any]) -> list[str]:
    expect(client.get("/api/health/ready"), 200)
    request_body = verify_task_api_request_body(client)
    assert request_body == {"two_mib_torrent": 422, "over_sixteen_mib": 413}
    assert verify_websocket(client)
    home = expect(client.get("/login"), 200)
    assert "<html" in home.text.lower()
    url = issue_link(client, fixtures["small_file_id"])
    full = expect(client.get(url), 200)
    assert full.content == fixtures["small_payload"]
    assert full.headers["content-length"] == str(len(fixtures["small_payload"]))
    assert full.headers["accept-ranges"] == "bytes"
    assert "filename*=UTF-8''" in full.headers["content-disposition"]
    partial = expect(client.get(url, headers={"Range": "bytes=2-5"}), 206)
    assert partial.content == fixtures["small_payload"][2:6]
    assert partial.headers["content-range"] == f"bytes 2-5/{len(fixtures['small_payload'])}"
    head = expect(client.head(url, headers={"Range": "bytes=2-5"}), 206)
    assert head.content == b"" and head.headers["content-length"] == "4"
    multi = expect(client.get(url, headers={"Range": "bytes=0-1,4-5"}), 200)
    assert multi.content == fixtures["small_payload"]
    invalid = expect(client.get(url, headers={"Range": "bytes=999999-"}), 416)
    assert invalid.json()["error"]["code"] == "range_not_satisfiable"
    forged = expect(client.get("/api/v2/dl/" + "x" * 43 + "/file"), 401)
    assert forged.json()["error"]["message"] == "链接已失效"

    entry_url = issue_link(client, fixtures["directory_file_id"], "目录 一/子 文件.bin")
    entry = expect(client.get(entry_url), 200)
    assert entry.content == fixtures["directory_payload"]
    assert quote("子 文件.bin", safe="") in entry.headers["content-disposition"]

    internal_path = "/_aria2deck_content/" + fixtures["small_path"].relative_to(DOWNLOAD_ROOT).as_posix()
    internal = expect(client.get(internal_path), 404)
    assert internal.json()["error"]["code"] == "not_found"
    for malformed in ("/api/v2/dl//file", "/api/v2/dl/abc"):
        assert client.get(malformed).status_code in {401, 404}

    small_path = fixtures["small_path"]
    container_small = Path("/app/backend/downloads") / small_path.relative_to(DOWNLOAD_ROOT)
    container_backup = container_small.with_name(container_small.name + ".backup")
    rename_program = (
        "from pathlib import Path; import sys; "
        "Path(sys.argv[1]).rename(sys.argv[2])"
    )
    compose(
        "exec", "-T", "app", "python", "-c", rename_program,
        str(container_small), str(container_backup),
    )
    try:
        missing = expect(client.get(url), 404)
        assert missing.json()["error"]["code"] == "not_found"
    finally:
        compose(
            "exec", "-T", "app", "python", "-c", rename_program,
            str(container_backup), str(container_small),
        )
    compose(
        "exec", "-T", "app", "python", "-c", rename_program,
        str(container_small), str(container_backup),
    )
    try:
        compose(
            "exec", "-T", "app", "python", "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).symlink_to('/etc/passwd')",
            str(container_small),
        )
        linked = client.get(url)
        assert linked.status_code in {403, 404}
        assert "root:" not in linked.text
    finally:
        compose(
            "exec", "-T", "app", "python", "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).unlink()",
            str(container_small),
        )
        compose(
            "exec", "-T", "app", "python", "-c", rename_program,
            str(container_backup), str(container_small),
        )
    return [
        "http",
        "range",
        "head",
        "unicode",
        "errors",
        "path-security",
        "task-api-request-body",
    ]


def verify_reload_success(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, Any]:
    original = dict(expect(client.get("/api/v2/settings"), 200).json()["download_connection_limits"])
    url = issue_link(client, fixtures["large_file_id"])
    before = worker_pids()
    try:
        patch_limits(client, {**original, "per_link_connections": 1})
        after_first = worker_pids()
        assert after_first - before
        assert_connection_statuses(
            [url, url.rsplit("/", 1)[0] + "/changed.bin?query=2"],
            [200, 429],
        )
        assert_connection_statuses([url], [200])
        patch_limits(client, {**original, "per_link_connections": 2})
        after_second = worker_pids()
        assert after_second - after_first
        assert_connection_statuses(
            [url + "?one=1", url + "?two=2", url + "?three=3"],
            [200, 200, 429],
        )
        return {"before": sorted(before), "after": sorted(after_second)}
    finally:
        patch_limits(client, original)


def verify_total_and_ip_limits(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, list[int]]:
    original = dict(expect(client.get("/api/v2/settings"), 200).json()["download_connection_limits"])
    url = issue_link(client, fixtures["large_file_id"])
    try:
        patch_limits(client, {**original, "per_ip_connections": 1})
        assert "limit_conn download_ip 1;" in read_nginx_locations()
        assert delayed_connection_statuses(url, url + "?second=ip") == [200, 429]
        patch_limits(client, {**original, "total_connections": 1})
        assert "limit_conn download_total 1;" in read_nginx_locations()
        assert delayed_connection_statuses(url, url + "?second=total") == [200, 429]
        return {"per_ip": [200, 429], "total": [200, 429]}
    finally:
        patch_limits(client, original)


def verify_form_download(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, Any]:
    """表单 POST 下载：前端 triggerFormDownload 以 urlencoded 提交，与 GET 走同一 X-Accel-Redirect，
    由 Nginx internal 静态位置承载；验证静态模块对 POST 的放行、正文一致与计数。"""
    previous = int(expect(client.get("/api/v2/settings"), 200).json()["share_access_rate_limit"])
    expect(client.patch("/api/v2/settings", json={"share_access_rate_limit": 10000}), 200)
    code = str(expect(
        client.post("/api/v2/shares", json={"user_file_id": fixtures["large_file_id"]}),
        201,
    ).json()["code"])
    path = f"/api/s/{code}/download"
    try:
        before = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        get_response = expect(client.get(path), 200)
        form_response = expect(
            client.post(path, data={}, headers={"Content-Type": "application/x-www-form-urlencoded"}),
            200,
        )
        assert form_response.content and form_response.content == get_response.content, (
            len(form_response.content),
            len(get_response.content),
        )
        assert (
            form_response.headers["content-disposition"]
            == get_response.headers["content-disposition"]
        )
        after = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        assert after == before + 2, (before, after)
        rejected = client.post(path, content=b"token=x", headers={"Content-Type": "text/plain"})
        assert rejected.status_code == 422, (rejected.status_code, rejected.text[:200])
        final = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        assert final == after, (after, final)
        return {"body_bytes": len(form_response.content), "downloads": after - before, "text_plain": rejected.status_code}
    finally:
        expect(client.patch("/api/v2/settings", json={"share_access_rate_limit": previous}), 200)


def verify_share_limits(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, Any]:
    original = dict(expect(client.get("/api/v2/settings"), 200).json()["download_connection_limits"])
    previous_rates = {
        key: int(expect(client.get("/api/v2/settings"), 200).json()[key])
        for key in ("public_api_rate_limit", "share_access_rate_limit")
    }
    expect(
        client.patch(
            "/api/v2/settings",
            json={"public_api_rate_limit": 10000, "share_access_rate_limit": 10000},
        ),
        200,
    )
    created = expect(
        client.post("/api/v2/shares", json={"user_file_id": fixtures["large_file_id"]}),
        201,
    )
    code = str(created.json()["code"])
    path = f"/api/s/{code}/download"
    try:
        patch_limits(client, {**original, "anonymous_per_file_connections": 1})
        assert "limit_conn anonymous_file 1;" in read_nginx_locations()
        before = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        assert delayed_connection_statuses(path, path + "?query=second") == [200, 429]
        after = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        assert after == before + 1
        patch_limits(client, {**original, "anonymous_total_connections": 0})
        assert "return 429;" in read_nginx_locations()
        connection, status, initial_body = start_request(path)
        assert_rate_limit_json(status, connection, initial_body)
        connection.close()
        assert status == 429
        final = expect(client.get(f"/api/s/{code}/info"), 200).json()["download_count"]
        assert final == after
        with httpx.Client(base_url=BASE_URL, verify=False, timeout=30) as fresh:  # noqa: S501 -- 本地 TLS 使用自签证书。
            limited = expect(fresh.get(path), 429)
            assert limited.json()["error"]["code"] == "rate_limited"

        second_code = str(expect(
            client.post("/api/v2/shares", json={"user_file_id": fixtures["large_file_id"]}),
            201,
        ).json()["code"])
        patch_limits(client, {**original, "anonymous_per_ip_connections": 1})
        assert delayed_connection_statuses(
            path, f"/api/s/{second_code}/download"
        ) == [200, 429]

        directory_code = str(expect(
            client.post("/api/v2/shares", json={"user_file_id": fixtures["directory_file_id"]}),
            201,
        ).json()["code"])
        patch_limits(client, {**original, "anonymous_per_file_connections": 1})
        raw_path = f"/api/s/{directory_code}/download?path=" + quote(
            "目录 一/大 文件.bin", safe="/"
        )
        encoded_path = f"/api/s/{directory_code}/download?path=" + quote(
            "目录 一/大 文件.bin", safe=""
        )
        same_path_statuses = delayed_connection_statuses(encoded_path, encoded_path)
        assert same_path_statuses == [200, 429], same_path_statuses
        variant_statuses = delayed_connection_statuses(raw_path, encoded_path)
        assert variant_statuses == [200, 200], variant_statuses
        return {
            "before": before,
            "after_rejected": after,
            "after_pool_disabled": final,
            "anonymous_per_ip": [200, 429],
            "encoded_path_variant": variant_statuses,
            "same_encoded_path": same_path_statuses,
        }
    finally:
        patch_limits(client, original)
        expect(client.patch("/api/v2/settings", json=previous_rates), 200)


def verify_reload_failure(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, Any]:
    original = dict(expect(client.get("/api/v2/settings"), 200).json()["download_connection_limits"])
    main_config_value = os.environ.get("NGINX_SMOKE_MAIN_CONFIG")
    assert main_config_value, "失败重载验收必须指定可写的主配置测试副本"
    main_config = Path(main_config_value)
    original_main_config = main_config.read_text()
    url = issue_link(client, fixtures["large_file_id"])
    patch_limits(client, {**original, "per_link_connections": 1})
    before = worker_pids()
    try:
        write_nginx_main_config(original_main_config + "\ninvalid_directive_for_smoke;\n")
        response = client.patch(
            "/api/v2/settings",
            json={"download_connection_limits": {**original, "per_link_connections": 2}},
            timeout=30,
        )
        expect(response, 503)
        assert response.json()["error"]["code"] == "recovery_unsafe"
        current = expect(client.get("/api/v2/settings"), 200).json()
        assert current["download_connection_limits"]["per_link_connections"] == 1
        assert "limit_conn download_user 1;" in read_nginx_locations()
    finally:
        write_nginx_main_config(original_main_config)
        compose(
            "exec",
            "-T",
            "app",
            "python",
            "-c",
            "import os, signal; os.kill(1, signal.SIGHUP)",
        )
    deadline = time.monotonic() + 10
    while not (worker_pids() - before) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert worker_pids() - before
    assert_connection_statuses([url, url + "?second=1"], [200, 429])
    patch_limits(client, original)
    return {"status": 503, "worker_recovery": True, "database_limit": 1}


def verify_delayed_open_deletion(
    client: httpx.Client, fixtures: dict[str, Any], run_id: str
) -> dict[str, Any]:
    content_id = int(fixtures["race_content_id"])
    host_path = fixtures["race_path"]
    url = issue_link(client, fixtures["race_file_id"])
    hold_file = APP_DATA_DIR / "hold-download"

    def handoff_registered() -> bool:
        output = compose(
            "exec", "-T", "app", "python", "-c",
            "import sqlite3, sys; "
            "db = sqlite3.connect('/app/backend/data/v2.db'); "
            "row = db.execute('SELECT next_delete_attempt_at_ms FROM content_objects WHERE id = ?', (int(sys.argv[1]),)).fetchone(); "
            "print(row is not None and row[0] is not None); db.close()",
            str(content_id),
        )
        return output.strip() == "True"

    hold_file.write_text("hold")
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(start_request, url)
    try:
        deadline = time.monotonic() + 15
        while not handoff_registered() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert handoff_registered(), "应用尚未完成授权登记"
        assert not future.done(), "受控代理尚未放行时不应已有响应"
        deleted = expect(
            client.request(
                "DELETE", "/api/v2/files", json={"file_ids": [fixtures["race_file_id"]]}
            ),
            200,
        )
        assert deleted.json()["accepted_count"] == 1
        assert host_path.exists(), "交接期限内不得删除尚未交给 Nginx 的内容"
        hold_file.unlink()
        connection, status, initial_body = future.result(timeout=30)
        body = bytearray(initial_body)
        while True:
            chunk = connection.recv(65536)
            if not chunk:
                break
            body.extend(chunk)
        connection.close()
        assert status == 200
        assert bytes(body) == f"竞态:{run_id}".encode()
    finally:
        hold_file.unlink(missing_ok=True)
        pool.shutdown(wait=True, cancel_futures=True)

    compose(
        "exec", "-T", "app", "python", "-c",
        "import sqlite3, sys; "
        "db = sqlite3.connect('/app/backend/data/v2.db'); "
        "db.execute('UPDATE content_objects SET next_delete_attempt_at_ms = 0 WHERE id = ?', (int(sys.argv[1]),)); "
        "db.commit(); db.close()",
        str(content_id),
    )
    deadline = time.monotonic() + 10
    while host_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not host_path.exists()
    fixtures["race_deleted"] = True
    return {"authorized_before_open": True, "delete_during_handoff": "preserved", "body_verified": True, "expired": "removed"}


def verify_deletion_and_cleanup(client: httpx.Client, fixtures: dict[str, Any]) -> dict[str, bool]:
    large_url = issue_link(client, fixtures["large_file_id"])
    expect(client.head(large_url), 200)
    file_ids = [
        fixtures["small_file_id"],
        fixtures["directory_file_id"],
        fixtures["large_file_id"],
        fixtures["unused_file_id"],
    ]
    if not fixtures.get("race_deleted"):
        file_ids.append(fixtures["race_file_id"])
    deleted = expect(client.request("DELETE", "/api/v2/files", json={"file_ids": file_ids}), 200)
    assert deleted.json()["accepted_count"] == len(file_ids)
    assert fixtures["large_path"].exists(), "登记后的内容不能在交接期限前删除"

    deadline = time.monotonic() + 10
    while fixtures["unused_path"].exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not fixtures["unused_path"].exists(), "未登记内容应立即回收"

    compose(
        "exec",
        "-T",
        "app",
        "python",
        "-c",
        "import sqlite3; "
        "db = sqlite3.connect('/app/backend/data/v2.db'); "
        "db.execute('UPDATE content_objects SET next_delete_attempt_at_ms = 0'); "
        "db.commit(); db.close()",
    )
    paths = [fixtures["small_path"], fixtures["directory_path"], fixtures["large_path"]]
    deadline = time.monotonic() + 10
    while any(path.exists() for path in paths) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert all(not path.exists() for path in paths)
    return {"registered_preserved": True, "unused_immediate": True, "expired_converged": True}


def verify_log_redaction(client: httpx.Client, fixtures: dict[str, Any]) -> bool:
    url = issue_link(client, fixtures["small_file_id"])
    expect(client.get(url), 200)
    token = url.split("/")[4]
    created = expect(
        client.post("/api/v2/shares", json={"user_file_id": fixtures["small_file_id"]}),
        201,
    )
    code = str(created.json()["code"])
    expect(client.get(f"/api/s/{code}/download"), 200)
    logs = compose("logs", "--no-color", "gateway")
    app_logs = compose("logs", "--no-color", "app")
    logs = logs + app_logs
    assert token not in logs
    assert code not in logs
    assert "/app/backend/downloads/" not in logs
    assert "/_aria2deck_content/objects/" not in logs
    return True


def verify_aria2_download(client: httpx.Client) -> dict[str, Any]:
    health_url = os.environ.get(
        "NGINX_SMOKE_ARIA2_HEALTH_URL", "http://gateway:8001/api/health"
    )
    compose("exec", "-T", "aria2", "wget", "-q", "-O", "/dev/null", health_url)
    uri = os.environ.get("ARIA2DECK_SMOKE_ARIA2_URI", "https://example.com/")
    created = expect(
        client.post("/api/v2/tasks", json={"tasks": [{"uri": uri}]}),
        200,
    )
    item = created.json()["items"][0]
    assert item["accepted"] is True, item.get("error")
    task = item["task"]
    task_id = int(task["id"])
    deadline = time.monotonic() + 90
    current = task
    while current.get("status") not in {"completed", "failed", "cancelled"} and time.monotonic() < deadline:
        time.sleep(0.2)
        current = None
        for path in ("/api/v2/tasks", "/api/v2/history"):
            items = expect(client.get(path, params={"page": 1, "page_size": 100}), 200).json()["items"]
            match = next((entry for entry in items if entry["id"] == task_id), None)
            if match is not None:
                current = match
                break
        assert current is not None, "任务投影消失"
    assert current["status"] == "completed", (current.get("status"), current.get("error_code"))

    files = expect(client.get("/api/v2/files", params={"page": 1, "page_size": 100}), 200).json()["items"]
    matching = [entry for entry in files if entry["display_name"] == current["name"]]
    assert matching, "完成后未找到同名文件"
    file_id = int(matching[-1]["id"])
    url = issue_link(client, file_id)
    downloaded = expect(client.get(url), 200).content
    source = httpx.get(uri, follow_redirects=True, timeout=30)
    assert source.status_code == 200
    assert hashlib.sha256(downloaded).digest() == hashlib.sha256(source.content).digest()
    return {
        "task_status": current["status"],
        "bytes": len(downloaded),
        "content_sha256": hashlib.sha256(downloaded).hexdigest(),
    }


def main() -> None:
    scenario = sys.argv[1] if len(sys.argv) > 1 else "all"
    if scenario == "aria2":
        with httpx.Client(base_url=BASE_URL, verify=False, timeout=30) as client:  # noqa: S501 -- 本地 TLS 使用自签证书。
            login(client)
            result = verify_aria2_download(client)
        print(json.dumps({"verdict": "PASS", "scenario": scenario, "checks": result}, ensure_ascii=False, indent=2))
        return
    if scenario not in {"all", "contract", "reload-success", "reload-failure", "deletion-race", "limits", "form-download"}:
        raise SystemExit("场景必须是 all、contract、reload-success、reload-failure、deletion-race、limits、form-download 或 aria2")
    run_id = secrets.token_hex(8)
    checks: dict[str, Any] = {}
    with httpx.Client(base_url=BASE_URL, verify=False, timeout=30) as client:  # noqa: S501 -- 本地 TLS 使用自签证书。
        user_id = login(client)
        fixtures = seed(user_id, run_id)
        if scenario in {"all", "contract", "form-download"}:
            checks["form_download"] = verify_form_download(client, fixtures)
        if scenario in {"all", "contract"}:
            checks["contract"] = verify_download_contract(client, fixtures)
        if scenario in {"all", "reload-success"}:
            checks["reload_success"] = verify_reload_success(client, fixtures)
        if scenario in {"all", "limits"}:
            checks["share_limits"] = verify_share_limits(client, fixtures)
            checks["total_and_ip_limits"] = verify_total_and_ip_limits(client, fixtures)
        if scenario in {"all", "deletion-race"}:
            checks["delayed_open_deletion"] = verify_delayed_open_deletion(client, fixtures, run_id)
        if scenario in {"all", "reload-failure"}:
            checks["reload_failure"] = verify_reload_failure(client, fixtures)
        if scenario in {"all", "contract"}:
            checks["log_redaction"] = verify_log_redaction(client, fixtures)
        checks["deletion"] = verify_deletion_and_cleanup(client, fixtures)
    print(json.dumps({"verdict": "PASS", "scenario": scenario, "checks": checks}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
