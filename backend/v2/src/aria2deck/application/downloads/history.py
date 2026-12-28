from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ...domain.downloads import (
    TERMINAL_SUBSCRIPTION_STATUSES,
    SubscriptionStatus,
    effective_task_status,
)
from ...domain.errors import DomainError, ErrorCode
from ..ports import UnitOfWork
from .models import DownloadRecord, DownloadWriteResult, HistoryExpiration, HistoryItem, HistoryPage
from .projection import TaskProjector

UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


class HistoryRepository(Protocol):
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
    ) -> tuple[list[DownloadRecord], int, bool]: ...

    async def user_file_ids_for_contents(
        self, *, user_id: int, content_ids: set[int]
    ) -> dict[int, int]: ...

    async def delete_history(self, *, user_id: int, task_id: int, now_ms: int) -> bool: ...

    async def clear_history(self, *, user_id: int, now_ms: int) -> int: ...

    async def expire_history(self, *, cutoff_ms: int, now_ms: int) -> HistoryExpiration: ...


RepositoryFactory = Callable[[UnitOfWork], HistoryRepository]


def _filter_statuses(
    status: SubscriptionStatus | None,
) -> tuple[SubscriptionStatus, ...]:
    if status is None:
        return tuple(TERMINAL_SUBSCRIPTION_STATUSES)
    if status is SubscriptionStatus.FAILED:
        # 前端把 expired 归入“失败”页签：failed 筛选同时命中 expired，计数才与“全部”一致。
        return (SubscriptionStatus.FAILED, SubscriptionStatus.EXPIRED)
    return (status,)


async def _search_history(
    repository: HistoryRepository,
    *,
    user_id: int,
    statuses: tuple[SubscriptionStatus, ...],
    keyword: str,
    page: int,
    page_size: int,
    sort: str,
    order: str,
) -> tuple[list[DownloadRecord], int, bool]:
    records = await repository.list_tasks(user_id=user_id, sort=sort, order=order)
    matches = [
        record
        for record in records
        if effective_task_status(record.subscription_status, record.attempt_status) in statuses
        and (
            keyword in record.name.casefold()
            or (record.display_uri is not None and keyword in record.display_uri.casefold())
        )
    ]
    start = (page - 1) * page_size
    end = start + page_size
    return matches[start:end], len(matches), end < len(matches)


class HistoryService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        projector: TaskProjector,
        clock_ms: Callable[[], int],
        retention_days: Callable[[], int],
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.projector = projector
        self.clock_ms = clock_ms
        self.retention_days = retention_days

    async def list_history(
        self,
        *,
        user_id: int,
        status: SubscriptionStatus | None,
        search: str,
        page: int,
        page_size: int,
        sort: str = "updated_at",
        order: str = "desc",
    ) -> HistoryPage:
        if status is not None and status not in TERMINAL_SUBSCRIPTION_STATUSES:
            raise DomainError(ErrorCode.INVALID_INPUT, "历史状态筛选无效")
        statuses = _filter_statuses(status)
        keyword = search.strip().casefold()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            records, total, _has_more = (
                await _search_history(
                    repository, user_id=user_id, statuses=statuses,
                    keyword=keyword, page=page, page_size=page_size,
                    sort=sort, order=order,
                )
                if keyword
                else await repository.page_tasks(
                    user_id=user_id,
                    statuses=statuses,
                    sort=sort,
                    order=order,
                    page=page,
                    page_size=page_size,
                )
            )
            projected = []
            for record in records:
                task = self.projector.project(record)
                content_id = record.completed_content_id if task.status is SubscriptionStatus.COMPLETED else None
                projected.append((task, content_id))
            content_ids = {content_id for _, content_id in projected if content_id is not None}
            file_ids = (
                await repository.user_file_ids_for_contents(user_id=user_id, content_ids=content_ids)
                if content_ids
                else {}
            )
        return HistoryPage(
            [
                HistoryItem(task, file_ids.get(content_id) if content_id is not None else None)
                for task, content_id in projected
            ],
            total,
            page,
            page_size,
        )

    async def delete(
        self, *, user_id: int, task_ids: list[int]
    ) -> list[DownloadWriteResult]:
        if not 1 <= len(task_ids) <= 1000:
            raise DomainError(
                ErrorCode.INVALID_INPUT,
                f"每批必须包含 1 到 1000 条历史，当前 {len(task_ids)} 条",
            )
        results: list[DownloadWriteResult] = []
        for task_id in task_ids:
            try:
                async with self.uow_factory() as uow:
                    await self.repository_factory(uow).delete_history(
                        user_id=user_id, task_id=task_id, now_ms=self.clock_ms()
                    )
                results.append(DownloadWriteResult(accepted=True, task_id=task_id))
            except DomainError as error:
                results.append(
                    DownloadWriteResult(
                        accepted=False,
                        task_id=task_id,
                        error_code=error.code.value,
                        message=str(error),
                    )
                )
        return results

    async def expire(self, *, cutoff_ms: int) -> HistoryExpiration:
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).expire_history(
                cutoff_ms=cutoff_ms, now_ms=self.clock_ms()
            )


    async def run_worker(self) -> None:
        while True:
            await self.expire(cutoff_ms=self.clock_ms() - self.retention_days() * 86400 * 1000)
            await asyncio.sleep(3600)
