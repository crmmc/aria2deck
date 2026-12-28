from __future__ import annotations

import asyncio
import socket

import aiohttp
import pytest

from aria2deck.application.downloads.preflight import PreflightLimits
from aria2deck.domain.downloads import UPSTREAM_SIZE_UNDECLARED
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.http import (
    PublicResolver,
    SafeHttpClient,
    require_public_address,
    validate_public_url,
)


@pytest.mark.parametrize("url", ["https://example.com/a?x=1", "http://8.8.8.8/a"])
def test_public_url_accepts_safe_http_targets(url: str) -> None:
    validate_public_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1",
        "http://10.0.0.1",
        "http://169.254.1.1",
        "http://[::1]",
        "http://localhost",
        "ftp://example.com",
        "https://user@example.com",
        "https://example.com/#fragment",
        "https://example.com:bad",
    ],
)
def test_public_url_rejects_non_public_or_ambiguous_targets(url: str) -> None:
    with pytest.raises(DomainError):
        validate_public_url(url)


def test_public_address_rejects_malformed_ip() -> None:
    with pytest.raises(DomainError):
        require_public_address("not-an-ip")


# 知名 NAT64 前缀 64:ff9b::/96 的末 32 位是内嵌 IPv4，Python 3.12 的 is_global 对整个前缀放行。
_NAT64_EMBEDDED_PRIVATE = [
    "64:ff9b::7f00:1",  # 回环 127.0.0.1
    "64:ff9b::a00:1",  # RFC 1918 10.0.0.1
    "64:ff9b::c0a8:101",  # RFC 1918 192.168.1.1
    "64:ff9b::169.254.169.254",  # 链路本地
    "64:ff9b::",  # 未指定 0.0.0.0
    "64:ff9b::100.64.0.1",  # 共享地址空间 100.64.0.0/10
]
_IPV6_REJECTED = [
    *_NAT64_EMBEDDED_PRIVATE,
    "::127.0.0.1",  # 已废弃的 IPv4 兼容地址
    "::8.8.8.8",  # 兼容范围整体拒绝，即使内嵌公网 IPv4
    "::",
    "::1",
    "::ffff:127.0.0.1",  # IPv4 映射私网
    "64:ff9b:1::7f00:1",  # 本地 NAT64 前缀 64:ff9b:1::/48 维持拒绝
    "64:ff9b:1::808:808",
    "2002:0808:0808::",  # 6to4 维持现有整体拒绝
    "2001:db8::1",
    "fc00::1",
    "fe80::1",
]
_IPV6_ACCEPTED = [
    "64:ff9b::808:808",  # 内嵌 8.8.8.8
    "64:ff9b::1.1.1.1",
    "::ffff:8.8.8.8",  # IPv4 映射公网
    "2001:4860:4860::8888",
]


@pytest.mark.parametrize("address", _IPV6_REJECTED)
def test_public_address_rejects_nat64_private_and_ipv4_compatible(address: str) -> None:
    with pytest.raises(DomainError) as caught:
        require_public_address(address)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", *_IPV6_ACCEPTED])
def test_public_address_keeps_nat64_public_and_existing_semantics(address: str) -> None:
    require_public_address(address)


@pytest.mark.parametrize("address", _IPV6_REJECTED)
def test_public_url_rejects_nat64_private_and_ipv4_compatible_literals(address: str) -> None:
    with pytest.raises(DomainError) as caught:
        validate_public_url(f"http://[{address}]:8080/file")
    assert caught.value.code is ErrorCode.PERMISSION_DENIED


@pytest.mark.parametrize("address", _IPV6_ACCEPTED)
def test_public_url_keeps_nat64_public_literals(address: str) -> None:
    validate_public_url(f"https://[{address}]/file")


