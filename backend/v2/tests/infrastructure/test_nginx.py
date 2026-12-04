from __future__ import annotations

from pathlib import Path

import pytest

from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.infrastructure.nginx import NginxConfigReloader


class FakeProcesses:
    def __init__(self) -> None:
        self.workers = frozenset({10})
        self.failed_reloads = 0
        self.signals = 0

    def pids(self) -> frozenset[int]:
        return self.workers

    def signal(self, pid: int, signal_number: int) -> None:
        assert pid == 1
        assert signal_number != 0
        self.signals += 1
        if self.failed_reloads > 0:
            self.failed_reloads -= 1
            return
        self.workers = frozenset({*self.workers, 10 + self.signals})


def _reloader(path: Path, processes: FakeProcesses) -> NginxConfigReloader:
    return NginxConfigReloader(
        path,
        timeout_seconds=0,
        worker_pids=processes.pids,
        signal_sender=processes.signal,
    )


async def test_reload_writes_candidate_and_skips_identical_config(tmp_path: Path) -> None:
    path = tmp_path / "download-locations.conf"
    path.write_text("old\n")
    processes = FakeProcesses()
    reloader = _reloader(path, processes)

    await reloader.apply({"per_link_connections": 2})
    assert "limit_conn download_user 2;" in path.read_text()
    assert processes.signals == 1

    await reloader.apply({"per_link_connections": 2})
    assert processes.signals == 1


async def test_failed_reload_restores_previous_file_and_signals_again(tmp_path: Path) -> None:
    path = tmp_path / "download-locations.conf"
    path.write_text("old\n")
    processes = FakeProcesses()
    processes.failed_reloads = 1

    with pytest.raises(DomainError) as caught:
        await _reloader(path, processes).apply({"per_link_connections": 2})

    assert caught.value.code is ErrorCode.RECOVERY_UNSAFE
    assert "restart.sh" not in str(caught.value)
    assert path.read_text() == "old\n"
    assert processes.signals == 2


async def test_failed_restore_keeps_old_file_and_returns_503_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "download-locations.conf"
    path.write_text("old\n")
    processes = FakeProcesses()
    processes.failed_reloads = 2

    with pytest.raises(DomainError) as caught:
        await _reloader(path, processes).apply({"per_link_connections": 2})

    assert caught.value.code is ErrorCode.RECOVERY_UNSAFE
    assert "deploy/nginx/restart.sh" in str(caught.value)
    assert "deploy/nginx/restart.sh" in caplog.text
    assert path.read_text() == "old\n"
    assert processes.signals == 2


async def test_failed_first_write_removes_new_file_during_restore(tmp_path: Path) -> None:
    path = tmp_path / "download-locations.conf"
    processes = FakeProcesses()
    processes.failed_reloads = 1

    with pytest.raises(DomainError):
        await _reloader(path, processes).apply({"per_link_connections": 2})

    assert not path.exists()
    assert processes.signals == 2


def test_proc_reader_selects_nginx_workers_of_the_shared_master(tmp_path: Path) -> None:
    for name, process_name, parent in (
        ("11", "nginx", 1),
        ("12", "nginx", 2),
        ("13", "python", 1),
        ("invalid", "nginx", 1),
    ):
        directory = tmp_path / name
        directory.mkdir()
        directory.joinpath("status").write_text(f"Name:\t{process_name}\nPPid:\t{parent}\n")
    missing = tmp_path / "14"
    missing.mkdir()
    reloader = NginxConfigReloader(tmp_path / "unused", proc_root=tmp_path)

    assert reloader._worker_pids() == frozenset({11})


async def test_reload_wait_uses_bounded_async_sleep_until_worker_changes(tmp_path: Path) -> None:
    workers = frozenset({10})

    async def complete_reload(_seconds: float) -> None:
        nonlocal workers
        workers = frozenset({11})

    reloader = NginxConfigReloader(
        tmp_path / "unused",
        worker_pids=lambda: workers,
        sleep=complete_reload,
        clock=lambda: 0.0,
    )
    await reloader._wait_for_new_worker(frozenset({10}))
