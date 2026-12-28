from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from threading import Event

import pytest

from aria2deck.application.system.logs import READ_LIMIT, LogRecord, LogService
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure import monitoring_logs
from aria2deck.infrastructure.monitoring_logs import MonitoringLogs

STAMP = 1734567890123
GID = "0123456789abcdef"


def _line(attempt: int) -> bytes:
    return (
        f"{STAMP + attempt} WARNING download_failure gid={GID} attempt_id={attempt} error_code=7\n"
    ).encode()


def _current(root: Path, source: str = "app") -> Path:
    directory = root / source
    directory.mkdir()
    return directory / "current"


async def _download(service: LogService, source: str, snapshot: str | None = None) -> str:
    stream = await service.download(source, snapshot=snapshot)
    return b"".join([part async for part in stream]).decode()


async def test_monitoring_preserves_default_console_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    logger = logging.getLogger("aria2deck")
    monkeypatch.setattr(logger, "propagate", False)
    store = MonitoringLogs(tmp_path)
    store.start()
    try:
        logger.warning("后台任务异常退出 worker=download-polling")
    finally:
        await store.stop()
    assert capsys.readouterr().err == "后台任务异常退出 worker=download-polling\n"
    assert not logger.handlers


async def test_capture_strips_sensitive_arguments_before_writing(tmp_path: Path) -> None:
    store = MonitoringLogs(tmp_path)
    store.start()
    try:
        logger = logging.getLogger("aria2deck.application.downloads.lifecycle")
        logger.warning(
            "aria2 报告下载失败 gid=%s attempt_id=%s error_code=%s error_message=%s",
            GID, 42, "3", "https://example.invalid/secret?signature=private\nattempt_id=9",
        )
        logger.warning("raw=%s", "Bearer private")
        logger.info("登记入库成功 storage_path=%s content_id=%s", "/secret", 7)
    finally:
        await store.stop()
    current = tmp_path / "app/current"
    assert current.stat().st_mode & 0o777 == 0o600
    raw = current.read_text()
    assert "private" not in raw and "secret" not in raw and "attempt_id=9" not in raw
    service = LogService(store)
    page = await service.query("app")
    assert [record.message for record in page.records] == [
        "应用日志已启动",
        f"aria2 报告下载失败 gid={GID} attempt_id=42 error_code=3",
        "应用事件",
        "登记入库成功 content_id=7",
    ]
    assert not (await service.query("app", keyword="secret")).records
    assert await _download(service, "app") == "".join(record.text() for record in page.records)


@pytest.mark.parametrize(
    ("source", "line", "expected"),
    [
        (
            "nginx", "Jan 1 08:00:00 b41188d21518 gateway: 2024-01-01T08:00:00+08:00 "
            "status=504 duration=1.200 method=GET",
            LogRecord(1704067200000, "ERROR", "请求异常 status=504 duration=1.200 method=GET"),
        ),
        (
            "nginx", "2024-01-01T00:00:00Z status=403 duration=0.023",
            LogRecord(1704067200000, "WARNING", "请求异常 status=403 duration=0.023"),
        ),
        ("nginx", "2024-40-60T00:00:00Z", LogRecord(None, "WARNING", "网关事件")),
        (
            "aria2", "2024-01-01 00:00:00.123456789  [WARN] download failure",
            LogRecord(1704067200123, "WARNING", "下载引擎警告"),
        ),
        (
            "aria2", f"2024-01-01 00:00:00.000  [ERROR] GID#{GID} errorCode=3",
            LogRecord(1704067200000, "ERROR", f"找不到资源 gid={GID} error_code=3"),
        ),
        ("app", "unstructured", LogRecord(None, "INFO", "应用事件")),
    ],
)
async def test_sanitize_before_matching_or_export(
    tmp_path: Path, source: str, line: str, expected: LogRecord,
) -> None:
    path = _current(tmp_path, source)
    path.write_text(f"\n{line} password=private /private/token?sign=hidden\n")
    service = LogService(MonitoringLogs(tmp_path, external=tmp_path))
    assert (await service.query(source)).records == (expected,)
    assert not (await service.query(source, keyword="private")).records
    assert await _download(service, source) == expected.text()
    if expected.timestamp is None:
        assert not (await service.query(source, start=0)).records
        assert not (await service.query(source, end=STAMP)).records


