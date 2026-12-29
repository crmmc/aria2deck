from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from ...domain.content import ContentKind, canonical_storage_path, pack_generation
from ...domain.errors import DomainError, ErrorCode
from ...domain.packs import (
    PackStatus,
    PackStep,
    PreparedOutput,
    require_pack_output_within_budget,
    retry_delay_ms,
)
from ...domain.settings import SystemSettings, resolve_pack_compression_threads
from ..ports import PackEventPort, UnitOfWork
from .models import (
    ArchiveResult,
    ArchiveSource,
    InstallOutcome,
    PackAdmissionSource,
    PackJobRecord,
    PackSourceRecord,
)

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2.0
PROGRESS_BRIDGE_TIMEOUT_SECONDS = 1.0
# 空闲等待按小片睡眠：新任务创建后最多一个小片就开始下一轮，而不是等满整个轮询节拍。
IDLE_SLICE_SECONDS = 0.05
# 暂态失败的重试上限：超过后落 failed，避免编程/数据错误无限重排。
MAX_TRANSIENT_RETRIES = 5
RETRY_EXHAUSTED_ERROR_CODE = "retry_exhausted"

_DETERMINISTIC_CODES = frozenset(
    {
        ErrorCode.INVALID_STATE,
        ErrorCode.DUPLICATE_RESOURCE,
        ErrorCode.INVALID_INPUT,
        ErrorCode.TASK_TOO_LARGE,
        ErrorCode.QUOTA_EXCEEDED,
    }
)


class ArchiveWriterPort(Protocol):
    async def write_archive(
        self,
        destination: Path,
        *,
        sources: list[ArchiveSource],
        pack_format: str,
        compression_level: int,
        compression_threads: int,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress: Callable[[int], None] | None = None,
    ) -> ArchiveResult: ...


class PackContentStorePort(Protocol):
    def physical_path(self, storage_path: str, entry_relative_path: str | None = None) -> Path: ...

    async def verify_prepared(self, storage_path: str) -> tuple[int, str]: ...

    async def remove_prepared(self, storage_path: str) -> None: ...

    async def install_prepared(
        self, storage_path: str, digest: str, *, canonical: str | None = None
    ) -> InstallOutcome: ...

    async def physical_delete(self, storage_path: str) -> None: ...


class PackRepositoryPort(Protocol):
    async def list_packing_jobs(self) -> list[PackJobRecord]: ...

    async def get_job(self, pack_id: int) -> PackJobRecord: ...

    async def claim_next_pending(self, *, now_ms: int) -> int | None: ...

    async def next_due_pending_id(self, *, now_ms: int) -> int | None: ...

    async def update_step(
        self, pack_id: int, *, from_step: PackStep, to_step: PackStep, now_ms: int
    ) -> bool: ...

    async def update_step_progress(
        self, pack_id: int, *, step: PackStep, progress: int, now_ms: int
    ) -> bool: ...

    async def set_prepared(self, pack_id: int, prepared: PreparedOutput, *, now_ms: int) -> None: ...

    async def requeue_transient(
        self,
        pack_id: int,
        *,
        delay_ms: int,
        now_ms: int,
        discard_prepared: bool = False,
    ) -> bool: ...

    async def fail_job(self, pack_id: int, *, error_code: str, now_ms: int) -> bool: ...

    async def content_registered_at(self, storage_path: str) -> bool: ...

    async def output_storage_path(self, digest: str, pack_id: int) -> str: ...

    async def complete_job(self, pack_id: int, *, now_ms: int, storage_path: str) -> int: ...

    async def list_admission_sources(
        self, *, user_id: int, user_file_ids: list[int]
    ) -> list[PackAdmissionSource]: ...

    async def list_sources(self, pack_id: int) -> list[PackSourceRecord]: ...


class QuotaRepositoryPort(Protocol):
    async def release_best_effort(self, user_id: int, amount: int) -> bool: ...


class WriterControlPort(Protocol):
    def register(
        self, pack_id: int, writer: asyncio.Task[None], cancel_event: threading.Event
    ) -> bool: ...

    async def stop_and_wait(self, pack_id: int) -> None: ...

    async def wait_for_writer(self, pack_id: int, writer: asyncio.Task[None]) -> None: ...

    def allows_resume(self, pack_id: int) -> bool: ...

    def cancel_unsettled(self, pack_id: int) -> bool: ...


