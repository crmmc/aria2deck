from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ...domain.accounts import AccountStatus
from ...domain.content import (
    ContentDeletionState,
    ContentKind,
    RangeFallback,
    RangeSpec,
    normalize_relative_path,
    parse_range_header,
)
from ...domain.errors import DomainError, ErrorCode
from ..ports import AccountRepositoryPort, UnitOfWork
from .models import (
    LINK_IDLE_MS,
    ContentEntryRecord,
    DownloadTarget,
    UserFileRecord,
    UserGuard,
)

DOWNLOAD_HANDOFF_GRACE_MS = 60_000


def _clock_ms() -> int:
    return time.time_ns() // 1_000_000


class DownloadRepository(Protocol):
    async def get_user_file(self, *, user_id: int, file_id: int) -> UserFileRecord: ...

    async def get_entry(self, *, content_id: int, path: str) -> ContentEntryRecord: ...

    async def register_download_handoff(
        self, content_id: int, *, now_ms: int, grace_ms: int
    ) -> None: ...


class LinkTokenRepository(Protocol):
    async def touch_token(self, *, digest: str, now_ms: int, idle_ms: int) -> bool: ...

    async def touch_token_for_user(
        self,
        *,
        digest: str,
        user_id: int,
        credential_generation: int,
        now_ms: int,
        idle_ms: int,
    ) -> bool: ...


RepositoryFactory = Callable[[UnitOfWork], DownloadRepository]
AccountRepositoryFactory = Callable[[UnitOfWork], AccountRepositoryPort]
LinkRepositoryFactory = Callable[[UnitOfWork], LinkTokenRepository]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
ClockMs = Callable[[], int]


class LibraryDownloadService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        account_repository_factory: AccountRepositoryFactory,
        link_repository_factory: LinkRepositoryFactory,
        clock_ms: ClockMs = _clock_ms,
        handoff_grace_ms: int = DOWNLOAD_HANDOFF_GRACE_MS,
        link_idle_ms: int = LINK_IDLE_MS,
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.account_repository_factory = account_repository_factory
        self.link_repository_factory = link_repository_factory
        self.clock_ms = clock_ms
        self.handoff_grace_ms = handoff_grace_ms
        self.link_idle_ms = link_idle_ms

    async def open_download(
        self,
        *,
        user_id: int,
        file_id: int,
        path: str | None = None,
        range_header: str | None = None,
        expected_user: UserGuard | None = None,
    ) -> DownloadTarget:
        async with self.uow_factory() as uow:
            if expected_user is not None:
                await self._require_user(uow, expected_user)
            repository = self.repository_factory(uow)
            record = await repository.get_user_file(user_id=user_id, file_id=file_id)
            entry_relative_path: str | None = None
            if path is None:
                if record.kind is not ContentKind.FILE:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录不能整体下载")
                display_name = record.display_name
                total_size = record.size
            else:
                if record.kind is not ContentKind.DIRECTORY:
                    raise DomainError(ErrorCode.INVALID_INPUT, "文件不包含子路径")
                entry = await repository.get_entry(
                    content_id=record.content_id, path=normalize_relative_path(path)
                )
                if entry.entry_kind is not ContentKind.FILE:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录条目不能整体下载")
                entry_relative_path = entry.path
                display_name = entry.name
                total_size = entry.size
            if record.deletion_state is not ContentDeletionState.ACTIVE:
                raise DomainError(ErrorCode.CONTENT_PENDING_DELETE, "内容正在删除，不能下载")
            self._resolve_range(range_header, total_size)
            await repository.register_download_handoff(
                record.content_id,
                now_ms=self.clock_ms(),
                grace_ms=self.handoff_grace_ms,
            )
        return DownloadTarget(
            content_id=record.content_id,
            storage_path=record.storage_path,
            entry_relative_path=entry_relative_path,
            display_name=display_name,
            total_size=total_size,
        )

    async def _require_user(self, uow: UnitOfWork, guard: UserGuard) -> None:
        """与归属查询同一事务：冻结/锁定/待删除/改密后的凭证一律 401，不区分原因。

        临时链接在同一事务里顺手滑动 `last_used_ms`：记录已被撤销或过期时当即失效。
        """
        if guard.token_digest is None or guard.verified_at_ms is None:
            user = await self.account_repository_factory(uow).get_user(guard.user_id)
            if (
                user.pending_delete
                or user.status is not AccountStatus.ACTIVE
                or user.credential_generation != guard.credential_generation
            ):
                raise DomainError(ErrorCode.UNAUTHENTICATED, "链接已失效")
            return
        touched = await self.link_repository_factory(uow).touch_token_for_user(
            digest=guard.token_digest,
            user_id=guard.user_id,
            credential_generation=guard.credential_generation,
            now_ms=guard.verified_at_ms,
            idle_ms=self.link_idle_ms,
        )
        if touched:
            return
        # 条件 UPDATE 失败只补查用户是否存在，保留硬删除的 404，其余原因统一 401。
        await self.account_repository_factory(uow).get_user(guard.user_id)
        raise DomainError(ErrorCode.UNAUTHENTICATED, "链接已失效")

    @staticmethod
    def _resolve_range(range_header: str | None, total_size: int) -> RangeSpec | None:
        if range_header is None:
            return None
        decision = parse_range_header(range_header, total_size)
        if isinstance(decision, RangeFallback):
            return None
        return decision
