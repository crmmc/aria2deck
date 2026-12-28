from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ...domain.content import ContentKind
from ...domain.errors import DomainError, ErrorCode
from ...domain.shares import (
    SHARE_PASSWORD_FAILURE_LIMIT,
    SHARE_REVOKE_REASON_PASSWORD_ATTEMPTS_EXHAUSTED,
    plan_share_download,
    require_password,
    require_share_available,
)
from ..library.download import DOWNLOAD_HANDOFF_GRACE_MS
from ..library.models import ContentEntryRecord, DownloadTarget, UserFileRecord
from ..ports import UnitOfWork
from .models import (
    PublicShareDownload,
    PublicShareEntryView,
    PublicShareInfoView,
    ShareEntryBreadcrumb,
    ShareMemberView,
    ShareRecord,
)
from .tokens import ShareAccessTokenStore

logger = logging.getLogger(__name__)


class SharePasswordFailureCounter(Protocol):
    def share_password_failure_count(self, code: str) -> int: ...

    def register_share_password_failure(self, code: str) -> int: ...


class ShareRepositoryPort(Protocol):
    async def find_share_by_code(self, code: str) -> ShareRecord | None: ...

    async def list_members(self, share_id: int) -> list[ShareMemberView]: ...

    async def member_file_id(self, share_id: int, member_id: int) -> int: ...

    async def increment_download_count(
        self, share_id: int, *, expected_count: int, now_ms: int
    ) -> None: ...

    async def revoke_share_for_attempts(
        self, share_id: int, *, reason: str, now_ms: int
    ) -> bool: ...


class ContentRepositoryPort(Protocol):
    async def get_user_file(self, *, user_id: int, file_id: int) -> UserFileRecord: ...

    async def get_entry(self, *, content_id: int, path: str) -> ContentEntryRecord: ...

    async def list_entries(
        self, *, content_id: int, parent_path: str, offset: int, limit: int
    ) -> tuple[list[ContentEntryRecord], int]: ...

    async def register_download_handoff(
        self, content_id: int, *, now_ms: int, grace_ms: int
    ) -> None: ...


RepositoryFactory = Callable[[UnitOfWork], ShareRepositoryPort]
ContentRepositoryFactory = Callable[[UnitOfWork], ContentRepositoryPort]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
ClockMs = Callable[[], int]


