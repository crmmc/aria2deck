from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from .connectivity import BackendConnectivity, BackendStatus
from .machine import MachineSpacePort
from .supervisor import WorkerStatus, WorkerSupervisor

SAMPLE_INTERVAL_SECONDS = 5


@dataclass(frozen=True, slots=True)
class Metrics:
    sampled_at_ms: int
    cpu_percent: float | None
    rss_bytes: int | None
    disk_total_bytes: int | None
    disk_free_bytes: int | None
    uptime_seconds: int
    download_backend: BackendStatus
    workers: tuple[WorkerStatus, ...]


class MonitoringService:
    def __init__(
        self,
        *,
        machine_space: MachineSpacePort,
        process_counters: Callable[[], tuple[float | None, int | None]],
        connectivity: BackendConnectivity,
        supervisor: WorkerSupervisor,
        clock_ms: Callable[[], int],
    ) -> None:
        self._machine_space = machine_space
        self._process_counters = process_counters
        self._connectivity = connectivity
        self._supervisor = supervisor
        self._clock_ms = clock_ms
        self._started = monotonic()
        self._last_sample = self._started
        self._last_cpu: float | None = None
        self._cached: Metrics | None = None
        self._lock = asyncio.Lock()

    def _read_counters(self) -> tuple[float | None, int | None, int | None, int | None]:
        cpu, rss = self._process_counters()
        try:
            total, _, free = self._machine_space.machine_disk_usage()
        except OSError:
            return cpu, rss, None, None
        return cpu, rss, total, free

    async def metrics(self) -> Metrics:
        async with self._lock:
            if self._cached and monotonic() - self._last_sample < SAMPLE_INTERVAL_SECONDS:
                return self._cached
            cpu, rss, total, free = await asyncio.to_thread(self._read_counters)
            now = monotonic()
            percent = None
            if cpu is not None and self._last_cpu is not None:
                percent = round(100 * (cpu - self._last_cpu) / (now - self._last_sample), 2)
            self._last_cpu = cpu
            self._last_sample = now
            self._cached = Metrics(
                sampled_at_ms=self._clock_ms(),
                cpu_percent=percent,
                rss_bytes=rss,
                disk_total_bytes=total,
                disk_free_bytes=free,
                uptime_seconds=int(now - self._started),
                download_backend=self._connectivity.status(is_admin=True),
                workers=tuple(self._supervisor.snapshot()),
            )
            return self._cached
