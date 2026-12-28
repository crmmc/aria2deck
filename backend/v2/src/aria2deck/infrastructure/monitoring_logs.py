from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from queue import Full, Queue
from threading import Thread

from ..application.system.logs import LogRecord, LogSegment
from ..domain.errors import DomainError, ErrorCode

logger = logging.getLogger(__name__)
FILE_LIMIT = 10 * 1024 * 1024
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_NONBLOCK | os.O_NOFOLLOW
_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_EVENTS = {
    "startup": "应用日志已启动",
    "download_failure": "aria2 报告下载失败",
    "worker": "后台任务异常退出",
    "rpc": "RPC 内部错误",
    "rpc_batch": "RPC 子调用错误",
    "rpc_network": "aria2 传输异常",
    "rpc_offline": "aria2 调用失败",
    "rpc_response": "aria2 非 200 响应",
    "request": "未处理请求异常",
    "ws": "WS 连接异常",
    "poll": "生命周期轮询单项失败",
    "cleanup": "终态清理单项失败",
    "link": "签发下载链接",
    "pack": "打包任务失败",
    "pack_retry": "打包任务暂态失败",
    "admission": "登记入库成功",
    "rejected": "登记入库失败",
    "admission_error": "登记入库异常",
    "nginx": "Nginx 配置热重载失败",
    "event": "应用事件",
}
_FIELD = re.compile(
    r"gid=[a-fA-F0-9]{16}|(?:attempt_id|pack_id|content_id|retry_count|total|issued)=[0-9]{1,19}"
    r"|error_code=[0-9]{1,3}|status=[1-5][0-9]{2}"
    r"|error_type=(?:DomainError|ValueError|TimeoutError|ConnectionError|OSError|RuntimeError"
    r"|ClientConnectionError|OperationalError|IntegrityError|WorkerExited|PermissionError)"
    r"|worker=(?:download-polling|download-recovery-pending|download-listener|account-deletion"
    r"|history-retention|tracker-refresh|content-deletion|disk-admission|pack-dispatcher"
    r"|pack-source-cleanup|download-link-janitor)"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T_ ][0-9:.]{8,18}(?:Z|[+-][0-9:]{5})?")
_GATEWAY = re.compile(
    r"status=([45][0-9]{2}) duration=([0-9]{1,8}\.[0-9]{3})"
    r"(?: method=(GET|PUT|HEAD|POST|PATCH|DELETE|OPTIONS)\b)?"
)
_ENGINE_ERRORS = {
    "2": "连接超时",
    "3": "找不到资源",
    "4": "多次找不到资源",
    "5": "下载速度过低",
    "6": "网络异常",
    "7": "下载中断",
    "8": "服务器不支持断点续传",
    "9": "磁盘空间不足",
    "13": "目标文件已存在",
    "15": "无法打开文件",
    "16": "无法创建或截断文件",
    "17": "文件读写失败",
    "18": "无法创建目录",
    "19": "域名解析失败",
    "22": "HTTP 响应头异常",
    "23": "重定向次数过多",
    "24": "HTTP 认证失败",
    "26": "种子文件损坏或信息缺失",
    "27": "磁力链接无效",
    "29": "远程服务暂不可用",
    "32": "校验失败",
}


def _application_line(record: logging.LogRecord) -> bytes:
    message = str(record.msg)
    event = next((key for key, text in _EVENTS.items() if message.startswith(text)), "event")
    fields = [str(int(record.created * 1000)), record.levelname, event]
    if event != "event" and isinstance(record.args, tuple):
        names = re.findall(r"(\w+)=%[sr]", message)
        for name, value in zip(names, record.args, strict=False):
            if isinstance(value, int | str) and _FIELD.fullmatch(f"{name}={value}"):
                fields.append(f"{name}={value}")
    return (" ".join(fields) + "\n").encode()


def _parse_application(text: str) -> LogRecord:
    parts = text.split()
    if len(parts) < 3 or not re.fullmatch(r"[0-9]{13}", parts[0]) or parts[1] not in _LEVELS:
        return LogRecord(None, "INFO", "应用事件")
    event = _EVENTS.get(parts[2], "应用事件")
    fields = [field for field in parts[3:] if _FIELD.fullmatch(field)]
    return LogRecord(int(parts[0]), parts[1], " ".join([event, *fields]))


def _timestamp(text: str) -> int | None:
    match = _DATE.search(text)
    if match:
        with suppress(ValueError, OverflowError, OSError):
            instant = datetime.fromisoformat(match[0])
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=UTC)
            return int(instant.timestamp() * 1000)
    return None


