from __future__ import annotations

import asyncio
import logging
import socket
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import AsyncClient, Response
from uvicorn.middleware.proxy_headers import _TrustedHosts

from aria2deck.api import aiohttp_file_response
from aria2deck.api.aiohttp_downloads import client_ip
from aria2deck.bootstrap import create_app
from aria2deck.infrastructure.config import Settings
from tests.api.conftest import login, portal_client
from tests.api.test_download_links import _link
from tests.api.test_files import seed_directory, seed_file, setup_users
from tests.api.test_public_shares import _make_share


def _request(
    client: TestClient,
    method: str,
    path: str,
    *,
    sendfile_calls: list[dict[str, Any]] | None = None,
    sendfile_error: Exception | None = None,
    wait_for_release: bool = False,
    **kwargs: Any,
) -> Response:
    async def send() -> Response:
        address = client.app.state.download_data_addresses[0]
        loop = asyncio.get_running_loop()
        original = loop.sendfile
        original_native = aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED
        aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED = True
        release_event: asyncio.Event | None = None
        original_release = client.app.state.library_download.release
        if wait_for_release:
            release_event = asyncio.Event()

            async def mark_release(target: Any) -> None:
                await original_release(target)
                release_event.set()

            client.app.state.library_download.release = mark_release

        async def counted(
            transport: Any,
            fobj: Any,
            offset: int = 0,
            count: int | None = None,
            fallback: bool = True,
        ) -> None:
            if sendfile_calls is not None:
                sendfile_calls.append(
                    {"offset": offset, "count": count, "fallback": fallback}
                )
            if sendfile_error is not None:
                raise sendfile_error
            if original_native and sys.platform != "darwin":
                await original(transport, fobj, offset, count, fallback=fallback)
            else:
                fobj.seek(offset)
                transport.write(fobj.read(count or -1))

        if (
            sendfile_calls is not None
            or sendfile_error is not None
            or not original_native
            or sys.platform == "darwin"
        ):
            loop.sendfile = counted
        try:
            async with AsyncClient(
                base_url=f"http://127.0.0.1:{address[1]}", timeout=10
            ) as session:
                response = await session.request(method, path, **kwargs)
        finally:
            loop.sendfile = original
            aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED = original_native
            if wait_for_release:
                client.app.state.library_download.release = original_release
        if release_event is not None:
            await asyncio.wait_for(release_event.wait(), timeout=2)
        return response

    if client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    return client.portal.call(send)


def test_aiohttp_temporary_link_matches_fastapi_contract(
    client: TestClient, app: FastAPI, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _, user_id = setup_users(client)
    payload = bytes(range(256)) * 4
    content_id, file_id = seed_file(
        settings, user_id=user_id, index=1, name="数据 文件.bin", payload=payload
    )
    url = _link(client, file_id)
    fallback = portal_client(client)
    calls: list[dict[str, Any]] = []

    full = _request(client, "GET", url, sendfile_calls=calls)
    fastapi_full = fallback.get(url)
    assert full.status_code == 200
    assert full.content == fastapi_full.content == payload
    for header in ("Content-Length", "Content-Type", "Content-Disposition", "Accept-Ranges"):
        assert full.headers[header] == fastapi_full.headers[header]
    assert full.headers["Server"] == "uvicorn"
    assert "filename*=UTF-8''" in full.headers["Content-Disposition"]

    head = _request(client, "HEAD", url, sendfile_calls=calls)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["Content-Length"] == str(len(payload))
    assert app.state.library_download.leases.in_flight(content_id) == 0

    ranged = _request(
        client, "GET", url, headers={"Range": "bytes=2-5"}, sendfile_calls=calls
    )
    fastapi_ranged = fallback.get(url, headers={"Range": "bytes=2-5"})
    assert ranged.status_code == 206
    assert ranged.content == fastapi_ranged.content == payload[2:6]
    assert ranged.headers["Content-Range"] == "bytes 2-5/1024"

    invalid = _request(
        client, "GET", url, headers={"Range": "bytes=9999-"}, sendfile_calls=calls
    )
    fastapi_invalid = fallback.get(url, headers={"Range": "bytes=9999-"})
    assert invalid.status_code == 416
    assert invalid.json() == fastapi_invalid.json()
    assert invalid.content == fastapi_invalid.content
    assert invalid.headers["Content-Type"] == fastapi_invalid.headers["Content-Type"] == "application/json"

    assert len(calls) == 2
    assert all(call["fallback"] is False for call in calls)
    assert calls[1]["offset"] == 2
    assert calls[1]["count"] == 4
    assert app.state.download_connections._counts == {}
    assert app.state.library_download.leases.in_flight(content_id) == 0
    token = url.split("/")[4]
    aiohttp_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("aiohttp")
    )
    assert token not in aiohttp_logs


