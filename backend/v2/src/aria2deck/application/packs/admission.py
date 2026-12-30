from __future__ import annotations

import os
from collections.abc import Callable, Collection, Iterable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ...domain.content import ContentDeletionState, ContentKind
from ...domain.downloads import allocate_download_display_name
from ...domain.errors import DomainError, ErrorCode
from ...domain.packs import (
    ArchiveBudget,
    ArchiveEntrySummary,
    ArchiveItem,
    compute_pack_signature,
    default_pack_output_name,
    resolve_pack_output_name,
)
from ...domain.quota import (
    PhysicalDownload,
    PhysicalPack,
    Quota,
    available_machine_bytes,
    available_user_bytes,
)
from ...domain.settings import SystemSettings, resolve_pack_compression_threads
from ..ports import UnitOfWork
from .models import (
    PackAdmissionSource,
    PackSourceSnapshot,
    PrecomputeItemView,
    PrecomputeResultView,
    ReusablePackOutput,
)

MAX_PACK_SOURCES = 100


class DownloadRepositoryPort(Protocol):
    async def list_active_physical(self) -> list[PhysicalDownload]: ...

    async def list_occupied_display_names(self, user_id: int) -> set[str]: ...


class PackRepositoryPort(Protocol):
    async def list_admission_sources(
        self, *, user_id: int, user_file_ids: list[int]
    ) -> list[PackAdmissionSource]: ...

    async def list_active_physical(self) -> list[PhysicalPack]: ...

    async def list_content_summaries(
        self, *, content_ids: list[int]
    ) -> dict[int, ArchiveEntrySummary]: ...

    async def create_job(
        self,
        *,
        owner_id: int,
        output_name: str,
        pack_format: str,
        source_size: int,
        reserved_bytes: int,
        physical_reserved_bytes: int,
        delete_source: bool,
        now_ms: int,
        signature: str | None = None,
    ) -> int: ...

    async def add_source(self, pack_id: int, snapshot: PackSourceSnapshot) -> int: ...

    async def find_active_job_id_by_signature(
        self, *, owner_id: int, signature: str
    ) -> int | None: ...

    async def find_reusable_output(self, signature: str) -> ReusablePackOutput | None: ...

    async def attach_completed_job(
        self,
        *,
        owner_id: int,
        output_name: str,
        pack_format: str,
        signature: str,
        delete_source: bool,
        source_size: int,
        sources: list[PackSourceSnapshot],
        output: ReusablePackOutput,
        now_ms: int,
        occupied_names: Collection[str],
    ) -> int: ...


class QuotaRepositoryPort(Protocol):
    async def get(self, user_id: int) -> Quota: ...

    async def reserve(self, user_id: int, amount: int) -> Quota: ...


class MachineSpacePort(Protocol):
    def machine_free_bytes(self) -> int: ...


RepositoryFactory = Callable[[UnitOfWork], PackRepositoryPort]
DownloadRepositoryFactory = Callable[[UnitOfWork], DownloadRepositoryPort]
QuotaRepositoryFactory = Callable[[UnitOfWork], QuotaRepositoryPort]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
ClockMs = Callable[[], int]
SettingsGetter = Callable[[], SystemSettings]


