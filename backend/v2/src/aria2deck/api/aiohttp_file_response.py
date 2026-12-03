from __future__ import annotations

import asyncio
import logging
import socket
import sys
from asyncio.exceptions import SendfileNotAvailableError
from collections.abc import Callable
from typing import IO, Protocol, cast

from aiohttp import ClientConnectionResetError, web
from aiohttp.abc import AbstractStreamWriter

from ..application.library.download import ContentReadStore
from ..application.library.models import DownloadTarget
from .download_headers import download_headers
from .streaming import Releaser, release_all

logger = logging.getLogger(__name__)

SENDFILE_CHUNK_BYTES = 2 * 1024 * 1024
# shortcut: Darwin 的 CPython 3.12 os.sendfile 在大块发送时会阻塞事件循环，CPython 修复后再恢复原生调用。
NATIVE_SENDFILE_SUPPORTED = sys.platform != "darwin"


def _peer_closed(transport: asyncio.Transport) -> bool:
    transport_socket = cast(socket.socket | None, transport.get_extra_info("socket"))
    if transport_socket is None:
        return False
    try:
        with transport_socket.dup() as probe:
            data = probe.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
    return data == b""


class DownloadFallback(Protocol):
    async def write(
        self,
        *,
        writer: AbstractStreamWriter,
        handle: IO[bytes],
        offset: int,
        count: int,
    ) -> None: ...


FallbackFactory = Callable[[], DownloadFallback]


class LeaseSendfileResponse(web.StreamResponse):
    def __init__(
        self,
        *,
        target: DownloadTarget,
        handle: IO[bytes],
        releases: tuple[Releaser, ...],
        fallback_id: int,
        fallback_factory: FallbackFactory | None,
    ) -> None:
        status, headers = download_headers(target, fallback_id=fallback_id)
        headers["Server"] = "uvicorn"
        super().__init__(status=status, headers=headers)
        self.target = target
        self.handle = handle
        self.releases = releases
        self.fallback_factory = fallback_factory

    @classmethod
    async def open(
        cls,
        *,
        target: DownloadTarget,
        content_store: ContentReadStore,
        releases: tuple[Releaser, ...],
        fallback_id: int,
        fallback_factory: FallbackFactory | None = None,
    ) -> LeaseSendfileResponse:
        try:
            handle = await content_store.open_read_handle(
                target.storage_path, target.entry_relative_path
            )
        except BaseException:
            await release_all(releases)
            raise
        return cls(
            target=target,
            handle=handle,
            releases=releases,
            fallback_id=fallback_id,
            fallback_factory=fallback_factory,
        )

    async def _write_fallback(
        self, *, writer: AbstractStreamWriter, offset: int, count: int
    ) -> None:
        if self.fallback_factory is None:
            raise SendfileNotAvailableError
        await self.fallback_factory().write(
            writer=writer, handle=self.handle, offset=offset, count=count
        )

    async def prepare(self, request: web.BaseRequest) -> AbstractStreamWriter | None:
        writer: AbstractStreamWriter | None = None
        try:
            writer = await super().prepare(request)
            if writer is None:
                raise RuntimeError("aiohttp 响应写入器不存在")
            transport = request.transport
            if transport is None:
                raise RuntimeError("aiohttp 请求传输通道不存在")
            range_spec = self.target.range_spec
            offset = 0 if range_spec is None else range_spec.start
            count = self.target.total_size if range_spec is None else range_spec.length
            if count > 0 and not NATIVE_SENDFILE_SUPPORTED:
                await self._write_fallback(writer=writer, offset=offset, count=count)
            elif count > 0:
                sent = 0
                while sent < count:
                    if transport.is_closing():
                        logger.info("下载客户端在文件发送前断开")
                        return writer
                    chunk = min(SENDFILE_CHUNK_BYTES, count - sent)
                    try:
                        await asyncio.get_running_loop().sendfile(
                            transport,
                            self.handle,
                            offset + sent,
                            chunk,
                            fallback=False,
                        )
                    except SendfileNotAvailableError:
                        if _peer_closed(transport):
                            logger.info("下载客户端在文件发送中断开")
                            return writer
                        if sent > 0:
                            raise
                        await self._write_fallback(writer=writer, offset=offset, count=count)
                        break
                    sent += chunk
            if transport.is_closing():
                logger.info("下载客户端在文件发送中断开")
                return writer
            await super().write_eof()
            return writer
        except (ConnectionError, ClientConnectionResetError) as error:
            logger.info("下载客户端连接中断 error_type=%s", type(error).__name__)
            return writer
        finally:
            try:
                await asyncio.to_thread(self.handle.close)
            finally:
                await release_all(self.releases)
