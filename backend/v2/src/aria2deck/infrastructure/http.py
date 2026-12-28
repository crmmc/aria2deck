from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import AsyncIterator, Mapping
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from ..application.downloads.models import UpstreamResponse
from ..application.downloads.preflight import PreflightLimits, PreflightOutcome
from ..domain.downloads import UPSTREAM_SIZE_UNDECLARED
from ..domain.errors import DomainError, ErrorCode

logger = logging.getLogger(__name__)

_REDIRECTS = {301, 302, 303, 307, 308}
# RFC 4291 已废弃的 IPv4 兼容地址 ::a.b.c.d。Python 3.12 的 is_global 不把它判为非公网。
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
# RFC 6052 知名 NAT64 前缀，末 32 位是内嵌 IPv4；is_global 同样不看内嵌地址。
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_MAX_REDIRECTS = 10
_READ_CHUNK = 64 * 1024
# 无长度来源的第二段探测：只要 1 字节，让服务器在 Content-Range 里回实体总长。
_RANGE_PROBE = "bytes=0-0"


def _upstream_error(message: str = "上游下载服务请求失败") -> DomainError:
    return DomainError(ErrorCode.UPSTREAM_FAILURE, message)


def require_public_address(value: str) -> None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise DomainError(ErrorCode.PERMISSION_DENIED, "目标地址无效") from None
    if isinstance(address, ipaddress.IPv6Address):
        if address in _IPV4_COMPATIBLE:
            raise DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址")
        if address in _NAT64_WELL_KNOWN:
            address = ipaddress.IPv4Address(address.packed[-4:])
    if not address.is_global:
        raise DomainError(ErrorCode.PERMISSION_DENIED, "目标地址不是公网地址")


def validate_public_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise DomainError(ErrorCode.PERMISSION_DENIED, "目标地址无效") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or host.rstrip(".").lower() == "localhost"
        or host.rstrip(".").lower().endswith(".localhost")
    ):
        raise DomainError(ErrorCode.PERMISSION_DENIED, "目标地址必须是安全的 HTTP(S) 地址")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    require_public_address(host)


class PublicResolver(AbstractResolver):
    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_UNSPEC
    ) -> list[ResolveResult]:
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, host, port, family=family, type=socket.SOCK_STREAM
            )
        except (socket.gaierror, UnicodeError):
            # 超长 IDNA 标签让 getaddrinfo 抛 UnicodeError（ValueError 子类，不是 OSError）。
            raise _upstream_error("目标域名无法解析") from None
        results: list[ResolveResult] = []
        seen: set[tuple[int, str, int]] = set()
        for info_family, _type, _proto, _canonical, sockaddr in infos:
            address = str(sockaddr[0])
            require_public_address(address)
            key = (info_family, address, port)
            if key in seen:
                continue
            seen.add(key)
            results.append(
                ResolveResult(
                    hostname=host,
                    host=address,
                    port=port,
                    family=info_family,
                    proto=socket.IPPROTO_TCP,
                    flags=0,
                )
            )
        if not results:
            raise _upstream_error("目标域名无法解析")
        return results

    async def close(self) -> None:
        return None


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port


