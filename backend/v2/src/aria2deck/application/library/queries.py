from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ...domain.content import ContentDeletionState, ContentKind
from ...domain.errors import DomainError, ErrorCode
from ..ports import UnitOfWork
from .models import (
    BreadcrumbItem,
    ContentEntryRecord,
    ContentRecord,
    DirectoryEntryOrder,
    DirectoryEntrySort,
    DirectoryEntryView,
    RootFilePage,
    RootFileQuery,
    SearchHitView,
    StorageDeleteTarget,
    StorageFileView,
    StorageObjectRecord,
    StorageReclaimCandidate,
    StorageReclaimItem,
    StorageReferencingUser,
    StorageReferencingUserView,
    UserFileRecord,
    UserFileSearchHit,
)


class LibraryQueryRepository(Protocol):
    async def get_object(self, content_id: int) -> ContentRecord: ...

    async def list_user_files(
        self, *, user_id: int, query: RootFileQuery
    ) -> RootFilePage: ...

    async def get_user_file(self, *, user_id: int, file_id: int) -> UserFileRecord: ...

    async def list_entries(
        self,
        *,
        content_id: int,
        parent_path: str,
        offset: int,
        limit: int,
        sort: DirectoryEntrySort | None = None,
        order: DirectoryEntryOrder = "asc",
    ) -> tuple[list[ContentEntryRecord], int]: ...

    async def get_entry(self, *, content_id: int, path: str) -> ContentEntryRecord: ...

    async def search_user_files(
        self, *, user_id: int, term: str, content_id: int | None = None
    ) -> tuple[list[UserFileSearchHit], bool]: ...

    async def list_storage_objects(
        self, *, offset: int, limit: int, search: str | None = None, orphans_only: bool = False
    ) -> tuple[list[StorageObjectRecord], int]: ...

    async def list_storage_file_names(
        self, content_ids: list[int]
    ) -> dict[int, list[str]]: ...

    async def list_referencing_users(self, content_id: int) -> list[StorageReferencingUser]: ...

    async def storage_reclaim_candidates(
        self, content_ids: list[int]
    ) -> dict[int, StorageReclaimCandidate]: ...


class StoragePresence(Protocol):
    def on_disk(self, storage_path: str) -> bool: ...


RepositoryFactory = Callable[[UnitOfWork], LibraryQueryRepository]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


