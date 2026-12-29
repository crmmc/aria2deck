from __future__ import annotations

import asyncio
import logging
import threading
import time
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import text

from aria2deck.application.library.deletion import ContentDeletionWorker
from aria2deck.application.packs.control import PackControlService
from aria2deck.application.packs.dispatcher import (
    IDLE_SLICE_SECONDS,
    MAX_TRANSIENT_RETRIES,
    PackDispatcher,
    _failure_error_code,
    _permanent_failure,
)
from aria2deck.application.packs.models import ArchiveResult, ArchiveSource
from aria2deck.domain.content import ContentKind
from aria2deck.domain.errors import DomainError, ErrorCode
from aria2deck.domain.packs import (
    PackStatus,
    PackStep,
    PreparedOutput,
    pack_failure_message,
)
from aria2deck.domain.quota import Quota
from aria2deck.domain.settings import SystemSettings
from aria2deck.infrastructure.archive_writer import ArchiveWriter
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.pack_writer import PackWriterControl
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.read_session import SQLiteReadSession
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork
from tests.pack_fakes import BrokenBus, RecordingEvents

from .test_library_services import FakeClock
from .test_pack_admission import (
    create_pack_user,
    make_admission,
    seed_pack_file,
    setup_pack_world,
)

RETRY_DELAYS = (250, 1000, 5000, 15000)


class FlakyWriter:
    """Delegates to a real writer after N transient failures."""

    def __init__(
        self,
        failures: int,
        *,
        chunk_size: int | None = None,
        progress_min_interval_seconds: float = 0.5,
    ) -> None:
        self.failures = failures
        self.inner = (
            ArchiveWriter(
                chunk_size=chunk_size,
                progress_min_interval_seconds=progress_min_interval_seconds,
            )
            if chunk_size
            else ArchiveWriter(progress_min_interval_seconds=progress_min_interval_seconds)
        )
        self.observed_options: list[tuple[str, int]] = []

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ):
        self.observed_options.append((pack_format, compression_level))
        if self.failures > 0:
            self.failures -= 1
            raise OSError("simulated storage hiccup")
        return await self.inner.write_archive(
            destination,
            sources=sources,
            pack_format=pack_format,
            compression_level=compression_level,
            compression_threads=compression_threads,
            max_output_bytes=max_output_bytes,
            min_free_bytes=min_free_bytes,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )


class BlockingWriter:
    """Blocks inside compression until the shared cancel event is set, then records the status it saw."""

    def __init__(self, database: SQLiteDatabase) -> None:
        self.database = database
        self.started = asyncio.Event()
        self.observed: list[str] = []
        self.calls = 0

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ):
        self.calls += 1
        self.started.set()
        while not cancel_event.is_set():
            await asyncio.sleep(0.005)
        database = SQLiteDatabase(self.database.path)
        try:
            async with SQLiteUnitOfWork(database) as uow:
                status = (
                    await uow.connection.execute(text("SELECT status FROM pack_jobs ORDER BY id"))
                ).scalar_one()
        finally:
            await database.close()
        self.observed.append(str(status))
        raise InterruptedError("打包写入已停止")


class StubbornWriter:
    """Ignores the stop event until the test releases it, to prove the bounded wait and safe pause."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ) -> ArchiveResult:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        raise InterruptedError("打包写入已停止")


class GatedContentStore(DownloadContentStore):
    """Blocks install_prepared until the test opens the gate."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.install_entered = asyncio.Event()
        self.install_gate = asyncio.Event()
        self.install_returned = False

    async def install_prepared(self, storage_path: str, digest: str, *, canonical: str | None = None):
        self.install_entered.set()
        await self.install_gate.wait()
        outcome = await super().install_prepared(storage_path, digest, canonical=canonical)
        self.install_returned = True
        return outcome


class RecordingControl:
    """Delegates to PackWriterControl and counts registrations."""

    def __init__(self, inner: PackWriterControl | None = None) -> None:
        self.inner = inner or PackWriterControl()
        self.registered: list[int] = []

    def register(
        self, pack_id: int, writer: asyncio.Task[None], cancel_event: threading.Event
    ) -> bool:
        self.registered.append(pack_id)
        return self.inner.register(pack_id, writer, cancel_event)

    async def stop_and_wait(self, pack_id: int) -> None:
        await self.inner.stop_and_wait(pack_id)

    async def wait_for_writer(self, pack_id: int, writer: asyncio.Task[None]) -> None:
        await self.inner.wait_for_writer(pack_id, writer)

    def allows_resume(self, pack_id: int) -> bool:
        return self.inner.allows_resume(pack_id)

    def cancel_unsettled(self, pack_id: int) -> bool:
        return self.inner.cancel_unsettled(pack_id)


class FrozenStepRepository(PackRepository):
    """update_step never advances: the dispatcher must stop the stage instead of guessing."""

    async def update_step(
        self, pack_id: int, *, from_step: PackStep, to_step: PackStep, now_ms: int
    ) -> bool:
        return False


