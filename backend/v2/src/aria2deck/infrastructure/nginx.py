from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from time import monotonic

from ..application.settings.nginx import NginxReloader, render_nginx_locations
from ..domain.errors import DomainError, ErrorCode

logger = logging.getLogger(__name__)

WorkerPids = Callable[[], frozenset[int]]
SignalSender = Callable[[int, int], None]
Sleep = Callable[[float], Awaitable[object]]
Clock = Callable[[], float]


class NginxConfigReloader(NginxReloader):
    def __init__(
        self,
        path: Path,
        *,
        master_pid: int = 1,
        timeout_seconds: float = 5.0,
        worker_pids: WorkerPids | None = None,
        signal_sender: SignalSender = os.kill,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = monotonic,
        proc_root: Path = Path("/proc"),
    ) -> None:
        self.path = path
        self.master_pid = master_pid
        self.timeout_seconds = timeout_seconds
        self._injected_worker_pids = worker_pids
        self.signal_sender = signal_sender
        self.sleep = sleep
        self.clock = clock
        self.proc_root = proc_root

    async def apply(self, limits: Mapping[str, int]) -> None:
        candidate = render_nginx_locations(limits)
        exists = self.path.exists()
        previous = self.path.read_text() if exists else None
        if previous == candidate:
            return
        old_workers = self._worker_pids()
        try:
            self._write(candidate)
            self.signal_sender(self.master_pid, signal.SIGHUP)
            await self._wait_for_new_worker(old_workers)
            return
        except (OSError, TimeoutError) as error:
            logger.warning("Nginx 配置热重载失败 error_type=%s", type(error).__name__)

        failed_workers = self._worker_pids()
        message = "下载连接配置热重载失败，请稍后重试"
        try:
            if previous is None:
                self.path.unlink(missing_ok=True)
            else:
                self._write(previous)
            self.signal_sender(self.master_pid, signal.SIGHUP)
            await self._wait_for_new_worker(failed_workers)
        except (OSError, TimeoutError) as error:
            logger.error(
                "Nginx 旧配置恢复失败，需要执行 deploy/nginx/restart.sh error_type=%s",
                type(error).__name__,
            )
            message = "下载连接配置热重载失败，请执行 deploy/nginx/restart.sh 联动恢复"
        raise DomainError(ErrorCode.RECOVERY_UNSAFE, message) from None

    def _write(self, content: str) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(content)
        temporary.replace(self.path)

    def _worker_pids(self) -> frozenset[int]:
        if self._injected_worker_pids is not None:
            return self._injected_worker_pids()
        workers: set[int] = set()
        for entry in self.proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = entry.joinpath("status").read_text()
            except OSError:
                continue
            fields = {
                line.split(":", 1)[0]: line.split(":", 1)[1].strip()
                for line in status.splitlines()
                if ":" in line
            }
            if fields.get("Name") == "nginx" and fields.get("PPid") == str(self.master_pid):
                workers.add(int(entry.name))
        return frozenset(workers)

    async def _wait_for_new_worker(self, previous: frozenset[int]) -> None:
        deadline = self.clock() + self.timeout_seconds
        while True:
            current = self._worker_pids()
            if current - previous:
                return
            if self.clock() >= deadline:
                raise TimeoutError
            await self.sleep(0.02)