def test_aiohttp_public_share_download_and_route_errors(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    payload = b"0123456789"
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=payload)
    code = _make_share(client, file_id)
    calls: list[dict[str, Any]] = []

    full = _request(client, "GET", f"/api/s/{code}/download", sendfile_calls=calls)
    assert full.status_code == 200
    assert full.content == payload
    ranged = _request(
        client,
        "GET",
        f"/api/s/{code}/download",
        headers={"Range": "bytes=-3"},
        sendfile_calls=calls,
    )
    assert ranged.status_code == 206
    assert ranged.content == payload[-3:]
    assert len(calls) == 2

    missing = _request(client, "GET", "/api/not-found")
    assert missing.status_code == 404
    assert missing.json() == {"error": {"code": "not_found", "message": "接口不存在"}}
    assert missing.headers["Server"] == "uvicorn"

    not_allowed = _request(client, "POST", f"/api/s/{code}/download")
    assert not_allowed.status_code == 405
    assert not_allowed.json() == {
        "error": {"code": "http_error", "message": "请求方法不允许"}
    }
    assert "GET" in not_allowed.headers["Allow"]

    directory_id = seed_directory(
        settings,
        user_id=user_id,
        index=2,
        entries=[("", "docs", "directory", 0), ("docs", "child.bin", "file", 4)],
    )[1]
    directory_code = _make_share(client, directory_id)
    rejected = _request(client, "GET", f"/api/s/{directory_code}/download")
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "invalid_input"
    assert app.state.download_connections._counts == {}

    login(client)
    assert client.patch(
        "/api/v2/settings", json={"public_api_rate_limit": 1}
    ).status_code == 200
    forwarded = {"X-Forwarded-For": "198.51.100.77"}
    first = _request(
        client, "GET", "/api/v2/dl/" + "x" * 43 + "/a.bin", headers=forwarded
    )
    limited = _request(
        client, "GET", "/api/v2/dl/" + "y" * 43 + "/a.bin", headers=forwarded
    )
    assert first.status_code == 401
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert limited.headers["Server"] == "uvicorn"


def test_aiohttp_empty_file_skips_sendfile_and_open_failure_releases(
    client: TestClient, app: FastAPI, settings: Settings
) -> None:
    _, user_id = setup_users(client)
    empty_content, empty_file = seed_file(
        settings, user_id=user_id, index=1, payload=b""
    )
    empty_url = _link(client, empty_file)
    calls: list[dict[str, Any]] = []
    empty = _request(
        client, "GET", empty_url, sendfile_calls=calls, wait_for_release=True
    )
    assert empty.status_code == 200
    assert empty.content == b""
    assert empty.headers["Content-Length"] == "0"
    assert calls == []
    assert app.state.library_download.leases.in_flight(empty_content) == 0

    missing_content, missing_file = seed_file(settings, user_id=user_id, index=2)
    missing_url = _link(client, missing_file)
    missing = _request(client, "GET", missing_url, wait_for_release=True)
    assert missing.status_code == 500
    assert missing.json() == {
        "error": {"code": "internal_error", "message": "服务器内部错误"}
    }
    assert app.state.download_connections._counts == {}
    assert app.state.library_download.leases.in_flight(missing_content) == 0


@pytest.mark.parametrize(
    "remote,forwarded,trusted,expected",
    [
        ("127.0.0.1", "203.0.113.7, 127.0.0.1, ::1", "127.0.0.1", "::1"),
        ("127.0.0.1", "203.0.113.7, 127.0.0.1, ::1", "127.0.0.1,::1", "203.0.113.7"),
        ("127.0.0.1", "::1, 127.0.0.1", "127.0.0.1", "::1"),
        ("203.0.113.8", "198.51.100.1", "127.0.0.1", "203.0.113.8"),
        ("127.0.0.1", "", "127.0.0.1", "127.0.0.1"),
        ("127.0.0.1", None, "127.0.0.1", "127.0.0.1"),
        ("172.16.0.1", "203.0.113.9", "172.16.0.0/12", "203.0.113.9"),
    ],
)
def test_aiohttp_client_ip_matches_uvicorn_proxy_rules(
    remote: str, forwarded: str | None, trusted: str, expected: str
) -> None:
    headers = {} if forwarded is None else {"X-Forwarded-For": forwarded}
    request = SimpleNamespace(remote=remote, headers=headers)
    assert client_ip(request, _TrustedHosts(trusted)) == expected


def test_aiohttp_lifespan_closes_dynamic_port(settings: Settings) -> None:
    app = create_app(settings=settings)
    with TestClient(app):
        address = app.state.download_data_addresses[0]
        with socket.create_connection(("127.0.0.1", address[1]), timeout=1):
            pass
    assert app.state.download_data_addresses == ()
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", address[1])) != 0