class RecordingWriter:
    """Writes for real and records the frozen budget, disk floor and cancellation event."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.progress_seconds: list[float] = []
        self.inner = ArchiveWriter()

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ) -> ArchiveResult:
        self.calls.append(
            {
                "max_output_bytes": max_output_bytes,
                "min_free_bytes": min_free_bytes,
                "cancel_event": cancel_event,
                "compression_threads": compression_threads,
            }
        )

        def timed_progress(percent: int):
            started = time.monotonic()
            if on_progress is not None:
                on_progress(percent)
            self.progress_seconds.append(time.monotonic() - started)

        return await self.inner.write_archive(
            destination,
            sources=sources,
            pack_format=pack_format,
            compression_level=compression_level,
            compression_threads=compression_threads,
            max_output_bytes=max_output_bytes,
            min_free_bytes=min_free_bytes,
            cancel_event=cancel_event,
            on_progress=timed_progress if on_progress is not None else None,
        )


class OversizedWriter:
    """Writes one byte past the frozen budget to simulate a diverged writer."""

    def __init__(self) -> None:
        self.budgets: list[int] = []

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ) -> ArchiveResult:
        self.budgets.append(max_output_bytes)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = b"o" * (max_output_bytes + 1)
        destination.write_bytes(payload)
        return ArchiveResult(len(payload))


class FailingWriter:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ) -> ArchiveResult:
        self.calls += 1
        raise self.error


class QuotaExhaustedRepository(PackRepository):
    """完成记账时抛出配额错误，模拟受控损坏/旧数据而非正常降配额。"""

    async def complete_job(self, pack_id: int, *, now_ms: int, storage_path: str) -> int:
        raise DomainError(ErrorCode.QUOTA_EXCEEDED, "配额账目不一致")


class FailingOnceCompleteRepository(PackRepository):
    """首次完成结算抛指定异常：模拟 prepared 已登记后的暂态失败。"""

    def __init__(self, connection, failures: list[Exception]) -> None:
        super().__init__(connection)
        self._failures = failures

    async def complete_job(self, pack_id: int, *, now_ms: int, storage_path: str) -> int:
        if self._failures:
            raise self._failures.pop()
        return await super().complete_job(pack_id, now_ms=now_ms, storage_path=storage_path)


def make_dispatcher(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    *,
    writer=None,
    control: PackWriterControl | None = None,
    settle_cancel=None,
    settings: SystemSettings | None = None,
    repository_factory=None,
    cpu_count: int | None = 8,
    sleep=None,
    poll_interval_seconds: float | None = None,
    events: RecordingEvents | None = None,
) -> PackDispatcher:
    resolved_settings = settings or SystemSettings(
        pack_format="zip", pack_compression_level=3, min_free_disk=0
    )
    resolved_repository = repository_factory or (lambda uow: PackRepository(uow.connection))
    resolved_control = control or PackWriterControl()
    resolved_events = events or RecordingEvents()
    # 调度器自取消结算走与 API 相同的控制服务：首次结算时才构造并与 dispatcher 共享事件端口；
    # 需要与 API 取消互斥的用例显式传入同一个服务的 settle_stopped。
    service: PackControlService | None = None

    async def default_settle(pack_id: int) -> None:
        nonlocal service
        if service is None:
            service = make_pack_control_service(
                database, clock, store, resolved_control, events=resolved_events
            )
        await service.settle_stopped(pack_id)

    return PackDispatcher(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=resolved_repository,
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        writer=writer or ArchiveWriter(),
        content_store=store,
        writer_control=resolved_control,
        settle_cancel=settle_cancel or default_settle,
        settings=lambda: resolved_settings,
        clock_ms=clock,
        events=resolved_events,
        cpu_count=lambda: cpu_count,
        **({} if sleep is None else {"sleep": sleep}),
        **(
            {}
            if poll_interval_seconds is None
            else {"poll_interval_seconds": poll_interval_seconds}
        ),
    )


def make_pack_control_service(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    control: PackWriterControl,
    *,
    lock: asyncio.Lock | None = None,
    quota_repository_factory=None,
    events: RecordingEvents | None = None,
) -> PackControlService:
    return PackControlService(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        content_repository_factory=lambda uow: ContentRepository(uow.connection),
        quota_repository_factory=quota_repository_factory
        or (lambda uow: QuotaRepository(uow.connection)),
        stop_writer=control.stop_and_wait,
        clear_writer=control.clear,
        cancel_unsettled=control.cancel_unsettled,
        prepared_store=store,
        clock_ms=clock,
        lease_owner="content-deletion",
        lease_ttl_ms=300_000,
        lock=lock or asyncio.Lock(),
        events=events or RecordingEvents(),
    )


async def corrupt_quota(database: SQLiteDatabase, user_id: int) -> None:
    """构造超额：把用户上限压到 used+reserved 以下，账目仍可读、可缩减。"""
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE users SET quota_bytes = 0 WHERE id = :id"), {"id": user_id}
        )


async def get_job(database: SQLiteDatabase, pack_id: int):
    async with SQLiteUnitOfWork(database) as uow:
        return await PackRepository(uow.connection).get_job(pack_id)


async def create_pack(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    user_id: int,
    file_ids: list[int],
    *,
    output_name: str = "bundle.zip",
    delete_source: bool = False,
) -> int:
    service = make_admission(database, clock, store)
    return await service.create(
        user_id, user_file_ids=file_ids, output_name=output_name, delete_source=delete_source
    )


async def test_full_chain_completes_installs_output_and_converts_quota(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 25)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first, second])
    second_pack = await create_pack(database, clock, store, user_id, [first], output_name="later.zip")

    dispatcher = make_dispatcher(database, clock, store)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert job.step is None and job.step_progress == 100
    assert (await get_job(database, second_pack)).status is PackStatus.PENDING  # 单活跃。

    digest = job.output_content_key.split(":", 1)[1]
    canonical = root / "objects" / f"file-{digest}"
    assert canonical.is_file()
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    with zipfile.ZipFile(canonical) as archive:
        assert archive.read("src-1") == b"a" * 10
        assert archive.read("src-2") == b"b" * 25

    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(user_id=user_id, content_id=job.output_content_id)
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
        sources = await PackRepository(uow.connection).list_sources(pack_id)
    assert output_file is not None
    # 第二个待执行任务仍占用完整输出预算（10 + 522 + 65536）；used 已含来源与输出。
    assert quota == Quota(100 * 1024 * 1024, 35 + canonical.stat().st_size, 66_068)
    assert rebuilt == quota
    assert [source.cleanup_status for source in sources] == ["kept", "kept"]

    clock.advance(RETRY_DELAYS[0])  # 第二个任务在下一轮被领取。
    await dispatcher.step_once()
    assert (await get_job(database, second_pack)).status is PackStatus.DONE


async def test_dispatcher_uses_non_default_compression_level(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [file_id])
    writer = FlakyWriter(0)
    dispatcher = make_dispatcher(database, clock, store, writer=writer)

    await dispatcher.step_once()

    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert writer.observed_options == [("zip", 3)]


async def test_compression_progress_persists_monotonically(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    payload = bytes(range(256)) * 1024  # 256 KiB
    _, big = await seed_pack_file(database, root, user_id, 1, payload=payload)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [big])
    # 该用例验证进度落库单调，不是节流本身：关掉节流让中间档位都上报。
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=FlakyWriter(0, chunk_size=64 * 1024, progress_min_interval_seconds=0),
    )
    recorded: list[int] = []
    original = dispatcher._save_progress

    async def spy(pack_id_arg: int, percent: int) -> None:
        recorded.append(percent)
        await original(pack_id_arg, percent)

    dispatcher._save_progress = spy  # type: ignore[method-assign]
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert recorded[0] == 0
    assert recorded[-1] == 100
    assert recorded == sorted(recorded)
    assert any(0 < value < 100 for value in recorded)


async def test_progress_bridge_drops_when_loop_is_blocked(tmp_path: Path):
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, file_id = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [file_id])
    writer = RecordingWriter()
    writer.inner = ArchiveWriter(progress_min_interval_seconds=0)
    dispatcher = make_dispatcher(database, clock, store, writer=writer)
    save_entered = asyncio.Event()
    release_save = asyncio.Event()
    original_save = dispatcher._save_progress

    async def blocked_save(pack_id_arg: int, percent: int):
        if percent != 0:
            await original_save(pack_id_arg, percent)
            return
        save_entered.set()
        await release_save.wait()
        await original_save(pack_id_arg, percent)

    dispatcher._save_progress = blocked_save  # type: ignore[method-assign]
    stepping = asyncio.create_task(dispatcher.step_once())
    try:
        await asyncio.wait_for(save_entered.wait(), timeout=5)
        for _ in range(30):
            if stepping.done():
                break
            await asyncio.sleep(0.05)
        assert stepping.done(), "进度回调阻塞时，真实写入线程不能无限等待事件循环"
        await stepping
    finally:
        release_save.set()
        await asyncio.wait_for(stepping, timeout=5)

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert writer.progress_seconds[0] == pytest.approx(1.0, abs=0.5)
    print(f"progress_bridge_blocked_elapsed={writer.progress_seconds[0]:.3f}s")


async def test_transient_failures_backoff_sequence_then_success(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store, writer=FlakyWriter(3))

    observed_delays: list[int] = []
    for expected in RETRY_DELAYS[:3]:
        await dispatcher.step_once()
        job = await get_job(database, pack_id)
        assert job.status is PackStatus.PENDING
        assert job.next_attempt_at_ms == clock() + expected
        observed_delays.append(expected)
        await dispatcher.step_once()  # 未到期：无事发生。
        assert (await get_job(database, pack_id)).retry_count == len(observed_delays)
        clock.advance(expected)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert observed_delays == [250, 1000, 5000]
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()


async def test_deterministic_source_drift_fails_and_releases(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], delete_source=True)
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=first, new_name="renamed.bin"
        )
    dispatcher = make_dispatcher(database, clock, store)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "invalid_state"
    assert job.reserved_bytes == 0
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        sources = await PackRepository(uow.connection).list_sources(pack_id)
    assert quota == Quota(100 * 1024 * 1024, 10, 0)
    assert [source.cleanup_status for source in sources] == ["kept"]


async def test_output_name_conflict_fails_deterministically(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    _, clash = await seed_pack_file(database, root, user_id, 2, payload=b"c" * 5, name="bundle.zip")
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], output_name="bundle.zip")
    await force_output_name_conflict(database, pack_id)
    dispatcher = make_dispatcher(database, clock, store)
    await dispatcher.step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "duplicate_resource"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0
    assert clash > 0


class ContentLookupFailingRepository(PackRepository):
    """回收前查内容对象失败：只记日志，不能掩盖原来的完成失败。"""

    async def content_registered_at(self, storage_path: str) -> bool:
        raise OSError("内容对象查询失败")


class PhysicalDeleteFailingStore(DownloadContentStore):
    """回收删除失败：只记日志，不能掩盖原来的完成失败。"""

    async def physical_delete(self, storage_path: str) -> None:
        raise OSError("回收删除失败")


async def seed_output_name_clash(
    database: SQLiteDatabase, root: Path, user_id: int
) -> None:
    await seed_pack_file(database, root, user_id, 2, payload=b"c" * 5, name="bundle.zip")


async def force_output_name_conflict(
    database: SQLiteDatabase, pack_id: int, output_name: str = "bundle.zip"
) -> None:
    """把输出名强制改回冲突名：模拟并发竞态绕过准入分配后的现场。

    B4 起准入把 bundle.zip 分配为 bundle (2).zip，正常路径完成时不再撞名。
    这些用例测的是 complete_job 唯一约束的最终防线，须绕过准入分配制造冲突。
    """
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE pack_jobs SET output_name = :name WHERE id = :id"),
            {"name": output_name, "id": pack_id},
        )


async def test_output_name_conflict_reclaims_the_canonical_created_by_this_attempt(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    await seed_output_name_clash(database, root, user_id)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], output_name="bundle.zip")
    await force_output_name_conflict(database, pack_id)

    await make_dispatcher(database, clock, store).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "duplicate_resource"
    assert job.prepared is not None
    canonical = root / "objects" / f"file-{job.prepared.digest}"
    assert not canonical.exists(), "本次新建且回滚后无内容对象的 canonical 必须回收"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        assert (
            await ContentRepository(uow.connection).find_object_by_key(
                f"file:{job.prepared.digest}"
            )
            is None
        ), "完成结算回滚后不得留下输出内容行"
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota == Quota(100 * 1024 * 1024, 15, 0)


async def prepare_with_shared_content(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    user_id: int,
    pack_id: int,
    first: int,
    *,
    canonical_installed: bool,
) -> tuple[int, int, int, str, Path]:
    """构造“同摘要内容已属于其他用户”的现场。

    返回 (其他用户, 内容 ID, 引用 ID, 摘要, canonical 路径)。
    """
    size, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    canonical = store.physical_path(f"objects/file-{digest}")
    if canonical_installed:
        canonical.parent.mkdir(parents=True, exist_ok=True)
        canonical.write_bytes(store.physical_path(f"packs/prepared-{pack_id}.part").read_bytes())
    other_user = await create_pack_user(database, "other")
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        content_id = await content.create_object(
            kind="file",
            digest=digest,
            size=size,
            storage_path=f"objects/file-{digest}",
            now_ms=clock(),
        )
        other_file = await content.add_user_file(
            user_id=other_user, content_id=content_id, display_name="shared.zip", now_ms=clock()
        )
        await QuotaRepository(uow.connection).rebuild(other_user)
    return other_user, content_id, other_file, digest, canonical


async def test_reused_canonical_is_preserved_when_completion_conflicts(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    await seed_output_name_clash(database, root, user_id)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], output_name="bundle.zip")
    await force_output_name_conflict(database, pack_id)
    other_user, content_id, other_file, digest, canonical = await prepare_with_shared_content(
        database, clock, store, user_id, pack_id, first, canonical_installed=True
    )
    async with SQLiteUnitOfWork(database) as uow:
        shared_quota = await QuotaRepository(uow.connection).get(other_user)

    await make_dispatcher(database, clock, store).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED and job.error_code == "duplicate_resource"
    assert canonical.is_file(), "created=False 的共享 canonical 必须保留"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        assert await content.find_object_by_key(f"file:{digest}") is not None
        assert await content.find_user_file(user_id=other_user, content_id=content_id) == other_file
        assert await QuotaRepository(uow.connection).get(other_user) == shared_quota


async def test_created_canonical_with_an_existing_content_row_is_preserved(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    await seed_output_name_clash(database, root, user_id)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], output_name="bundle.zip")
    await force_output_name_conflict(database, pack_id)
    other_user, content_id, other_file, digest, canonical = await prepare_with_shared_content(
        database, clock, store, user_id, pack_id, first, canonical_installed=False
    )

    await make_dispatcher(database, clock, store).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED and job.error_code == "duplicate_resource"
    assert canonical.is_file(), "回滚后仍有内容对象：不得按本次新建回收"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        shared = await content.find_object_by_key(f"file:{digest}")
        assert shared is not None and shared.id == content_id
        assert await content.find_user_file(user_id=other_user, content_id=content_id) == other_file


async def test_cancel_after_a_reused_install_keeps_the_shared_canonical(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = GatedContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    part = root / "packs" / f"prepared-{pack_id}.part"
    canonical = root / "objects" / f"file-{digest}"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(part.read_bytes())  # 同摘要规范位已存在：本次只能复用。
    dispatcher = make_dispatcher(database, clock, store)
    installing = asyncio.create_task(dispatcher._install(pack_id))
    await asyncio.wait_for(store.install_entered.wait(), timeout=5)

    installing.cancel()
    await asyncio.sleep(0.05)
    assert not installing.done()
    store.install_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(installing, timeout=5)

    assert store.install_returned
    assert canonical.is_file(), "created=False 的共享 canonical 不得回收"
    assert not part.exists()
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


@pytest.mark.parametrize("failing", ["probe", "delete"])
async def test_reclaim_failures_do_not_mask_the_completion_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failing: str
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    await seed_output_name_clash(database, root, user_id)
    store = PhysicalDeleteFailingStore(root) if failing == "delete" else DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first], output_name="bundle.zip")
    await force_output_name_conflict(database, pack_id)
    caplog.set_level(logging.WARNING)
    repository_factory = (
        (lambda uow: ContentLookupFailingRepository(uow.connection))
        if failing == "probe"
        else None
    )

    await make_dispatcher(
        database, clock, store, repository_factory=repository_factory
    ).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED, "回收失败不得替换原来的确定性失败结算"
    assert job.error_code == "duplicate_resource"
    assert job.prepared is not None
    assert (root / "objects" / f"file-{job.prepared.digest}").is_file(), "无法证明归属时保留 canonical"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    assert "回收" in caplog.text


async def test_cancel_stops_writer_before_status_change(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl()
    blocking = BlockingWriter(database)
    dispatcher = make_dispatcher(database, clock, store, writer=blocking, control=control)
    service = make_pack_control_service(database, clock, store, control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(blocking.started.wait(), timeout=5)
    await service.cancel(user_id, pack_id)
    await asyncio.wait_for(stepping, timeout=5)

    assert blocking.observed == ["packing"], "写入者被停止时任务必须仍是 packing（先停后改状态）"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0

    with pytest.raises(DomainError) as caught:
        await service.cancel(user_id, pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    foreign = await create_pack_user(database, "foreign")
    with pytest.raises(DomainError) as caught:
        await service.cancel(foreign, pack_id)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_cancel_pending_job_without_writer(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl()
    service = make_pack_control_service(database, clock, store, control)
    await service.cancel(user_id, pack_id)
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota == Quota(100 * 1024 * 1024, 10, 0)


async def prepare_output(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    user_id: int,
    pack_id: int,
    file_id: int,
) -> tuple[int, str]:
    """Drive a job to verifying with a real archive part on disk."""
    async with SQLiteUnitOfWork(database) as uow:
        repository = PackRepository(uow.connection)
        await repository.claim_next_pending(now_ms=clock())
        await repository.update_step(
            pack_id, from_step=PackStep.VALIDATING, to_step=PackStep.COMPRESSING, now_ms=clock()
        )
        await repository.update_step(
            pack_id, from_step=PackStep.COMPRESSING, to_step=PackStep.VERIFYING, now_ms=clock()
        )
        job = await repository.get_job(pack_id)
        sources = await repository.list_admission_sources(
            user_id=user_id, user_file_ids=[file_id]
        )
    part = f"packs/prepared-{pack_id}.part"
    await ArchiveWriter().write_archive(
        store.physical_path(part),
        sources=[
            ArchiveSource(
                sources[0].display_name,
                store.physical_path(sources[0].storage_path),
                ContentKind.FILE,
            )
        ],
        pack_format="zip",
        compression_level=3,
        max_output_bytes=job.reserved_bytes,
        min_free_bytes=0,
        cancel_event=threading.Event(),
    )
    size, digest = await store.verify_prepared(part)
    async with SQLiteUnitOfWork(database) as uow:
        await PackRepository(uow.connection).set_prepared(
            pack_id, PreparedOutput(part, size, digest), now_ms=clock()
        )
    return size, digest


async def shrink_frozen_budget(
    database: SQLiteDatabase, user_id: int, pack_id: int, budget: int
) -> None:
    """受控损坏/旧数据：把已冻结预算改小，并同步减少对应的用户预留。"""
    async with SQLiteUnitOfWork(database) as uow:
        job = await PackRepository(uow.connection).get_job(pack_id)
        await uow.connection.execute(
            text(
                "UPDATE pack_jobs SET reserved_bytes = :budget, "
                "physical_reserved_bytes = :budget WHERE id = :id"
            ),
            {"budget": budget, "id": pack_id},
        )
        await QuotaRepository(uow.connection).release(user_id, job.reserved_bytes - budget)


async def test_dispatcher_passes_the_frozen_budget_and_real_disk_floor(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    writer = RecordingWriter()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        settings=SystemSettings(
            pack_format="zip", pack_compression_level=3, min_free_disk=987_654
        ),
    )

    await dispatcher.step_once()

    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert len(writer.calls) == 1
    call = writer.calls[0]
    assert frozen.reserved_bytes == 10 + 512 + 2 * len("src-1") + 65_536
    assert call["max_output_bytes"] == frozen.reserved_bytes
    assert call["min_free_bytes"] == 987_654
    assert isinstance(call["cancel_event"], threading.Event)
    assert not call["cancel_event"].is_set()


async def test_over_budget_writer_output_fails_deterministically_at_verify(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    writer = OversizedWriter()

    await make_dispatcher(database, clock, store, writer=writer).step_once()

    job = await get_job(database, pack_id)
    assert writer.budgets == [frozen.reserved_bytes]
    assert job.status is PackStatus.FAILED
    assert job.error_code == "task_too_large"
    assert job.retry_count == 0
    assert job.next_attempt_at_ms is None
    assert job.reserved_bytes == 0
    assert job.physical_reserved_bytes == 0
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0
    assert quota.used_bytes == 10


async def test_over_budget_prepared_output_fails_at_install_and_resume(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    size, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    await shrink_frozen_budget(database, user_id, pack_id, size - 1)
    part = root / "packs" / f"prepared-{pack_id}.part"
    canonical = root / "objects" / f"file-{digest}"
    dispatcher = make_dispatcher(database, clock, store)

    with pytest.raises(DomainError) as caught:
        await dispatcher._install(pack_id)
    assert caught.value.code is ErrorCode.TASK_TOO_LARGE
    assert part.exists(), "预算复核必须发生在 rename 之前"
    assert not canonical.exists()

    await dispatcher.step_once()  # 重启恢复：重验后仍超预算，确定性失败。
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "task_too_large"
    assert job.retry_count == 0
    assert job.reserved_bytes == 0
    assert job.physical_reserved_bytes == 0
    assert not part.exists()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


async def test_completion_quota_error_fails_without_requeue(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        repository_factory=lambda uow: QuotaExhaustedRepository(uow.connection),
    )

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "quota_exceeded"
    assert job.retry_count == 0
    assert job.next_attempt_at_ms is None
    assert job.reserved_bytes == 0
    assert job.physical_reserved_bytes == 0
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


async def test_transient_physical_space_error_keeps_reservation_and_backs_off(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    writer = FailingWriter(
        DomainError(ErrorCode.PHYSICAL_SPACE_EXCEEDED, "机器剩余空间不足")
    )

    await make_dispatcher(database, clock, store, writer=writer).step_once()

    job = await get_job(database, pack_id)
    assert writer.calls == 1
    assert job.status is PackStatus.PENDING
    assert job.error_code is None
    assert job.retry_count == 1
    assert job.next_attempt_at_ms == clock() + RETRY_DELAYS[0]
    assert job.reserved_bytes == frozen.reserved_bytes
    assert job.physical_reserved_bytes == frozen.physical_reserved_bytes
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes


class InterruptingWriter:
    """Raises InterruptedError; optionally sets the stop event first."""

    def __init__(self, *, stop_requested: bool) -> None:
        self.stop_requested = stop_requested
        self.calls = 0

    async def write_archive(
        self,
        destination: Path,
        *,
        sources,
        pack_format,
        compression_level,
        compression_threads,
        max_output_bytes: int,
        min_free_bytes: int,
        cancel_event: threading.Event,
        on_progress=None,
    ) -> ArchiveResult:
        self.calls += 1
        if self.stop_requested:
            cancel_event.set()
        raise InterruptedError("打包写入已取消")


async def test_interrupted_writer_becomes_cancellation_only_when_stop_is_requested(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    writer = InterruptingWriter(stop_requested=True)

    await make_dispatcher(database, clock, store, writer=writer).step_once()

    job = await get_job(database, pack_id)
    assert writer.calls == 1
    # 停止由控制服务落库；本阶段 dispatcher 只识别取消，不改状态或释放预留。
    assert job.status is PackStatus.PACKING
    assert job.retry_count == 0
    assert job.reserved_bytes == frozen.reserved_bytes
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes


async def test_interrupted_writer_without_stop_request_stays_a_transient_io_error(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    writer = InterruptingWriter(stop_requested=False)

    await make_dispatcher(database, clock, store, writer=writer).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == 1
    assert job.next_attempt_at_ms == clock() + RETRY_DELAYS[0]
    assert job.reserved_bytes == frozen.reserved_bytes
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes


async def test_over_budget_canonical_output_fails_when_resuming_completion(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    size, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    # 崩溃于「移动到规范位之后、DB 完成之前」，同时预算被受控改小。
    await store.install_prepared(f"packs/prepared-{pack_id}.part", digest)
    await shrink_frozen_budget(database, user_id, pack_id, size - 1)

    await make_dispatcher(database, clock, store).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "task_too_large"
    assert job.retry_count == 0
    assert job.reserved_bytes == 0
    # canonical 由写入后的安装产生，本阶段不回收 ownership。
    assert (root / "objects" / f"file-{digest}").is_file()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


async def test_active_writer_ids_only_include_live_registered_tasks():
    control = PackWriterControl()
    first = asyncio.create_task(asyncio.Event().wait())
    second = asyncio.create_task(asyncio.Event().wait())
    try:
        assert control.active_writer_ids() == []
        control.register(7, first, threading.Event())
        control.register(9, second, threading.Event())
        assert control.active_writer_ids() == [7, 9]

        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        assert control.active_writer_ids() == [7]
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)

    assert control.active_writer_ids() == []


async def test_cancel_unsettled_distinguishes_a_live_writer_from_a_finished_one() -> None:
    """B10：调度器只接管「已请求取消且写入者已结束」的记录，活写入者必须继续等。"""
    control = PackWriterControl(stop_timeout_seconds=1.0)
    assert control.cancel_unsettled(1) is False  # 无记录。
    cancel_event = threading.Event()
    running = asyncio.create_task(asyncio.sleep(10))
    assert control.register(1, running, cancel_event) is True
    assert control.cancel_unsettled(1) is False  # 未请求取消。

    stopping = asyncio.create_task(control.stop_and_wait(1))
    await asyncio.sleep(0)
    assert control.cancel_unsettled(1) is False, "写入者仍在运行：不得结算"

    running.cancel()
    await asyncio.gather(running, stopping, return_exceptions=True)
    assert control.cancel_unsettled(1) is True  # 写入者结束：可接管。
    control.clear(1)
    assert control.cancel_unsettled(1) is False


async def test_early_stop_before_claim_settles_cancel_without_running_the_writer(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    other_id = await create_pack_user(database, "other")
    _, first = await seed_pack_file(database, root, user_id, 1)
    _, other_file = await seed_pack_file(database, root, other_id, 2, payload=b"b" * 20)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    later = await create_pack(database, clock, store, other_id, [other_file], output_name="later.zip")
    control = PackWriterControl(stop_timeout_seconds=1.0)
    await control.stop_and_wait(pack_id)  # 取消请求早于 claim：关闭 PENDING→claim 窗口。
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"stale part")

    writer = RecordingWriter()
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, writer=writer, control=control, events=events)
    await dispatcher.step_once()

    assert writer.calls == [], "已请求停止的任务不得启动写入"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED, "register 返回 False 的自取消必须当轮结算"
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert not part.exists()
    assert control.allows_resume(pack_id) is True, "结算后控制记录必须清除"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0
    assert _frames_for(events, pack_id) == ["cancelled"]

    await dispatcher.step_once()

    assert (await get_job(database, later)).status is PackStatus.DONE, "全局单活跃槽位已释放"
    assert len(writer.calls) == 1


async def test_concurrent_stop_requests_share_the_running_writer(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl(stop_timeout_seconds=2.0)
    blocking = BlockingWriter(database)
    dispatcher = make_dispatcher(database, clock, store, writer=blocking, control=control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(blocking.started.wait(), timeout=5)
    first_stop = asyncio.create_task(control.stop_and_wait(pack_id))
    second_stop = asyncio.create_task(control.stop_and_wait(pack_id))

    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), timeout=5)
    await asyncio.wait_for(stepping, timeout=5)

    assert blocking.calls == 1
    assert blocking.observed == ["packing"]
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING
    assert control.allows_resume(pack_id) is False

    await control.stop_and_wait(pack_id)  # 重复取消：写入者已结束，只保留取消记录。
    assert control.allows_resume(pack_id) is False

    await make_pack_control_service(database, clock, store, control).cancel(user_id, pack_id)
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED
    assert control.allows_resume(pack_id) is True


async def test_shutdown_cancellation_stops_the_writer_within_the_budget(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    control = PackWriterControl(stop_timeout_seconds=2.0)
    blocking = BlockingWriter(database)
    dispatcher = make_dispatcher(database, clock, store, writer=blocking, control=control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(blocking.started.wait(), timeout=5)
    stepping.cancel()  # supervisor 关停：父任务外部取消。
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stepping, timeout=5)

    assert blocking.observed == ["packing"], "关停必须先让写入者停下，再传播原取消"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING
    assert job.reserved_bytes == frozen.reserved_bytes
    assert control.allows_resume(pack_id) is False
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()


async def test_timed_out_stop_pauses_the_queue_and_is_not_resumed(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    control = PackWriterControl(stop_timeout_seconds=0.05)
    stubborn = StubbornWriter()
    dispatcher = make_dispatcher(database, clock, store, writer=stubborn, control=control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(stubborn.started.wait(), timeout=5)
    stepping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stepping, timeout=5)

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING, "超时是安全暂停：不落库、不释放、不重排"
    assert job.reserved_bytes == frozen.reserved_bytes
    assert control.allows_resume(pack_id) is False
    record = control._records[pack_id]
    writer_task = record.writer
    assert writer_task is not None and not writer_task.done()

    stubborn.release.set()
    await asyncio.wait_for(asyncio.gather(writer_task, return_exceptions=True), timeout=5)

    # 写入者结束不等于可以重跑：下一轮不得自动恢复。取消意图已明确且写入者已停，
    # 调度器接管结算，不让全局单活跃槽位被已停止的任务占住。
    await dispatcher.step_once()
    assert stubborn.calls == 1
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED
    assert control.allows_resume(pack_id) is True

    with pytest.raises(DomainError) as caught:
        await make_pack_control_service(database, clock, store, control).cancel(user_id, pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE


def _counting_quota_factory(quotas: list[CountingQuotaRepository]):
    def make_quota(uow) -> CountingQuotaRepository:
        instance = CountingQuotaRepository(uow.connection)
        quotas.append(instance)
        return instance

    return make_quota


async def test_self_cancel_retries_after_a_transient_part_cleanup_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B10：part 删除暂态失败保留取消意图与 packing，下一轮接管并只释放一次配额。"""
    caplog.set_level(logging.WARNING)
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = PartCleanupFailureStore(root, failures=1)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    control = PackWriterControl(stop_timeout_seconds=1.0)
    await control.stop_and_wait(pack_id)
    quotas: list[CountingQuotaRepository] = []
    events = RecordingEvents()
    service = make_pack_control_service(
        database, clock, store, control,
        quota_repository_factory=_counting_quota_factory(quotas), events=events,
    )
    dispatcher = make_dispatcher(
        database, clock, store, control=control, settle_cancel=service.settle_stopped, events=events
    )
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"half")

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING, "清理失败不得先提交 cancelled"
    assert job.reserved_bytes == frozen.reserved_bytes
    assert part.exists()
    assert control.allows_resume(pack_id) is False, "取消请求必须保留到清理成功"
    assert "保留取消请求" in caplog.text
    assert all(quota.released == [] for quota in quotas)
    assert _frames_for(events, pack_id) == []

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert not part.exists()
    assert control.allows_resume(pack_id) is True
    assert sum(len(quota.released) for quota in quotas) == 1, "配额只释放一次"
    assert _frames_for(events, pack_id) == ["cancelled"]