async def test_resolver_validates_real_dns_results_and_deduplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    def addresses(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    resolver = PublicResolver()
    assert len(await resolver.resolve("example.com", 443)) == 1
    await resolver.close()


async def test_resolver_rejects_private_dns_and_handles_empty_or_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def private(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", private)
    with pytest.raises(DomainError) as caught:
        await PublicResolver().resolve("rebind.example", 80)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED

    def failed(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        raise socket.gaierror("offline")

    monkeypatch.setattr(socket, "getaddrinfo", failed)
    with pytest.raises(DomainError) as caught:
        await PublicResolver().resolve("missing.example", 80)
    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE

    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])
    with pytest.raises(DomainError):
        await PublicResolver().resolve("empty.example", 80)


async def test_resolver_maps_idna_label_too_long_to_upstream_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超长 IDNA 标签让 getaddrinfo 抛 UnicodeError（ValueError 子类，不是 OSError），
    必须与 gaierror 同样按「目标域名无法解析」处理，不能穿出成 500。"""

    def too_long(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(socket, "getaddrinfo", too_long)
    with pytest.raises(DomainError) as caught:
        await PublicResolver().resolve("a" * 64 + ".com", 80)
    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE


@pytest.mark.parametrize(
    ("dns_address", "accepted"),
    [
        ("64:ff9b::7f00:1", False),
        ("64:ff9b::a00:1", False),
        ("64:ff9b::169.254:169.254", False),
        ("::127.0.0.1", False),
        ("64:ff9b::808:808", True),
    ],
)
async def test_resolver_applies_nat64_rules_to_dns_results(
    monkeypatch: pytest.MonkeyPatch, dns_address: str, accepted: bool
) -> None:
    def nat64(host: str, port: int, *, family: int, type: int) -> list[tuple[object, ...]]:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (dns_address, port, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", nat64)
    if accepted:
        results = await PublicResolver().resolve("cdn.example", 443)
        assert [(result["host"], result["family"]) for result in results] == [
            (dns_address, socket.AF_INET6)
        ]
        return
    with pytest.raises(DomainError) as caught:
        await PublicResolver().resolve("rebind.example", 443)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED


class Content:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.iterated = 0
        self.yielded = 0

    async def iter_chunked(self, size: int):
        self.iterated += 1
        for chunk in self.chunks:
            self.yielded += len(chunk)
            yield chunk


class Response:
    def __init__(
        self,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = Content(chunks or [])
        self.closed = False
        self.released = False
        self.close_count = 0
        self.release_count = 0

    def release(self) -> None:
        self.released = True
        self.release_count += 1

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


class Session:
    def __init__(self, responses: list[Response | Exception]) -> None:
        self.responses = responses
        # 每项 (method, url, headers)：三段探测的 GET / 带 Range 的 GET / HEAD 要能区分。
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False
        self.close_count = 0
        self.last_response: Response | None = None
        self.timeout: aiohttp.ClientTimeout | None = None

    async def request(
        self, method: str, url: str, *, headers: dict[str, str], allow_redirects: bool
    ) -> Response:
        self.requests.append((method, url, headers))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        self.last_response = response
        return response

    async def close(self) -> None:
        self.closed = True
        self.close_count += 1


class HangingSession(Session):
    """首个请求永远挂起，用于取消与总时长超时路径。"""

    def __init__(self) -> None:
        super().__init__([])
        self.started = asyncio.Event()

    async def request(
        self, method: str, url: str, *, headers: dict[str, str], allow_redirects: bool
    ) -> Response:
        self.requests.append((method, url, headers))
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def install_session(monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    def new_session(**kwargs: object) -> Session:
        timeout = kwargs.get("timeout")
        if isinstance(timeout, aiohttp.ClientTimeout):
            session.timeout = timeout
        return session

    monkeypatch.setattr("aria2deck.infrastructure.http.aiohttp.ClientSession", new_session)
    monkeypatch.setattr("aria2deck.infrastructure.http.aiohttp.TCPConnector", lambda **kwargs: object())


LIMITS = PreflightLimits()


async def preflight(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Response | Exception],
    *,
    url: str = "https://example.com/file",
    headers: dict[str, str] | None = None,
    max_bytes: int = 0,
    limits: PreflightLimits = LIMITS,
) -> object:
    session = Session(responses)
    install_session(monkeypatch, session)
    return await SafeHttpClient().preflight(
        url=url, headers=headers or {}, max_bytes=max_bytes, limits=limits
    ), session


async def collect(response: object) -> bytes:
    chunks = []
    async for chunk in response.body:  # type: ignore[attr-defined]
        chunks.append(chunk)
    return b"".join(chunks)


# --- 预检：大小判定 ---


@pytest.mark.parametrize(
    ("responses", "max_bytes", "expected_size", "expect_body_read"),
    [
        ([Response(200, {"Content-Length": "1024"})], 0, 1024, False),
        ([Response(200, {"Content-Length": "8"}, [b"12345678"])], 10, 8, False),
        # 无长度：第一段拿不到，第二段带 Range 的 GET 取总长，两段都不读 body。
        (
            [Response(200, {}, [b"ab", b"cd"]), Response(206, {"Content-Range": "bytes 0-0/4"})],
            10,
            4,
            False,
        ),
        ([Response(206, {"Content-Range": "bytes 0-3/2048", "Content-Length": "4"})], 0, 2048, False),
        (
            [Response(206, {"Content-Range": "bytes 0-1/*"}), Response(206, {"Content-Range": "bytes 0-0/4"})],
            10,
            4,
            False,
        ),
    ],
)
async def test_preflight_declared_or_measured_size(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Response],
    max_bytes: int,
    expected_size: int,
    expect_body_read: bool,
) -> None:
    outcome, session = await preflight(monkeypatch, responses, max_bytes=max_bytes)
    assert outcome.final_url == "https://example.com/file"
    assert outcome.declared_size == expected_size
    body_read = [response.content.iterated > 0 for response in responses]
    assert body_read == [expect_body_read] * len(responses)
    assert all(response.closed for response in responses)
    assert session.closed is True


@pytest.mark.parametrize(
    "responses",
    [
        [Response(200, {"Content-Length": "11"})],  # 声明长度超限：不读 body 立即拒绝
        [Response(200, {}), Response(206, {"Content-Range": "bytes 0-0/11"})],  # Range 探测拿到总长超限
        [Response(413)],
        [Response(206, {"Content-Range": "bytes 0-0/11"})],
    ],
)
async def test_preflight_oversize_is_rejected_before_submitting(
    monkeypatch: pytest.MonkeyPatch, responses: list[Response]
) -> None:
    with pytest.raises(DomainError) as caught:
        await preflight(monkeypatch, responses, max_bytes=10)
    assert caught.value.code is ErrorCode.TASK_TOO_LARGE
    assert str(caught.value) == "下载超过系统单任务大小上限"
    assert all(response.content.yielded == 0 for response in responses)
    assert all(response.closed or response.released for response in responses)


@pytest.mark.parametrize(
    ("responses", "expected_size", "expected_error", "expected_requests"),
    [
        # expected_requests 每项是 (方法, 是否带 Range, 是否带 Authorization)。
        (
            [Response(206, {"Content-Range": "bytes 0-1/*"}), Response(206, {"Content-Range": "bytes 0-0/4"})],
            4,
            None,
            [("GET", False, True), ("GET", True, True)],
        ),  # 第一段 206 带 *：Range 探测取总长
        (
            [Response(200, {}), Response(200, {"Content-Length": "4"})],
            4,
            None,
            [("GET", False, True), ("GET", True, True)],
        ),  # Range 被忽略返回 200：取完整长度
        (
            [Response(200, {}), Response(416), Response(200, {"Content-Length": "4"})],
            4,
            None,
            [("GET", False, True), ("GET", True, True), ("HEAD", False, True)],
        ),  # 416：进 HEAD
        (
            [Response(200, {}), Response(200, {}), Response(405)],
            None,
            "不支持 Range 或 HEAD 探测",
            [("GET", False, True), ("GET", True, True), ("HEAD", False, True)],
        ),  # HEAD 405：三段都无长度，拒绝
        (
            [Response(200, {}), Response(416), Response(200, {})],
            None,
            "不支持 Range 或 HEAD 探测",
            [("GET", False, True), ("GET", True, True), ("HEAD", False, True)],
        ),  # HEAD 无长度：三段都无长度，拒绝
        (
            [Response(200, {}), Response(206, {"Content-Range": "invalid"})],
            None,
            "Content-Range",
            [("GET", False, True), ("GET", True, True)],
        ),  # 第二段 206 格式错误照抛，不退化到 HEAD
        (
            [
                Response(200, {}),
                Response(302, {"Location": "https://other.example/file"}),
                Response(206, {"Content-Range": "bytes 0-0/4"}),
            ],
            4,
            None,
            [("GET", False, True), ("GET", True, True), ("GET", False, False)],
        ),  # Range 探测跨源重定向：第二跳清空全部请求头（含 Range 与认证）
    ],
)
async def test_preflight_range_head_branches(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Response],
    expected_size: int | None,
    expected_error: str | None,
    expected_requests: list[tuple[str, bool, bool]],
) -> None:
    session = Session(list(responses))
    install_session(monkeypatch, session)
    if expected_error is not None:
        with pytest.raises(DomainError) as caught:
            await SafeHttpClient().preflight(
                url="https://example.com/file",
                headers={"Authorization": "secret"},
                max_bytes=0,
                limits=LIMITS,
            )
        assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
        assert expected_error in str(caught.value)
    else:
        outcome = await SafeHttpClient().preflight(
            url="https://example.com/file",
            headers={"Authorization": "secret"},
            max_bytes=0,
            limits=LIMITS,
        )
        assert outcome.final_url == "https://example.com/file"
        assert outcome.declared_size == expected_size
    assert [
        (method, "Range" in request_headers, "Authorization" in request_headers)
        for method, _url, request_headers in session.requests
    ] == expected_requests
    assert all(response.closed or response.released for response in responses)
    assert session.closed is True


@pytest.mark.parametrize(
    ("responses", "expected_size", "expected_code", "expected_requests"),
    [
        (
            [Response(200, {}), aiohttp.ClientError("offline"), Response(200, {"Content-Length": "4"})],
            4,
            None,
            [("GET", False, True), ("GET", True, True), ("HEAD", False, True)],
        ),  # Range 探测网络错误归为拿不到长度，进 HEAD
        (
            [Response(200, {}), TimeoutError(), Response(200, {"Content-Length": "4"})],
            4,
            None,
            [("GET", False, True), ("GET", True, True), ("HEAD", False, True)],
        ),  # Range 探测超时同样进 HEAD
        (
            [Response(200, {}), Response(413)],
            None,
            ErrorCode.TASK_TOO_LARGE,
            [("GET", False, True), ("GET", True, True)],
        ),  # Range 探测 413 照抛超限，不进 HEAD
    ],
    ids=["range-client-error", "range-timeout", "range-413"],
)
async def test_preflight_range_probe_failures_fall_through_or_raise(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Response | Exception],
    expected_size: int | None,
    expected_code: ErrorCode | None,
    expected_requests: list[tuple[str, bool, bool]],
) -> None:
    session = Session(list(responses))
    install_session(monkeypatch, session)
    if expected_code is not None:
        with pytest.raises(DomainError) as caught:
            await SafeHttpClient().preflight(
                url="https://example.com/file",
                headers={"Authorization": "secret"},
                max_bytes=0,
                limits=LIMITS,
            )
        assert caught.value.code is expected_code
    else:
        outcome = await SafeHttpClient().preflight(
            url="https://example.com/file",
            headers={"Authorization": "secret"},
            max_bytes=0,
            limits=LIMITS,
        )
        assert outcome.declared_size == expected_size
    assert [
        (method, "Range" in request_headers, "Authorization" in request_headers)
        for method, _url, request_headers in session.requests
    ] == expected_requests
    assert session.closed is True


@pytest.mark.parametrize(
    "responses",
    [
        [Response(200, {}), Response(200, {}), Response(405)],  # GET 无长度 + Range 被忽略 + HEAD 405
        [Response(200, {}), Response(416), Response(200, {})],  # GET 无长度 + Range 416 + HEAD 无长度
    ],
    ids=["range-ignored-head-405", "range-416-head-undeclared"],
)
async def test_preflight_rejects_when_all_probes_undeclared(
    monkeypatch: pytest.MonkeyPatch, responses: list[Response]
) -> None:
    """三段都拿不到长度的来源在添加前拒绝，body 一个字节都不读。"""
    session = Session(list(responses))
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com/file", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert str(caught.value) == UPSTREAM_SIZE_UNDECLARED
    assert "不支持 Range 或 HEAD 探测" in str(caught.value)
    assert all(response.content.yielded == 0 for response in responses)
    assert all(response.closed or response.released for response in responses)
    assert [method for method, _url, _headers in session.requests] == ["GET", "GET", "HEAD"]
    assert session.closed is True


@pytest.mark.parametrize(
    ("response", "expected_code", "message_part"),
    [
        (Response(416), ErrorCode.UPSTREAM_FAILURE, "416"),
        (Response(500), ErrorCode.UPSTREAM_FAILURE, "500"),
        (Response(404), ErrorCode.UPSTREAM_FAILURE, "404"),
        (Response(200, {"Content-Length": "bad"}), ErrorCode.UPSTREAM_FAILURE, "Content-Length"),
        (Response(200, {"Content-Length": "-1"}), ErrorCode.UPSTREAM_FAILURE, "Content-Length"),
        (Response(206, {"Content-Range": "invalid"}), ErrorCode.UPSTREAM_FAILURE, "Content-Range"),
        (Response(206, {"Content-Range": "bytes 6-5/20"}), ErrorCode.UPSTREAM_FAILURE, "Content-Range"),
        (Response(206, {"Content-Range": "bytes 5-20/20"}), ErrorCode.UPSTREAM_FAILURE, "Content-Range"),
        (aiohttp.ClientError("offline"), ErrorCode.UPSTREAM_FAILURE, "上游下载服务请求失败"),
        (UnicodeError("label empty or too long"), ErrorCode.UPSTREAM_FAILURE, "上游下载服务请求失败"),
        (TimeoutError(), ErrorCode.UPSTREAM_FAILURE, "上游下载服务请求失败"),
    ],
)
async def test_preflight_upstream_failures_are_not_disguised_as_risk_control(
    monkeypatch: pytest.MonkeyPatch, response: Response | Exception, expected_code: ErrorCode, message_part: str
) -> None:
    session = Session([response])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com/file", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is expected_code
    assert message_part in str(caught.value)
    assert session.closed is True


# --- 预检：重定向 ---


async def test_preflight_cross_origin_redirect_drops_source_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = Response(302, {"Location": "https://other.example/final"})
    final = Response(200, {"Content-Length": "2"})
    outcome, session = await preflight(
        monkeypatch,
        [redirect, final],
        headers={"Authorization": "secret", "X-Custom": "v", "Accept-Encoding": "br"},
    )
    assert (outcome.final_url, outcome.declared_size) == ("https://other.example/final", 2)
    assert session.requests[0][2] == {"Authorization": "secret", "X-Custom": "v", "Accept-Encoding": "br"}
    assert session.requests[1] == ("GET", "https://other.example/final", {"Accept-Encoding": "identity"})
    assert redirect.released is True
    assert final.closed is True
    assert session.closed is True


async def test_preflight_same_origin_redirect_keeps_authentication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session([Response(301, {"Location": "/next"}), Response(200, {"Content-Length": "1"})])
    install_session(monkeypatch, session)
    outcome = await SafeHttpClient().preflight(
        url="https://example.com/start",
        headers={"Authorization": "secret"},
        max_bytes=0,
        limits=LIMITS,
    )
    assert outcome.final_url == "https://example.com/next"
    assert session.requests[1][2]["Authorization"] == "secret"


@pytest.mark.parametrize("url", ["http://127.0.0.1/file", "http://10.0.0.1/file"])
async def test_preflight_rejects_private_ip_literal_without_request(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    session = Session([Response(200, {"Content-Length": "1"})])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(url=url, headers={}, max_bytes=0, limits=LIMITS)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == "目标地址不是公网地址"
    assert session.requests == []
    assert session.closed is True


@pytest.mark.parametrize("url", ["http://localhost/file", "http://app.localhost/file"])
async def test_preflight_rejects_localhost_without_request(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    session = Session([Response(200, {"Content-Length": "1"})])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(url=url, headers={}, max_bytes=0, limits=LIMITS)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == "目标地址必须是安全的 HTTP(S) 地址"
    assert session.requests == []


@pytest.mark.parametrize("address", ["64:ff9b::7f00:1", "::ffff:127.0.0.1", "::127.0.0.1"])
async def test_preflight_rejects_nat64_private_literals_without_request(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    session = Session([Response(200, {"Content-Length": "1"})])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url=f"http://[{address}]/file", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert session.requests == []


async def test_preflight_redirect_to_private_target_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = Response(302, {"Location": "http://127.0.0.1/private"})
    session = Session([redirect])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(url="https://example.com", headers={}, max_bytes=0, limits=LIMITS)
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == "目标地址不是公网地址"
    assert len(session.requests) == 1
    assert redirect.released is True
    assert session.closed is True


@pytest.mark.parametrize(
    ("responses", "expected_message", "expected_requests"),
    [
        ([Response(302)], "重定向无效", 1),  # 缺 Location
        ([Response(302, {"Location": ""})], "重定向无效", 1),  # 空目标等于回到自身，判循环
        (
            [Response(302, {"Location": "ftp://example.com/x"})],
            "目标地址必须是安全的 HTTP(S) 地址",
            1,
        ),
        (
            [Response(302, {"Location": f"/hop{n}"}) for n in range(11)],
            "重定向无效",
            11,
        ),  # 每跳不同地址，超过 max_redirects=10
    ],
)
async def test_preflight_invalid_redirects_are_risk_control_rejections(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Response],
    expected_message: str,
    expected_requests: int,
) -> None:
    session = Session(list(responses))
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == expected_message
    assert len(session.requests) == expected_requests
    assert session.closed is True


async def test_preflight_repeated_same_target_is_a_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([Response(302, {"Location": "/next"})] * 3)
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    # 第二次访问同一地址即判循环，不发第三个请求。
    assert len(session.requests) == 2
    assert session.closed is True


async def test_preflight_detects_redirect_loop_early(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session(
        [Response(302, {"Location": "/b"}), Response(302, {"Location": "/a"})]
    )
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com/a", headers={}, max_bytes=0, limits=LIMITS
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert [url for _method, url, _headers in session.requests] == [
        "https://example.com/a",
        "https://example.com/b",
    ]
    assert session.closed is True


async def test_preflight_max_redirects_comes_from_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([Response(302, {"Location": f"/hop{n}"}) for n in range(5)])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com",
            headers={},
            max_bytes=0,
            limits=PreflightLimits(max_redirects=2),
        )
    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert len(session.requests) == 3


# --- 预检：取消、超时与关闭 ---


async def test_preflight_closes_session_when_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    session = HangingSession()
    install_session(monkeypatch, session)
    task = asyncio.create_task(
        SafeHttpClient().preflight(url="https://example.com", headers={}, max_bytes=0, limits=LIMITS)
    )
    await asyncio.wait_for(session.started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.closed is True


async def test_preflight_uses_limit_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([Response(200, {"Content-Length": "1"})])
    install_session(monkeypatch, session)
    limits = PreflightLimits(connect_timeout_seconds=3.0, read_timeout_seconds=4.0)
    await SafeHttpClient().preflight(url="https://example.com", headers={}, max_bytes=0, limits=limits)
    assert session.timeout is not None
    assert session.timeout.total is None
    assert session.timeout.sock_connect == 3.0
    assert session.timeout.sock_read == 4.0


# --- Tracker 列表抓取（保留的 open 路径） ---


@pytest.mark.parametrize(
    "responses,expected",
    [
        ([Response(302)], ErrorCode.UPSTREAM_FAILURE),
        ([Response(413)], ErrorCode.TASK_TOO_LARGE),
        ([Response(500)], ErrorCode.UPSTREAM_FAILURE),
        ([aiohttp.ClientError("offline")], ErrorCode.UPSTREAM_FAILURE),
        ([UnicodeError("label empty or too long")], ErrorCode.UPSTREAM_FAILURE),
    ],
)
async def test_open_maps_errors_and_closes_session(
    monkeypatch: pytest.MonkeyPatch, responses: list[Response | Exception], expected: ErrorCode
) -> None:
    session = Session(responses)
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().open(url="https://example.com", headers={})
    assert caught.value.code is expected
    assert session.closed is True


async def test_tracker_fetch_is_limited_and_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([Response(200, chunks=[b"udp://tracker.example:80"])])
    install_session(monkeypatch, session)
    assert await SafeHttpClient().fetch_text("https://example.com/list") == "udp://tracker.example:80"

    session = Session([Response(200, chunks=[b"x" * (1024 * 1024 + 1)])])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().fetch_text("https://example.com/large")
    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE

    session = Session([Response(200, chunks=[b"\xff"])])
    install_session(monkeypatch, session)
    with pytest.raises(DomainError):
        await SafeHttpClient().fetch_text("https://example.com/invalid")


async def test_tracker_fetch_keeps_total_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([Response(200, chunks=[b"udp://tracker.example:80"])])
    install_session(monkeypatch, session)
    await SafeHttpClient(timeout_seconds=7.5).fetch_text("https://example.com/trackers")
    assert session.timeout is not None
    assert session.timeout.total == 7.5
    assert session.timeout.sock_connect is None
    assert session.timeout.sock_read is None


async def test_safe_http_b7_preflight_malformed_location_is_domain_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = Response(302, {"Location": "http://["})
    session = Session([redirect])
    install_session(monkeypatch, session)

    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().preflight(
            url="https://example.com", headers={}, max_bytes=0, limits=LIMITS
        )

    assert caught.value.code is ErrorCode.PERMISSION_DENIED
    assert str(caught.value) == "重定向无效"
    assert redirect.release_count == 1
    assert redirect.close_count == 0
    assert session.close_count == 1


async def test_safe_http_b7_tracker_malformed_location_is_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = Response(302, {"Location": "http://["})
    session = Session([redirect])
    install_session(monkeypatch, session)

    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().fetch_text("https://example.com/list")

    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert str(caught.value) == "上游重定向地址无效"
    assert redirect.release_count == 1
    assert redirect.close_count == 0
    assert session.close_count == 1


async def test_safe_http_b7_open_cancellation_closes_session_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = HangingSession()
    install_session(monkeypatch, session)
    task = asyncio.create_task(SafeHttpClient().open(url="https://example.com", headers={}))
    await asyncio.wait_for(session.started.wait(), timeout=1)

    task.cancel("b7-cancel")
    with pytest.raises(asyncio.CancelledError) as caught:
        await task

    assert str(caught.value) == "b7-cancel"
    assert task.cancelled() is True
    assert session.close_count == 1


@pytest.mark.parametrize("status", [400, 500])
async def test_safe_http_b7_open_non_success_releases_response_once(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    response = Response(status)
    session = Session([response])
    install_session(monkeypatch, session)

    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().open(url="https://example.com", headers={})

    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert str(caught.value) == "上游下载服务请求失败"
    assert response.release_count == 1
    assert response.close_count == 0
    assert session.close_count == 1


async def test_safe_http_b7_open_unexpected_value_error_is_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ValueError("programming error")
    session = Session([error])
    install_session(monkeypatch, session)

    with pytest.raises(ValueError) as caught:
        await SafeHttpClient().open(url="https://example.com", headers={})

    assert caught.value is error
    assert session.close_count == 1


async def test_safe_http_b7_open_invalid_header_closes_response_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = Response(200, {"Content-Length": "invalid"})
    session = Session([response])
    install_session(monkeypatch, session)

    with pytest.raises(DomainError) as caught:
        await SafeHttpClient().open(url="https://example.com", headers={})

    assert caught.value.code is ErrorCode.UPSTREAM_FAILURE
    assert str(caught.value) == "上游 Content-Length 无效"
    assert response.close_count == 1
    assert response.release_count == 0
    assert session.close_count == 1


async def test_safe_http_b7_open_success_keeps_response_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = Response(200, {"Content-Length": "7"}, [b"tracker"])
    session = Session([response])
    install_session(monkeypatch, session)

    opened = await SafeHttpClient().open(url="https://example.com", headers={})
    assert response.close_count == 0
    assert response.release_count == 0
    assert session.close_count == 0

    assert await collect(opened) == b"tracker"
    assert response.close_count == 1
    assert response.release_count == 0
    assert session.close_count == 1
