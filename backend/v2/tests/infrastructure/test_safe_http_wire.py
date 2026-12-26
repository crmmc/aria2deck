"""真实 aiohttp 上游服务下的 HTTP 客户端线缆回归测试。

A3 后应用退出 HTTP 文件数据面，保留的只有 Tracker 列表抓取（`fetch_text`）与
添加任务前的一次 GET 预检（`preflight`）。这里验证真实套接字下的行为：
跨源重定向清头、可信长度判定、无长度按线缆字节计数、超限即停。
"""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import aria2deck.infrastructure.http as http_module
from aria2deck.application.downloads.preflight import PreflightLimits, PreflightOutcome
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.http import SafeHttpClient

RAW = b"aria2deck wire regression payload " * 32
COMPRESSED = gzip.compress(RAW, mtime=0)
assert len(COMPRESSED) < len(RAW)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
LIMITS = PreflightLimits()


@pytest.fixture(autouse=True)
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 线级行为测试不关心 SSRF 策略（已有独立单测），只放开回环地址。
    monkeypatch.setattr(http_module, "require_public_address", lambda value: None)


@pytest.fixture
async def run_upstream() -> AsyncIterator[Callable[..., Awaitable[TestServer]]]:
    started: list[TestServer] = []

    async def start(**routes: Handler) -> TestServer:
        app = web.Application()
        for path, handler in routes.items():
            app.router.add_get(path, handler)
        server = TestServer(app)
        await server.start_server()
        started.append(server)
        return server

    yield start
    for server in started:
        await server.close()


async def preflight(url: str, *, max_bytes: int = 0) -> PreflightOutcome:
    return await SafeHttpClient().preflight(
        url=url, headers={}, max_bytes=max_bytes, limits=LIMITS
    )


async def test_wire_preflight_cross_origin_redirect_drops_authorization(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """跨源重定向后认证头与自定义头都不再发往新主机。"""
    second: list[dict[str, str]] = []

    async def final(request: web.Request) -> web.Response:
        second.append({name: value for name, value in request.headers.items()})
        return web.Response(body=RAW)

    other = await run_upstream(**{"/file": final})

    async def redirect(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": str(other.make_url("/file"))})

    origin = await run_upstream(**{"/file": redirect})

    outcome = await SafeHttpClient().preflight(
        url=str(origin.make_url("/file")),
        headers={"Authorization": "secret", "X-Custom": "v", "Accept-Encoding": "br"},
        max_bytes=0,
        limits=LIMITS,
    )

    assert outcome.final_url == str(other.make_url("/file"))
    assert outcome.declared_size == len(RAW)
    assert "Authorization" not in second[0]
    assert "X-Custom" not in second[0]
    assert second[0]["Accept-Encoding"] == "identity"


async def test_wire_preflight_same_origin_redirect_keeps_authorization(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    seen: list[dict[str, str]] = []

    async def redirect(request: web.Request) -> web.Response:
        return web.Response(status=301, headers={"Location": "/next"})

    async def final(request: web.Request) -> web.Response:
        seen.append({name: value for name, value in request.headers.items()})
        return web.Response(body=RAW)

    server = await run_upstream(**{"/start": redirect, "/next": final})

    outcome = await SafeHttpClient().preflight(
        url=str(server.make_url("/start")),
        headers={"Authorization": "secret"},
        max_bytes=0,
        limits=LIMITS,
    )

    assert outcome.final_url == str(server.make_url("/next"))
    assert seen[0]["Authorization"] == "secret"


async def test_wire_preflight_declared_length_is_not_read(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """有 Content-Length 时不读 body：上游写一半就挂起也能立刻拿到可信大小。"""
    release = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Length": str(len(RAW))})
        await response.prepare(request)
        await response.write(RAW[:16])
        await release.wait()
        return response

    server = await run_upstream(**{"/file": handler})
    try:
        outcome = await asyncio.wait_for(preflight(str(server.make_url("/file"))), timeout=2)
    finally:
        release.set()
    assert outcome.declared_size == len(RAW)


async def test_wire_preflight_declared_oversize_is_rejected_without_reading(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(body=RAW)

    server = await run_upstream(**{"/file": handler})
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url=str(server.make_url("/file")),
            headers={},
            max_bytes=len(RAW) - 1,
            limits=LIMITS,
        )
    assert caught.value.code is ErrorCode.TASK_TOO_LARGE


async def test_wire_preflight_undeclared_length_counts_wire_bytes(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """无 Content-Length 时读到 EOF，可信大小等于线缆字节数（压缩原样，与 aria2 写盘一致）。"""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.headers["Accept-Encoding"] if "Accept-Encoding" in request.headers else "")
        return web.Response(body=COMPRESSED, headers={"Content-Encoding": "gzip"})

    server = await run_upstream(**{"/file": handler})
    outcome = await preflight(str(server.make_url("/file")))
    assert outcome.declared_size == len(COMPRESSED)
    assert seen == ["identity"]


async def test_wire_preflight_undeclared_oversize_stops_at_limit_plus_one(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """无长度分块流：读到上限加一字节即停；客户端断开后上游写失败，不会把整份写完。"""
    written = 0
    total_chunks = 256
    finished = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        nonlocal written
        response = web.StreamResponse()
        await response.prepare(request)
        try:
            for _ in range(total_chunks):
                await response.write(b"x" * 65536)
                written += 1
                await asyncio.sleep(0)
            await response.write_eof()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            finished.set()
        return response

    server = await run_upstream(**{"/file": handler})
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url=str(server.make_url("/file")), headers={}, max_bytes=200, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.TASK_TOO_LARGE
    # 16 MiB 远超套接字缓冲区：客户端在 201 字节处断开后，上游写失败，不会把整份写完。
    await asyncio.wait_for(finished.wait(), timeout=5)
    assert written < total_chunks


@pytest.mark.parametrize("name", ["accept-encoding", "Accept-Encoding", "ACCEPT-ENCODING"])
async def test_wire_user_supplied_accept_encoding_is_not_duplicated(
    run_upstream: Callable[..., Awaitable[TestServer]], name: str
) -> None:
    echoed: list[list[str]] = []

    async def handler(request: web.Request) -> web.Response:
        echoed.append(request.headers.getall("Accept-Encoding", []))
        return web.Response(body=RAW)

    server = await run_upstream(**{"/file": handler})
    outcome = await SafeHttpClient().preflight(
        url=str(server.make_url("/file")), headers={name: "br"}, max_bytes=0, limits=LIMITS
    )
    assert outcome.declared_size == len(RAW)
    assert echoed == [["br"]]


async def test_wire_preflight_206_uses_entity_total(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            status=206,
            body=RAW[:10],
            headers={"Content-Range": f"bytes 0-9/{len(RAW)}"},
        )

    server = await run_upstream(**{"/file": handler})
    outcome = await preflight(str(server.make_url("/file")))
    assert outcome.declared_size == len(RAW)


async def test_wire_fetch_text_reads_tracker_list(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(body="udp://tracker.example:80")

    server = await run_upstream(**{"/file": handler})
    assert await SafeHttpClient().fetch_text(str(server.make_url("/file"))) == "udp://tracker.example:80"
