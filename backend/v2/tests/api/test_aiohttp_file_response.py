from __future__ import annotations

import asyncio
import logging
import socket
import struct
from asyncio.exceptions import SendfileNotAvailableError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aria2deck.api.aiohttp_buffer import DownloadBufferPool
from aria2deck.api.aiohttp_file_response import LeaseSendfileResponse, _peer_closed
from aria2deck.application.library.models import DownloadTarget
from aria2deck.domain.content import RangeSpec
from aria2deck.infrastructure.config import Settings
from tests.api.test_aiohttp_downloads import _request
from tests.api.test_download_links import _link
from tests.api.test_files import seed_file, setup_users


def request_with_open_transport(method: str, path: str) -> web.Request:
    request = make_mocked_request(method, path)
    request._protocol.transport.is_closing = lambda: False
    return request


def test_sendfile_unavailable_uses_dynamic_fallback_with_exact_bytes(
    client: TestClient, app: FastAPI, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    _, user_id = setup_users(client)
    payload = bytes((index * 17 + index // 127) % 256 for index in range(3 * 1024 * 1024 + 123))
    content_id, file_id = seed_file(settings, user_id=user_id, index=1, payload=payload)
    url = _link(client, file_id)
    calls: list[dict[str, Any]] = []

    full = _request(
        client,
        "GET",
        url,
        sendfile_calls=calls,
        sendfile_error=SendfileNotAvailableError(),
        wait_for_release=True,
    )
    assert full.status_code == 200
    assert full.content == payload
    ranged = _request(
        client,
        "GET",
        url,
        headers={"Range": "bytes=17-131177"},
        sendfile_calls=calls,
        sendfile_error=SendfileNotAvailableError(),
        wait_for_release=True,
    )
    assert ranged.status_code == 206
    assert ranged.content == payload[17:131178]
    assert ranged.headers["Content-Range"] == f"bytes 17-131177/{len(payload)}"
    assert len(calls) == 2
    assert all(call["fallback"] is False for call in calls)
    assert app.state.download_connections._counts == {}
    assert app.state.library_download.leases.in_flight(content_id) == 0


def test_native_path_does_not_touch_dynamic_pool(
    client: TestClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, user_id = setup_users(client)
    _, file_id = seed_file(settings, user_id=user_id, index=1, payload=b"native")
    url = _link(client, file_id)

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("原生 sendfile 不得创建或使用动态缓冲")

    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    monkeypatch.setattr(DownloadBufferPool, "write", forbidden)
    response = _request(client, "GET", url, wait_for_release=True)
    assert response.status_code == 200
    assert response.content == b"native"


def test_client_disconnect_releases_leases_without_error_log(
    client: TestClient,
    app: FastAPI,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _, user_id = setup_users(client)
    payload = bytes(range(256)) * 32768
    content_id, file_id = seed_file(settings, user_id=user_id, index=1, payload=payload)
    url = _link(client, file_id)

    async def disconnect() -> None:
        loop = asyncio.get_running_loop()
        original_sendfile = loop.sendfile
        original_release = app.state.library_download.release
        released = asyncio.Event()

        async def unavailable(*args: object, **kwargs: object) -> None:
            raise SendfileNotAvailableError

        async def mark_release(target: object) -> None:
            await original_release(target)
            released.set()

        loop.sendfile = unavailable
        app.state.library_download.release = mark_release
        try:
            address = app.state.download_data_addresses[0]
            reader, writer = await asyncio.open_connection("127.0.0.1", address[1])
            writer.write(
                f"GET {url} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            await asyncio.wait_for(reader.read(1024), timeout=2)
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(released.wait(), timeout=3)
        finally:
            loop.sendfile = original_sendfile
            app.state.library_download.release = original_release

    if client.portal is None:
        raise RuntimeError("TestClient portal 未启动")
    client.portal.call(disconnect)
    assert app.state.download_connections._counts == {}
    assert app.state.library_download.leases.in_flight(content_id) == 0
    errors = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and record.name.startswith(("aiohttp", "aria2deck.api.aiohttp"))
    ]
    assert errors == []


async def test_peer_probe_reports_oserror_as_closed() -> None:
    def fail_dup() -> None:
        raise OSError("simulated reset")

    transport = SimpleNamespace(
        get_extra_info=lambda name: SimpleNamespace(dup=fail_dup)
    )
    assert _peer_closed(transport) is True


async def test_open_failure_releases_before_response_exists(tmp_path: Path) -> None:
    class MissingStore:
        async def open_read_handle(self, storage_path: str, entry: str | None = None) -> None:
            raise FileNotFoundError("missing")

    releases: list[str] = []

    async def release() -> None:
        releases.append("released")

    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=tmp_path / "missing.bin",
        display_name="missing.bin",
        total_size=0,
        range_spec=None,
    )
    with pytest.raises(FileNotFoundError):
        await LeaseSendfileResponse.open(
            target=target,
            content_store=MissingStore(),  # type: ignore[arg-type]
            releases=(release,),
            fallback_id=1,
        )
    assert releases == ["released"]


async def test_empty_file_skips_sendfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "empty.bin"
    path.write_bytes(b"")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="empty.bin",
        total_size=0,
        range_spec=None,
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("released")

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("空文件不得调用 sendfile")

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", forbidden)
    response = LeaseSendfileResponse(
        target=target,
        handle=path.open("rb"),
        releases=(release,),
        fallback_id=1,
        fallback_factory=None,
    )
    await response.prepare(request_with_open_transport("GET", "/api/v2/dl/token/empty.bin"))
    assert releases == ["released"]


@pytest.mark.parametrize("error", [OSError("simulated sendfile failure"), SendfileNotAvailableError()])
async def test_sendfile_error_closes_handle_and_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=RangeSpec(0, 6),
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("released")

    handle = path.open("rb")
    response = LeaseSendfileResponse(
        target=target,
        handle=handle,
        releases=(release,),
        fallback_id=1,
        fallback_factory=None,
    )
    request = request_with_open_transport("GET", "/api/v2/dl/token/payload.bin")

    async def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", fail)
    with pytest.raises(type(error)):
        await response.prepare(request)
    assert handle.closed
    assert releases == ["released"]


@pytest.mark.parametrize("reset", [False, True])
def test_peer_closed_probe_distinguishes_open_and_closed_sockets(reset: bool) -> None:
    left, right = socket.socketpair()
    try:
        transport = SimpleNamespace(get_extra_info=lambda name: left)
        assert _peer_closed(transport) is False
        if reset:
            right.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
        right.close()
        assert _peer_closed(transport) is True
    finally:
        left.close()
        right.close()


async def test_sendfile_unavailable_with_closed_peer_skips_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=None,
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("released")

    async def forbidden() -> None:
        raise AssertionError("对端已关闭时不得创建回退缓冲")

    handle = path.open("rb")
    response = LeaseSendfileResponse(
        target=target,
        handle=handle,
        releases=(release,),
        fallback_id=1,
        fallback_factory=forbidden,
    )
    request = request_with_open_transport("GET", "/api/v2/dl/token/payload.bin")
    left, right = socket.socketpair()
    right.close()
    request._protocol = SimpleNamespace(
        transport=SimpleNamespace(
            get_extra_info=lambda name: left, is_closing=lambda: False
        ),
        ssl_context=None,
        peername=None,
    )

    async def unavailable(*args: object, **kwargs: object) -> None:
        raise SendfileNotAvailableError

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", unavailable)
    try:
        await response.prepare(request)
    finally:
        left.close()
    assert handle.closed
    assert releases == ["released"]


async def test_darwin_uses_fallback_without_calling_native_sendfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", False)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=None,
    )
    calls: list[str] = []

    async def release() -> None:
        calls.append("release")

    class Fallback:
        async def write(
            self, *, writer: object, handle: object, offset: int, count: int
        ) -> None:
            calls.append(f"fallback:{offset}:{count}")

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Darwin 回退不得调用原生 sendfile")

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", forbidden)
    response = LeaseSendfileResponse(
        target=target,
        handle=path.open("rb"),
        releases=(release,),
        fallback_id=1,
        fallback_factory=Fallback,
    )
    await response.prepare(request_with_open_transport("GET", "/api/v2/dl/token/payload.bin"))
    assert calls == ["fallback:0:7", "release"]


async def test_later_sendfile_chunk_failure_does_not_restart_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=4 * 1024 * 1024 + 1,
        range_spec=None,
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("release")

    async def forbidden() -> None:
        raise AssertionError("首块成功后不得重新回退")

    response = LeaseSendfileResponse(
        target=target,
        handle=path.open("rb"),
        releases=(release,),
        fallback_id=1,
        fallback_factory=forbidden,
    )
    calls = 0

    async def fail_second_chunk(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise SendfileNotAvailableError

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", fail_second_chunk)
    with pytest.raises(SendfileNotAvailableError):
        await response.prepare(request_with_open_transport("GET", "/api/v2/dl/token/payload.bin"))
    assert calls == 2
    assert releases == ["release"]


async def test_client_closes_before_first_sendfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=None,
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("release")

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("已关闭 transport 不得调用 sendfile 或 write_eof")

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", forbidden)
    response = LeaseSendfileResponse(
        target=target,
        handle=path.open("rb"),
        releases=(release,),
        fallback_id=1,
        fallback_factory=None,
    )
    request = request_with_open_transport("GET", "/api/v2/dl/token/payload.bin")
    request._protocol = SimpleNamespace(
        transport=SimpleNamespace(is_closing=lambda: True),
        ssl_context=None,
        peername=None,
    )
    await response.prepare(request)
    assert response.handle.closed
    assert releases == ["release"]


async def test_client_closes_after_sendfile_before_write_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aria2deck.api.aiohttp_file_response.NATIVE_SENDFILE_SUPPORTED", True)
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=None,
    )
    releases: list[str] = []
    calls: list[int] = []
    closing = {"value": False}

    async def release() -> None:
        releases.append("release")

    async def sendfile(
        transport: object, fobj: object, offset: int, count: int, *, fallback: bool
    ) -> None:
        calls.append(offset)
        closing["value"] = True

    async def forbidden_write_eof(self: object, data: bytes = b"") -> None:
        raise AssertionError("transport 关闭后不得 write_eof")

    monkeypatch.setattr(asyncio.get_running_loop(), "sendfile", sendfile)
    monkeypatch.setattr(web.StreamResponse, "write_eof", forbidden_write_eof)
    response = LeaseSendfileResponse(
        target=target,
        handle=path.open("rb"),
        releases=(release,),
        fallback_id=1,
        fallback_factory=None,
    )
    request = request_with_open_transport("GET", "/api/v2/dl/token/payload.bin")
    request._protocol = SimpleNamespace(
        transport=SimpleNamespace(is_closing=lambda: closing["value"]),
        ssl_context=None,
        peername=None,
    )
    await response.prepare(request)
    assert calls == [0]
    assert response.handle.closed
    assert releases == ["release"]


@pytest.mark.parametrize("missing", ["writer", "transport"])
async def test_missing_response_prerequisite_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    path = tmp_path / "payload.bin"
    path.write_bytes(b"payload")
    target = DownloadTarget(
        content_id=1,
        storage_path="objects/file-1",
        entry_relative_path=None,
        physical_path=path,
        display_name="payload.bin",
        total_size=7,
        range_spec=None,
    )
    releases: list[str] = []

    async def release() -> None:
        releases.append("released")

    handle = path.open("rb")
    response = LeaseSendfileResponse(
        target=target,
        handle=handle,
        releases=(release,),
        fallback_id=1,
        fallback_factory=None,
    )
    request = request_with_open_transport("GET", "/api/v2/dl/token/payload.bin")
    if missing == "transport":
        request._protocol = SimpleNamespace(transport=None, ssl_context=None, peername=None)
    if missing == "writer":

        async def no_prepare(self: object, request: object) -> None:
            return None

        monkeypatch.setattr(web.StreamResponse, "prepare", no_prepare)
    with pytest.raises(RuntimeError):
        await response.prepare(request)
    assert handle.closed
    assert releases == ["released"]