RepositoryFactory = Callable[[UnitOfWork], PackRepositoryPort]
QuotaRepositoryFactory = Callable[[UnitOfWork], QuotaRepositoryPort]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
ClockMs = Callable[[], int]
SettingsGetter = Callable[[], SystemSettings]
Sleep = Callable[[float], Awaitable[object]]
SettleCancel = Callable[[int], Awaitable[None]]


def _part_path(pack_id: int) -> str:
    return f"packs/prepared-{pack_id}.part"


def _permanent_failure(error: Exception, retry_count: int) -> bool:
    """重试耗尽、确定性业务码与「既不是 IO 也不是 DomainError」的异常都不再重排。"""
    if retry_count >= MAX_TRANSIENT_RETRIES:
        return True
    if isinstance(error, DomainError):
        return error.code in _DETERMINISTIC_CODES
    return not isinstance(error, OSError)


def _failure_error_code(error: Exception, retry_count: int) -> str:
    """落库的 error_code：异常类型优先，重试耗尽只兜住 IO 异常。

    重试耗尽排在异常类型之前会丢掉信息量：第 6 次尝试抛出的确定性 DomainError 本来是
    `invalid_state`，落库成 `retry_exhausted` 只会说"重试很多次"。所以 DomainError 一律用
    自身错误码，既不是 OSError 也不是 DomainError 的用 `internal`，只有 IO 异常耗尽重试
    才落 `retry_exhausted`（用户据此知道可以重新创建任务）。
    """
    if isinstance(error, DomainError):
        return str(error.code)
    if isinstance(error, OSError) and retry_count >= MAX_TRANSIENT_RETRIES:
        return RETRY_EXHAUSTED_ERROR_CODE
    return "internal"


def _raise_if_stopped(cancel_event: threading.Event) -> None:
    """停止请求是取消，不是失败：直接离开当前阶段，不落库伪造终态。"""
    if cancel_event.is_set():
        raise asyncio.CancelledError


