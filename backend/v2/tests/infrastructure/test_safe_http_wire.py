"""真实 aiohttp 上游服务下的 HTTP 客户端线缆回归测试。

A3 后应用退出 HTTP 文件数据面，保留的只有 Tracker 列表抓取（`fetch_text`）与
添加任务前的三段探测预检（`preflight`）。这里验证真实套接字下的行为：
跨源重定向清头、可信长度判定、无长度来源经 Range 与 HEAD 取总长且不读 body。
"""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import AsyncIterator, Awaitable, Callable

import aiohttp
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


async def _stream_without_length(request: web.Request) -> web.StreamResponse:
    """不带 Content-Length 的 200：GET 下即 chunked，HEAD 下 aiohttp 不设长度也不写 body。"""
    response = web.StreamResponse()
    await response.prepare(request)
    return response


async def _range_206(request: web.Request) -> web.Response:
    return web.Response(
        status=206, body=RAW[:1], headers={"Content-Range": f"bytes 0-0/{len(RAW)}"}
    )


async def _head_with_length(request: web.Request) -> web.Response:
    return web.Response(status=200, headers={"Content-Length": str(len(RAW))})


async def _head_not_allowed(request: web.Request) -> web.Response:
    return web.Response(status=405)


class ChunkedOrigin:
    """不带 Content-Length 的上游：普通 GET 回 chunked 200，准备响应后等 release 才写 body；
    带 Range 的 GET 与 HEAD 按场景分流。"""

    def __init__(self, *, ranged: Handler, head: Handler = _head_not_allowed) -> None:
        self.ranged = ranged
        self.head = head
        self.release = asyncio.Event()
        self.methods: list[str] = []
        self.get_body_written = 0

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            self.methods.append("HEAD")
            return await self.head(request)
        if "Range" in request.headers:
            self.methods.append("RANGE")
            return await self.ranged(request)
        self.methods.append("GET")
        response = web.StreamResponse()
        await response.prepare(request)
        await self.release.wait()
        try:
            await response.write(RAW)
            self.get_body_written += len(RAW)
        except (ConnectionError, asyncio.CancelledError):
            pass
        return response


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
    """带 Content-Encoding 的压缩响应按压缩后长度计数，不透明解压。"""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.headers["Accept-Encoding"] if "Accept-Encoding" in request.headers else "")
        return web.Response(body=COMPRESSED, headers={"Content-Encoding": "gzip"})

    server = await run_upstream(**{"/file": handler})
    outcome = await preflight(str(server.make_url("/file")))
    assert outcome.declared_size == len(COMPRESSED)
    assert seen == ["identity"]


async def test_wire_preflight_chunked_stream_is_never_read(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """chunked 流不读 body：Range 被忽略、HEAD 回 200 但无 Content-Length，三段都拿不到长度，添加前拒绝。"""
    origin = ChunkedOrigin(ranged=_stream_without_length, head=_stream_without_length)
    server = await run_upstream(**{"/file": origin.handle})
    try:
        with pytest.raises(DomainError) as caught:
            await asyncio.wait_for(
                preflight(str(server.make_url("/file")), max_bytes=200), timeout=2
            )
        assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
        assert origin.methods == ["GET", "RANGE", "HEAD"]
        assert origin.get_body_written == 0
    finally:
        origin.release.set()


@pytest.mark.parametrize(
    ("ranged", "head", "expected_size", "expected_methods"),
    [
        (_range_206, _head_not_allowed, len(RAW), ["GET", "RANGE"]),  # A 支持 Range
        (_stream_without_length, _head_with_length, len(RAW), ["GET", "RANGE", "HEAD"]),  # B 忽略 Range
        (_stream_without_length, _head_not_allowed, None, ["GET", "RANGE", "HEAD"]),  # C 都不支持
    ],
    ids=["range", "head", "rejected"],
)
async def test_wire_preflight_chunked_source_probes_range_then_head(
    run_upstream: Callable[..., Awaitable[TestServer]],
    ranged: Handler,
    head: Handler,
    expected_size: int | None,
    expected_methods: list[str],
) -> None:
    """无长度来源在真实套接字下的三段探测：GET 的 body 一个字节都不需要。"""
    origin = ChunkedOrigin(ranged=ranged, head=head)
    server = await run_upstream(**{"/file": origin.handle})
    try:
        if expected_size is None:
            with pytest.raises(DomainError) as caught:
                await asyncio.wait_for(preflight(str(server.make_url("/file"))), timeout=2)
            assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
        else:
            outcome = await asyncio.wait_for(preflight(str(server.make_url("/file"))), timeout=2)
            assert outcome.final_url == str(server.make_url("/file"))
            assert outcome.declared_size == expected_size
        assert origin.methods == expected_methods
        assert origin.get_body_written == 0
    finally:
        origin.release.set()


async def test_wire_preflight_range_probe_clears_authorization_across_origins(
    run_upstream: Callable[..., Awaitable[TestServer]],
) -> None:
    """场景 D：Range 探测被 302 到另一 origin，第二跳不带 Authorization，206 的总长即结果。"""
    seen: list[dict[str, str]] = []

    async def target(request: web.Request) -> web.Response:
        seen.append({name: value for name, value in request.headers.items()})
        return await _range_206(request)

    other = await run_upstream(**{"/file": target})

    async def redirect(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": str(other.make_url("/file"))})

    origin = ChunkedOrigin(ranged=redirect)
    server = await run_upstream(**{"/file": origin.handle})
    try:
        outcome = await asyncio.wait_for(
            SafeHttpClient().preflight(
                url=str(server.make_url("/file")),
                headers={"Authorization": "secret"},
                max_bytes=0,
                limits=LIMITS,
            ),
            timeout=2,
        )
        assert outcome.final_url == str(server.make_url("/file"))
        assert outcome.declared_size == len(RAW)
        assert origin.methods == ["GET", "RANGE"]
        assert "Authorization" not in seen[0]
        assert origin.get_body_written == 0
    finally:
        origin.release.set()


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


async def test_safe_http_b7_wire_preflight_malformed_location_is_domain_error(
    run_upstream: Callable[..., Awaitable[TestServer]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def redirect(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "http://["})

    close_count = 0
    original_close = aiohttp.ClientSession.close

    async def counted_close(session: aiohttp.ClientSession) -> None:
        nonlocal close_count
        close_count += 1
        await original_close(session)

    monkeypatch.setattr(aiohttp.ClientSession, "close", counted_close)
    server = await run_upstream(**{"/file": redirect})

    with pytest.raises(DomainError) as caught:
        await preflight(str(server.make_url("/file")))

    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == "重定向无效"
    assert close_count == 1