def _parse_external(source: str, text: str) -> LogRecord | None:
    stamp = _timestamp(text)
    if source == "nginx":
        if "syslogd " in text:
            return None
        match = _GATEWAY.search(text)
        if not match:
            return LogRecord(stamp, "WARNING", "网关事件")
        status, duration, method = match.groups()
        detail = f"请求异常 status={status} duration={duration}"
        if method:
            detail += f" method={method}"
        return LogRecord(stamp, "ERROR" if status.startswith("5") else "WARNING", detail)
    code = re.search(r"\berrorCode=([0-9]{1,3})\b", text)
    if not code and "[ERROR]" not in text and "[WARN]" not in text:
        return None
    level = "ERROR" if "[ERROR]" in text or code else "WARNING"
    message = "下载引擎异常" if level == "ERROR" else "下载引擎警告"
    details = [_ENGINE_ERRORS.get(code[1], message) if code else message]
    if match := re.search(r"\bGID[=#:]? *([a-fA-F0-9]{16})\b", text, re.IGNORECASE):
        details.append(f"gid={match[1]}")
    if code:
        details.append(f"error_code={code[1]}")
    return LogRecord(stamp, level, " ".join(details))


def _filenames(directory: int, source: str) -> list[str]:
    if source == "aria2":
        with os.scandir(directory) as entries:
            archives = sorted(
                entry.name for entry in entries
                if re.fullmatch(r"@[0-9a-f]{24}\.[su]", entry.name)
            )
        return [*archives[-4:], "current"]
    oldest = 3 if source == "app" else 2
    return [f"current.{oldest - index}" for index in range(3)] + ["current"]


def _read_block(descriptor: int, offset: int, size: int) -> bytes:
    data = os.pread(descriptor, size, offset)
    if len(data) != size:
        raise DomainError(ErrorCode.STALE_EVENT, "日志已变更，请重新查询")
    return data


class MonitoringLogs(logging.Handler):
    def __init__(self, root: Path, external: Path = Path("/var/log/monitoring")) -> None:
        super().__init__(logging.INFO)
        self._root = root
        self._external = external
        self._logger = logging.getLogger("aria2deck")
        self._queue: Queue[bytes | None] = Queue(maxsize=1024)
        self.dropped = 0

    def start(self) -> None:
        self._thread = Thread(target=self._write, name="monitoring-log", daemon=True)
        self._thread.start()
        self._level = self._logger.level
        self._fallback = None if self._logger.hasHandlers() else logging.lastResort
        if self._fallback:
            self._logger.addHandler(self._fallback)
        self._logger.setLevel(logging.INFO)
        self._logger.addHandler(self)
        logger.info("应用日志已启动")

    async def stop(self) -> None:
        self._logger.removeHandler(self)
        if self._fallback:
            self._logger.removeHandler(self._fallback)
        self._logger.setLevel(self._level)
        try:
            await asyncio.to_thread(self._queue.put, None, True, 0.1)
        except Full:
            pass
        await asyncio.to_thread(self._thread.join, 0.5)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._queue.put_nowait(_application_line(record))
        except Full:
            self.dropped += 1

    def _write(self) -> None:
        while (line := self._queue.get()) is not None:
            try:
                self._append(line)
            except Exception:  # noqa: BLE001  # 单条日志异常计入 dropped 后继续消费
                self.dropped += 1

    def _append(self, line: bytes) -> None:
        self._root.mkdir(mode=0o700, exist_ok=True)
        with ExitStack() as resources:
            root = os.open(self._root, _DIR)
            resources.callback(os.close, root)
            with suppress(FileExistsError):
                os.mkdir("app", mode=0o700, dir_fd=root)
            directory = os.open("app", _DIR, dir_fd=root)
            resources.callback(os.close, directory)
            with suppress(FileNotFoundError):
                current = os.stat("current", dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(current.st_mode):
                    raise OSError
                if current.st_size + len(line) > FILE_LIMIT:
                    names = _filenames(directory, "app")
                    for backup, previous in zip(names, names[1:], strict=False):
                        with suppress(FileNotFoundError):
                            os.replace(previous, backup, src_dir_fd=directory, dst_dir_fd=directory)
            flags = _FILE | os.O_WRONLY | os.O_APPEND | os.O_CREAT
            descriptor = os.open("current", flags, 0o600, dir_fd=directory)
            resources.callback(os.close, descriptor)
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise OSError
            if os.write(descriptor, line) != len(line):
                raise OSError

    @contextmanager
    def segments(self, source: str) -> Iterator[list[LogSegment]]:
        if source not in {"app", "aria2", "nginx"}:
            raise DomainError(ErrorCode.INVALID_INPUT, "日志来源无效")
        path = self._root if source == "app" else self._external
        with ExitStack() as resources:
            try:
                root = os.open(path, _DIR)
                resources.callback(os.close, root)
                directory = os.open(source, _DIR, dir_fd=root)
                resources.callback(os.close, directory)
            except FileNotFoundError:
                yield []
                return
            files = []
            for name in _filenames(directory, source):
                try:
                    descriptor = os.open(name, _FILE | os.O_RDONLY, dir_fd=directory)
                except FileNotFoundError:
                    continue
                resources.callback(os.close, descriptor)
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise DomainError(ErrorCode.INVALID_STATE, "日志文件无效")
                files.append(LogSegment(
                    metadata.st_ino, metadata.st_size,
                    partial(_read_block, descriptor),
                ))
            yield files

    def parse(self, source: str, line: bytes) -> LogRecord | None:
        text = line[:4096].decode(errors="replace").strip()
        if not text:
            return None
        if source == "app":
            return _parse_application(text)
        return _parse_external(source, text)