async def test_api_cancel_and_self_cancel_settle_once(tmp_path: Path) -> None:
    """B10：API 取消与调度器自取消并发时，后到者只看到已结算，不重复释放、删 part 或发帧。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = PartCleanupFailureStore(root, failures=0)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = PackWriterControl(stop_timeout_seconds=1.0)
    await control.stop_and_wait(pack_id)
    quotas: list[CountingQuotaRepository] = []
    events = RecordingEvents()
    lock = asyncio.Lock()
    service = make_pack_control_service(
        database, clock, store, control, lock=lock,
        quota_repository_factory=_counting_quota_factory(quotas), events=events,
    )
    dispatcher = make_dispatcher(
        database, clock, store, control=control, settle_cancel=service.settle_stopped, events=events
    )
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"half")

    api_result, _ = await asyncio.gather(
        service.cancel(user_id, pack_id), dispatcher.step_once(), return_exceptions=True
    )

    if api_result is not None:
        assert isinstance(api_result, DomainError)
        assert api_result.code is ErrorCode.INVALID_STATE, "后到者只能得到已结束"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert not part.exists()
    assert control.allows_resume(pack_id) is True
    assert sum(len(quota.released) for quota in quotas) == 1
    assert len(store.removed) == 1
    assert _frames_for(events, pack_id) == ["cancelled"]


class UserGoneQuotaRepository(QuotaRepository):
    """账目行缺失且用户不存在：rebuild 自己抛 NOT_FOUND，结算必须上抛而不是伪装成功。"""

    async def rebuild(self, user_id: int) -> Quota:
        raise DomainError(ErrorCode.NOT_FOUND, "用户不存在")


async def test_self_cancel_lets_a_missing_user_error_escape(tmp_path: Path) -> None:
    """B10：rebuild 仍找不到用户时异常上抛，任务与控制记录保持原状等待 supervisor 重启。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    control = PackWriterControl(stop_timeout_seconds=1.0)
    await control.stop_and_wait(pack_id)
    service = make_pack_control_service(
        database, clock, store, control,
        quota_repository_factory=lambda uow: UserGoneQuotaRepository(uow.connection),
    )
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("DELETE FROM quota_accounts WHERE user_id = :id"), {"id": user_id}
        )
    dispatcher = make_dispatcher(
        database, clock, store, control=control, settle_cancel=service.settle_stopped
    )

    with pytest.raises(DomainError) as caught:
        await dispatcher.step_once()

    assert caught.value.code is ErrorCode.NOT_FOUND
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING and job.reserved_bytes == frozen.reserved_bytes
    assert control.allows_resume(pack_id) is False


