from __future__ import annotations

import asyncio
from typing import IO, Protocol, cast

from aiohttp.abc import AbstractStreamWriter

MIN_CHUNK_BYTES = 1024 * 1024
MAX_CHUNK_BYTES = 16 * 1024 * 1024
_CHUNK_SIZES = (1, 2, 4, 8, 16)


class _ReadIntoHandle(Protocol):
    def readinto(self, view: memoryview) -> int: ...


class DownloadBufferPool:
    def __init__(self, budget_bytes: int) -> None:
        if budget_bytes < MIN_CHUNK_BYTES:
            raise ValueError("下载缓冲预算不能小于 1 MiB")
        self.budget_bytes = budget_bytes
        self._allocated_bytes = 0
        self._free: dict[int, list[bytearray]] = {size * MIN_CHUNK_BYTES: [] for size in _CHUNK_SIZES}
        self._active_streams = 0
        self._condition = asyncio.Condition()

    @property
    def allocated_bytes(self) -> int:
        return self._allocated_bytes

    @property
    def free_bytes(self) -> int:
        return sum(len(buffers) * size for size, buffers in self._free.items())

    @property
    def in_use_bytes(self) -> int:
        return self._allocated_bytes - self.free_bytes

    @property
    def active_streams(self) -> int:
        return self._active_streams

    async def register_stream(self) -> None:
        async with self._condition:
            self._active_streams += 1

    async def unregister_stream(self) -> None:
        async with self._condition:
            self._active_streams -= 1
            self._condition.notify_all()

    def chunk_size(self, remaining: int) -> int:
        share = self.budget_bytes // max(self._active_streams, 1)
        target = 1 << (max(share, 1).bit_length() - 1)
        target = min(MAX_CHUNK_BYTES, max(MIN_CHUNK_BYTES, target))
        return min(target, remaining)

    def _take_free(self, size: int) -> bytearray | None:
        for candidate in sorted(self._free):
            if candidate >= size and self._free[candidate]:
                return self._free[candidate].pop()
        return None

    def _trim_free_for(self, size: int) -> None:
        for candidate in sorted(self._free, reverse=True):
            buffers = self._free[candidate]
            while buffers and self._allocated_bytes + size > self.budget_bytes:
                buffers.pop()
                self._allocated_bytes -= candidate

    async def acquire(self, requested: int) -> bytearray:
        if requested < 1 or requested > MAX_CHUNK_BYTES:
            raise ValueError("下载缓冲块大小必须在 1 字节到 16 MiB 之间")
        size = max(MIN_CHUNK_BYTES, 1 << (requested - 1).bit_length())
        async with self._condition:
            while True:
                buffer = self._take_free(size)
                if buffer is not None:
                    return buffer
                self._trim_free_for(size)
                if self._allocated_bytes + size <= self.budget_bytes:
                    buffer = bytearray(size)
                    self._allocated_bytes += size
                    return buffer
                await self._condition.wait()

    async def release(self, buffer: bytearray) -> None:
        async with self._condition:
            self._free[len(buffer)].append(buffer)
            self._condition.notify_all()

    async def write(
        self,
        *,
        writer: AbstractStreamWriter,
        handle: IO[bytes],
        offset: int,
        count: int,
    ) -> None:
        await self.register_stream()
        try:
            await asyncio.to_thread(handle.seek, offset)
            readinto = cast(_ReadIntoHandle, handle).readinto
            remaining = count
            while remaining > 0:
                chunk = self.chunk_size(remaining)
                buffer = await self.acquire(chunk)
                read_view = memoryview(buffer)[:chunk]
                write_view: memoryview | None = None
                try:
                    actual = await asyncio.to_thread(readinto, read_view)
                    if actual == 0:
                        break
                    write_view = read_view[:actual]
                    await writer.write(write_view)
                    await _drain_transport(writer)
                    remaining -= actual
                finally:
                    if write_view is not None:
                        write_view.release()
                    read_view.release()
                    del write_view, read_view
                    await self.release(buffer)
        finally:
            await self.unregister_stream()


async def _drain_transport(writer: AbstractStreamWriter) -> None:
    transport = cast(asyncio.Transport | None, getattr(writer, "transport", None))
    if transport is None:
        raise RuntimeError("aiohttp 回退写入缺少 transport")
    transport.set_write_buffer_limits(high=0, low=0)
    await writer.drain()
    while transport.get_write_buffer_size() > 0:
        if transport.is_closing():
            raise ConnectionError("下载连接在写缓冲清空前关闭")
        await writer.drain()


class DownloadBufferFactory:
    def __init__(self, budget_bytes: int) -> None:
        self.budget_bytes = budget_bytes
        self.pool: DownloadBufferPool | None = None

    def __call__(self) -> DownloadBufferPool:
        if self.pool is None:
            self.pool = DownloadBufferPool(self.budget_bytes)
        return self.pool


def buffer_factory(budget_bytes: int) -> DownloadBufferFactory:
    return DownloadBufferFactory(budget_bytes)
