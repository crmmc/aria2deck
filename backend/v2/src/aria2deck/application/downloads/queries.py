from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from typing import Protocol

from ...domain.content import ContentKind
from ...domain.downloads import SubscriptionStatus, TaskCursor, parse_task_cursor
from ...domain.errors import DomainError, ErrorCode
from ...domain.quota import (
    PhysicalDownload,
    PhysicalPack,
    VisibleSpace,
    available_machine_bytes,
    visible_space,
)
from ...domain.settings import SystemSettings
from ..library.models import ContentEntryRecord, ContentRecord
from ..ports import AccountRepositoryPort, UnitOfWork
from .models import DownloadRecord, ObservedFile, TaskPage, TaskProjection, TaskStats
from .projection import TaskProjector


class DownloadReadRepository(Protocol):
    async def list_tasks(
        self,
        *,
        user_id: int,
        sort: str = "updated_at",
        order: str = "desc",
    ) -> list[DownloadRecord]: ...

    async def page_tasks(
        self,
        *,
        user_id: int,
        statuses: tuple[SubscriptionStatus, ...] | None,
        sort: str,
        order: str,
        page: int,
        page_size: int,
        cursor: TaskCursor | None = None,
    ) -> tuple[list[DownloadRecord], int, bool]: ...

    async def get_task(self, *, user_id: int, task_id: int) -> DownloadRecord: ...

    async def count_tasks_by_status(
        self, *, user_id: int
    ) -> dict[SubscriptionStatus, int]: ...

    async def list_active_tasks(self, *, user_id: int) -> list[DownloadRecord]: ...

    async def list_active_physical(self) -> list[PhysicalDownload]: ...


class ContentReadRepository(Protocol):
    async def get_object(self, content_id: int) -> ContentRecord: ...

    async def list_files(self, content_id: int) -> list[ContentEntryRecord]: ...


class PackReadRepository(Protocol):
    async def list_active_physical(self) -> list[PhysicalPack]: ...


class MachineSpacePort(Protocol):
    def machine_free_bytes(self) -> int: ...


RepositoryFactory = Callable[[UnitOfWork], DownloadReadRepository]
ContentRepositoryFactory = Callable[[UnitOfWork], ContentReadRepository]
PackRepositoryFactory = Callable[[UnitOfWork], PackReadRepository]
AccountRepositoryFactory = Callable[[UnitOfWork], AccountRepositoryPort]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


def _next_task_cursor(
    last: DownloadRecord | TaskProjection | None,
    *,
    sort: str,
    order: str,
    has_more: bool,
) -> str | None:
    if last is None or not has_more or (sort != "created_at" or order != "desc"):
        return None
    return TaskCursor(last.created_at_ms, last.id).encode()