async def test_update_step_false_stops_the_stage_without_writing(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = RecordingWriter()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        repository_factory=lambda uow: FrozenStepRepository(uow.connection),
    )

    await dispatcher.step_once()

    assert writer.calls == [], "阶段迁移失败后不得继续压缩"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING and job.step is PackStep.VALIDATING
    await make_pack_control_service(database, clock, store, PackWriterControl()).cancel(
        user_id, pack_id
    )
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED


async def test_stop_during_install_waits_for_the_rename_to_finish(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = GatedContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    control = PackWriterControl(stop_timeout_seconds=2.0)
    dispatcher = make_dispatcher(database, clock, store, writer=RecordingWriter(), control=control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(store.install_entered.wait(), timeout=5)
    stopping = asyncio.create_task(control.stop_and_wait(pack_id))
    await asyncio.sleep(0.05)
    assert not stopping.done(), "安装进行中：停止必须等真实安装返回"

    store.install_gate.set()
    await asyncio.wait_for(stopping, timeout=5)
    await asyncio.wait_for(stepping, timeout=5)

    canonical = root / "objects" / f"file-{digest}"
    assert not canonical.exists(), "本次新建且无内容对象的 canonical 必须在取消后回收"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING, "安装返回后观察到取消：不完成结算"
    assert control.allows_resume(pack_id) is False

    await make_pack_control_service(database, clock, store, control).cancel(user_id, pack_id)
    assert (await get_job(database, pack_id)).status is PackStatus.CANCELLED
    assert control.allows_resume(pack_id) is True


async def test_register_happens_once_for_a_normal_attempt(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = RecordingControl()
    dispatcher = make_dispatcher(database, clock, store, control=control)

    await dispatcher.step_once()

    assert control.registered == [pack_id], "正常执行只注册一次"
    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert control.allows_resume(pack_id) is True


async def test_failure_releases_once_and_the_worker_keeps_working(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"b" * 7)
    store = DownloadContentStore(root)
    failing = await create_pack(database, clock, store, user_id, [first], output_name="fail.zip")
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=first, new_name="renamed.bin"
        )
    dispatcher = make_dispatcher(database, clock, store)

    await dispatcher.step_once()
    assert (await get_job(database, failing)).status is PackStatus.FAILED
    async with SQLiteUnitOfWork(database) as uow:
        released = await QuotaRepository(uow.connection).get(user_id)
    assert released.reserved_bytes == 0

    await dispatcher._handle_failure(
        failing, DomainError(ErrorCode.INVALID_STATE, "迟到的重复失败事件")
    )
    async with SQLiteUnitOfWork(database) as uow:
        assert await QuotaRepository(uow.connection).get(user_id) == released, "终态不得再次释放"

    later = await create_pack(database, clock, store, user_id, [second], output_name="later.zip")
    await dispatcher.step_once()
    assert (await get_job(database, later)).status is PackStatus.DONE, "worker 必须继续工作"


async def test_failure_with_overdraft_quota_releases_and_zeroes_the_job(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=first, new_name="renamed.bin"
        )
    await corrupt_quota(database, user_id)

    await make_dispatcher(database, clock, store).step_once()  # 超额账目不得击穿 worker

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "invalid_state"
    assert job.reserved_bytes == 0
    assert job.physical_reserved_bytes == 0
    async with SQLiteUnitOfWork(database) as uow:
        account = await QuotaRepository(uow.connection).get(user_id)
    assert account.reserved_bytes == 0


class LateFrozenStepRepository(PackRepository):
    """只允许进入压缩阶段，之后的阶段迁移一律失败。"""

    async def update_step(
        self, pack_id: int, *, from_step: PackStep, to_step: PackStep, now_ms: int
    ) -> bool:
        if to_step is PackStep.COMPRESSING:
            return await super().update_step(
                pack_id, from_step=from_step, to_step=to_step, now_ms=now_ms
            )
        return False


async def test_stage_move_failure_after_compression_stops_before_verify(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = RecordingWriter()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        repository_factory=lambda uow: LateFrozenStepRepository(uow.connection),
    )

    await dispatcher.step_once()

    assert len(writer.calls) == 1, "压缩已经发生，但阶段没推进"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING and job.step is PackStep.COMPRESSING
    assert job.prepared is None, "未进入验收阶段就不得登记 prepared"
    await make_pack_control_service(database, clock, store, PackWriterControl()).cancel(
        user_id, pack_id
    )
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()


async def test_install_rejects_a_prepared_output_missing_from_both_locations(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    await prepare_output(database, clock, store, user_id, pack_id, first)
    (root / "packs" / f"prepared-{pack_id}.part").unlink()

    with pytest.raises(DomainError) as caught:
        await make_dispatcher(database, clock, store)._install(pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE


async def test_install_rejects_a_conflicting_canonical_when_the_part_is_gone(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    (root / "packs" / f"prepared-{pack_id}.part").unlink()
    canonical = root / "objects" / f"file-{digest}"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(b"a different object")

    with pytest.raises(DomainError) as caught:
        await make_dispatcher(database, clock, store)._install(pack_id)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert canonical.read_bytes() == b"a different object"


async def test_resume_fails_deterministically_when_the_canonical_path_is_a_directory(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 10)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    frozen = await get_job(database, pack_id)
    assert frozen.reserved_bytes > 0
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.unlink()  # part 缺失且规范位不是普通文件：不得误判为「双缺失」而重排。
    canonical = root / "objects" / f"file-{digest}"
    canonical.mkdir(parents=True)
    (canonical / "keep.bin").write_bytes(b"keep")

    await make_dispatcher(database, clock, store).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED, "目录规范位是持久冲突，不能重排重压缩"
    assert job.error_code == "invalid_state"
    assert job.retry_count == 0
    assert job.next_attempt_at_ms is None
    assert job.reserved_bytes == 0 and job.physical_reserved_bytes == 0
    assert not part.exists()
    assert canonical.is_dir() and (canonical / "keep.bin").read_bytes() == b"keep"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


class BrokenVerifyStore(DownloadContentStore):
    """非「文件不存在」的存储错误必须如实上抛。"""

    async def verify_prepared(self, storage_path: str) -> tuple[int, str]:
        raise DomainError(ErrorCode.INVALID_INPUT, "存储路径无效")


async def test_probe_lets_unexpected_storage_errors_escape(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    await prepare_output(database, clock, store, user_id, pack_id, first)
    dispatcher = make_dispatcher(database, clock, BrokenVerifyStore(root))

    with pytest.raises(DomainError) as caught:
        await dispatcher._install(pack_id)
    assert caught.value.code is ErrorCode.INVALID_INPUT


async def test_install_waits_for_the_rename_when_its_own_task_is_cancelled(
    tmp_path: Path,
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = GatedContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    dispatcher = make_dispatcher(database, clock, store)
    installing = asyncio.create_task(dispatcher._install(pack_id))
    await asyncio.wait_for(store.install_entered.wait(), timeout=5)

    installing.cancel()
    await asyncio.sleep(0.05)
    assert not installing.done(), "外层取消也必须等真实安装返回"
    store.install_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(installing, timeout=5)
    assert store.install_returned, "必须拿到 InstallOutcome 后才允许清理"
    assert not (root / "objects" / f"file-{digest}").exists(), "本次新建且无内容对象：回收"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


async def test_second_cancellation_still_waits_for_the_install_outcome(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = GatedContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    dispatcher = make_dispatcher(database, clock, store)
    installing = asyncio.create_task(dispatcher._install(pack_id))
    await asyncio.wait_for(store.install_entered.wait(), timeout=5)

    installing.cancel()
    await asyncio.sleep(0.05)
    installing.cancel()  # 第二次取消不能提前中断对真实安装的等待。
    await asyncio.sleep(0.05)
    assert not installing.done(), "二次取消仍必须等真实安装返回"
    assert not store.install_returned

    store.install_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(installing, timeout=5)
    assert store.install_returned, "二次取消后仍必须取得安装结果"
    assert not (root / "objects" / f"file-{digest}").exists()
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


class CancelledInstallStore(DownloadContentStore):
    async def install_prepared(self, storage_path: str, digest: str, *, canonical: str | None = None):
        raise asyncio.CancelledError


async def test_install_task_cancellation_does_not_trap_the_wait_loop(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    _, digest = await prepare_output(database, clock, store, user_id, pack_id, first)
    dispatcher = make_dispatcher(database, clock, CancelledInstallStore(root))

    with pytest.raises(asyncio.CancelledError):
        await dispatcher._install_shielded(PreparedOutput(f"packs/prepared-{pack_id}.part", 1, digest))


class ExplodingControl:
    def __init__(self) -> None:
        self.writer: asyncio.Task[None] | None = None

    def register(
        self, pack_id: int, writer: asyncio.Task[None], cancel_event: threading.Event
    ) -> bool:
        self.writer = writer
        raise DomainError(ErrorCode.INVALID_STATE, "打包写入者仍在运行")

    async def stop_and_wait(self, pack_id: int) -> None:
        return None

    async def wait_for_writer(self, pack_id: int, writer: asyncio.Task[None]) -> None:
        return None

    def allows_resume(self, pack_id: int) -> bool:
        return True


async def test_register_failure_reaps_the_new_task(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    control = ExplodingControl()
    dispatcher = PackDispatcher(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: PackRepository(uow.connection),
        quota_repository_factory=lambda uow: QuotaRepository(uow.connection),
        writer=RecordingWriter(),
        content_store=store,
        writer_control=control,
        settle_cancel=make_pack_control_service(
            database, clock, store, PackWriterControl()
        ).settle_stopped,
        settings=lambda: SystemSettings(pack_format="zip", pack_compression_level=3, min_free_disk=0),
        clock_ms=clock,
        events=RecordingEvents(),
    )

    with pytest.raises(DomainError) as caught:
        await dispatcher.step_once()
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING
    assert control.writer is not None
    assert control.writer.done() and control.writer.cancelled(), "注册失败后必须回收新建任务"


class StopFailingControl:
    """停止等待抛错：DomainError 不伪装成取消，CancelledError 原样传播。"""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.task: asyncio.Task[None] | None = None
        self.cancel_event: threading.Event | None = None

    def register(
        self, pack_id: int, writer: asyncio.Task[None], cancel_event: threading.Event
    ) -> bool:
        self.task = writer
        self.cancel_event = cancel_event
        return True

    async def stop_and_wait(self, pack_id: int) -> None:
        if self.cancel_event is not None:
            self.cancel_event.set()
        raise self.error

    async def wait_for_writer(self, pack_id: int, writer: asyncio.Task[None]) -> None:
        return None

    def allows_resume(self, pack_id: int) -> bool:
        return True


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (DomainError(ErrorCode.INVALID_STATE, "停止失败"), DomainError),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
async def test_shutdown_stop_failure_is_not_swallowed(
    tmp_path: Path, error: BaseException, expected: type[BaseException]
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    await create_pack(database, clock, store, user_id, [first])
    control = StopFailingControl(error)
    blocking = BlockingWriter(database)
    dispatcher = make_dispatcher(database, clock, store, writer=blocking, control=control)

    stepping = asyncio.create_task(dispatcher.step_once())
    await asyncio.wait_for(blocking.started.wait(), timeout=5)
    stepping.cancel()
    with pytest.raises(expected):
        await asyncio.wait_for(stepping, timeout=5)
    if control.task is not None:
        await asyncio.wait_for(asyncio.gather(control.task, return_exceptions=True), timeout=5)


class PartCleanupFailureStore(DownloadContentStore):
    """前 N 次 prepared 清理失败；可选记录每次清理时的任务状态。"""

    def __init__(
        self,
        root: Path,
        *,
        failures: int = 1,
        database: SQLiteDatabase | None = None,
    ) -> None:
        super().__init__(root)
        self.failures = failures
        self.database = database
        self.removed: list[str] = []
        self.statuses: list[PackStatus] = []

    async def remove_prepared(self, storage_path: str) -> None:
        self.removed.append(storage_path)
        if self.database is not None:
            pack_id = int(storage_path.removeprefix("packs/prepared-").removesuffix(".part"))
            async with SQLiteUnitOfWork(self.database) as uow:
                self.statuses.append((await PackRepository(uow.connection).get_job(pack_id)).status)
        if self.failures:
            self.failures -= 1
            raise OSError("模拟 prepared 清理失败")
        await super().remove_prepared(storage_path)


async def test_deterministic_failure_keeps_packing_until_the_part_cleanup_succeeds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = PartCleanupFailureStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    part = root / "packs" / f"prepared-{pack_id}.part"
    dispatcher = make_dispatcher(database, clock, store, writer=OversizedWriter())
    caplog.set_level(logging.WARNING)

    await dispatcher.step_once()  # 超预算确定性失败，但现场清理失败。

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING, "清理失败不得先提交 FAILED"
    assert job.reserved_bytes == frozen.reserved_bytes
    assert job.physical_reserved_bytes == frozen.physical_reserved_bytes
    assert part.exists(), "现场必须留给恢复重试"
    assert "现场清理失败" in caplog.text
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes

    await dispatcher.step_once()  # 恢复：清掉 part 后暂态重排。

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == 1
    assert not part.exists()

    clock.advance(15_000)
    await dispatcher.step_once()  # 再次领取仍超预算，这次清理成功才结算失败。

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "task_too_large"
    assert job.reserved_bytes == 0 and job.physical_reserved_bytes == 0
    assert not part.exists()
    assert store.removed == [f"packs/prepared-{pack_id}.part"] * 3
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


async def test_transient_failure_keeps_packing_when_part_cleanup_fails_and_worker_survives(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = PartCleanupFailureStore(root, failures=2, database=database)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    frozen = await get_job(database, pack_id)
    part = root / "packs" / f"prepared-{pack_id}.part"
    dispatcher = make_dispatcher(database, clock, store, writer=FlakyWriter(1))
    caplog.set_level(logging.WARNING)

    # 第一轮：写入暂态失败，现场清理也失败；worker 必须正常返回并保留 PACKING 与预留。
    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING, "清理失败必须保留 PACKING 供恢复重试"
    assert job.reserved_bytes == frozen.reserved_bytes
    assert job.physical_reserved_bytes == frozen.physical_reserved_bytes
    assert job.retry_count == 0
    assert "打包任务暂态失败" in caplog.text
    assert "现场清理失败" in caplog.text
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes

    # 第二轮：恢复清理第二次失败；同一轮收尾的第三次清理成功后才重排。
    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == 1
    assert store.removed == [f"packs/prepared-{pack_id}.part"] * 3
    assert store.statuses == [PackStatus.PACKING] * 3, "两次清理失败都发生在 PACKING 状态"
    assert not part.exists()

    # 恢复后真实写入成功：worker 未退出，后续任务仍可继续完成。
    clock.advance(RETRY_DELAYS[0])
    await dispatcher.step_once()
    assert (await get_job(database, pack_id)).status is PackStatus.DONE

    _, second = await seed_pack_file(database, root, user_id, 2)
    later = await create_pack(
        database, clock, store, user_id, [second], output_name="later.zip"
    )
    await dispatcher.step_once()
    assert (await get_job(database, later)).status is PackStatus.DONE


class CountingProbeStore(DownloadContentStore):
    """计数 verify_prepared 的调用次数，用来区分「连续路径一次读回」与「恢复路径重新探测」。"""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.verified: list[str] = []

    async def verify_prepared(self, storage_path: str) -> tuple[int, str]:
        self.verified.append(storage_path)
        return await super().verify_prepared(storage_path)

    def reset(self) -> None:
        self.verified.clear()


class GatedThreadedWriter(ArchiveWriter):
    """真实写入器：压缩已经开始写入后阻塞在进度回调里，由测试放行再继续。

    阻塞点在写入线程的同步回调内，所以「取消是否等真实工作结束」是能被观测到的：
    取消请求到达时压缩正在进行（tar.zst 那组是多线程 zstd），part 文件也已创建。
    """

    def __init__(self) -> None:
        # 关掉节流：本用例靠第一次真实进度回调卡住压缩，不是测节流本身。
        super().__init__(progress_min_interval_seconds=0)
        self.observed_threads: list[int] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    async def write_archive(
        self, destination: Path, *, on_progress=None, **kwargs
    ) -> ArchiveResult:
        self.observed_threads.append(kwargs["compression_threads"])

        def gated(percent: int) -> None:
            if on_progress is not None:
                on_progress(percent)
            if percent >= 1 and not self.entered.is_set():
                self.entered.set()
                assert self.release.wait(10), "取消用例的放行信号超时"

        return await super().write_archive(destination, on_progress=gated, **kwargs)


@pytest.mark.parametrize(
    "pack_format,threads,level",
    [("zip", 1, 3), ("tar.zst", 2, 3)],
    ids=["zip", "tar-zst-multithread"],
)
async def test_cancel_stops_the_real_writer_before_the_status_changes(
    tmp_path: Path, pack_format: str, threads: int, level: int
) -> None:
    """AC8：取消在真实写入器（含多线程 tar.zst）下必须等写入停下再落库，且不留 part。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    # 4MB 保证压缩真的进行到中途，取消请求落在压缩阶段之内。
    _, first = await seed_pack_file(
        database, root, user_id, 1, payload=b"c" * (4 * 1024 * 1024)
    )
    store = DownloadContentStore(root)
    pack_id = await make_admission(
        database, clock, store, pack_format=pack_format
    ).create(
        user_id,
        user_file_ids=[first],
        output_name=f"cancel.{pack_format}",
        delete_source=False,
    )
    control = PackWriterControl(stop_timeout_seconds=10.0)
    writer = GatedThreadedWriter()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        control=control,
        settings=SystemSettings(
            pack_format=pack_format,
            pack_compression_level=level,
            pack_compression_threads=threads,
            min_free_disk=0,
        ),
        cpu_count=8,
    )
    service = make_pack_control_service(database, clock, store, control)
    part = root / "packs" / f"prepared-{pack_id}.part"

    stepping = asyncio.create_task(dispatcher.step_once())
    assert await asyncio.to_thread(writer.entered.wait, 10), "压缩必须已开始写入"
    cancel = asyncio.create_task(service.cancel(user_id, pack_id))
    try:
        done, _ = await asyncio.wait({cancel}, timeout=0.2)
        assert not done, "写入者退出前取消不得落库"
        assert (await get_job(database, pack_id)).status is PackStatus.PACKING
    finally:
        writer.release.set()

    await asyncio.wait_for(cancel, 10)
    await asyncio.wait_for(stepping, 10)

    assert writer.observed_threads == [threads]
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.reserved_bytes == 0
    assert not part.exists(), "取消后不得残留 part 文件"
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0


@pytest.mark.parametrize(
    "threads,cpu_count,expected",
    [(0, 8, 8), (-2, 8, 6), (3, 8, 3), (-100, 8, 1), (0, None, 1)],
)
async def test_dispatcher_passes_the_resolved_thread_count_to_the_writer(
    tmp_path: Path, threads: int, cpu_count: int | None, expected: int
) -> None:
    """AC2：写入器收到的线程数必须等于设置值的换算结果。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = RecordingWriter()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        settings=SystemSettings(
            pack_format="zip", pack_compression_level=3, min_free_disk=0,
            pack_compression_threads=threads,
        ),
        cpu_count=cpu_count,
    )

    await dispatcher.step_once()

    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert writer.calls[0]["compression_threads"] == expected


async def test_consecutive_path_reads_the_output_back_only_once(tmp_path: Path) -> None:
    """AC11：连续路径的 verify 读回结果直接用于安装，安装前不再探测 part。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 100)
    store = CountingProbeStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])

    await make_dispatcher(database, clock, store).step_once()

    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    part = f"packs/prepared-{pack_id}.part"
    assert store.verified.count(part) == 1, "part 只允许在 verify 阶段读回一次"
    assert store.verified[0] == part


async def test_resume_path_probes_the_part_before_installing(tmp_path: Path) -> None:
    """AC11：恢复路径跨重启，安装前必须重新探测 part。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1, payload=b"a" * 100)
    store = CountingProbeStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    # 局部导入：test_pack_recovery 也导入本模块，顶层导入会成环。
    from .test_pack_recovery import _prepare_real_output

    prepared = await _prepare_real_output(database, clock, store, user_id, pack_id, first)
    store.reset()

    await make_dispatcher(database, clock, store).step_once()

    assert (await get_job(database, pack_id)).status is PackStatus.DONE
    assert store.verified[0] == prepared.path, "恢复路径必须先探测登记的 part"


async def test_dispatcher_wakes_within_one_idle_slice(tmp_path: Path) -> None:
    """AC9：`wake()` 之后下一轮不等满轮询节拍就再次 step。"""
    database, clock, root = await setup_pack_world(tmp_path)
    store = DownloadContentStore(root)
    slices: list[float] = []

    dispatcher = make_dispatcher(database, clock, store, poll_interval_seconds=5.0)

    async def recording_sleep(seconds: float) -> None:
        slices.append(seconds)
        if len(slices) == 1:
            # 第一个小片内请求唤醒，模拟准入事务刚刚提交。
            dispatcher.wake()
        await asyncio.sleep(seconds)

    dispatcher.sleep = recording_sleep
    await dispatcher._idle()

    assert slices, "空闲等待必须经注入的 sleep 分片睡眠"
    assert all(0 < value <= 0.05 for value in slices), slices
    assert len(slices) == 1, "唤醒后应在下一个小片前退出等待"
    assert sum(slices) < 5.0, "唤醒后不得等满整个轮询节拍"


async def test_idle_sleeps_the_full_interval_without_a_wake(tmp_path: Path) -> None:
    """没有唤醒时按小片睡满整个轮询节拍，然后清掉唤醒标志进入下一轮。"""
    database, clock, root = await setup_pack_world(tmp_path)
    store = DownloadContentStore(root)
    slices: list[float] = []

    dispatcher = make_dispatcher(database, clock, store, poll_interval_seconds=0.2)

    async def recording_sleep(seconds: float) -> None:
        slices.append(seconds)
        await asyncio.sleep(seconds)

    dispatcher.sleep = recording_sleep
    started = time.monotonic()
    await dispatcher._idle()
    elapsed = time.monotonic() - started

    assert len(slices) >= 4, slices
    assert all(0 < value <= 0.05 for value in slices), slices
    assert elapsed >= 0.2, f"没有唤醒时必须睡满整个轮询节拍（实际 {elapsed}）"
    assert not dispatcher._wake.is_set()


async def test_worker_loop_wakes_on_a_newly_created_job(tmp_path: Path) -> None:
    """AC9：dispatcher 空闲时创建任务，wake() 让它立刻推进而不是等满节拍。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    slices: list[float] = []
    started = asyncio.Event()

    async def recording_sleep(seconds: float) -> None:
        slices.append(seconds)
        started.set()
        await asyncio.sleep(seconds)

    dispatcher = make_dispatcher(
        database, clock, store, sleep=recording_sleep, poll_interval_seconds=5.0
    )
    worker = asyncio.create_task(dispatcher.run_worker())
    try:
        await asyncio.wait_for(started.wait(), 5)
        pack_id = await create_pack(database, clock, store, user_id, [first])
        # 只统计唤醒之后的睡眠：唤醒失效时 _idle 会睡满 5 秒节拍，这里会远超两个小片。
        slices.clear()
        dispatcher.wake()
        for _ in range(400):
            if (await get_job(database, pack_id)).status is PackStatus.DONE:
                break
            await asyncio.sleep(0.01)
        job = await get_job(database, pack_id)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert job.status is PackStatus.DONE
    assert sum(slices) <= 2 * IDLE_SLICE_SECONDS, (
        f"唤醒后不该再等满节拍（实际又睡了 {sum(slices):.3f}s）"
    )


async def test_wake_is_idempotent(tmp_path: Path) -> None:
    database, clock, root = await setup_pack_world(tmp_path)
    store = DownloadContentStore(root)
    dispatcher = make_dispatcher(database, clock, store)

    dispatcher.wake()
    dispatcher.wake()

    assert dispatcher._wake.is_set()


async def test_non_io_exception_fails_immediately_as_internal(tmp_path: Path) -> None:
    """AC12：既不是 OSError 也不是 DomainError 的异常一次就落 failed/internal。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = FailingWriter(TypeError("程序缺陷"))

    await make_dispatcher(database, clock, store, writer=writer).step_once()

    job = await get_job(database, pack_id)
    assert writer.calls == 1
    assert job.status is PackStatus.FAILED
    assert job.error_code == "internal"
    assert job.retry_count == 0
    assert job.next_attempt_at_ms is None
    assert job.reserved_bytes == 0
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        sources = await PackRepository(uow.connection).list_sources(pack_id)
    assert quota.reserved_bytes == 0
    assert [source.cleanup_status for source in sources] == ["kept"]


async def test_retry_exhaustion_fails_with_a_dedicated_code(tmp_path: Path) -> None:
    """AC12：连续 5 次暂态失败后不再重排，第 6 次落 failed/retry_exhausted。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    writer = FailingWriter(OSError("磁盘抖动"))
    dispatcher = make_dispatcher(database, clock, store, writer=writer)

    for _ in range(MAX_TRANSIENT_RETRIES):
        await dispatcher.step_once()
        job = await get_job(database, pack_id)
        assert job.status is PackStatus.PENDING
        clock.advance(RETRY_DELAYS[-1] + 1)

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert writer.calls == MAX_TRANSIENT_RETRIES + 1
    assert job.status is PackStatus.FAILED
    assert job.error_code == "retry_exhausted"
    assert job.next_attempt_at_ms is None
    assert job.reserved_bytes == 0
    assert pack_failure_message(job.error_code) == "多次重试后仍然失败"


@pytest.mark.parametrize(
    "error,retry_count,permanent,error_code",
    [
        # 确定性业务码：一次即终态。
        (DomainError(ErrorCode.TASK_TOO_LARGE, "超预算"), 0, True, "task_too_large"),
        (DomainError(ErrorCode.INVALID_STATE, "状态变了"), 0, True, "invalid_state"),
        # 暂态业务码：继续重排。
        (DomainError(ErrorCode.PHYSICAL_SPACE_EXCEEDED, "空间不足"), 0, False, "physical_space_exceeded"),
        # IO 异常：继续重排。
        (OSError("磁盘抖动"), 0, False, "internal"),
        # 既不是 OSError 也不是 DomainError：编程/数据错误，一次即终态。
        (TypeError("程序缺陷"), 0, True, "internal"),
        (ValueError("数据错误"), 3, True, "internal"),
        # 重试耗尽：IO 异常落 retry_exhausted（用户可重新创建任务）。
        (OSError("磁盘抖动"), MAX_TRANSIENT_RETRIES, True, "retry_exhausted"),
        # 异常类型优先于重试耗尽：第 6 次抛出的 DomainError 仍用自身错误码，
        # 不能把 invalid_state 这类更有信息量的原因换成 retry_exhausted。
        (
            DomainError(ErrorCode.PHYSICAL_SPACE_EXCEEDED, "空间不足"),
            MAX_TRANSIENT_RETRIES,
            True,
            "physical_space_exceeded",
        ),
        (
            DomainError(ErrorCode.INVALID_STATE, "状态变了"),
            MAX_TRANSIENT_RETRIES,
            True,
            "invalid_state",
        ),
        # 既不是 IO 也不是 DomainError：无论重试次数都是 internal。
        (TypeError("程序缺陷"), MAX_TRANSIENT_RETRIES + 3, True, "internal"),
    ],
)
def test_failure_classification_table(
    error: Exception, retry_count: int, permanent: bool, error_code: str
) -> None:
    """R10：暂态与终态判定、落库码的完整判定表。"""
    assert _permanent_failure(error, retry_count) is permanent
    assert _failure_error_code(error, retry_count) == error_code


async def test_pack_update_frames_cover_all_five_publish_points(tmp_path: Path) -> None:
    """R3：阶段切换、进度、完成各发一帧，只发给任务所有者，帧体固定五字段。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    other_id = await create_pack_user(database, "bystander")
    payload = bytes(range(256)) * 1024  # 256 KiB：产生中间进度档位。
    _, big = await seed_pack_file(database, root, user_id, 1, payload=payload)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [big])
    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        events=events,
        writer=FlakyWriter(0, chunk_size=64 * 1024, progress_min_interval_seconds=0),
    )

    await dispatcher.step_once()

    assert {user_id} == {frame_user for frame_user, _ in events.frames}, "只发给任务所有者"
    assert events.by_user().get(other_id) is None
    assert set(events.frames[0][1]) == {"id", "status", "step", "step_progress", "updated_at_ms"}
    frames = [frame for _user_id, frame in events.frames]
    assert all(frame["id"] == pack_id for frame in frames)

    steps = [(frame["status"], frame["step"]) for frame in frames]
    assert steps[0] == ("packing", "compressing"), "阶段切换到压缩后先发"
    assert ("packing", "verifying") in steps
    assert steps[-1] == ("done", None)
    assert frames[-1]["step_progress"] == 100
    assert any(frame["step"] == "compressing" and 0 < frame["step_progress"] < 100 for frame in frames)
    assert [frame["updated_at_ms"] for frame in frames] == sorted(
        frame["updated_at_ms"] for frame in frames
    ), "帧按时间单调"


async def test_pack_update_publishes_failure_frame_once(tmp_path: Path) -> None:
    """确定性失败发布一帧 failed；重复的迟到失败事件不再发帧。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=first, new_name="renamed.bin"
        )
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)

    await dispatcher.step_once()
    failed_frames = [
        frame for _user_id, frame in events.frames if frame["status"] == "failed"
    ]
    assert len(failed_frames) == 1
    assert failed_frames[0] == {
        "id": pack_id,
        "status": "failed",
        "step": None,
        "step_progress": 0,
        "updated_at_ms": clock(),
    }

    await dispatcher._handle_failure(
        pack_id, DomainError(ErrorCode.INVALID_STATE, "迟到的重复失败事件")
    )
    assert len(events.frames) == 1, "终态已由对方结算，不重复发帧"


async def test_pack_update_publishes_cancel_frame(tmp_path: Path) -> None:
    """取消结算后发布 cancelled 帧，且只发给任务所有者。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    other_id = await create_pack_user(database, "bystander")
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    events = RecordingEvents()

    control = PackWriterControl()
    await make_pack_control_service(
        database, clock, store, control, events=events
    ).cancel(user_id, pack_id)

    assert events.frames == [
        (
            user_id,
            {
                "id": pack_id,
                "status": "cancelled",
                "step": None,
                "step_progress": 0,
                "updated_at_ms": clock(),
            },
        )
    ]
    assert events.by_user().get(other_id) is None

    async with SQLiteUnitOfWork(database) as uow:
        await PackRepository(uow.connection).mark_cancelled(pack_id, now_ms=clock())
    with pytest.raises(DomainError):
        await make_pack_control_service(
            database, clock, store, PackWriterControl(), events=events
        ).cancel(user_id, pack_id)
    assert len(events.frames) == 1, "终态任务不重复发取消帧"


async def test_publish_failure_does_not_change_the_terminal_state(tmp_path: Path) -> None:
    """总线投递抛异常时任务仍到终态，error_code 不受影响（适配器吞掉发布失败）。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    done_pack = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store, events=BrokenBus())

    await dispatcher.step_once()

    job = await get_job(database, done_pack)
    assert job.status is PackStatus.DONE
    assert job.output_content_id is not None
    assert job.error_code is None
    # 多带一个来源让签名不同于已完成任务：B8 不再允许同用户对同来源再建活动任务。
    _, second = await seed_pack_file(database, root, user_id, 2, payload=b"y" * 25)
    displaced = await create_pack(database, clock, store, user_id, [first, second], output_name="fail.zip")
    async with SQLiteUnitOfWork(database) as uow:
        await ContentRepository(uow.connection).rename_user_file(
            user_id=user_id, file_id=first, new_name="renamed.bin"
        )
    clock.advance(RETRY_DELAYS[0])
    await dispatcher.step_once()
    failed = await get_job(database, displaced)
    assert failed.status is PackStatus.FAILED
    assert failed.error_code == "invalid_state"


class StatusChangingPartStore(DownloadContentStore):
    """清 part 时触发状态变化，并记录清理调用次数。

    `on_remove` 决定状态变化的落点（取消 / 删行），`removals` 用来证明「终态任务
    连清 part 都不该做」——否则首次读的提前返回就没有可观测差异。
    """

    def __init__(self, root: Path, on_remove=None) -> None:
        super().__init__(root)
        self.on_remove = on_remove
        self.removals: list[str] = []

    async def remove_prepared(self, storage_path: str) -> None:
        self.removals.append(storage_path)
        await super().remove_prepared(storage_path)
        if self.on_remove is not None:
            pack_id = int(storage_path.removeprefix("packs/prepared-").removesuffix(".part"))
            await self.on_remove(pack_id)


class CountingPackRepository(PackRepository):
    """记录终态写入与配额释放次数：状态已变时这两件事都不该发生。"""

    def __init__(self, connection) -> None:
        super().__init__(connection)
        self.fail_calls: list[str] = []
        self.requeue_calls = 0

    async def fail_job(self, pack_id: int, *, error_code: str, now_ms: int) -> bool:
        self.fail_calls.append(error_code)
        return await super().fail_job(pack_id, error_code=error_code, now_ms=now_ms)

    async def requeue_transient(
        self,
        pack_id: int,
        *,
        delay_ms: int,
        now_ms: int,
        discard_prepared: bool = False,
    ) -> bool:
        self.requeue_calls += 1
        return await super().requeue_transient(
            pack_id, delay_ms=delay_ms, now_ms=now_ms, discard_prepared=discard_prepared
        )


class CountingQuotaRepository(QuotaRepository):
    def __init__(self, connection) -> None:
        super().__init__(connection)
        self.released: list[int] = []

    async def release(self, user_id: int, amount: int) -> Quota:
        self.released.append(amount)
        return await super().release(user_id, amount)


class UnclaimedFailJobRepository(PackRepository):
    """fail_job 没打到任何行（写谓词不满足），用来验证预留随终态一起回滚。"""

    async def fail_job(self, pack_id: int, *, error_code: str, now_ms: int) -> bool:
        return False


class UnexpectedReleaseErrorQuota(QuotaRepository):
    """结算时配额仓储抛放行码之外的意外错误：必须原样上抛而不是吞成终态。"""

    async def release(self, user_id: int, amount: int) -> Quota:
        raise DomainError(ErrorCode.NOT_FOUND, "用户配额账目不存在")


async def _packing_job(database, clock, store, user_id: int, file_id: int) -> int:
    """建一个打包任务并认领到 packing，供直接调用 _handle_failure 的用例使用。"""
    pack_id = await create_pack(database, clock, store, user_id, [file_id])
    async with SQLiteUnitOfWork(database) as uow:
        claimed = await PackRepository(uow.connection).claim_next_pending(now_ms=clock())
    assert claimed == pack_id
    return pack_id


async def test_handle_failure_skips_a_job_row_removed_by_external_cleanup(
    tmp_path: Path,
) -> None:
    """失败收尾时行已被外部清理删除：防御性返回，绝不触碰复用 ID 的新任务。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)
    async with SQLiteUnitOfWork(database) as uow:
        assert await PackRepository(uow.connection).delete_job(pack_id) is True

    await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "已被清理"))

    assert events.frames == []
    with pytest.raises(DomainError) as caught:
        await get_job(database, pack_id)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_handle_failure_lets_an_unexpected_read_error_escape(tmp_path: Path) -> None:
    """失败收尾的首次读抛出非 NOT_FOUND 错误时不得被吞成静默返回。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)

    class BrokenReadRepository(PackRepository):
        async def get_job(self, pack_id_arg: int):
            raise DomainError(ErrorCode.INVALID_STATE, "仓储读失败")

    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        events=events,
        repository_factory=lambda uow: BrokenReadRepository(uow.connection),
    )

    with pytest.raises(DomainError) as caught:
        await dispatcher._handle_failure(pack_id, OSError("late failure"))

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert events.frames == []
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


async def _handle_failure_with_recording(
    tmp_path: Path, on_remove
) -> tuple[list[CountingPackRepository], list[CountingQuotaRepository], list, RecordingEvents]:
    """跑一次失败收尾并返回仓储替身：用于断言状态已变时不动配额、不写终态。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = StatusChangingPartStore(root, on_remove(database, clock))
    pack_id = await _packing_job(database, clock, store, user_id, first)
    events = RecordingEvents()
    repositories: list[CountingPackRepository] = []
    quotas: list[CountingQuotaRepository] = []

    def make_repository(uow) -> CountingPackRepository:
        instance = CountingPackRepository(uow.connection)
        repositories.append(instance)
        return instance

    def make_quota(uow) -> CountingQuotaRepository:
        instance = CountingQuotaRepository(uow.connection)
        quotas.append(instance)
        return instance

    dispatcher = make_dispatcher(
        database, clock, store, events=events, repository_factory=make_repository
    )
    dispatcher.quota_repository_factory = make_quota

    await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "来源已变"))
    return repositories, quotas, [database, clock, pack_id], events


def _cancel_on_remove(database: SQLiteDatabase, clock: FakeClock):
    async def cancel_now(pack_id: int) -> None:
        async with SQLiteUnitOfWork(database) as uow:
            await PackRepository(uow.connection).mark_cancelled(pack_id, now_ms=clock())

    return cancel_now


def _delete_on_remove(database: SQLiteDatabase, clock: FakeClock):
    async def delete_now(pack_id: int) -> None:
        async with SQLiteUnitOfWork(database) as uow:
            assert await PackRepository(uow.connection).delete_job(pack_id) is True

    return delete_now


async def test_handle_failure_returns_early_when_the_job_is_already_terminal(
    tmp_path: Path,
) -> None:
    """首次读就看到终态（基线 595-599）：直接返回，不写配额、不写终态、不发帧。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = StatusChangingPartStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    async with SQLiteUnitOfWork(database) as uow:
        await PackRepository(uow.connection).mark_cancelled(pack_id, now_ms=clock())
    events = RecordingEvents()
    repositories: list[CountingPackRepository] = []
    quotas: list[CountingQuotaRepository] = []

    def make_repository(uow) -> CountingPackRepository:
        instance = CountingPackRepository(uow.connection)
        repositories.append(instance)
        return instance

    def make_quota(uow) -> CountingQuotaRepository:
        instance = CountingQuotaRepository(uow.connection)
        quotas.append(instance)
        return instance

    dispatcher = make_dispatcher(
        database, clock, store, events=events, repository_factory=make_repository
    )
    dispatcher.quota_repository_factory = make_quota

    await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "迟到失败"))

    assert store.removals == [], "终态任务连清 part 都不该做"
    assert all(repository.fail_calls == [] for repository in repositories)
    assert all(quota.released == [] for quota in quotas)
    assert events.frames == []
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED and job.error_code is None


async def test_handle_failure_stops_when_cancellation_lands_during_part_cleanup(
    tmp_path: Path,
) -> None:
    """清 part 后重读发现已被取消：不写终态、不释放预留、不发 failed 帧。"""

    repositories, quotas, context, events = await _handle_failure_with_recording(
        tmp_path, _cancel_on_remove
    )
    database, _clock, pack_id = context

    assert all(repository.fail_calls == [] for repository in repositories), "不得再写终态"
    assert all(quota.released == [] for quota in quotas), "取消方已释放，不得重复释放"
    assert events.frames == [], "状态已变时不发终态帧"
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.CANCELLED
    assert job.error_code is None


async def test_handle_failure_does_not_touch_a_row_removed_during_part_cleanup(
    tmp_path: Path,
) -> None:
    """清 part 后行已被外部清理删除：不写配额、不写终态、不发帧。"""

    repositories, quotas, context, events = await _handle_failure_with_recording(
        tmp_path, _delete_on_remove
    )
    database, _clock, pack_id = context

    assert all(repository.fail_calls == [] for repository in repositories)
    assert all(quota.released == [] for quota in quotas), "行已删除时不得再动配额"
    assert events.frames == []
    async with SQLiteUnitOfWork(database) as uow:
        with pytest.raises(DomainError) as caught:
            await PackRepository(uow.connection).get_job(pack_id)
    assert caught.value.code is ErrorCode.NOT_FOUND


async def test_handle_failure_rolls_back_when_the_terminal_update_does_not_land(
    tmp_path: Path,
) -> None:
    """终态 UPDATE 没打到任何行：预留释放随事务回滚并抛 INVALID_STATE，不发 failed 帧。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    frozen = await get_job(database, pack_id)
    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        events=events,
        repository_factory=lambda uow: UnclaimedFailJobRepository(uow.connection),
    )

    with pytest.raises(DomainError) as caught:
        await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "来源已变"))

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert events.frames == []
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING
    assert job.reserved_bytes == frozen.reserved_bytes
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == frozen.reserved_bytes, "预留释放必须随终态一起回滚"


