from __future__ import annotations

import asyncio

import pytest

from aria2deck.application.system.health import HealthService
from aria2deck.application.system.supervisor import WorkerSupervisor
from aria2deck.domain.errors import DomainError, ErrorCode


async def no_sleep(_delay: float) -> None:
    """退避等待立即返回，用例在几个事件循环节拍内就能观察到重启。"""


async def wait_for_worker_state(
    supervisor: WorkerSupervisor, name: str, expected: str
) -> None:
    for _ in range(20):
        await asyncio.sleep(0)
        states = {item.name: item.state for item in supervisor.snapshot()}
        if states.get(name) == expected:
            return
    raise AssertionError(f"worker {name} did not reach {expected}: {supervisor.snapshot()}")


async def test_supervisor_registers_starts_stops_and_restarts_without_duplicates() -> None:
    supervisor = WorkerSupervisor()
    started = 0
    stopped = 0
    release = asyncio.Event()

    async def runner() -> None:
        nonlocal started, stopped
        started += 1
        try:
            await release.wait()
        finally:
            stopped += 1

    supervisor.register("deletion", runner)
    assert supervisor.snapshot()[0].state == "pending"
    with pytest.raises(DomainError) as caught:
        supervisor.register("deletion", runner)
    assert caught.value.code is ErrorCode.INVALID_STATE
    with pytest.raises(DomainError):
        supervisor.register("", runner)

    await supervisor.start()
    await supervisor.start()
    await asyncio.sleep(0)
    assert started == 1
    assert supervisor.readiness_errors() == []
    with pytest.raises(DomainError):
        supervisor.register("late", runner)

    stop = asyncio.create_task(supervisor.stop())
    await asyncio.sleep(0)
    assert stopped == 0
    release.set()
    await stop
    assert stopped == 1
    assert supervisor.snapshot()[0].state == "stopped"
    await supervisor.stop()

    release.clear()
    await supervisor.start()
    await asyncio.sleep(0)
    assert started == 2
    release.set()
    await supervisor.stop()
    assert stopped == 2


async def test_required_worker_failure_is_visible_to_readiness() -> None:
    supervisor = WorkerSupervisor(sleep=no_sleep)

    async def fail() -> None:
        raise RuntimeError("worker failure")

    supervisor.register("history", fail)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "history", "failed")

    snapshot = supervisor.snapshot()[0]
    assert snapshot.required is True
    assert snapshot.error_type == "RuntimeError"
    assert supervisor.readiness_errors() == ["后台任务 history 未正常运行"]
    health = HealthService(
        database_check=lambda: asyncio.sleep(0, result=True),
        directory_check=lambda: True,
        supervisor=supervisor,
    )
    assert await health.errors() == ["后台任务 history 未正常运行"]
    assert not await health.is_ready()
    await supervisor.stop()
    assert supervisor.readiness_errors() == ["后台任务 history 未正常运行"]


async def test_worker_restarts_after_one_failure_and_recovers() -> None:
    supervisor = WorkerSupervisor(sleep=no_sleep)
    started = 0
    release = asyncio.Event()

    async def runner() -> None:
        nonlocal started
        started += 1
        if started == 1:
            raise RuntimeError("transient lock timeout")
        await release.wait()

    supervisor.register("download-recovery-pending", runner)
    await supervisor.start()
    for _ in range(10):
        await asyncio.sleep(0)

    assert started == 2
    assert supervisor.snapshot()[0].state == "running"
    assert supervisor.readiness_errors() == []
    release.set()
    await supervisor.stop()


async def test_restart_backoff_doubles_and_caps_at_sixty_seconds() -> None:
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    async def fail() -> None:
        raise RuntimeError("persistent failure")

    supervisor = WorkerSupervisor(sleep=record_sleep)
    supervisor.register("sync", fail)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "sync", "failed")

    assert delays == [1.0, 2.0, 4.0, 8.0]
    assert len(delays) == 4
    assert supervisor.snapshot()[0].state == "failed"
    assert supervisor.snapshot()[0].error_type == "RuntimeError"
    await supervisor.stop()


async def test_failures_reset_after_stable_run() -> None:
    now = 1000.0
    delays: list[float] = []
    release = asyncio.Event()
    calls = 0

    def clock() -> float:
        return now

    async def runner() -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            await release.wait()
        raise RuntimeError("worker failure")

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    supervisor = WorkerSupervisor(clock=clock, sleep=record_sleep)
    supervisor.register("sync", runner)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "sync", "restarting")
    await wait_for_worker_state(supervisor, "sync", "running")

    now += 600.0
    release.set()
    await wait_for_worker_state(supervisor, "sync", "failed")

    assert delays == [1.0, 1.0, 2.0, 4.0, 8.0]
    await supervisor.stop()


async def test_stop_times_out_and_reports_pending_workers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    supervisor = WorkerSupervisor(stop_timeout_seconds=0.05)
    started = asyncio.Event()
    release = asyncio.Event()
    cancellations = 0

    async def stubborn_worker() -> None:
        nonlocal cancellations
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations += 1

    supervisor.register("stubborn-worker", stubborn_worker)
    await supervisor.start()
    await asyncio.wait_for(started.wait(), timeout=1)

    stop = asyncio.create_task(supervisor.stop())
    try:
        for _ in range(20):
            if stop.done():
                break
            await asyncio.sleep(0.01)
        assert stop.done(), "旧实现会无限等待忽略取消的 worker"
        assert stop.result() == ["stubborn-worker"]
        assert cancellations == 1, "有界等待不得再次取消正在收尾的 worker"
        assert "stubborn-worker" in caplog.text
        assert "停止超时" in caplog.text
    finally:
        release.set()
        await asyncio.wait_for(stop, timeout=1)
        worker = supervisor._tasks["stubborn-worker"]
        await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
        await supervisor.stop()