class DownloadQueryService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        content_repository_factory: ContentRepositoryFactory,
        pack_repository_factory: PackRepositoryFactory,
        account_repository_factory: AccountRepositoryFactory,
        projector: TaskProjector,
        machine_space: MachineSpacePort,
        settings: Callable[[], SystemSettings],
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.content_repository_factory = content_repository_factory
        self.pack_repository_factory = pack_repository_factory
        self.account_repository_factory = account_repository_factory
        self.projector = projector
        self.machine_space = machine_space
        self.settings = settings

    async def list_tasks(
        self,
        *,
        user_id: int,
        status: SubscriptionStatus | Collection[SubscriptionStatus] | None,
        search: str,
        page: int,
        page_size: int,
        sort: str = "created_at",
        order: str = "desc",
        cursor: str | None = None,
    ) -> TaskPage:
        task_cursor = parse_task_cursor(cursor) if cursor is not None else None
        if task_cursor is not None and (sort != "created_at" or order != "desc"):
            raise DomainError(ErrorCode.INVALID_INPUT, "任务游标无效")
        statuses: tuple[SubscriptionStatus, ...] | None
        if status is None:
            statuses = None
        elif isinstance(status, SubscriptionStatus):
            statuses = (status,)
        else:
            statuses = tuple(status)
        if not search.strip().casefold():
            async with self.uow_factory() as uow:
                records, total, has_more = await self.repository_factory(uow).page_tasks(
                    user_id=user_id,
                    statuses=statuses,
                    sort=sort,
                    order=order,
                    page=page,
                    page_size=page_size,
                    cursor=task_cursor,
                )
            return TaskPage(
                items=[self.projector.project(record) for record in records],
                total=total,
                page=page,
                page_size=page_size,
                next_cursor=_next_task_cursor(
                    records[-1] if records else None,
                    sort=sort,
                    order=order,
                    has_more=has_more,
                ),
            )
        # 搜索保持服务层精确语义（Unicode casefold 无法下推到 SQLite LIKE）。
        async with self.uow_factory() as uow:
            records = await self.repository_factory(uow).list_tasks(
                user_id=user_id, sort=sort, order=order
            )
        tasks = [self.projector.project(record) for record in records]
        if statuses is not None:
            tasks = [task for task in tasks if task.status in statuses]
        keyword = search.strip().casefold()
        tasks = [
            task
            for task in tasks
            if keyword in task.name.casefold()
            or (
                task.display_uri is not None
                and keyword in task.display_uri.casefold()
            )
        ]
        total = len(tasks)
        if task_cursor is not None:
            tasks = [
                task
                for task in tasks
                if (task.created_at_ms, task.id) < (task_cursor.created_at_ms, task_cursor.id)
            ]
        start = (page - 1) * page_size
        if task_cursor is not None:
            start = 0
        end = start + page_size
        page_items = tasks[start:end]
        return TaskPage(
            items=page_items,
            total=total,
            page=page,
            page_size=page_size,
            next_cursor=_next_task_cursor(
                page_items[-1] if page_items else None,
                sort=sort,
                order=order,
                has_more=end < len(tasks),
            )
        )

    async def get_task(self, *, user_id: int, task_id: int) -> TaskProjection:
        async with self.uow_factory() as uow:
            record = await self.repository_factory(uow).get_task(
                user_id=user_id, task_id=task_id
            )
            projection = self.projector.project(record)
            if projection.files or record.completed_content_id is None:
                return projection
            contents = self.content_repository_factory(uow)
            content = await contents.get_object(record.completed_content_id)
            files: tuple[ObservedFile, ...]
            if content.kind is ContentKind.FILE:
                files = (
                    ObservedFile(
                        name=projection.name,
                        total_bytes=content.size,
                        completed_bytes=content.size,
                        selected=True,
                        relpath=projection.name,
                        index=1,
                    ),
                )
            else:
                files = tuple(
                    ObservedFile(
                        name=entry.path,
                        total_bytes=entry.size,
                        completed_bytes=entry.size,
                        selected=True,
                        relpath=entry.path,
                        index=index,
                    )
                    for index, entry in enumerate(
                        await contents.list_files(content.id), start=1
                    )
                )
        return replace(projection, files=files)

    async def list_user_records(self, *, user_id: int) -> list[DownloadRecord]:
        """RPC/WS 适配用的原始记录视图（含真实 GID，仅在服务端解析，绝不外发）。"""
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).list_tasks(user_id=user_id)

    async def user_visible_space(self, *, user_id: int) -> VisibleSpace:
        """用户可见空间的唯一计算入口：/tasks/stats 的 disk 块与 /files 的 space 块共用。"""
        async with self.uow_factory() as uow:
            quota = await self.account_repository_factory(uow).get_quota(user_id)
            downloads = await self.repository_factory(uow).list_active_physical()
            packs = await self.pack_repository_factory(uow).list_active_physical()
        headroom = available_machine_bytes(
            self.machine_space.machine_free_bytes(),
            self.settings().min_free_disk,
            downloads,
            packs,
        )
        return visible_space(quota, machine_available_bytes=headroom)

    async def stats(self, *, user_id: int) -> TaskStats:
        """状态计数在 SQL 聚合，只有活跃任务逐条投影求速度（速度只在内存观测里）。"""
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            grouped = await repository.count_tasks_by_status(user_id=user_id)
            active = await repository.list_active_tasks(user_id=user_id)
            quota = await self.account_repository_factory(uow).get_quota(user_id)
        counts = {status: 0 for status in SubscriptionStatus}
        counts.update(grouped)
        tasks = [self.projector.project(record) for record in active]
        return TaskStats(
            counts=counts,
            total=sum(counts.values()),
            download_speed=sum(task.download_speed for task in tasks),
            upload_speed=sum(task.upload_speed for task in tasks),
            quota=quota,
            disk=await self.user_visible_space(user_id=user_id),
        )