async def test_handle_failure_lets_an_unexpected_release_error_escape(tmp_path: Path) -> None:
    """配额释放抛放行码（INVALID_STATE / INVALID_INPUT）之外的意外错误：原样上抛，事务回滚后任务仍是 packing。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)
    dispatcher.quota_repository_factory = lambda uow: UnexpectedReleaseErrorQuota(uow.connection)

    with pytest.raises(DomainError) as caught:
        await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "来源已变"))

    assert caught.value.code is ErrorCode.NOT_FOUND
    assert events.frames == []
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PACKING
    assert job.reserved_bytes > 0


async def test_progress_publishes_only_when_the_step_update_lands(tmp_path: Path) -> None:
    """进度落库没打到行（阶段不匹配）时不发帧，命中后发一帧带该档位。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)
    job = await get_job(database, pack_id)
    assert job.step is PackStep.VALIDATING

    await dispatcher._save_progress(job, 42)  # 阶段不匹配：UPDATE 不命中。
    assert events.frames == []

    advancing = await dispatcher._advance(job, PackStep.VALIDATING, PackStep.COMPRESSING)
    assert advancing is True
    await dispatcher._save_progress(job, 42)
    assert events.frames[-1][1] == {
        "id": pack_id,
        "status": "packing",
        "step": "compressing",
        "step_progress": 42,
        "updated_at_ms": clock(),
    }


