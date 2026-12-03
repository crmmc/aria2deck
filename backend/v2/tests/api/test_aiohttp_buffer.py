from __future__ import annotations

import asyncio
from io import BytesIO

import pytest

from aria2deck.api.aiohttp_buffer import (
    MAX_CHUNK_BYTES,
    MIN_CHUNK_BYTES,
    DownloadBufferPool,
)


@pytest.mark.parametrize(
    "budget,active,expected",
    [
        (16, 1, 16),
        (16, 2, 8),
        (16, 4, 4),
        (16, 16, 1),
        (16, 32, 1),
        (32, 1, 16),
        (32, 2, 16),
        (32, 4, 8),
        (32, 8, 4),
        (32, 32, 1),
        (64, 1, 16),
        (64, 4, 16),
        (64, 8, 8),
        (64, 64, 1),
    ],
)
def test_dynamic_chunk_curve(budget: int, active: int, expected: int) -> None:
    pool = DownloadBufferPool(budget * MIN_CHUNK_BYTES)
    pool._active_streams = active
    assert pool.chunk_size(64 * MIN_CHUNK_BYTES) == expected * MIN_CHUNK_BYTES
    assert pool.chunk_size(123) == 123


async def test_budget_wait_resume_and_accounting() -> None:
    pool = DownloadBufferPool(8 * MIN_CHUNK_BYTES)
    first = await pool.acquire(MIN_CHUNK_BYTES)
    second = await pool.acquire(2 * MIN_CHUNK_BYTES)
    third = await pool.acquire(4 * MIN_CHUNK_BYTES)
    assert pool.allocated_bytes == 7 * MIN_CHUNK_BYTES
    assert pool.in_use_bytes == 7 * MIN_CHUNK_BYTES

    waiting = asyncio.create_task(pool.acquire(2 * MIN_CHUNK_BYTES))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(waiting), timeout=0.05)
    assert pool.in_use_bytes == 7 * MIN_CHUNK_BYTES

    await pool.release(first)
    fourth = await asyncio.wait_for(waiting, timeout=1)
    assert len(fourth) == 2 * MIN_CHUNK_BYTES
    assert pool.allocated_bytes == 8 * MIN_CHUNK_BYTES
    for buffer in (second, third, fourth):
        await pool.release(buffer)
    assert pool.in_use_bytes == 0
    assert pool.free_bytes == 8 * MIN_CHUNK_BYTES
    assert pool.allocated_bytes <= pool.budget_bytes


async def test_larger_free_buffer_counts_actual_capacity() -> None:
    pool = DownloadBufferPool(16 * MIN_CHUNK_BYTES)
    large = await pool.acquire(4 * MIN_CHUNK_BYTES)
    await pool.release(large)
    reused = await pool.acquire(MIN_CHUNK_BYTES)
    assert reused is large
    assert len(reused) == 4 * MIN_CHUNK_BYTES
    assert pool.in_use_bytes == 4 * MIN_CHUNK_BYTES
    await pool.release(reused)


async def test_free_small_buffers_are_trimmed_for_large_request() -> None:
    pool = DownloadBufferPool(16 * MIN_CHUNK_BYTES)
    buffers = [
        await pool.acquire(MIN_CHUNK_BYTES),
        await pool.acquire(2 * MIN_CHUNK_BYTES),
        await pool.acquire(4 * MIN_CHUNK_BYTES),
    ]
    for buffer in buffers:
        await pool.release(buffer)
    large = await asyncio.wait_for(pool.acquire(MAX_CHUNK_BYTES), timeout=1)
    assert len(large) == MAX_CHUNK_BYTES
    assert pool.allocated_bytes == MAX_CHUNK_BYTES
    await pool.release(large)


async def test_cancelled_waiter_does_not_change_budget() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    held = await pool.acquire(MIN_CHUNK_BYTES)
    waiting = asyncio.create_task(pool.acquire(MIN_CHUNK_BYTES))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(waiting), timeout=0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await pool.release(held)
    assert pool.in_use_bytes == 0
    assert pool.allocated_bytes == MIN_CHUNK_BYTES


class _Transport:
    def __init__(self) -> None:
        self.pending = 0
        self.closing = False
        self.limits: tuple[int, int] | None = None

    def set_write_buffer_limits(self, *, high: int, low: int) -> None:
        self.limits = (high, low)

    def get_write_buffer_size(self) -> int:
        return self.pending

    def is_closing(self) -> bool:
        return self.closing


