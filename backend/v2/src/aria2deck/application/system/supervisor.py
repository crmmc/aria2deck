from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Any

from ...domain.errors import DomainError, ErrorCode

logger = logging.getLogger(__name__)
Runner = Callable[[], Coroutine[Any, Any, None]]
Sleep = Callable[[float], Awaitable[object]]

RESTART_BASE_SECONDS = 1.0
RESTART_MAX_SECONDS = 60.0
MAX_FAILURES = 5
STABLE_RESET_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class WorkerStatus:
    name: str
    state: str
    required: bool
    error_type: str | None


class WorkerSupervisor:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        stop_timeout_seconds: float = 30.0,
    ) -> None:
        self._definitions: dict[str, tuple[Runner, bool, bool]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._restart_tasks: dict[str, asyncio.Task[None]] = {}
        self._states: dict[str, str] = {}
        self._errors: dict[str, str | None] = {}
        self._failures: dict[str, int] = {}
        self._stable_since: dict[str, float] = {}
        self._stopping = False
        self._stop_timeout_seconds = stop_timeout_seconds
        self.clock = clock
        self.sleep = sleep

    def register(
        self, name: str, runner: Runner, *, required: bool = True, once: bool = False
    ) -> None:
        """注册后台任务；once=True 的任务执行一次后标记 done，异常退出也不重启。

        一次性任务用于启动补偿这类只做一次的场景，不参与就绪检查时应传 required=False。
        """
        if not name or name in self._definitions or self._tasks:
            raise DomainError(ErrorCode.INVALID_STATE, "后台任务注册无效")
        self._definitions[name] = (runner, required, once)
        self._states[name] = "pending"
        self._errors[name] = None

    async def start(self) -> None:
        if self._tasks:
            return
        self._stopping = False
        for name in self._definitions:
            self._launch(name)

    def _launch(self, name: str) -> None:
        runner, _required, _once = self._definitions[name]
        self._states[name] = "running"
        self._errors[name] = None
        self._stable_since[name] = self.clock()
        task: asyncio.Task[None] = asyncio.create_task(runner(), name=f"aria2deck:{name}")
        self._tasks[name] = task
        task.add_done_callback(partial(self._finished, name))

    def _finished(self, name: str, task: asyncio.Task[None]) -> None:
        if self._stopping or task.cancelled():
            self._states[name] = "stopped"
            return
        if self._definitions[name][2]:
            # 一次性任务：完成即终态，异常也不重启，待重建类状态由任务自己维护。
            self._states[name] = "done"
            self._errors[name] = None
            return
        error = task.exception()
        error_type = type(error).__name__ if error is not None else "WorkerExited"
        if self.clock() - self._stable_since[name] >= STABLE_RESET_SECONDS:
            self._failures.pop(name, None)
        failures = self._failures.get(name, 0) + 1
        self._failures[name] = failures
        self._errors[name] = error_type
        if failures >= MAX_FAILURES:
            self._states[name] = "failed"
            logger.warning(
                "后台任务重启次数耗尽 worker=%s error_type=%s failures=%s",
                name, error_type, failures,
            )
            return
        delay = min(RESTART_BASE_SECONDS * 2 ** (failures - 1), RESTART_MAX_SECONDS)
        self._states[name] = "restarting"
        logger.warning(
            "后台任务异常退出 worker=%s error_type=%s failures=%s restart_in_seconds=%s",
            name, error_type, failures, delay,
        )
        self._restart_tasks[name] = asyncio.create_task(
            self._restart(name, delay), name=f"aria2deck:restart:{name}"
        )

    async def _restart(self, name: str, delay: float) -> None:
        await self.sleep(delay)
        self._launch(name)

    async def stop(self) -> list[str]:
        first_stop = not self._stopping
        self._stopping = True
        restarts = self._restart_tasks
        self._restart_tasks = {}
        if first_stop:
            for task in (*restarts.values(), *self._tasks.values()):
                if not task.done():
                    task.cancel()
        task_names = {task: name for name, task in self._tasks.items()}
        task_names.update({task: name for name, task in restarts.items()})
        if task_names:
            done, pending = await asyncio.wait(
                task_names, timeout=self._stop_timeout_seconds
            )
        else:
            done, pending = set(), set()
        for task in done:
            if not task.cancelled():
                task.exception()
        self._restart_tasks = {
            name: task for name, task in restarts.items() if task in pending
        }
        pending_names: list[str] = []
        stopped: dict[str, asyncio.Task[None]] = {}
        for name, task in self._tasks.items():
            restart = restarts.get(name)
            if task in pending or (restart is not None and restart in pending):
                self._states[name] = "stopping"
                pending_names.append(name)
                logger.warning(
                    "后台任务停止超时 worker=%s timeout_seconds=%s",
                    name,
                    self._stop_timeout_seconds,
                )
                if task in pending:
                    stopped[name] = task
                continue
            self._states[name] = "stopped"
            self._errors[name] = None
        self._tasks = stopped
        return pending_names

    def snapshot(self) -> list[WorkerStatus]:
        return [
            WorkerStatus(name, self._states[name], required, self._errors[name])
            for name, (_runner, required, _once) in self._definitions.items()
        ]

    def readiness_errors(self) -> list[str]:
        errors: list[str] = []
        for name, (_runner, required, _once) in self._definitions.items():
            if required and self._states[name] != "running":
                errors.append(f"后台任务 {name} 未正常运行")
        return errors