class PackAdmissionService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        download_repository_factory: DownloadRepositoryFactory,
        quota_repository_factory: QuotaRepositoryFactory,
        machine_space: MachineSpacePort,
        settings: SettingsGetter,
        clock_ms: ClockMs,
        wake: Callable[[], None] | None = None,
        cpu_count: Callable[[], int | None] = os.cpu_count,
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.download_repository_factory = download_repository_factory
        self.quota_repository_factory = quota_repository_factory
        self.machine_space = machine_space
        self.settings = settings
        self.clock_ms = clock_ms
        # 签名里的线程数必须与 dispatcher 实际传给 writer 的解析值同源。
        self.cpu_count = cpu_count
        # 事务提交后叫醒 dispatcher；None 表示没有可唤醒的调度者（单测与离线场景）。
        self.wake = wake

    async def precompute(self, user_id: int, user_file_ids: list[int]) -> PrecomputeResultView:
        unique_ids = list(dict.fromkeys(user_file_ids))
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            sources = {
                source.user_file_id: source
                for source in await repository.list_admission_sources(
                    user_id=user_id, user_file_ids=unique_ids
                )
            }
            summaries = await self._directory_summaries(repository, sources.values())
            quota = await self.quota_repository_factory(uow).get(user_id)
            physical = await self._machine_available(uow)
        items: list[PrecomputeItemView] = []
        budget = ArchiveBudget()
        for file_id in unique_ids:
            source = sources.get(file_id)
            if source is None:
                items.append(
                    PrecomputeItemView(file_id, False, "not_found", "来源文件不存在")
                )
                continue
            if source.deletion_state is not ContentDeletionState.ACTIVE:
                items.append(
                    PrecomputeItemView(
                        file_id, False, "content_pending_delete", "来源正在删除，不能打包"
                    )
                )
                continue
            try:
                # 来源级原子试加：失败只拒绝该来源，不污染已接受来源的累计预算。
                budget = self._add_source(budget, source, summaries)
            except DomainError as error:
                items.append(
                    PrecomputeItemView(file_id, False, str(error.code), str(error))
                )
                continue
            items.append(
                PrecomputeItemView(
                    file_id, True, display_name=source.display_name, size=source.size
                )
            )
        available = min(available_user_bytes(quota), physical)
        return PrecomputeResultView(
            items=items, total_size=budget.reserved_bytes, available_bytes=available
        )

    async def create(
        self,
        user_id: int,
        *,
        user_file_ids: list[int],
        output_name: str,
        delete_source: bool,
    ) -> int:
        if not 1 <= len(user_file_ids) <= MAX_PACK_SOURCES:
            raise DomainError(ErrorCode.INVALID_INPUT, "打包来源数量必须在 1 到 100 之间")
        pack_format = self.settings().pack_format
        resolved_name = (
            resolve_pack_output_name(output_name, pack_format) if output_name else None
        )
        unique_ids = list(dict.fromkeys(user_file_ids))
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            sources = await repository.list_admission_sources(
                user_id=user_id, user_file_ids=unique_ids
            )
            if len(sources) != len(unique_ids):
                raise DomainError(ErrorCode.NOT_FOUND, "存在无效的打包来源")
            for source in sources:
                if source.deletion_state is not ContentDeletionState.ACTIVE:
                    raise DomainError(ErrorCode.CONTENT_PENDING_DELETE, "来源正在删除，不能打包")
            if resolved_name is None:
                resolved_name = (
                    default_pack_output_name(
                        sources[0].display_name, kind=sources[0].kind, pack_format=pack_format
                    )
                    if len(sources) == 1
                    else resolve_pack_output_name("", pack_format)
                )
            summaries = await self._directory_summaries(repository, sources)
            budget = ArchiveBudget()
            for source in sources:
                budget = self._add_source(budget, source, summaries)
            signature = self._signature(sources, pack_format)
            active_id = await repository.find_active_job_id_by_signature(
                owner_id=user_id, signature=signature
            )
            if active_id is not None:
                return active_id
            # 下载注册与打包准入共用同一份占用定义（含活跃下载、用户文件与活跃打包输出名），
            # 新建与挂接在本事务内各分配一次名，后注册的一方看到后注册前的占用。
            occupied = await self.download_repository_factory(uow).list_occupied_display_names(user_id)
            reusable = await repository.find_reusable_output(signature)
            if reusable is not None:
                return await repository.attach_completed_job(
                    owner_id=user_id,
                    output_name=resolved_name,
                    pack_format=pack_format,
                    signature=signature,
                    delete_source=delete_source,
                    source_size=sum(source.size for source in sources),
                    sources=[source.snapshot() for source in sources],
                    output=reusable,
                    now_ms=now_ms,
                    occupied_names=occupied,
                )
            reserved = budget.reserved_bytes
            machine_available = await self._machine_available(uow)
            if reserved > machine_available:
                raise DomainError(ErrorCode.PHYSICAL_SPACE_EXCEEDED, "机器可用空间不足")
            pack_id = await repository.create_job(
                owner_id=user_id,
                output_name=allocate_download_display_name(resolved_name, occupied),
                pack_format=pack_format,
                source_size=sum(source.size for source in sources),
                reserved_bytes=reserved,
                physical_reserved_bytes=reserved,
                delete_source=delete_source,
                now_ms=now_ms,
                signature=signature,
            )
            for source in sources:
                await repository.add_source(pack_id, source.snapshot())
            await self.quota_repository_factory(uow).reserve(user_id, reserved)
        if self.wake is not None:
            # 事务已提交才叫醒调度者：worker 读不到未提交的任务。
            self.wake()
        return pack_id

    def _signature(self, sources: list[PackAdmissionSource], pack_format: str) -> str:
        settings = self.settings()
        return compute_pack_signature(
            [source.snapshot() for source in sources],
            pack_format=pack_format,
            compression_level=settings.pack_compression_level,
            compression_threads=resolve_pack_compression_threads(
                settings.pack_compression_threads, self.cpu_count()
            ),
        )

    async def _directory_summaries(
        self, repository: PackRepositoryPort, sources: Iterable[PackAdmissionSource]
    ) -> dict[int, ArchiveEntrySummary]:
        content_ids = sorted(
            {source.content_id for source in sources if source.kind is ContentKind.DIRECTORY}
        )
        if not content_ids:
            return {}
        return await repository.list_content_summaries(content_ids=content_ids)

    def _add_source(
        self,
        budget: ArchiveBudget,
        source: PackAdmissionSource,
        summaries: dict[int, ArchiveEntrySummary],
    ) -> ArchiveBudget:
        if source.kind is ContentKind.FILE:
            return budget.with_items(
                [ArchiveItem(arcname=source.display_name, is_dir=False, size=source.size)]
            )
        # 缺失聚合是空目录的零摘要，不是投影漂移；目录 file_bytes 必须等于内容大小。
        summary = summaries.get(source.content_id, ArchiveEntrySummary())
        if summary.file_bytes != source.size:
            raise DomainError(ErrorCode.INVALID_STATE, "目录内容投影与来源大小不一致")
        return budget.with_directory(prefix=source.display_name, summary=summary)

    async def _machine_available(self, uow: UnitOfWork) -> int:
        downloads = await self.download_repository_factory(uow).list_active_physical()
        packs = await self.repository_factory(uow).list_active_physical()
        return available_machine_bytes(
            self.machine_space.machine_free_bytes(),
            self.settings().min_free_disk,
            downloads,
            packs,
        )