class _Writer:
    def __init__(self, *, block_drain: bool = False) -> None:
        self.transport = _Transport()
        self.received = bytearray()
        self.block_drain = block_drain
        self.drain_started = asyncio.Event()
        self._pending: memoryview | None = None

    async def write(self, chunk: memoryview) -> None:
        self._pending = chunk
        self.transport.pending = len(chunk)

    async def drain(self) -> None:
        self.drain_started.set()
        if self.block_drain:
            await asyncio.Event().wait()
        if self._pending is not None:
            self.received.extend(self._pending)
        self.transport.pending = 0


async def test_readinto_write_waits_for_transport_and_preserves_tail() -> None:
    pool = DownloadBufferPool(2 * MIN_CHUNK_BYTES)
    payload = bytes((index * 31 + index // 251) % 256 for index in range(3 * MIN_CHUNK_BYTES + 123))
    writer = _Writer()

    await pool.write(writer=writer, handle=BytesIO(payload), offset=17, count=len(payload) - 17)

    assert bytes(writer.received) == payload[17:]
    assert writer.transport.limits == (0, 0)
    assert pool.active_streams == 0
    assert pool.in_use_bytes == 0
    assert pool.allocated_bytes <= pool.budget_bytes


async def test_write_cancellation_releases_stream_and_buffer() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    writer = _Writer(block_drain=True)
    task = asyncio.create_task(
        pool.write(writer=writer, handle=BytesIO(b"x" * (2 * MIN_CHUNK_BYTES)), offset=0, count=2 * MIN_CHUNK_BYTES)
    )
    await asyncio.wait_for(writer.drain_started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.active_streams == 0
    assert pool.in_use_bytes == 0


class _FailingHandle:
    def seek(self, offset: int) -> None:
        return None

    def readinto(self, view: memoryview) -> int:
        raise OSError("simulated read failure")


async def test_read_failure_releases_stream_and_buffer() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    with pytest.raises(OSError):
        await pool.write(writer=_Writer(), handle=_FailingHandle(), offset=0, count=MIN_CHUNK_BYTES)
    assert pool.active_streams == 0
    assert pool.in_use_bytes == 0


async def test_invalid_budget_and_chunk_requests_are_rejected() -> None:
    with pytest.raises(ValueError):
        DownloadBufferPool(0)
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    with pytest.raises(ValueError):
        await pool.acquire(0)
    with pytest.raises(ValueError):
        await pool.acquire(MAX_CHUNK_BYTES + 1)


class _DelayedDrainWriter(_Writer):
    def __init__(self) -> None:
        super().__init__()
        self.drain_calls = 0

    async def drain(self) -> None:
        self.drain_calls += 1
        if self.drain_calls < 2:
            return
        await super().drain()


async def test_buffer_is_returned_only_after_transport_buffer_is_zero() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    payload = b"x" * MIN_CHUNK_BYTES
    writer = _DelayedDrainWriter()
    await pool.write(writer=writer, handle=BytesIO(payload), offset=0, count=len(payload))
    assert writer.drain_calls == 2
    assert bytes(writer.received) == payload
    assert pool.in_use_bytes == 0
    assert pool.active_streams == 0


async def test_readinto_eof_stops_without_looping() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    writer = _Writer()
    await pool.write(writer=writer, handle=BytesIO(b"x"), offset=0, count=1024)
    assert bytes(writer.received) == b"x"
    assert pool.active_streams == 0


class _ClosingWriter(_Writer):
    async def drain(self) -> None:
        self.transport.closing = True


async def test_close_during_drain_releases_stream_and_buffer() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)
    with pytest.raises(ConnectionError):
        await pool.write(
            writer=_ClosingWriter(),
            handle=BytesIO(b"x" * MIN_CHUNK_BYTES),
            offset=0,
            count=MIN_CHUNK_BYTES,
        )
    assert pool.active_streams == 0
    assert pool.in_use_bytes == 0


async def test_missing_transport_is_rejected() -> None:
    pool = DownloadBufferPool(MIN_CHUNK_BYTES)

    class _NoTransportWriter(_Writer):
        async def write(self, chunk: memoryview) -> None:
            self._pending = chunk

    writer = _NoTransportWriter()
    writer.transport = None
    with pytest.raises(RuntimeError):
        await pool.write(writer=writer, handle=BytesIO(b"x"), offset=0, count=1)
    assert pool.active_streams == 0