async def test_install_without_prepared_fails_deterministically(tmp_path: Path) -> None:
    """没有 prepared 登记就进安装：确定性失败，任务不得假装完成。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    dispatcher = make_dispatcher(database, clock, store)
    job = await get_job(database, pack_id)
    assert job.prepared is None

    with pytest.raises(DomainError) as caught:
        await dispatcher._install_and_complete(job, threading.Event())

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert (await get_job(database, pack_id)).status is PackStatus.PACKING


async def test_handle_failure_lets_an_unexpected_error_inside_the_final_read_escape(
    tmp_path: Path,
) -> None:
    """落终态的 UoW 内重读抛非 NOT_FOUND 错误：原样上抛，不伪装成已收尾。"""

    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)

    class SecondReadBrokenRepository(PackRepository):
        reads = 0

        async def get_job(self, pack_id_arg: int):
            type(self).reads += 1
            if type(self).reads > 1:
                raise DomainError(ErrorCode.INVALID_STATE, "仓储读失败")
            return await super().get_job(pack_id_arg)

    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        events=events,
        repository_factory=lambda uow: SecondReadBrokenRepository(uow.connection),
    )

    with pytest.raises(DomainError) as caught:
        await dispatcher._handle_failure(pack_id, DomainError(ErrorCode.INVALID_STATE, "来源已变"))

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert events.frames == []


async def test_v42_handle_failure_settles_when_the_quota_reservation_is_under_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """V42：账目 reserved_bytes 低于任务预留时 release 抛 INVALID_STATE，仍须落终态且不穿出 worker。"""
    caplog.set_level(logging.WARNING)
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job(database, clock, store, user_id, first)
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE quota_accounts SET reserved_bytes = 0 WHERE user_id = :id"),
            {"id": user_id},
        )
    dispatcher = make_dispatcher(database, clock, store)

    await dispatcher._handle_failure(
        pack_id, DomainError(ErrorCode.INVALID_STATE, "来源快照与当前状态不一致")
    )

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "invalid_state", "保留原始失败码"
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert "配额账目已损坏" in caplog.text


async def _pack_then_claim_output_for_deletion(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    user_id: int,
    file_id: int,
) -> tuple[int, int, str]:
    """打包到 done 后删除产物引用并认领删除：产物停在 pending_delete，返回 (pack_id, content_id, digest)。"""
    pack_id = await create_pack(database, clock, store, user_id, [file_id])
    await make_dispatcher(database, clock, store).step_once()
    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE and job.output_content_id is not None
    async with SQLiteUnitOfWork(database) as uow:
        content = ContentRepository(uow.connection)
        output_file = await content.find_user_file(user_id=user_id, content_id=job.output_content_id)
        assert output_file is not None
        await content.remove_user_file(user_id=user_id, file_id=output_file)
        assert await content.claim_orphan_delete(
            job.output_content_id,
            now_ms=clock(),
            lease_owner="content-deletion",
            lease_ttl_ms=300_000,
        )
    return pack_id, job.output_content_id, job.output_content_key.split(":", 1)[1]


async def _drive_until_terminal(
    dispatcher: PackDispatcher, database: SQLiteDatabase, clock: FakeClock, pack_id: int
):
    """推进时钟并驱动 dispatcher 直到任务离开 pending，返回终态记录。"""
    job = await get_job(database, pack_id)
    while job.status is PackStatus.PENDING:
        clock.advance(15_000)
        await dispatcher.step_once()
        job = await get_job(database, pack_id)
    return job


async def test_pending_delete_output_completes_immediately_in_a_new_generation(
    tmp_path: Path,
) -> None:
    """B5：产物处于 pending_delete 且交接期限未到，再次打包同来源立即在新代际完成，不重排。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    _, retired_id, digest = await _pack_then_claim_output_for_deletion(
        database, clock, store, user_id, first
    )
    async with SQLiteUnitOfWork(database) as uow:
        # 下载交接期限内删除 worker 不推进物理删除。
        await uow.connection.execute(
            text(
                "UPDATE content_objects SET next_delete_attempt_at_ms = :deadline WHERE id = :id"
            ),
            {"deadline": clock() + 3_600_000, "id": retired_id},
        )
    second = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store)

    await dispatcher.step_once()  # 第一步即完成：不撞旧代际，不等删除。
    job = await get_job(database, second)

    assert job.status is PackStatus.DONE
    generation = f"objects/file-{digest}-p{second}"
    assert (root / generation).is_file()
    assert (root / f"objects/file-{digest}").is_file(), "旧代际字节保留给删除 worker"
    assert not (root / "packs" / f"prepared-{second}.part").exists()
    async with SQLiteUnitOfWork(database) as uow:
        rows = (
            await uow.connection.execute(
                text("SELECT storage_path, deletion_state FROM content_objects WHERE digest = :digest"),
                {"digest": digest},
            )
        ).all()
        registered = {
            row.storage_path
            for row in (await uow.connection.execute(text("SELECT storage_path FROM content_objects"))).all()
        }
    assert sorted((row.storage_path, row.deletion_state) for row in rows) == [
        (f"objects/file-{digest}", "pending_delete"),
        (generation, "active"),
    ]
    # 新旧两行并存且都被登记：不留无记录引用的孤儿。
    assert registered == {
        path.relative_to(root).as_posix() for path in (root / "objects").iterdir()
    }