async def test_filtered_export_follows_snapshot_across_rotations(tmp_path: Path) -> None:
    path = _current(tmp_path)
    path.write_bytes(_line(0) + _line(1) + _line(2))
    service = LogService(MonitoringLogs(tmp_path))
    page = await service.query("app", start=STAMP + 1, end=STAMP + 1, keyword="ARIA2")
    assert [record.timestamp for record in page.records] == [STAMP + 1]
    assert not (await service.query("app", level="INFO")).records
    with path.open("ab") as output:
        output.write(_line(3))
    path.rename(path.with_name("current.2"))
    path.with_name("current.1").write_bytes(_line(4))
    path.write_bytes(_line(5))
    stream = await service.download(
        "app", snapshot=page.snapshot, start=STAMP + 1, end=STAMP + 1, level="WARNING",
    )
    assert b"".join([part async for part in stream]).decode() == (
        f"2024-12-19T00:24:50.124Z WARNING aria2 报告下载失败 gid={GID} attempt_id=1 error_code=7\n"
    )
    recent = await service.query("app", cursor=page.cursor)
    assert [item.timestamp for item in recent.records] == [STAMP + index for index in (3, 4, 5)]
    assert not (await service.query("app", cursor=recent.cursor)).records
    assert len((await _download(service, "app", page.snapshot)).splitlines()) == 3
    path.with_name("current.2").unlink()
    with pytest.raises(DomainError, match="轮转"):
        await service.download("app", snapshot=page.snapshot)
    with pytest.raises(DomainError, match="轮转"):
        await service.query("app", before=recent.before)
    with pytest.raises(DomainError, match="轮转"):
        await service.query("app", cursor=page.cursor)


async def test_archive_names_are_source_specific(tmp_path: Path) -> None:
    aria = _current(tmp_path, "aria2")
    nginx = _current(tmp_path, "nginx")
    for index in range(3):
        aria.with_name(f"@{index:024x}.s").write_text(f"[ERROR] errorCode={index}\n")
        nginx.with_name(f"current.{index}").write_text(f"status=50{index} duration=1.000\n")
    aria.with_name("secret.log").write_text("[ERROR] errorCode=9\n")
    service = LogService(MonitoringLogs(tmp_path, external=tmp_path))
    engine = await service.query("aria2")
    gateway = await service.query("nginx")
    assert [item.message[-1] for item in engine.records] == ["0", "1", "2"]
    assert [item.message.split()[1] for item in gateway.records] == [
        "status=502", "status=501", "status=500",
    ]


async def test_multiline_engine_exception_and_daemon_noise(tmp_path: Path) -> None:
    _current(tmp_path, "aria2").write_text(
        "2024-01-01 00:00:00.123456789 12/15 10:00:12 [ERROR] https://private\n"
        "2024-01-01 00:00:00.123456789 Exception: [AbstractCommand.cc:351] errorCode=3 URI=secret\n"
        "2024-01-01 00:00:00.123456789   -> [stack frame] private\n"
    )
    _current(tmp_path, "nginx").write_text("Dec 15 02:02:14 host syslogd started: BusyBox\n")
    service = LogService(MonitoringLogs(tmp_path, external=tmp_path))
    assert (await service.query("aria2")).records == (
        LogRecord(1704067200123, "ERROR", "下载引擎异常"),
        LogRecord(1704067200123, "ERROR", "找不到资源 error_code=3"),
    )
    assert not (await service.query("nginx")).records


async def test_oversized_line_cannot_stall_tail(tmp_path: Path) -> None:
    path = _current(tmp_path)
    path.write_bytes(b"")
    service = LogService(MonitoringLogs(tmp_path))
    empty = await service.query("app")
    path.write_bytes(b"x" * READ_LIMIT + b"\n" + _line(1))
    partial = await service.query("app", cursor=empty.cursor)
    assert not partial.records and partial.cursor != empty.cursor
    tail = await service.query("app", cursor=partial.cursor)
    assert tail.records[0].timestamp == STAMP + 1