class PackDispatcher:
    """Single driver of pack jobs: claim → validate → compress → verify → install → done."""

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        read_factory: UowFactory,
        repository_factory: RepositoryFactory,
        quota_repository_factory: QuotaRepositoryFactory,
        writer: ArchiveWriterPort,
        content_store: PackContentStorePort,
        writer_control: WriterControlPort,
        settle_cancel: SettleCancel,
        settings: SettingsGetter,
        clock_ms: ClockMs,
        events: PackEventPort,
        sleep: Sleep = asyncio.sleep,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
        cpu_count: Callable[[], int | None] = os.cpu_count,
    ) -> None:
        self.uow_factory = uow_factory
        self.read_factory = read_factory
        self.repository_factory = repository_factory
        self.quota_repository_factory = quota_repository_factory
        self.writer = writer
        self.content_store = content_store
        self.writer_control = writer_control
        self.settle_cancel = settle_cancel
        self.settings = settings
        self.clock_ms = clock_ms
        self.events = events
        self.sleep = sleep
        self.poll_interval_seconds = poll_interval_seconds
        self.cpu_count = cpu_count
        # 准入提交后置位：空闲等待不等满整个轮询节拍就进入下一轮。
        self._wake = asyncio.Event()
        # dispatcher 是唯一推进者：串行化 step_once，避免把同进程内在途的 packing 任务
        # 误判为崩溃残留（恢复逻辑会清 part 并重排）。
        self._step_lock = asyncio.Lock()

    def wake(self) -> None:
        """请求尽快推进一轮；必须在事件循环线程内调用（准入事务提交后就是）。"""
        self._wake.set()

    def _publish(
        self,
        job: PackJobRecord,
        status: PackStatus,
        *,
        step: PackStep | None,
        step_progress: int,
    ) -> None:
        """发布一帧给任务所有者；四处发布点共用同一帧体。"""
        self.events.publish_pack_update(
            job.owner_id,
            {
                "id": job.id,
                "status": status.value,
                "step": None if step is None else step.value,
                "step_progress": step_progress,
                "updated_at_ms": self.clock_ms(),
            },
        )

    async def run_worker(self) -> None:
        while True:
            await self.step_once()
            await self._idle()

    async def _idle(self) -> None:
        """轮询节拍内按小片睡眠，新任务创建后最多一个小片就开始下一轮。"""
        deadline = time.monotonic() + self.poll_interval_seconds
        while not self._wake.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await self.sleep(min(IDLE_SLICE_SECONDS, remaining))
        self._wake.clear()

    async def step_once(self) -> None:
        """One scheduling tick: resume stale packing jobs first, then claim at most one job."""
        async with self._step_lock:
            # 一次只读预判两条候选：正常运行时 packing 恒为空，一个只读会话就够。
            async with self.read_factory() as read:
                repository = self.repository_factory(read)
                packing = await repository.list_packing_jobs()
                due = (
                    None
                    if packing
                    else await repository.next_due_pending_id(now_ms=self.clock_ms())
                )
            if packing:
                await self._resume_packing_jobs(packing)
                # 恢复期间单活跃槽位已变化：认领前重新预判。
                due = await self._peek_due_pending()
            if due is None:
                return
            pack_id = await self._claim()
            if pack_id is None:
                return
            await self._run_job(pack_id, partial(self._execute, pack_id))

    async def _run_job(
        self,
        pack_id: int,
        runner: Callable[[threading.Event], Coroutine[Any, Any, None]],
    ) -> None:
        """Create the per-job stop event and task, register both, then await the task."""
        cancel_event = threading.Event()
        task = asyncio.create_task(self._run_registered_job(pack_id, runner, cancel_event))
        try:
            registered = self.writer_control.register(pack_id, task, cancel_event)
        except BaseException:
            # 注册失败也不得留下未等待的孤儿任务。
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        if not registered:
            # 取消请求早于注册：业务一行不跑，写入者立即结束，由本进程完成取消结算。
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self._settle_requested_cancel(pack_id)
            return
        await self._supervise(pack_id, task)

    async def _run_registered_job(
        self,
        pack_id: int,
        runner: Callable[[threading.Event], Coroutine[Any, Any, None]],
        cancel_event: threading.Event,
    ) -> None:
        """业务执行与失败收尾同属注册任务：停止等待和 ID 复用都必须等它结束。"""
        try:
            await runner(cancel_event)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._handle_failure(pack_id, error)

    async def _supervise(self, pack_id: int, task: asyncio.Task[None]) -> None:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # 外部关停：只请求一次有上限的停止，再继续传播原取消。
                await self._stop_for_shutdown(pack_id)
                raise
            # 执行任务内部的停止：状态由取消端点落库，这里不重复失败处理。
        finally:
            # 只观察已有等待：不再请求停止，也不取消执行任务。
            await self.writer_control.wait_for_writer(pack_id, task)

    async def _stop_for_shutdown(self, pack_id: int) -> None:
        try:
            await self.writer_control.stop_and_wait(pack_id)
        except DomainError as error:
            if error.code is not ErrorCode.RECOVERY_UNSAFE:
                raise
            logger.warning("打包写入者停止超时 pack_id=%s 保留现场等待重试或重启", pack_id)
        except asyncio.CancelledError:
            logger.warning("关停期间的停止等待被中断 pack_id=%s 保留现场", pack_id)

    async def _peek_due_pending(self) -> int | None:
        async with self.read_factory() as read:
            return await self.repository_factory(read).next_due_pending_id(now_ms=self.clock_ms())

    async def _claim(self) -> int | None:
        # 认领 UPDATE 内重申 due 与全局无 packing；只读预判只是提示。
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).claim_next_pending(now_ms=self.clock_ms())

    async def _resume_packing_jobs(self, jobs: list[PackJobRecord]) -> None:
        for job in jobs:
            if self.writer_control.allows_resume(job.id):
                await self._run_job(job.id, partial(self._resume, job))
                continue
            if self.writer_control.cancel_unsettled(job.id):
                # 本进程仍在停止/已请求停止：写入者还在跑时不得重排也不得结算；
                # 写入者已结束而取消未落库（上次结算失败或刚被停止），本轮接管。
                await self._settle_requested_cancel(job.id)

    async def _settle_requested_cancel(self, pack_id: int) -> None:
        try:
            await self.settle_cancel(pack_id)
        except OSError:
            # 现场清理暂态失败：保留取消记录与活动状态，下一轮重试；其他异常上抛，
            # 由 supervisor 退避重启并把持续故障反映到健康状态。
            logger.warning(
                "打包取消结算清理现场失败，保留取消请求待重试 pack_id=%s",
                pack_id,
                exc_info=True,
            )

    async def _resume(self, job: PackJobRecord, cancel_event: threading.Event) -> None:
        """Restart recovery for a packing job left behind by a crash."""
        _raise_if_stopped(cancel_event)
        if job.prepared is None:
            # 压缩未完成：丢弃半成品 part 文件并暂态重排。
            await self.content_store.remove_prepared(_part_path(job.id))
            await self._requeue(job)
            return
        prepared = job.prepared
        canonical = await self._output_target(job.id, prepared.digest)
        part_state = await self._probe(prepared.path)
        if part_state is None:
            # 崩溃前可能已经按当时的库状态装到本任务代际位：先探测它，避免重启后旧代际已
            # finalize、按新状态重算就把该文件丢掉。
            own_generation = canonical_storage_path(
                ContentKind.FILE, prepared.digest, generation=pack_generation(job.id)
            )
            if await self._probe(own_generation) == (prepared.size, prepared.digest):
                canonical = own_generation
            canonical_state = await self._probe(canonical)
            if canonical_state is None:
                # part 与规范位都不在：旧登记无法证明可用，清空后重新压缩。
                await self._requeue(job, discard_prepared=True)
                return
            if canonical_state != (prepared.size, prepared.digest):
                # 持久性内容冲突：重压缩修不好，确定性失败并保留 canonical。
                raise DomainError(ErrorCode.INVALID_STATE, "规范位内容与登记结果不一致")
        elif part_state != (prepared.size, prepared.digest):
            await self.content_store.remove_prepared(_part_path(job.id))
            await self._requeue(job, discard_prepared=True)
            return
        _raise_if_stopped(cancel_event)
        await self._install_and_complete(job, cancel_event, canonical=canonical)

    async def _requeue(self, job: PackJobRecord, *, discard_prepared: bool = False) -> None:
        if job.retry_count >= MAX_TRANSIENT_RETRIES:
            # 恢复重排与进程内失败共用同一上限：反复崩溃/重启不得让任务无限循环。
            await self._settle_permanent_failure(
                job, error_code=RETRY_EXHAUSTED_ERROR_CODE, error_type="recovery"
            )
            return
        # transient=True 时 retry_delay_ms 必有返回值。
        delay = retry_delay_ms(job.retry_count + 1, transient=True) or 0
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).requeue_transient(
                job.id,
                delay_ms=delay,
                now_ms=self.clock_ms(),
                discard_prepared=discard_prepared,
            )

    async def _execute(self, pack_id: int, cancel_event: threading.Event) -> None:
        _raise_if_stopped(cancel_event)
        async with self.uow_factory() as uow:
            job = await self.repository_factory(uow).get_job(pack_id)
        if job.status is not PackStatus.PACKING:
            return  # 已被取消/完成：晚到的执行不得推进状态。
        if job.prepared is not None:
            # 已有 prepared：走同一恢复/安装路径，不重新压缩、不重复注册。
            await self._resume(job, cancel_event)
            return
        _raise_if_stopped(cancel_event)
        sources = await self._validate_sources(job)
        _raise_if_stopped(cancel_event)
        if not await self._advance(job, PackStep.VALIDATING, PackStep.COMPRESSING):
            return
        _raise_if_stopped(cancel_event)
        await self._compress(job, sources, cancel_event)
        _raise_if_stopped(cancel_event)
        if not await self._advance(job, PackStep.COMPRESSING, PackStep.VERIFYING):
            return
        _raise_if_stopped(cancel_event)
        part_state = await self._verify(pack_id)
        await self._install(pack_id, cancel_event=cancel_event, part_state=part_state)

    async def _advance(self, job: PackJobRecord, source: PackStep, target: PackStep) -> bool:
        async with self.uow_factory() as uow:
            advanced = await self.repository_factory(uow).update_step(
                job.id, from_step=source, to_step=target, now_ms=self.clock_ms()
            )
        if advanced:
            self._publish(job, PackStatus.PACKING, step=target, step_progress=0)
        return advanced

    async def _validate_sources(self, job: PackJobRecord) -> list[PackAdmissionSource]:
        async with self.uow_factory() as uow:
            records = await self.repository_factory(uow).list_sources(job.id)
            sources = await self.repository_factory(uow).list_admission_sources(
                user_id=job.owner_id,
                user_file_ids=[record.snapshot.user_file_id for record in records],
            )
            snapshots = {record.snapshot.user_file_id: record.snapshot for record in records}
        by_file = {source.user_file_id: source for source in sources}
        for file_id, snapshot in snapshots.items():
            current = by_file.get(file_id)
            if current is None or current.snapshot() != snapshot:
                raise DomainError(ErrorCode.INVALID_STATE, "来源快照与当前状态不一致")
        return sources

    async def _compress(
        self,
        job: PackJobRecord,
        sources: list[PackAdmissionSource],
        cancel_event: threading.Event,
    ) -> None:
        archive_sources = [
            ArchiveSource(
                display_name=source.display_name,
                root=self.content_store.physical_path(source.storage_path),
                kind=source.kind,
            )
            for source in sources
        ]
        loop = asyncio.get_running_loop()
        settings = self.settings()
        compression_threads = resolve_pack_compression_threads(
            settings.pack_compression_threads, self.cpu_count()
        )

        def save_progress(percent: int) -> None:
            # 写入线程内同步回调：桥接回事件循环落库，单次进度超时可丢弃。
            future = asyncio.run_coroutine_threadsafe(
                self._save_progress(job, percent), loop
            )
            try:
                future.result(timeout=PROGRESS_BRIDGE_TIMEOUT_SECONDS)
            except TimeoutError:
                future.cancel()
                logger.info("打包进度回报超时，丢弃本次进度 pack_id=%s", job.id)

        try:
            await self.writer.write_archive(
                self.content_store.physical_path(_part_path(job.id)),
                sources=archive_sources,
                pack_format=job.pack_format,
                compression_level=settings.pack_compression_level,
                compression_threads=compression_threads,
                max_output_bytes=job.reserved_bytes,
                min_free_bytes=settings.min_free_disk,
                cancel_event=cancel_event,
                on_progress=save_progress,
            )
        except InterruptedError:
            # 只有停止事件已设置才视为取消；普通 OSError 继续走暂态失败分类。
            if cancel_event.is_set():
                raise asyncio.CancelledError from None
            raise

    async def _save_progress(self, job: PackJobRecord, percent: int) -> None:
        async with self.uow_factory() as uow:
            saved = await self.repository_factory(uow).update_step_progress(
                job.id, step=PackStep.COMPRESSING, progress=percent, now_ms=self.clock_ms()
            )
        if saved:
            self._publish(job, PackStatus.PACKING, step=PackStep.COMPRESSING, step_progress=percent)

    async def _verify(self, pack_id: int) -> tuple[int, str]:
        """读回产物一次拿 (size, digest) 并登记 prepared，结果直接交给安装步骤。"""
        async with self.uow_factory() as uow:
            job = await self.repository_factory(uow).get_job(pack_id)
        size, digest = await self.content_store.verify_prepared(_part_path(pack_id))
        require_pack_output_within_budget(size, job.reserved_bytes)
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).set_prepared(
                pack_id, PreparedOutput(_part_path(pack_id), size, digest), now_ms=self.clock_ms()
            )
        return size, digest

    async def _install(
        self,
        pack_id: int,
        *,
        cancel_event: threading.Event | None = None,
        part_state: tuple[int, str] | None = None,
    ) -> None:
        async with self.uow_factory() as uow:
            job = await self.repository_factory(uow).get_job(pack_id)
        await self._install_and_complete(
            job, cancel_event or threading.Event(), part_state=part_state
        )

    async def _install_and_complete(
        self,
        job: PackJobRecord,
        cancel_event: threading.Event,
        *,
        part_state: tuple[int, str] | None = None,
        canonical: str | None = None,
    ) -> None:
        """校验、安装并结算一个 prepared 输出；正常执行与恢复共用同一条安装路径。

        `part_state` 由连续路径的读回校验直接给出：part 是本进程刚写出、位于私有目录的
        文件，两次读回之间没有外部写入者，无需再探测一次。恢复路径跨重启，必须传 None
        让这里重新探测。`canonical` 由 _resume 在探测到本任务代际位时一并传入，
        避免按新库状态重算把已安装的文件丢掉。
        """
        _raise_if_stopped(cancel_event)
        prepared = job.prepared
        if prepared is None:
            raise DomainError(ErrorCode.INVALID_STATE, "prepared 输出缺失，不能安装")
        canonical = canonical or await self._output_target(job.id, prepared.digest)
        if part_state is None:
            part_state = await self._probe(prepared.path)
        outcome: InstallOutcome | None = None
        try:
            if part_state is None:
                # part 已不在：只能补登记 canonical，本次没有安装产生的新建归属。
                canonical_state = await self._probe(canonical)
                if canonical_state is None:
                    raise DomainError(ErrorCode.INVALID_STATE, "prepared 输出文件不存在")
                if canonical_state != (prepared.size, prepared.digest):
                    raise DomainError(ErrorCode.INVALID_STATE, "规范位内容与登记结果不一致")
                require_pack_output_within_budget(canonical_state[0], job.reserved_bytes)
            else:
                if part_state != (prepared.size, prepared.digest):
                    raise DomainError(ErrorCode.INVALID_STATE, "prepared 输出与登记结果不一致")
                require_pack_output_within_budget(part_state[0], job.reserved_bytes)
                existing = await self._probe(canonical)
                if existing is not None and existing != (prepared.size, prepared.digest):
                    raise DomainError(ErrorCode.INVALID_STATE, "规范位内容与登记结果不一致")
                outcome, cancelled = await self._install_shielded(prepared, canonical)
                if cancelled:
                    raise asyncio.CancelledError
            # 无论直接安装或 canonical 补登记，完成前都再次确认停止事件。
            _raise_if_stopped(cancel_event)
            installed_path = outcome.storage_path if outcome is not None else canonical
            async with self.uow_factory() as uow:
                await self.repository_factory(uow).complete_job(
                    job.id, now_ms=self.clock_ms(), storage_path=installed_path
                )
            # 竞态下 ACTIVE 已指向别处：本次新建的规范位没被登记，与失败路径同一套回收逻辑清掉。
            await self._reclaim_canonical_if_owned(prepared, outcome)
            self._publish(job, PackStatus.DONE, step=None, step_progress=100)
        except asyncio.CancelledError:
            # 取消：回收本次新建、且回滚后仍无内容对象的 canonical。
            await self._reclaim_canonical_if_owned(prepared, outcome)
            raise
        except Exception:
            # complete 失败或确定性失败都按 ownership 回收；已有/共享内容不受影响。
            await self._reclaim_canonical_if_owned(prepared, outcome)
            raise

    async def _install_shielded(
        self, prepared: PreparedOutput, canonical: str | None = None
    ) -> tuple[InstallOutcome, bool]:
        """shield 真实安装，并返回 (安装结果, 是否在等待中收到取消)。

        外层取消时必须继续等到真实 rename 结束，否则会丢掉 created 归属信息。
        """
        installing = asyncio.create_task(
            self.content_store.install_prepared(prepared.path, prepared.digest, canonical=canonical)
        )
        cancelled = False
        while not installing.done():
            try:
                await asyncio.shield(installing)
            except asyncio.CancelledError:
                # 第二次取消也不能提前返回：同一真实安装只有一个结果。
                cancelled = True
        if installing.cancelled():
            raise asyncio.CancelledError
        return installing.result(), cancelled

    async def _reclaim_canonical_if_owned(
        self, prepared: PreparedOutput, outcome: InstallOutcome | None
    ) -> None:
        """回收本次安装新建、且仍无内容对象的 canonical；共享或历史内容一律保留。"""
        if outcome is None or not outcome.created_by_this_attempt:
            return
        try:
            async with self.uow_factory() as uow:
                registered = await self.repository_factory(uow).content_registered_at(
                    outcome.storage_path
                )
            if registered:
                return
            await self.content_store.physical_delete(outcome.storage_path)
        except Exception:
            # 不能因为回收失败就改写原来的取消/失败语义。
            logger.warning(
                "打包安装后的 canonical 回收失败，保留现场 storage_path=%s",
                outcome.storage_path,
                exc_info=True,
            )

    async def _output_target(self, pack_id: int, digest: str) -> str:
        """由仓储决定本任务产物的安装目标（复用 ACTIVE 路径或本任务代际位）。"""
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).output_storage_path(digest, pack_id)

    async def _probe(self, storage_path: str) -> tuple[int, str] | None:
        """返回 (size, digest)；只有真实不存在返回 None，目录/符号链接等错误如实上抛。"""
        try:
            return await self.content_store.verify_prepared(storage_path)
        except DomainError as error:
            if error.code is not ErrorCode.NOT_FOUND:
                raise
            return None

    async def _handle_failure(self, pack_id: int, error: Exception) -> None:
        part = _part_path(pack_id)
        try:
            async with self.uow_factory() as uow:
                job = await self.repository_factory(uow).get_job(pack_id)
                if job.status is not PackStatus.PACKING:
                    return  # 已被取消或完成：不覆盖外部状态。
        except DomainError as read_error:
            if read_error.code is not ErrorCode.NOT_FOUND:
                raise
            # 行已被外部清理删除：防御性返回，绝不触碰复用 ID 的新任务。
            return
        if not _permanent_failure(error, job.retry_count):
            logger.warning(
                "打包任务暂态失败 pack_id=%s error_type=%s retry_count=%s",
                pack_id,
                type(error).__name__,
                job.retry_count,
            )
            try:
                # 仍在 packing 时先清现场；删除失败保留 PACKING 与预留，交给恢复重试。
                await self.content_store.remove_prepared(part)
            except OSError:
                logger.warning(
                    "打包失败后的现场清理失败，保留 packing 待恢复重试 pack_id=%s",
                    pack_id,
                    exc_info=True,
                )
                return
            # part 已删：已登记的 prepared 随之失效，同事务清空，否则下一轮恢复会因
            # 「part 与规范位都缺失」再排一次，一次真实失败消耗两次 retry_count。
            await self._requeue(job, discard_prepared=job.prepared is not None)
            return
        await self._settle_permanent_failure(
            job,
            error_code=_failure_error_code(error, job.retry_count),
            error_type=type(error).__name__,
        )

    async def _settle_permanent_failure(
        self, job: PackJobRecord, *, error_code: str, error_type: str
    ) -> None:
        """永久失败结算：清 part，再在同一 UoW 内重读、释放预留并落 failed。

        进程内失败与恢复重排耗尽共用这一入口。重读时状态已不是 packing 就什么都不做，
        所以重复恢复、与取消竞态都只结算一次。
        """
        pack_id = job.id
        logger.warning(
            "打包任务失败 pack_id=%s error_type=%s error_code=%s retry_count=%s",
            pack_id,
            error_type,
            error_code,
            job.retry_count,
        )
        try:
            # 仍在 packing 时先清现场；删除失败不得提交 FAILED，否则物理清理再无入口。
            await self.content_store.remove_prepared(_part_path(pack_id))
        except OSError:
            logger.warning(
                "打包失败后的现场清理失败，保留 packing 待恢复重试 pack_id=%s",
                pack_id,
                exc_info=True,
            )
            return
        async with self.uow_factory() as uow:
            # 同一 BEGIN IMMEDIATE UoW 内重读：取消与失败竞态只允许一方结算。
            try:
                fresh = await self.repository_factory(uow).get_job(pack_id)
            except DomainError as read_error:
                if read_error.code is not ErrorCode.NOT_FOUND:
                    raise
                return  # 行已被外部清理删除：不做任何旧收尾。
            if fresh.status is not PackStatus.PACKING:
                return  # 现场已清，状态由对方结算。
            await self.quota_repository_factory(uow).release_best_effort(
                fresh.owner_id, fresh.reserved_bytes
            )
            failed = await self.repository_factory(uow).fail_job(
                pack_id, error_code=error_code, now_ms=self.clock_ms()
            )
            if not failed:
                # 预留释放与终态同事务：没落到终态就一起回滚，与取消结算口径一致，
                # 否则账目已释放而任务仍是 packing，后续结算会再释放一次。
                raise DomainError(ErrorCode.INVALID_STATE, "打包任务已变化，失败未落库")
        self._publish(fresh, PackStatus.FAILED, step=None, step_progress=0)