async def test_pending_delete_output_keeps_working_after_the_retired_generation_is_removed(
    tmp_path: Path,
) -> None:
    """B5：新代际完成后，删除 worker 只清掉旧路径；新产物、新内容行与引用保持可用。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    first_pack, retired_id, digest = await _pack_then_claim_output_for_deletion(
        database, clock, store, user_id, first
    )
    second = await create_pack(database, clock, store, user_id, [first])
    dispatcher = make_dispatcher(database, clock, store)
    deletion = ContentDeletionWorker(
        uow_factory=lambda: SQLiteUnitOfWork(database),
        read_factory=lambda: SQLiteReadSession(database),
        repository_factory=lambda uow: ContentRepository(uow.connection),
        content_store=store,
        clock_ms=clock,
    )

    await dispatcher.step_once()
    job = await get_job(database, second)
    assert job.status is PackStatus.DONE
    generation = f"objects/file-{digest}-p{second}"

    await deletion.step_once()  # pending_delete → tombstoned → 物理删除旧路径
    await deletion.step_once()  # finalize：旧行删除，首份打包历史转为 pack_output_deleted

    assert (root / generation).is_file()
    assert not (root / f"objects/file-{digest}").exists()
    async with SQLiteUnitOfWork(database) as uow:
        states = (
            await uow.connection.execute(
                text("SELECT deletion_state FROM content_objects WHERE digest = :digest"),
                {"digest": digest},
            )
        ).scalars().all()
    assert states == ["active"], "只剩新代际一行且为 active"
    assert (await get_job(database, second)).output_content_id == job.output_content_id
    retired_history = await get_job(database, first_pack)
    assert retired_history.status is PackStatus.FAILED
    assert retired_history.error_code == "pack_output_deleted"


async def _inject_retry_count(database: SQLiteDatabase, pack_id: int, retry_count: int) -> None:
    """恢复状态注入：直接改写重试计数，模拟反复崩溃重启后留下的 packing 残留行。"""
    async with SQLiteUnitOfWork(database) as uow:
        await uow.connection.execute(
            text("UPDATE pack_jobs SET retry_count = :retry WHERE id = :id"),
            {"retry": retry_count, "id": pack_id},
        )


async def _packing_job_with_retry(
    database: SQLiteDatabase,
    clock: FakeClock,
    store: DownloadContentStore,
    user_id: int,
    file_id: int,
    retry_count: int,
) -> int:
    pack_id = await _packing_job(database, clock, store, user_id, file_id)
    await _inject_retry_count(database, pack_id, retry_count)
    return pack_id


def _frames_for(events: RecordingEvents, pack_id: int) -> list[str]:
    return [str(frame["status"]) for _user, frame in events.frames if frame["id"] == pack_id]


async def test_resume_retry_exhaustion_settles_failed_and_releases_quota(
    tmp_path: Path,
) -> None:
    """B9：prepared 为空的恢复重排同样受 MAX_TRANSIENT_RETRIES 约束，耗尽后走永久失败结算。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job_with_retry(
        database, clock, store, user_id, first, MAX_TRANSIENT_RETRIES
    )
    part = root / "packs" / f"prepared-{pack_id}.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"stale part")
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "retry_exhausted"
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert job.next_attempt_at_ms is None
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert not part.exists()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
        rebuilt = await QuotaRepository(uow.connection).rebuild(user_id)
    assert quota.reserved_bytes == 0
    assert quota == rebuilt, "配额口径必须与权威 rebuild 一致"
    assert _frames_for(events, pack_id) == ["failed"]