async def test_v48_backward_paging_crosses_oversized_line(tmp_path: Path) -> None:
    path = _current(tmp_path)
    # 前缀需大于 2 × READ_LIMIT − 超长行长，四次翻页才都落在文件内部。
    prefix = b"".join(_line(index) for index in range(3200))

    def fill(attempt: int, size: int) -> bytes:
        head = f"{STAMP + attempt} INFO ".encode()
        return head + b"p" * (size - len(head) - 1) + b"\n"

    oversized = fill(10000, 300 * 1024)
    block = fill(20000, 1454) + fill(20001, 1310) * 199
    assert len(block) == READ_LIMIT
    path.write_bytes(prefix + oversized + block)
    service = LogService(MonitoringLogs(tmp_path))
    page = await service.query("app")
    timestamps = set()
    for _ in range(4):
        before = page.before
        assert before is not None
        page = await service.query("app", before=before)
        assert page.before != before
        timestamps.update(record.timestamp for record in page.records)
    assert page.before is not None
    assert {STAMP + 20000, STAMP + 3199} <= timestamps


async def test_navigation_limited_reads_and_partial_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _current(tmp_path)
    service = LogService(MonitoringLogs(tmp_path))
    path.write_bytes(b"")
    empty = await service.query("app")
    assert empty.available and not empty.records
    path.write_bytes(b"".join(_line(index) for index in range(4000)) + _line(4000)[:-1])
    sizes = []
    original = os.pread

    def measure(descriptor: int, size: int, offset: int) -> bytes:
        sizes.append(size)
        return original(descriptor, size, offset)

    monkeypatch.setattr(os, "pread", measure)
    latest = await service.query("app")
    assert sum(sizes) == READ_LIMIT
    assert [record.timestamp for record in latest.records] == list(range(STAMP + 3800, STAMP + 4000))
    previous = await service.query("app", before=latest.before)
    assert previous.records[-1].timestamp == STAMP + 3799
    earliest = await service.query("app", cursor=empty.cursor)
    assert len(earliest.records) == 200
    assert earliest.records[0].timestamp == STAMP
    assert (await service.query("app", cursor=earliest.cursor)).records[0].timestamp == STAMP + 200
    older = await service.query("app", keyword="attempt_id=42 ")
    assert not older.records and older.before
    assert len((await service.query("app", before=older.before, keyword="attempt_id=42 ")).records) == 1
    with path.open("ab") as output:
        output.write(b"\n")
    sizes.clear()
    last = await service.query("app", cursor=latest.cursor)
    assert sizes == [len(_line(4000))]
    assert last.records[0].timestamp == STAMP + 4000
    assert len((await _download(service, "app")).splitlines()) == 4001


async def test_unavailable_invalid_and_cross_source_positions(tmp_path: Path) -> None:
    service = LogService(MonitoringLogs(tmp_path, external=tmp_path))
    assert not (await service.query("aria2")).available
    with pytest.raises(DomainError, match="未接入"):
        await service.download("aria2")
    with pytest.raises(DomainError, match="来源无效"):
        await service.query("../app")
    _current(tmp_path).write_bytes(_line(0))
    _current(tmp_path, "aria2").write_text("[WARN] event\n")
    page = await service.query("app")
    with pytest.raises(DomainError, match="位置无效"):
        await service.query("aria2", cursor=page.cursor)
    with pytest.raises(DomainError, match="位置无效"):
        await service.download("app", snapshot="invalid")
    with pytest.raises(DomainError, match="只能指定"):
        await service.query("app", cursor=page.cursor, before=page.cursor)


async def test_application_rotation_write_failure_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(monitoring_logs, "FILE_LIMIT", 40)
    store = MonitoringLogs(tmp_path)
    path = _current(tmp_path)
    outside = tmp_path / "private"
    outside.write_text("private")
    path.symlink_to(outside)
    store.start()
    await store.stop()
    assert outside.read_text() == "private" and store.dropped == 1
    with pytest.raises(OSError):
        await LogService(store).query("app")
    path.unlink()
    for _ in range(6):
        store.start()
        await store.stop()
    assert sorted(item.name for item in path.parent.iterdir()) == [
        "current", "current.1", "current.2", "current.3",
    ]
    page = await LogService(store).query("app")
    assert len(page.records) == 4 and page.dropped == 1
    assert sum(item.stat().st_size for item in path.parent.iterdir()) <= 4 * 40


