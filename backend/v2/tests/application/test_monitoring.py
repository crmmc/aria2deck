from __future__ import annotations

import asyncio
import mmap
from pathlib import Path
from unittest.mock import Mock

import pytest

from aria2deck.application.system import monitoring
from aria2deck.application.system.connectivity import BackendConnectivity
from aria2deck.application.system.machine import MachineSpacePort
from aria2deck.application.system.monitoring import MonitoringService
from aria2deck.application.system.supervisor import WorkerSupervisor
from aria2deck.infrastructure import monitoring as process


async def test_metrics_share_samples_without_scanning_or_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 10.0
    monkeypatch.setattr(monitoring, "monotonic", lambda: now)
    machine = Mock(spec=MachineSpacePort)
    machine.machine_disk_usage.side_effect = [(100, 30, 70), OSError(), (100, 60, 40)]
    counters = Mock(side_effect=[(1.0, 1024), (3.5, 2048), (None, None)])
    connection = BackendConnectivity()
    supervisor = WorkerSupervisor()
    service = MonitoringService(
        machine_space=machine,
        process_counters=counters,
        connectivity=connection,
        supervisor=supervisor,
        clock_ms=lambda: int(now * 1000),
    )
    counters.assert_not_called()
    first, second, third = await asyncio.gather(*(service.metrics() for _ in range(3)))
    assert first is second is third
    assert first.sampled_at_ms == 10000
    assert first.cpu_percent is None
    assert first.rss_bytes == 1024
    assert (first.disk_total_bytes, first.disk_free_bytes) == (100, 70)
    assert first.download_backend.status == "ok"
    now = 14.999
    assert await service.metrics() is first
    counters.assert_called_once_with()
    machine.machine_disk_usage.assert_called_once_with()

    connection.record_failure()
    connection.record_failure()
    now = 15.0
    degraded = await service.metrics()
    assert degraded.download_backend.status == "degraded"
    assert degraded.uptime_seconds == 5
    assert degraded.cpu_percent == 50.0
    assert degraded.rss_bytes == 2048
    assert degraded.disk_total_bytes is degraded.disk_free_bytes is None

    connection.record_success()
    now = 20.0
    recovered = await service.metrics()
    assert recovered.download_backend.status == "ok"
    assert recovered.cpu_percent is recovered.rss_bytes is None
    assert (recovered.disk_total_bytes, recovered.disk_free_bytes) == (100, 40)
    machine.download_used_bytes.assert_not_called()
    assert machine.machine_disk_usage.call_count == counters.call_count == 3


@pytest.mark.parametrize(
    ("statm", "expected"),
    [
        (b"65536 256 128 32 0 0 0\n", 256 * mmap.PAGESIZE),
        (b"", None),
        (b"65536 invalid", None),
        (FileNotFoundError(), None),
    ],
)
def test_process_rss_is_current_or_unavailable(
    monkeypatch: pytest.MonkeyPatch, statm: bytes | OSError, expected: int | None
) -> None:
    monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=[statm]))
    monkeypatch.setattr(process, "process_time", lambda: 1.25)
    assert process.read_process_counters() == (1.25, expected)


def test_cpu_failure_preserves_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "process_time", Mock(side_effect=OSError()))
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"128 64")
    assert process.read_process_counters() == (None, 64 * mmap.PAGESIZE)