async def test_resume_retry_boundary_requeues_at_four_and_fails_at_five(tmp_path: Path) -> None:
    """B9：retry_count=4 仍重排并递增到 5；再次崩溃后 5 落 failed，边界恰好正确。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job_with_retry(
        database, clock, store, user_id, first, MAX_TRANSIENT_RETRIES - 1
    )
    frozen = await get_job(database, pack_id)
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert job.next_attempt_at_ms == clock() + RETRY_DELAYS[-1]
    assert job.reserved_bytes == frozen.reserved_bytes, "未到上限的重排保留预留"
    assert _frames_for(events, pack_id) == []

    # 再次崩溃重启：到期认领后留下的 packing 残留已到上限，必须落 failed 而不是第 6 次重排。
    clock.advance(RETRY_DELAYS[-1] + 1)
    async with SQLiteUnitOfWork(database) as uow:
        assert await PackRepository(uow.connection).claim_next_pending(now_ms=clock()) == pack_id
    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "retry_exhausted"
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert _frames_for(events, pack_id) == ["failed"]


@pytest.mark.parametrize("scenario", ["both_missing", "part_mismatch"])
async def test_resume_retry_cap_covers_every_requeue_branch(
    tmp_path: Path, scenario: str
) -> None:
    """B9：part 与规范位都缺失、part 不匹配两个重排分支执行同一上限。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    await prepare_output(database, clock, store, user_id, pack_id, first)
    part = root / "packs" / f"prepared-{pack_id}.part"
    if scenario == "both_missing":
        await store.remove_prepared(f"packs/prepared-{pack_id}.part")
    else:
        part.write_bytes(b"tampered")
    await _inject_retry_count(database, pack_id, MAX_TRANSIENT_RETRIES)
    events = RecordingEvents()

    await make_dispatcher(database, clock, store, events=events).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "retry_exhausted"
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert not part.exists()
    async with SQLiteUnitOfWork(database) as uow:
        quota = await QuotaRepository(uow.connection).get(user_id)
    assert quota.reserved_bytes == 0
    assert _frames_for(events, pack_id) == ["failed"]


async def test_resume_with_valid_prepared_completes_at_the_retry_cap(tmp_path: Path) -> None:
    """B9：prepared 有效的恢复安装不经过重排，计数到上限也照常完成。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    await prepare_output(database, clock, store, user_id, pack_id, first)
    await _inject_retry_count(database, pack_id, MAX_TRANSIENT_RETRIES)
    writer = RecordingWriter()
    events = RecordingEvents()

    await make_dispatcher(database, clock, store, writer=writer, events=events).step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert job.output_content_id is not None
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert writer.calls == [], "有效 prepared 直接安装，不重新压缩"
    assert _frames_for(events, pack_id) == ["done"]


async def test_repeated_resume_settlement_neither_releases_nor_publishes_twice(
    tmp_path: Path,
) -> None:
    """B9：同一快照的重复恢复与之后的再次调度都不重复释放配额或重复发布终态。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await _packing_job_with_retry(
        database, clock, store, user_id, first, MAX_TRANSIENT_RETRIES
    )
    stale = await get_job(database, pack_id)  # 恢复读到的 packing 快照。
    events = RecordingEvents()
    dispatcher = make_dispatcher(database, clock, store, events=events)

    await dispatcher.step_once()
    assert (await get_job(database, pack_id)).status is PackStatus.FAILED
    async with SQLiteUnitOfWork(database) as uow:
        settled = await QuotaRepository(uow.connection).get(user_id)
    published = len(events.frames)

    await dispatcher._requeue(stale)
    await dispatcher.step_once()

    async with SQLiteUnitOfWork(database) as uow:
        assert await QuotaRepository(uow.connection).get(user_id) == settled
    assert len(events.frames) == published
    assert (await get_job(database, pack_id)).status is PackStatus.FAILED


@pytest.mark.parametrize(
    "error",
    [
        OSError("模拟完成结算暂态失败"),
        DomainError(ErrorCode.CONTENT_PENDING_DELETE, "产物内容仍在删除中"),
    ],
    ids=["oserror", "content_pending_delete"],
)
async def test_prepared_transient_failure_counts_once_and_recompresses_next_round(
    tmp_path: Path, error: Exception
) -> None:
    """F04：prepared 已登记后的一次暂态失败只消耗一次 retry_count，part 已删则同事务清空登记。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    failures = [error]
    writer = RecordingWriter()
    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database,
        clock,
        store,
        writer=writer,
        events=events,
        repository_factory=lambda uow: FailingOnceCompleteRepository(uow.connection, failures),
    )

    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == 1, "一次真实失败只消耗一次 retry_count"
    assert job.prepared is None, "part 已删，prepared 必须同事务清空"
    assert job.reserved_bytes > 0, "暂态失败保留预留"
    assert not (root / "packs" / f"prepared-{pack_id}.part").exists()
    assert not {"failed", "done", "cancelled"} & set(_frames_for(events, pack_id)), "暂态重排不发终态帧"

    clock.advance(RETRY_DELAYS[0])
    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.DONE
    assert job.retry_count == 1, "下一轮直接重新压缩完成，不再因双缺失多排一次"
    assert len(writer.calls) == 2, "失败一次、重压一次"


async def test_prepared_transient_failures_still_stop_at_the_retry_cap(tmp_path: Path) -> None:
    """F04：清空 prepared 不绕过 B9 的统一上限，第 5 次暂态失败后落 retry_exhausted。"""
    database, clock, root = await setup_pack_world(tmp_path)
    user_id = await create_pack_user(database)
    _, first = await seed_pack_file(database, root, user_id, 1)
    store = DownloadContentStore(root)
    pack_id = await create_pack(database, clock, store, user_id, [first])
    await prepare_output(database, clock, store, user_id, pack_id, first)
    await _inject_retry_count(database, pack_id, MAX_TRANSIENT_RETRIES - 1)
    events = RecordingEvents()
    dispatcher = make_dispatcher(
        database, clock, store, writer=FailingWriter(OSError("磁盘抖动")), events=events
    )

    await dispatcher._handle_failure(pack_id, OSError("模拟完成结算暂态失败"))

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.PENDING
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert job.prepared is None

    clock.advance(RETRY_DELAYS[-1])
    await dispatcher.step_once()

    job = await get_job(database, pack_id)
    assert job.status is PackStatus.FAILED
    assert job.error_code == "retry_exhausted"
    assert job.retry_count == MAX_TRANSIENT_RETRIES
    assert (job.reserved_bytes, job.physical_reserved_bytes) == (0, 0)
    assert _frames_for(events, pack_id).count("failed") == 1