async def test_reject_hardlinks_and_short_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _current(tmp_path)
    path.write_bytes(_line(1))
    secret = tmp_path / "private"
    secret.hardlink_to(path)
    store = MonitoringLogs(tmp_path)
    store.start()
    await store.stop()
    assert store.dropped == 1
    with pytest.raises(DomainError, match="文件无效"):
        await LogService(store).query("app")
    secret.unlink()
    monkeypatch.setattr(os, "write", lambda *args: 0)
    store.start()
    await store.stop()
    assert store.dropped == 2
    assert path.read_bytes() == _line(1)


async def test_queue_saturation_does_not_block_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MonitoringLogs(tmp_path)
    entered = Event()
    resume = Event()

    def blocked_writer(line: bytes) -> None:
        entered.set()
        assert resume.wait(timeout=5)

    monkeypatch.setattr(store, "_append", blocked_writer)
    store.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        logger = logging.getLogger("aria2deck")
        for _ in range(1027):
            logger.info("测试")
        assert store.dropped == 3
    finally:
        resume.set()
        await store.stop()


async def test_writer_recovers_after_non_os_errors_and_counts_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitoring_logs.logger, "info", lambda *args: None)
    store = MonitoringLogs(tmp_path)
    attempts = 0
    third_written = Event()
    written: list[bytes] = []

    def fail_twice(line: bytes) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise RuntimeError("simulated writer failure")
        written.append(line)
        third_written.set()

    monkeypatch.setattr(store, "_append", fail_twice)
    store.start()
    try:
        for _ in range(3):
            store.emit(
                logging.LogRecord(
                    "test", logging.INFO, __file__, 1, "应用事件", (), None
                )
            )
        assert await asyncio.to_thread(third_written.wait, 2)
    finally:
        await store.stop()

    assert attempts == 3
    assert store.dropped == 2
    assert len(written) == 1


async def test_stop_is_bounded_when_the_writer_is_dead_and_queue_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MonitoringLogs(tmp_path)
    for _ in range(1024):
        store._queue.put_nowait(b"pending")

    class DeadThread:
        def __init__(self) -> None:
            self.join_timeouts: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_timeouts.append(timeout)

    dead_thread = DeadThread()
    monkeypatch.setattr(store, "_thread", dead_thread, raising=False)
    monkeypatch.setattr(store, "_fallback", None, raising=False)
    monkeypatch.setattr(store, "_level", store._logger.level, raising=False)
    put_timeouts: list[float | None] = []
    original_put = store._queue.put

    def checked_put(
        item: bytes | None, block: bool = True, timeout: float | None = None
    ) -> None:
        put_timeouts.append(timeout)
        if timeout is None:
            raise AssertionError("满队列停止必须提供 put 超时")
        original_put(item, block=block, timeout=timeout)

    monkeypatch.setattr(store._queue, "put", checked_put)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(store.stop(), timeout=1)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 1
    assert put_timeouts and all(timeout is not None for timeout in put_timeouts)
    assert dead_thread.join_timeouts and all(
        timeout is not None for timeout in dead_thread.join_timeouts
    )


async def test_export_release_after_abort_and_truncation(tmp_path: Path) -> None:
    path = _current(tmp_path)
    path.write_bytes(_line(1))
    service = LogService(MonitoringLogs(tmp_path))
    stream = await service.download("app")
    with pytest.raises(DomainError) as busy:
        await service.download("app")
    assert busy.value.code == ErrorCode.RATE_LIMITED
    await stream.aclose()
    stream = await service.download("app")
    path.write_bytes(b"")
    with pytest.raises(DomainError, match="变更"):
        await anext(stream)
    assert not await _download(service, "app")


async def test_cancel_during_read_releases_export_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _current(tmp_path)
    path.write_bytes(_line(1))
    service = LogService(MonitoringLogs(tmp_path))
    entered = Event()
    resume = Event()
    closed = Event()
    original = os.close

    def blocked_read(descriptor: int, size: int, offset: int) -> bytes:
        entered.set()
        assert resume.wait(timeout=5)
        return _line(1)

    def mark_closed(descriptor: int) -> None:
        original(descriptor)
        closed.set()

    with monkeypatch.context() as patch:
        patch.setattr(os, "pread", blocked_read)
        patch.setattr(os, "close", mark_closed)
        stream = await service.download("app")
        task = asyncio.create_task(anext(stream))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        resume.set()
        assert await asyncio.to_thread(closed.wait, 2)
    assert "attempt_id=1" in await _download(service, "app")