def _content_length(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        raise _upstream_error("上游 Content-Length 无效") from None
    if parsed < 0:
        raise _upstream_error("上游 Content-Length 无效")
    return parsed


def _content_range_total(value: str) -> int | None:
    """206 的 Content-Range 只取实体总大小；`*` 表示上游没有可信总长。"""
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", value)
    if match is None:
        raise _upstream_error("上游 Content-Range 无效")
    start, end = int(match.group(1)), int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    if end < start or total is not None and (total <= start or end >= total):
        raise _upstream_error("上游 Content-Range 无效")
    return total


def _redirect_rejected(strict: bool, message: str) -> DomainError:
    # 预检把无效重定向归为风控拒绝（用户看到「被风控拒绝添加的任务」）；
    # Tracker 列表抓取保持上游故障语义，不伪装成安全风险。
    if strict:
        return DomainError(ErrorCode.PERMISSION_DENIED, "重定向无效")
    return _upstream_error(message)


class SafeHttpClient:
    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _session(timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=timeout,
            # 逐字读取线缆字节：自动解压会让读到的字节数与上游声明的（压缩后）
            # Content-Length 不一致；预检累计的实际字节数必须是 aria2 将写盘的字节数。
            # shortcut: 无视 Accept-Encoding 强推压缩的源按压缩原样计数，需要透明解压时再升级。
            auto_decompress=False,
        )

    async def _follow(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: Mapping[str, str],
        *,
        method: str,
        max_redirects: int,
        strict: bool,
    ) -> tuple[aiohttp.ClientResponse, str]:
        """逐跳校验重定向，返回 (最终响应, 最终 URL)；调用方负责关闭响应与会话。"""
        current = url
        current_headers = dict(headers)
        visited = {current}
        redirect_count = 0
        while True:
            validate_public_url(current)
            request_headers = dict(current_headers)
            if not any(name.lower() == "accept-encoding" for name in request_headers):
                # 请求原始字节；用户自带的编码偏好优先。
                request_headers["Accept-Encoding"] = "identity"
            response = await session.request(
                method, current, headers=request_headers, allow_redirects=False
            )
            if response.status not in _REDIRECTS:
                return response, current
            location = response.headers.get("Location")
            response.release()
            if location is None:
                raise _redirect_rejected(strict, "上游重定向缺少目标")
            try:
                following = urljoin(current, location)
            except ValueError:
                raise _redirect_rejected(strict, "上游重定向地址无效") from None
            validate_public_url(following)
            if _origin(following) != _origin(current):
                # Source headers are authentication context, not redirect payloads.
                current_headers = {}
            current = following
            redirect_count += 1
            if current in visited:
                raise _redirect_rejected(strict, "上游重定向循环")
            visited.add(current)
            if redirect_count > max_redirects:
                raise _redirect_rejected(strict, "上游重定向次数过多")

    async def open(
        self, *, url: str, headers: Mapping[str, str], total_timeout: bool = False
    ) -> UpstreamResponse:
        timeout = (
            aiohttp.ClientTimeout(total=self.timeout_seconds)
            if total_timeout
            else aiohttp.ClientTimeout(
                total=None,
                sock_connect=self.timeout_seconds,
                sock_read=self.timeout_seconds,
            )
        )
        session = self._session(timeout)
        response: aiohttp.ClientResponse | None = None
        try:
            response, _final_url = await self._follow(
                session, url, headers, method="GET", max_redirects=_MAX_REDIRECTS, strict=False
            )
            if response.status == 413:
                response.release()
                response = None
                raise DomainError(ErrorCode.TASK_TOO_LARGE, "上游内容超过大小限制")
            if response.status not in {200, 206}:
                response.release()
                response = None
                raise _upstream_error()
            return self._response(session, response)
        except BaseException as error:
            if response is not None:
                response.close()
            await session.close()
            if isinstance(error, TimeoutError | aiohttp.ClientError | OSError | UnicodeError):
                raise _upstream_error() from None
            raise

    def _response(
        self, session: aiohttp.ClientSession, response: aiohttp.ClientResponse
    ) -> UpstreamResponse:
        length = _content_length(response.headers.get("Content-Length"))
        total = length
        if response.status == 206:
            total = _content_range_total(response.headers.get("Content-Range", ""))

        async def close() -> None:
            response.close()
            await session.close()

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.content.iter_chunked(_READ_CHUNK):
                    yield chunk
            finally:
                await close()

        return UpstreamResponse(
            status=response.status,
            headers={
                key: response.headers[key]
                for key in ("Content-Length", "Content-Range")
                if key in response.headers
            },
            body=body(),
            total_bytes=total,
            body_bytes=length,
            close=close,
        )

    async def preflight(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        limits: PreflightLimits,
    ) -> PreflightOutcome:
        """三段探测取可信大小：GET → 带 Range 的 GET → HEAD，任一段拿到长度即结束，全程不读 body。

        第一段是真实 GET，与 aria2 的请求方式一致，最终 URL 只取第一段的。后两段是尽力而为的
        探测，从原始 URL 出发：网络错误、非 2xx 与无长度落到下一段，风控拒绝、413 与格式错误照抛。
        三段都拿不到长度时拒绝。所有退出路径都关闭响应与会话。
        """
        session = self._session(
            aiohttp.ClientTimeout(
                total=None,
                sock_connect=limits.connect_timeout_seconds,
                sock_read=limits.read_timeout_seconds,
            )
        )
        try:
            response, final_url = await self._follow(
                session, url, headers, method="GET", max_redirects=limits.max_redirects, strict=True
            )
            if response.status == 413:
                response.release()
                raise DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限")
            if response.status not in {200, 206}:
                logger.warning("预检上游返回状态码 status=%s", response.status)
                response.release()
                raise _upstream_error(f"上游返回状态码 {response.status}")
            declared = (
                _content_range_total(response.headers.get("Content-Range", ""))
                if response.status == 206
                else _content_length(response.headers.get("Content-Length"))
            )
            response.close()
            if declared is None:
                declared = await self._probe(
                    session, url, {**headers, "Range": _RANGE_PROBE}, method="GET", limits=limits
                )
            if declared is None:
                declared = await self._probe(session, url, headers, method="HEAD", limits=limits)
            if declared is None:
                raise _upstream_error(UPSTREAM_SIZE_UNDECLARED)
            self._require_within(declared, max_bytes)
            return PreflightOutcome(final_url, declared)
        except DomainError:
            raise
        except (TimeoutError, aiohttp.ClientError, OSError, UnicodeError):
            raise _upstream_error() from None
        finally:
            await session.close()

    async def _probe(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: Mapping[str, str],
        *,
        method: str,
        limits: PreflightLimits,
    ) -> int | None:
        """Range / HEAD 探测：206 取 Content-Range 总长（`*` 与格式错误口径同第一段），200 取 Content-Length。"""
        try:
            response, _final_url = await self._follow(
                session, url, headers, method=method, max_redirects=limits.max_redirects, strict=True
            )
        except (TimeoutError, aiohttp.ClientError, OSError, UnicodeError):
            return None
        try:
            if response.status == 413:
                raise DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限")
            if response.status == 206:
                return _content_range_total(response.headers.get("Content-Range", ""))
            if response.status == 200:
                return _content_length(response.headers.get("Content-Length"))
            return None
        finally:
            response.close()

    @staticmethod
    def _require_within(size: int, max_bytes: int) -> None:
        if max_bytes > 0 and size > max_bytes:
            raise DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限")

    async def fetch_text(self, url: str) -> str:
        response = await self.open(url=url, headers={}, total_timeout=True)
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in response.body:
                size += len(chunk)
                if size > 1024 * 1024:
                    raise DomainError(ErrorCode.UPSTREAM_FAILURE, "Tracker 远程列表超过 1 MiB")
                chunks.append(chunk)
        finally:
            await response.close()
        try:
            return b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError:
            raise _upstream_error("Tracker 远程列表不是 UTF-8 文本") from None