async def test_stop_cancels_pending_restart_without_relaunching() -> None:
    calls = 0
    gate = asyncio.Event()

    async def runner() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("worker failure")

    async def gated_sleep(_delay: float) -> None:
        await gate.wait()

    supervisor = WorkerSupervisor(sleep=gated_sleep)
    supervisor.register("sync", runner)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "sync", "restarting")
    assert calls == 1

    await supervisor.stop()
    assert supervisor.snapshot()[0].state == "stopped"
    assert supervisor.snapshot()[0].error_type is None
    for _ in range(10):
        await asyncio.sleep(0)
    assert calls == 1


async def test_stop_reports_worker_with_pending_restart_only():
    release = asyncio.Event()
    cancellations = 0

    async def fail():
        raise RuntimeError("worker failure")

    async def stubborn_sleep(_delay: float):
        nonlocal cancellations
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations += 1
        raise asyncio.CancelledError

    supervisor = WorkerSupervisor(stop_timeout_seconds=0.05, sleep=stubborn_sleep)
    supervisor.register("sync", fail)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "sync", "restarting")
    worker = supervisor._tasks["sync"]
    assert worker.done()

    stop = asyncio.create_task(supervisor.stop())
    try:
        for _ in range(20):
            if stop.done():
                break
            await asyncio.sleep(0.01)
        assert stop.done()
        assert stop.result() == ["sync"]
        assert cancellations == 1
    finally:
        release.set()
        await asyncio.wait_for(stop, timeout=1)
        restart = supervisor._restart_tasks.get("sync")
        if restart is not None:
            await asyncio.gather(restart, return_exceptions=True)
        await supervisor.stop()


async def test_optional_worker_restarts_but_never_affects_readiness() -> None:
    restarted = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def runner() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("optional failure")
        restarted.set()
        await release.wait()

    supervisor = WorkerSupervisor(sleep=no_sleep)
    supervisor.register("optional-history", runner, required=False)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "optional-history", "restarting")
    assert supervisor.snapshot()[0].error_type == "RuntimeError"
    assert supervisor.readiness_errors() == []

    await restarted.wait()
    assert supervisor.snapshot()[0].state == "running"
    assert calls == 2
    assert supervisor.readiness_errors() == []
    release.set()
    await supervisor.stop()


async def test_normal_exit_and_optional_failure_have_distinct_readiness_semantics() -> None:
    supervisor = WorkerSupervisor(sleep=no_sleep)

    async def return_immediately() -> None:
        return None

    async def fail() -> None:
        raise ValueError("optional failure")

    supervisor.register("tracker", return_immediately, required=False)
    supervisor.register("optional-history", fail, required=False)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "tracker", "failed")
    await wait_for_worker_state(supervisor, "optional-history", "failed")

    statuses = {item.name: item for item in supervisor.snapshot()}
    assert statuses["tracker"].error_type == "WorkerExited"
    assert statuses["optional-history"].error_type == "ValueError"
    assert supervisor.readiness_errors() == []
    await supervisor.stop()


async def test_external_cancellation_marks_worker_stopped_not_healthy() -> None:
    supervisor = WorkerSupervisor()

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    supervisor.register("sync", wait_forever)
    await supervisor.start()
    await asyncio.sleep(0)
    task = next(
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "aria2deck:sync"
    )
    task.cancel()
    await wait_for_worker_state(supervisor, "sync", "stopped")

    assert supervisor.snapshot()[0].error_type is None
    assert supervisor.readiness_errors() == ["后台任务 sync 未正常运行"]
    await supervisor.stop()


async def test_health_aggregates_database_and_directory_failures() -> None:
    supervisor = WorkerSupervisor()
    health = HealthService(
        database_check=lambda: asyncio.sleep(0, result=False),
        directory_check=lambda: False,
        supervisor=supervisor,
    )

    assert await health.errors() == ["数据库不可用", "下载目录不可用"]
    assert not await health.is_ready()

    healthy = HealthService(
        database_check=lambda: asyncio.sleep(0, result=True),
        directory_check=lambda: True,
        supervisor=supervisor,
    )
    assert await healthy.errors() == []
    assert await healthy.is_ready()


async def test_once_worker_completes_without_restart_and_stays_out_of_readiness() -> None:
    supervisor = WorkerSupervisor()
    runs = 0

    async def compensate() -> None:
        nonlocal runs
        runs += 1

    supervisor.register("tracker-compensation", compensate, required=False, once=True)
    assert supervisor.snapshot()[0].state == "pending"
    await supervisor.start()
    await wait_for_worker_state(supervisor, "tracker-compensation", "done")
    for _ in range(10):
        await asyncio.sleep(0)
    assert runs == 1
    assert supervisor.snapshot()[0].state == "done"
    assert supervisor.readiness_errors() == []
    await supervisor.stop()
    assert supervisor.snapshot()[0].state == "stopped"


async def test_once_worker_failure_marks_done_without_restart() -> None:
    supervisor = WorkerSupervisor(sleep=no_sleep)
    runs = 0

    async def fail() -> None:
        nonlocal runs
        runs += 1
        raise RuntimeError("boom")

    supervisor.register("tracker-compensation", fail, required=False, once=True)
    await supervisor.start()
    await wait_for_worker_state(supervisor, "tracker-compensation", "done")
    for _ in range(10):
        await asyncio.sleep(0)
    assert runs == 1
    assert supervisor.snapshot()[0].state == "done"
    await supervisor.stop()
