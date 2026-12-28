from __future__ import annotations

import asyncio
import hmac
import secrets
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from ...domain.errors import DomainError, ErrorCode

READ_LIMIT = 256 * 1024
PAGE_LIMIT = 200


@dataclass(frozen=True, slots=True)
class LogRecord:
    timestamp: int | None
    level: str
    message: str

    def text(self) -> str:
        stamp = "?"
        if self.timestamp is not None:
            instant = datetime.fromtimestamp(self.timestamp / 1000, UTC)
            stamp = instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return f"{stamp} {self.level} {self.message}\n"


@dataclass(frozen=True, slots=True)
class LogPage:
    available: bool
    records: tuple[LogRecord, ...]
    cursor: str | None
    before: str | None
    snapshot: str | None
    dropped: int


@dataclass(frozen=True, slots=True)
class LogSegment:
    identity: int
    size: int
    read: Callable[[int, int], bytes]


class LogStore(Protocol):
    @property
    def dropped(self) -> int: ...

    def segments(self, source: str) -> AbstractContextManager[list[LogSegment]]: ...

    def parse(self, source: str, line: bytes) -> LogRecord | None: ...


@dataclass(frozen=True, slots=True)
class _Filter:
    start: int | None
    end: int | None
    level: str | None
    keyword: str

    def matches(self, record: LogRecord) -> bool:
        if self.level and record.level != self.level:
            return False
        if self.start is not None and (record.timestamp is None or record.timestamp < self.start):
            return False
        if self.end is not None and (record.timestamp is None or record.timestamp > self.end):
            return False
        return self.keyword in record.message.casefold()


def _expired() -> DomainError:
    return DomainError(ErrorCode.STALE_EVENT, "日志已轮转，请重新查询")


def _offset(files: list[LogSegment], identity: int, position: int) -> int:
    base = 0
    for segment in files:
        if segment.identity == identity and position <= segment.size:
            return base + position
        base += segment.size
    raise _expired()


def _position(files: list[LogSegment], offset: int) -> tuple[int, int]:
    for segment in files[:-1]:
        if offset < segment.size:
            return segment.identity, offset
        offset -= segment.size
    return files[-1].identity, offset


def _read(files: list[LogSegment], start: int, end: int) -> bytes:
    blocks = []
    for segment in files:
        if end <= 0:
            break
        if start < segment.size:
            blocks.append(segment.read(max(0, start), min(end, segment.size) - max(0, start)))
        start -= segment.size
        end -= segment.size
    return b"".join(blocks)


class LogService:
    def __init__(self, store: LogStore) -> None:
        self._store = store
        self._key = secrets.token_bytes(32)
        self._exporting = False

    def _token(self, kind: str, *values: int) -> str:
        payload = ".".join(map(str, values))
        signature = hmac.digest(self._key, f"{kind}:{payload}".encode(), "sha256")
        return f"{payload}.{signature.hex()}"

    def _decode(self, kind: str, token: str) -> tuple[int, ...]:
        fields = token.split(".")[:-1]
        if fields and all(field.isascii() and field.isdigit() for field in fields):
            values = tuple(map(int, fields))
            if hmac.compare_digest(self._token(kind, *values).encode(), token.encode()):
                return values
        raise DomainError(ErrorCode.INVALID_INPUT, "日志位置无效，请重新查询")

    async def query(
        self, source: str, *, start: int | None = None, end: int | None = None,
        level: str | None = None, keyword: str = "", cursor: str | None = None,
        before: str | None = None,
    ) -> LogPage:
        if cursor is not None and before is not None:
            raise DomainError(ErrorCode.INVALID_INPUT, "只能指定一个日志位置")
        criteria = _Filter(start, end, level, keyword.casefold())
        return await asyncio.to_thread(
            self._page, source=source, criteria=criteria, cursor=cursor, before=before
        )

    def _page(
        self,
        *,
        source: str,
        criteria: _Filter,
        cursor: str | None,
        before: str | None,
    ) -> LogPage:
        dropped = self._store.dropped if source == "app" else 0
        forward = cursor is not None
        with self._store.segments(source) as files:
            if not files:
                return LogPage(False, (), None, None, None, dropped)
            end = sum(segment.size for segment in files)
            start = 0
            if cursor is not None:
                identity, position = self._decode(source + ".cursor", cursor)
                start = _offset(files, identity, position)
            if before is not None:
                first, identity, position = self._decode(source + ".before", before)
                if first != files[0].identity:
                    raise _expired()
                end = _offset(files, identity, position)
            if forward:
                end = min(end, start + READ_LIMIT)
            start = max(start, end - READ_LIMIT)
            data = _read(files, start, end)
            if start and not forward:
                skip = data.find(b"\n") + 1
                if skip < len(data):
                    start += skip
                data = data[skip:]
            complete = data.rfind(b"\n") + 1
            if complete or len(data) < READ_LIMIT:
                end = start + complete
            data = data[:complete]
            lines = data.split(b"\n")[:-1]
            records = []
            scanned = 0
            for line in lines if forward else reversed(lines):
                scanned += len(line) + 1
                record = self._store.parse(source, line)
                if record and criteria.matches(record):
                    records.append(record)
                    if len(records) == PAGE_LIMIT:
                        if forward:
                            end = start + scanned
                        if not forward:
                            start = end - scanned
                        break
            if not forward:
                records.reverse()
            first = files[0].identity
            last = _position(files, end)
            previous = self._token(source + ".before", first, *_position(files, start))
            return LogPage(
                True, tuple(records), self._token(source + ".cursor", *last),
                previous if start else None, self._token(source + ".snapshot", first, *last),
                dropped,
            )

    def _chunks(
        self, source: str, snapshot: str | None, criteria: _Filter,
    ) -> Generator[bytes, None, None]:
        with self._store.segments(source) as files:
            if not files:
                raise DomainError(ErrorCode.NOT_FOUND, "日志来源未接入")
            end = sum(segment.size for segment in files)
            if snapshot is not None:
                first, identity, position = self._decode(source + ".snapshot", snapshot)
                if first != files[0].identity:
                    raise _expired()
                end = _offset(files, identity, position)
            yield b""
            start = 0
            remainder = b""
            while start < end:
                stop = min(start + 65536, end)
                lines = (remainder + _read(files, start, stop)).split(b"\n")
                start = stop
                remainder = lines.pop()[:4096]
                yield "".join(
                    record.text() for line in lines
                    if (record := self._store.parse(source, line)) and criteria.matches(record)
                ).encode()

    async def download(
        self, source: str, *, start: int | None = None, end: int | None = None,
        level: str | None = None, keyword: str = "", snapshot: str | None = None,
    ) -> AsyncGenerator[bytes, None]:
        if self._exporting:
            raise DomainError(ErrorCode.RATE_LIMITED, "已有日志正在导出，请稍后重试")
        criteria = _Filter(start, end, level, keyword.casefold())
        chunks = self._chunks(source, snapshot, criteria)
        self._exporting = True

        def release(pending: asyncio.Task[bytes | None]) -> None:
            pending.exception()
            chunks.close()
            self._exporting = False

        async def stream() -> AsyncGenerator[bytes, None]:
            try:
                while True:
                    pending = asyncio.create_task(asyncio.to_thread(next, chunks, None))
                    block = await asyncio.shield(pending)
                    if block is None:
                        return
                    yield block
            finally:
                if pending.done():
                    release(pending)
                if not pending.done():
                    pending.add_done_callback(release)

        result = stream()
        await anext(result)
        return result