class PublicShareService:
    """Public share access chain: info, verify, browse, download (no authentication)."""

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        content_repository_factory: ContentRepositoryFactory,
        tokens: ShareAccessTokenStore,
        clock_ms: ClockMs,
        password_failures: SharePasswordFailureCounter,
        handoff_grace_ms: int = DOWNLOAD_HANDOFF_GRACE_MS,
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.content_repository_factory = content_repository_factory
        self.tokens = tokens
        self.clock_ms = clock_ms
        self.password_failures = password_failures
        self._password_failure_lock = asyncio.Lock()
        self.handoff_grace_ms = handoff_grace_ms

    async def info(self, code: str) -> PublicShareInfoView:
        record = await self._active_share(code)
        if record.file_kind == "group":
            return PublicShareInfoView(
                file_name=record.file_name, file_size=0, file_kind=record.file_kind,
                has_password=record.password_hash is not None, expires_at_ms=record.expires_at_ms,
                max_downloads=None, download_count=0,
            )
        async with self.uow_factory() as uow:
            file_record = await self._owned_file(self.content_repository_factory(uow), record)
        if file_record is None:  # pragma: no cover
            # DB 层不可达：user_file_id 为 NULL 时 _active_share 已按 UNAVAILABLE 410；
            # 真正的删除竞态由 get_user_file 抛 NOT_FOUND 呈现（同样不回退快照）。
            # 保留本分支防御仓储实现不一致，并与 download() 的既有判空写法对齐。
            raise DomainError(ErrorCode.SHARE_UNAVAILABLE, "分享文件已删除")
        return PublicShareInfoView(
            file_name=file_record.display_name,
            file_size=file_record.size,
            file_kind=file_record.kind.value,
            has_password=record.password_hash is not None,
            expires_at_ms=record.expires_at_ms,
            max_downloads=record.max_downloads,
            download_count=record.download_count,
        )

    async def verify(self, code: str, password: str | None) -> tuple[str, int]:
        record = await self._active_share(code)
        try:
            await asyncio.to_thread(
                require_password, record.password_hash, code, password
            )
        except DomainError as error:
            if error.code is ErrorCode.INVALID_CREDENTIALS:
                await self._record_password_failure(record)
            raise
        return self.tokens.issue(code)

    async def _record_password_failure(self, record: ShareRecord) -> None:
        """撤销提交成功后才登记计数，提交失败时数据库与内存都保持原状态。"""
        async with self._password_failure_lock:
            revoked = False
            async with self.uow_factory() as uow:
                failures = self.password_failures.share_password_failure_count(record.code)
                if failures + 1 >= SHARE_PASSWORD_FAILURE_LIMIT:
                    revoked = await self.repository_factory(uow).revoke_share_for_attempts(
                        record.id,
                        reason=SHARE_REVOKE_REASON_PASSWORD_ATTEMPTS_EXHAUSTED,
                        now_ms=self.clock_ms(),
                    )
            self.password_failures.register_share_password_failure(record.code)
        if revoked:
            logger.warning("分享验密失败次数达到上限，已自动撤销 share_id=%s", record.id)

    async def members(self, code: str, token: str) -> list[ShareMemberView]:
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            record = await self._require_active(repository, code)
            self._require_token(record, token)
            if record.file_kind != "group":
                raise DomainError(ErrorCode.INVALID_INPUT, "该分享不包含文件组")
            return await repository.list_members(record.id)

    async def browse(
        self,
        *,
        code: str,
        token: str | None,
        path: str,
        page: int,
        page_size: int,
    ) -> tuple[list[PublicShareEntryView], list[ShareEntryBreadcrumb], int]:
        record = await self._active_share(code)
        self._require_token(record, token)
        async with self.uow_factory() as uow:
            content = self.content_repository_factory(uow)
            file_record = await self._owned_file(content, record)
            if file_record is None or file_record.kind is not ContentKind.DIRECTORY:
                raise DomainError(ErrorCode.INVALID_INPUT, "单文件分享不支持目录浏览")
            if path:
                entry = await content.get_entry(content_id=file_record.content_id, path=path)
                if entry.entry_kind is not ContentKind.DIRECTORY:
                    raise DomainError(ErrorCode.NOT_FOUND, "目录不存在")
            entries, total = await content.list_entries(
                content_id=file_record.content_id,
                parent_path=path,
                offset=(page - 1) * page_size,
                limit=page_size,
            )
        breadcrumbs = [ShareEntryBreadcrumb(file_record.display_name, "")]
        cumulative = ""
        for segment in path.split("/") if path else []:
            cumulative = f"{cumulative}/{segment}" if cumulative else segment
            breadcrumbs.append(ShareEntryBreadcrumb(segment, cumulative))
        return [
            PublicShareEntryView(
                name=entry.name, path=entry.path, kind=entry.entry_kind, size=entry.size
            )
            for entry in entries
        ], breadcrumbs, total

    async def download(
        self,
        code: str,
        token: str | None,
        path: str | None,
        range_header: str | None,
        *,
        count_request: bool = True,
        member_id: str | None = None,
    ) -> PublicShareDownload:
        now_ms = self.clock_ms()
        record = await self._active_share(code)
        self._require_token(record, token)
        if record.file_kind == "group":
            return await self._download_group(
                code=code,
                token=token,
                member_id=member_id,
                path=path,
                range_header=range_header,
            )
        if member_id is not None:
            raise DomainError(ErrorCode.INVALID_INPUT, "该分享不包含文件组")
        async with self.uow_factory() as uow:
            content = self.content_repository_factory(uow)
            file_record = await self._owned_file(content, record)
            if file_record is None:
                raise DomainError(ErrorCode.NOT_FOUND, "分享文件不存在")
            entry_relative_path: str | None = None
            if file_record.kind is ContentKind.FILE:
                if path:
                    raise DomainError(ErrorCode.INVALID_INPUT, "文件分享不支持子路径")
                display_name = file_record.display_name
                total_size = file_record.size
            else:
                if not path:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录不能整体下载")
                entry = await content.get_entry(content_id=file_record.content_id, path=path)
                if entry.entry_kind is not ContentKind.FILE:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录条目不能整体下载")
                entry_relative_path = entry.path
                display_name = entry.name
                total_size = entry.size
            content_id = file_record.content_id
            storage_path = file_record.storage_path
        decision = plan_share_download(
            record.as_domain(), now_ms=now_ms, size=total_size, range_header=range_header
        )
        if count_request:
            await self._count_download(record, content_id)
        else:
            await self._register_uncounted_download(record.code, content_id)
        return PublicShareDownload(
            decision=decision,
            content_id=content_id,
            target=DownloadTarget(
                content_id=content_id,
                storage_path=storage_path,
                entry_relative_path=entry_relative_path,
                display_name=display_name,
                total_size=total_size,
            ),
        )

    async def _download_group(
        self,
        *,
        code: str,
        token: str | None,
        member_id: str | None,
        path: str | None,
        range_header: str | None,
    ) -> PublicShareDownload:
        if path:
            raise DomainError(ErrorCode.INVALID_INPUT, "多文件分享不支持子路径")
        if member_id is None or len(member_id) > 3 or not member_id.isascii() or not member_id.isdecimal():
            raise DomainError(ErrorCode.INVALID_INPUT, "请选择要下载的分享文件")
        ordinal = int(member_id)
        if not 1 <= ordinal <= 100:
            raise DomainError(ErrorCode.INVALID_INPUT, "分享文件编号无效")
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            record = await self._require_active(repository, code)
            self._require_token(record, token)
            file_id = await repository.member_file_id(record.id, ordinal)
            content = self.content_repository_factory(uow)
            file = await content.get_user_file(user_id=record.owner_id, file_id=file_id)
            now_ms = self.clock_ms()
            decision = plan_share_download(record.as_domain(), now_ms=now_ms, size=file.size, range_header=range_header)
            await content.register_download_handoff(file.content_id, now_ms=now_ms, grace_ms=self.handoff_grace_ms)
        return PublicShareDownload(
            decision=decision,
            content_id=file.content_id,
            target=DownloadTarget(
                content_id=file.content_id, storage_path=file.storage_path, entry_relative_path=None,
                display_name=file.display_name, total_size=file.size,
            ),
        )

    async def _require_active(self, repository: ShareRepositoryPort, code: str) -> ShareRecord:
        record = await repository.find_share_by_code(code)
        if record is None:
            raise DomainError(ErrorCode.NOT_FOUND, "分享不存在")
        require_share_available(record.as_domain(), self.clock_ms())
        return record

    async def _active_share(self, code: str) -> ShareRecord:
        async with self.uow_factory() as uow:
            return await self._require_active(self.repository_factory(uow), code)

    def _require_token(self, record: ShareRecord, token: str | None) -> None:
        # 无密码分享凭分享码直接访问：token 是「过密码门」的证明，无门则无需证明。
        if record.password_hash is None:
            return
        if not token or not self.tokens.verify(record.code, token):
            raise DomainError(ErrorCode.UNAUTHENTICATED, "分享访问令牌无效或已过期")

    async def _owned_file(
        self, content: ContentRepositoryPort, record: ShareRecord
    ) -> UserFileRecord | None:
        if record.user_file_id is None:
            return None
        return await content.get_user_file(user_id=record.owner_id, file_id=record.user_file_id)

    async def _register_uncounted_download(self, code: str, content_id: int) -> None:
        async with self.uow_factory() as uow:
            record = await self.repository_factory(uow).find_share_by_code(code)
            if record is None:
                raise DomainError(ErrorCode.NOT_FOUND, "分享不存在")
            require_share_available(record.as_domain(), self.clock_ms())
            await self.content_repository_factory(uow).register_download_handoff(
                content_id,
                now_ms=self.clock_ms(),
                grace_ms=self.handoff_grace_ms,
            )

    async def _count_download(self, record: ShareRecord, content_id: int) -> None:
        # 条件计数 + 失败重读重试：并发完整下载恰好到达 max 次时全部成功，越界即 410。
        for _ in range(5):
            try:
                async with self.uow_factory() as uow:
                    now_ms = self.clock_ms()
                    await self.repository_factory(uow).increment_download_count(
                        record.id,
                        expected_count=record.download_count,
                        now_ms=now_ms,
                    )
                    await self.content_repository_factory(uow).register_download_handoff(
                        content_id,
                        now_ms=now_ms,
                        grace_ms=self.handoff_grace_ms,
                    )
                return
            except DomainError:
                fresh = await self._find_share(record.code)
                require_share_available(fresh.as_domain(), self.clock_ms())
                record = fresh
        raise DomainError(ErrorCode.INVALID_STATE, "分享计数冲突，请重试")

    async def _find_share(self, code: str) -> ShareRecord:
        async with self.uow_factory() as uow:
            record = await self.repository_factory(uow).find_share_by_code(code)
        if record is None:
            raise DomainError(ErrorCode.NOT_FOUND, "分享不存在")
        return record