class LibraryQueryService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        read_factory: UowFactory,
        repository_factory: RepositoryFactory,
        storage_presence: StoragePresence,
    ) -> None:
        self.uow_factory = uow_factory
        self.read_factory = read_factory
        self.repository_factory = repository_factory
        self.storage_presence = storage_presence

    async def list_root_files(self, *, user_id: int, query: RootFileQuery) -> RootFilePage:
        async with self.read_factory() as uow:
            return await self.repository_factory(uow).list_user_files(user_id=user_id, query=query)

    async def browse_directory(
        self,
        *,
        user_id: int,
        file_id: int,
        path: str,
        page: int,
        page_size: int,
        sort: DirectoryEntrySort | None = None,
        order: DirectoryEntryOrder = "asc",
    ) -> tuple[list[DirectoryEntryView], list[BreadcrumbItem], int]:
        offset = (page - 1) * page_size
        async with self.read_factory() as uow:
            repository = self.repository_factory(uow)
            record = await repository.get_user_file(user_id=user_id, file_id=file_id)
            if record.kind is not ContentKind.DIRECTORY:
                raise DomainError(ErrorCode.INVALID_INPUT, "只能浏览目录内容")
            if path:
                entry = await repository.get_entry(content_id=record.content_id, path=path)
                if entry.entry_kind is not ContentKind.DIRECTORY:
                    raise DomainError(ErrorCode.NOT_FOUND, "目录不存在")
            entries, total = await repository.list_entries(
                content_id=record.content_id,
                parent_path=path,
                offset=offset,
                limit=page_size,
                sort=sort,
                order=order,
            )
        breadcrumbs = [BreadcrumbItem(record.display_name, "")]
        cumulative = ""
        for segment in path.split("/") if path else []:
            cumulative = f"{cumulative}/{segment}" if cumulative else segment
            breadcrumbs.append(BreadcrumbItem(segment, cumulative))
        return [_entry_view(entry) for entry in entries], breadcrumbs, total

    async def search(
        self, *, user_id: int, term: str, scope_file_id: int | None
    ) -> tuple[list[SearchHitView], bool]:
        normalized = term.strip()
        if not normalized:
            raise DomainError(ErrorCode.INVALID_INPUT, "搜索词不能为空白")
        content_id: int | None = None
        if scope_file_id is not None:
            async with self.read_factory() as uow:
                try:
                    record = await self.repository_factory(uow).get_user_file(
                        user_id=user_id, file_id=scope_file_id
                    )
                except DomainError as error:
                    if error.code is ErrorCode.NOT_FOUND:
                        raise DomainError(ErrorCode.INVALID_INPUT, "搜索范围无效") from None
                    raise  # pragma: no cover -- get_user_file 对归属查询只会抛 NOT_FOUND
            if record.kind is not ContentKind.DIRECTORY:
                raise DomainError(ErrorCode.INVALID_INPUT, "搜索范围必须是目录文件")
            content_id = record.content_id
        async with self.read_factory() as uow:
            hits, truncated = await self.repository_factory(uow).search_user_files(
                user_id=user_id, term=normalized, content_id=content_id
            )
        return [
            SearchHitView(
                user_file_id=hit.user_file_id,
                display_name=hit.display_name,
                path=hit.path,
                kind=hit.kind,
                size=hit.size,
            )
            for hit in hits
        ], truncated

    async def list_storage_files(
        self,
        *,
        page: int,
        page_size: int,
        search: str | None = None,
        orphans_only: bool = False,
    ) -> tuple[list[StorageFileView], int]:
        offset = (page - 1) * page_size
        async with self.read_factory() as uow:
            repository = self.repository_factory(uow)
            records, total = await repository.list_storage_objects(
                offset=offset, limit=page_size, search=search, orphans_only=orphans_only
            )
            names = await repository.list_storage_file_names(
                [record.content_id for record in records]
            )
        return [
            StorageFileView(
                content_id=record.content_id,
                content_key=record.content_key,
                kind=record.kind,
                size=record.size,
                storage_path=record.storage_path,
                on_disk=self.storage_presence.on_disk(record.storage_path),
                reference_count=record.reference_count,
                deletion_state=record.deletion_state,
                created_at_ms=record.created_at_ms,
                file_names=tuple(names.get(record.content_id, [])[:3]),
            )
            for record in records
        ], total

    async def list_referencing_users(self, content_id: int) -> list[StorageReferencingUserView]:
        async with self.read_factory() as uow:
            repository = self.repository_factory(uow)
            await repository.get_object(content_id)
            users = await repository.list_referencing_users(content_id)
        return [
            StorageReferencingUserView(
                user_id=row.user_id,
                username=row.username,
                display_name=row.display_name,
                referenced_at_ms=row.referenced_at_ms,
            )
            for row in users
        ]

    async def preview_storage_reclaim(
        self, targets: dict[int, StorageDeleteTarget]
    ) -> list[StorageReclaimItem]:
        async with self.read_factory() as session:
            candidates = await self.repository_factory(session).storage_reclaim_candidates(
                list(targets)
            )
        return await asyncio.to_thread(self._storage_reclaim_items, targets, candidates)

    def _storage_reclaim_items(
        self, targets: dict[int, StorageDeleteTarget], candidates: dict[int, StorageReclaimCandidate]
    ) -> list[StorageReclaimItem]:
        return [
            self._storage_reclaim_item(target, candidates.get(content_id))
            for content_id, target in targets.items()
        ]

    def _storage_reclaim_item(
        self, target: StorageDeleteTarget, candidate: StorageReclaimCandidate | None
    ) -> StorageReclaimItem:
        content_id = target.content_id
        if candidate is None:
            return StorageReclaimItem(content_id, "missing")
        if not target.matches(candidate.content_key, candidate.created_at_ms):
            return StorageReclaimItem(content_id, "changed")
        if candidate.deletion_state is not ContentDeletionState.ACTIVE:
            return StorageReclaimItem(content_id, "deleting")
        if candidate.referenced:
            return StorageReclaimItem(content_id, "referenced")
        if candidate.in_use:
            return StorageReclaimItem(content_id, "in_use")
        try:
            on_disk = self.storage_presence.on_disk(candidate.storage_path)
        except OSError:
            return StorageReclaimItem(content_id, "unknown")
        if not on_disk:
            return StorageReclaimItem(content_id, "missing_on_disk")
        return StorageReclaimItem(content_id, "reclaimable", candidate.size)


def _entry_view(entry: ContentEntryRecord) -> DirectoryEntryView:
    return DirectoryEntryView(
        name=entry.name,
        path=entry.path,
        kind=entry.entry_kind,
        size=entry.size,
    )
