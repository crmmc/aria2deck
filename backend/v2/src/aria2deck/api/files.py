from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from pydantic import Field

from ..application.accounts.models import Principal
from ..application.downloads.queries import DownloadQueryService
from ..application.library.commands import LibraryCommandService
from ..application.library.disk_scan import (
    DeleteOutcome,
    DiskOrphanService,
    EnqueueOutcome,
    QueueSnapshot,
)
from ..application.library.download import LibraryDownloadService
from ..application.library.download_links import (
    DownloadLinkService,
    IssuedLink,
    LinkCheck,
    LinkGrant,
    LinkIssued,
    LinkRequest,
)
from ..application.library.models import (
    CanonicalEntry,
    DownloadTarget,
    RootFileQuery,
    StorageDeleteTarget,
    UserFileView,
    UserGuard,
)
from ..application.library.queries import LibraryQueryService
from ..application.settings.rate_limit import RateLimiter
from ..domain.accounts import require_session
from ..domain.content import ContentKind, file_type_label
from ..domain.errors import DomainError, ErrorCode
from ..domain.quota import VisibleSpace
from .contracts import (
    DiskOrphanItemResponse,
    DiskOrphanListResponse,
    DownloadLinkItem,
    DownloadLinksRequest,
    DownloadLinksResponse,
    ErrorBody,
    FileBatchDeleteRequest,
    FileBatchDeleteResponse,
    FileBatchDeleteResultResponse,
    FileEntryItemResponse,
    FileEntryListResponse,
    FileItemResponse,
    FileListResponse,
    FileRenameRequest,
    FileSearchHitResponse,
    FileSearchResponse,
    QueueDeleteRequest,
    QueueDeleteResultResponse,
    QueueEnqueueRequest,
    QueueEnqueueResultResponse,
    QueueItemResponse,
    QueueSnapshotResponse,
    RootFileItemResponse,
    StorageDeleteRequest,
    StorageDeleteResponse,
    StorageDeleteResultResponse,
    StorageDeleteTargetsRequest,
    StorageFileListResponse,
    StorageFileResponse,
    StorageReclaimItemResponse,
    StorageReclaimPreviewResponse,
    StorageReferencingUserListResponse,
    StorageReferencingUserResponse,
    TaskQuotaResponse,
)
from .dependencies import (
    client_ip,
    disk_orphans,
    download_links,
    download_queries,
    library_commands,
    library_download,
    library_queries,
    rate_limiter,
    required_admin_principal,
    required_principal,
    required_session_principal,
)
from .download_headers import download_response
from .errors import error_responses

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2", tags=["files"])
_SQLITE_INTEGER_MAX = 2**63 - 1
_FileType = Annotated[str, Field(min_length=1, max_length=400)]


def _kind(kind: ContentKind) -> Literal["file", "directory"]:
    return "directory" if kind is ContentKind.DIRECTORY else "file"


def _file(item: UserFileView) -> FileItemResponse:
    return FileItemResponse(
        id=item.id,
        display_name=item.display_name,
        kind=_kind(item.kind),
        size=item.size,
        created_at_ms=item.created_at_ms,
    )


def _space(visible: VisibleSpace) -> TaskQuotaResponse:
    # 与 /tasks/stats 的 disk 块同一 user_visible_space 结果（S1：唯一口径）。
    return TaskQuotaResponse(
        quota_bytes=visible.total_bytes,
        used_bytes=visible.used_bytes,
        reserved_bytes=visible.reserved_bytes,
        available_bytes=visible.available_bytes,
        limited=visible.limited,
    )


def _orphan(entry: CanonicalEntry) -> DiskOrphanItemResponse:
    return DiskOrphanItemResponse(
        storage_path=entry.storage_path,
        kind=_kind(entry.kind),
        digest=entry.digest,
        size=entry.size,
        modified_at_ms=entry.modified_at_ms,
    )


def _error(code: str | None, message: str | None) -> ErrorBody | None:
    if code is None or message is None:
        return None
    return ErrorBody(code=code, message=message)


def _queue_snapshot(snapshot: QueueSnapshot) -> QueueSnapshotResponse:
    return QueueSnapshotResponse(
        running=snapshot.running,
        items=[
            QueueItemResponse(
                storage_path=item.storage_path,
                kind=_kind(item.kind),
                digest=item.digest,
                size=item.size,
                state=item.state.value,
                enqueued_at_ms=item.enqueued_at_ms,
                started_at_ms=item.started_at_ms,
                finished_at_ms=item.finished_at_ms,
                processed_bytes=item.processed_bytes,
                content_id=item.content_id,
                error=_error(item.error_code, item.message),
            )
            for item in snapshot.items
        ],
        queued_count=snapshot.queued_count,
        running_count=snapshot.running_count,
        done_count=snapshot.done_count,
        failed_count=snapshot.failed_count,
        pending_bytes=snapshot.pending_bytes,
    )


def _enqueue_result(outcome: EnqueueOutcome) -> QueueEnqueueResultResponse:
    return QueueEnqueueResultResponse(
        storage_path=outcome.storage_path,
        accepted=outcome.accepted,
        state=outcome.state.value if outcome.state is not None else None,
        error=_error(outcome.error_code, outcome.message),
    )


def _delete_result(outcome: DeleteOutcome) -> QueueDeleteResultResponse:
    return QueueDeleteResultResponse(
        storage_path=outcome.storage_path,
        accepted=outcome.accepted,
        mode=outcome.mode,
        freed_bytes=outcome.freed_bytes,
        error=_error(outcome.error_code, outcome.message),
    )


@router.get(
    "/files",
    response_model=FileListResponse | FileSearchResponse,
    responses=error_responses(400, 401, 404, 422, 429, 500),
)
async def list_files(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    scope: int | None = Query(default=None, ge=1),
    sort: Literal["name", "type", "size", "created_at"] | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    type_eq: str | None = Query(default=None, min_length=1, max_length=400),
    type_ne: Annotated[list[_FileType] | None, Query(max_length=100)] = None,
    size_gte: int | None = Query(default=None, ge=0, le=_SQLITE_INTEGER_MAX),
    size_lt: int | None = Query(default=None, ge=0, le=_SQLITE_INTEGER_MAX),
    locate_id: int | None = Query(default=None, ge=1, le=_SQLITE_INTEGER_MAX),
    locate_history_id: int | None = Query(default=None, ge=1, le=_SQLITE_INTEGER_MAX),
    principal: Principal = Depends(required_principal),
    service: LibraryQueryService = Depends(library_queries),
    queries: DownloadQueryService = Depends(download_queries),
    limiter: RateLimiter = Depends(rate_limiter),
) -> FileListResponse | FileSearchResponse:
    if locate_history_id is not None and (locate_id is None or search is not None or scope is not None):
        raise DomainError(ErrorCode.INVALID_INPUT, "历史定位必须指定文件，并使用根列表")
    if search is not None:
        limiter.check_file_search(user_id=principal.user.id)
        hits, truncated = await service.search(
            user_id=principal.user.id, term=search, scope_file_id=scope
        )
        return FileSearchResponse(
            hits=[
                FileSearchHitResponse(
                    user_file_id=hit.user_file_id,
                    display_name=hit.display_name,
                    path=hit.path,
                    kind=_kind(hit.kind),
                    size=hit.size,
                )
                for hit in hits
            ],
            truncated=truncated,
        )
    result = await service.list_root_files(
        user_id=principal.user.id,
        query=RootFileQuery(
            page=page, page_size=page_size, sort=sort, order=order,
            type_eq=type_eq, type_ne=tuple(type_ne or ()),
            size_gte=size_gte, size_lt=size_lt, locate_id=locate_id,
            locate_history_id=locate_history_id,
        ),
    )
    return FileListResponse(
        items=[
            RootFileItemResponse(
                id=item.id,
                display_name=item.display_name,
                kind=_kind(item.kind),
                size=item.size,
                created_at_ms=item.created_at_ms,
                file_type=file_type_label(item.display_name, item.kind),
            )
            for item in result.items
        ],
        type_options=result.type_options,
        total=result.total,
        page=result.page,
        page_size=page_size,
        space=_space(await queries.user_visible_space(user_id=principal.user.id)),
    )


@router.get(
    "/files/{file_id}/entries",
    response_model=FileEntryListResponse,
    responses=error_responses(400, 401, 404, 422, 429, 500),
)
async def list_file_entries(
    file_id: int = Path(ge=1),
    path: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort: Literal["name", "size", "modified_at_ms"] | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    principal: Principal = Depends(required_principal),
    service: LibraryQueryService = Depends(library_queries),
) -> FileEntryListResponse:
    entries, breadcrumbs, total = await service.browse_directory(
        user_id=principal.user.id,
        file_id=file_id,
        path=path,
        page=page,
        page_size=page_size,
        sort=sort,
        order=order,
    )
    return FileEntryListResponse(
        items=[
            FileEntryItemResponse(
                name=entry.name,
                path=entry.path,
                kind=_kind(entry.kind),
                size=entry.size,
            )
            for entry in entries
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/files/download-links",
    response_model=DownloadLinksResponse,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def issue_download_links(
    payload: DownloadLinksRequest,
    principal: Principal = Depends(required_session_principal),
    service: DownloadLinkService = Depends(download_links),
) -> DownloadLinksResponse:
    """批量签发临时下载链接：逐项受理，单项失败不阻断其余（对齐 POST /tasks）。"""
    require_session(principal.kind)  # API Token 不能下载文件，仅浏览器会话可用。
    issued = await service.issue(
        user_id=principal.user.id,
        credential_generation=principal.user.credential_generation,
        requests=[LinkRequest(entry.file_id, entry.path) for entry in payload.entries],
    )
    return DownloadLinksResponse(
        links=[_link_item(index, item) for index, item in enumerate(issued)]
    )


def _link_item(index: int, item: IssuedLink) -> DownloadLinkItem:
    if isinstance(item, LinkIssued):
        return DownloadLinkItem(
            index=index, url=_download_url(item.token, item.filename), filename=item.filename
        )
    return DownloadLinkItem(index=index, error=ErrorBody(code=item.error_code, message=item.message))


def _download_url(token: str, filename: str) -> str:
    # filename 段只给下载器命名，不参与查找；返回相对路径，绝对化由前端拼 origin。
    return f"/api/v2/dl/{token}/{quote(filename, safe='')}"


def _link_expired(token: str) -> DomainError:
    # 无效/过期/被淘汰一律同一响应；日志只记长度，不记 token 明文。
    logger.debug("下载链接拒绝 link_length=%s", len(token))
    return DomainError(ErrorCode.UNAUTHENTICATED, "链接已失效")


async def _verify_link(
    token: str,
    links: DownloadLinkService,
    limiter: RateLimiter,
    client: str,
) -> LinkGrant:
    """缓存未命中先按来源 IP 记账再查库；缓存命中的合法链接不计数、不被越限桶挡住。"""
    if not links.cached(token):
        limiter.check_public(client)
    check: LinkCheck = await links.verify(token)
    if check.grant is None:
        raise _link_expired(token)
    return check.grant


async def _open_link_download(
    grant: LinkGrant,
    range_header: str | None,
    service: LibraryDownloadService,
    links: DownloadLinkService,
) -> DownloadTarget:
    try:
        return await service.open_download(
            user_id=grant.user_id,
            file_id=grant.file_id,
            path=grant.path,
            range_header=range_header,
            expected_user=UserGuard(
                grant.user_id,
                grant.credential_generation,
                grant.token_digest,
                grant.verified_at_ms,
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        # 429/404/409 等准入失败也保留验证成功时的滑动续期语义。
        try:
            await links.mark_used(grant)
        except Exception as error:
            logger.warning("下载链接补偿续期失败 error_type=%s", type(error).__name__)
        raise


@router.get(
    "/dl/{token}/{filename}",
    responses=error_responses(400, 401, 404, 409, 416, 422, 429, 500),
)
async def download_by_link(
    token: str,
    filename: str,
    request: Request,
    range_header: str | None = Header(default=None, alias="Range"),
    service: LibraryDownloadService = Depends(library_download),
    links: DownloadLinkService = Depends(download_links),
    limiter: RateLimiter = Depends(rate_limiter),
) -> Response:
    grant = await _verify_link(token, links, limiter, client_ip(request))
    target = await _open_link_download(grant, range_header, service, links)
    return download_response(target, fallback_id=grant.file_id)


@router.head(
    "/dl/{token}/{filename}",
    responses=error_responses(400, 401, 404, 409, 416, 422, 429, 500),
)
async def download_by_link_head(
    token: str,
    filename: str,
    request: Request,
    range_header: str | None = Header(default=None, alias="Range"),
    service: LibraryDownloadService = Depends(library_download),
    links: DownloadLinkService = Depends(download_links),
    limiter: RateLimiter = Depends(rate_limiter),
) -> Response:
    grant = await _verify_link(token, links, limiter, client_ip(request))
    target = await _open_link_download(grant, range_header, service, links)
    return download_response(target, fallback_id=grant.file_id)


@router.patch(
    "/files/{file_id}",
    response_model=FileItemResponse,
    responses=error_responses(401, 404, 409, 422, 429, 500),
)
async def rename_file(
    file_id: int,
    payload: FileRenameRequest,
    principal: Principal = Depends(required_principal),
    service: LibraryCommandService = Depends(library_commands),
) -> FileItemResponse:
    view = await service.rename(
        user_id=principal.user.id, file_id=file_id, new_name=payload.name
    )
    return _file(view)


@router.delete(
    "/files",
    response_model=FileBatchDeleteResponse,
    responses=error_responses(401, 404, 409, 422, 429, 500),
)
async def delete_files(
    payload: FileBatchDeleteRequest,
    principal: Principal = Depends(required_principal),
    service: LibraryCommandService = Depends(library_commands),
) -> FileBatchDeleteResponse:
    """批量删除本人文件引用（A1）：逐项受理，单项失败不阻断其余。"""
    outcomes = await service.delete_user_files(
        user_id=principal.user.id, file_ids=payload.file_ids
    )
    results = [
        FileBatchDeleteResultResponse(
            file_id=outcome.content_id,
            accepted=outcome.accepted,
            error=(
                ErrorBody(code=outcome.error_code, message=outcome.message)
                if outcome.error_code is not None and outcome.message is not None
                else None
            ),
        )
        for outcome in outcomes
    ]
    accepted = sum(result.accepted for result in results)
    return FileBatchDeleteResponse(
        accepted_count=accepted,
        rejected_count=len(results) - accepted,
        results=results,
    )


@router.get(
    "/storage/files",
    response_model=StorageFileListResponse,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def list_storage_files(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    orphans_only: bool = Query(default=False),
    principal: Principal = Depends(required_admin_principal),
    service: LibraryQueryService = Depends(library_queries),
) -> StorageFileListResponse:
    items, total = await service.list_storage_files(
        page=page,
        page_size=page_size,
        search=search,
        orphans_only=orphans_only,
    )
    return StorageFileListResponse(
        items=[
            StorageFileResponse(
                content_id=item.content_id,
                content_key=item.content_key,
                kind=_kind(item.kind),
                size=item.size,
                on_disk=item.on_disk,
                reference_count=item.reference_count,
                deletion_state=item.deletion_state.value,
                created_at_ms=item.created_at_ms,
                file_names=list(item.file_names),
            )
            for item in items
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/storage/files/{content_id}/users",
    response_model=StorageReferencingUserListResponse,
    responses=error_responses(401, 403, 404, 422, 429, 500),
)
async def list_storage_referencing_users(
    content_id: int = Path(ge=1),
    principal: Principal = Depends(required_admin_principal),
    service: LibraryQueryService = Depends(library_queries),
) -> StorageReferencingUserListResponse:
    users = await service.list_referencing_users(content_id)
    return StorageReferencingUserListResponse(
        items=[
            StorageReferencingUserResponse(
                user_id=row.user_id,
                username=row.username,
                display_name=row.display_name,
                referenced_at_ms=row.referenced_at_ms,
            )
            for row in users
        ]
    )


def _storage_delete_targets(payload: StorageDeleteTargetsRequest) -> dict[int, StorageDeleteTarget]:
    targets: dict[int, StorageDeleteTarget] = {}
    for item in payload.targets:
        target = StorageDeleteTarget(item.content_id, item.content_key, item.created_at_ms)
        if targets.setdefault(item.content_id, target) != target:
            raise DomainError(ErrorCode.INVALID_INPUT, "同一内容编号对应多个清理目标")
    return targets


@router.post(
    "/storage/files/delete/preview",
    response_model=StorageReclaimPreviewResponse,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def preview_storage_delete(
    payload: StorageDeleteTargetsRequest,
    principal: Principal = Depends(required_admin_principal),
    service: LibraryQueryService = Depends(library_queries),
) -> StorageReclaimPreviewResponse:
    items = await service.preview_storage_reclaim(_storage_delete_targets(payload))
    return StorageReclaimPreviewResponse(
        estimated_reclaimable_bytes=sum(item.estimated_bytes for item in items),
        items=[
            StorageReclaimItemResponse(
                content_id=item.content_id, status=item.status, estimated_bytes=item.estimated_bytes
            )
            for item in items
        ],
    )


@router.post(
    "/storage/files/delete",
    response_model=StorageDeleteResponse,
    status_code=202,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def delete_storage_files(
    payload: StorageDeleteRequest | StorageDeleteTargetsRequest,
    principal: Principal = Depends(required_admin_principal),
    service: LibraryCommandService = Depends(library_commands),
) -> StorageDeleteResponse:
    if isinstance(payload, StorageDeleteTargetsRequest):
        targets = _storage_delete_targets(payload)
        outcomes = await service.storage_delete_orphans(list(targets), targets=targets)
    if isinstance(payload, StorageDeleteRequest):
        outcomes = await service.storage_delete_orphans(list(dict.fromkeys(payload.content_ids)))
    results = [
        StorageDeleteResultResponse(
            content_id=outcome.content_id,
            accepted=outcome.accepted,
            error=(
                ErrorBody(code=outcome.error_code, message=outcome.message)
                if outcome.error_code is not None and outcome.message is not None
                else None
            ),
        )
        for outcome in outcomes
    ]
    accepted = sum(result.accepted for result in results)
    return StorageDeleteResponse(
        accepted_count=accepted,
        rejected_count=len(results) - accepted,
        results=results,
    )


@router.get(
    "/storage/disk-orphans",
    response_model=DiskOrphanListResponse,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def list_disk_orphans(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> DiskOrphanListResponse:
    """扫描下载目录中未登记进库的规范存储文件；只读元数据，不算哈希。"""
    result = await service.scan(search=search, page=page, page_size=page_size)
    return DiskOrphanListResponse(
        items=[_orphan(entry) for entry in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        unrecognized_count=result.unrecognized_count,
    )


@router.get(
    "/storage/disk-orphans/queue",
    response_model=QueueSnapshotResponse,
    responses=error_responses(401, 403, 429, 500),
)
async def get_disk_orphan_queue(
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> QueueSnapshotResponse:
    return _queue_snapshot(service.snapshot())


@router.post(
    "/storage/disk-orphans/queue",
    response_model=list[QueueEnqueueResultResponse],
    responses=error_responses(401, 403, 422, 429, 500),
)
async def enqueue_disk_orphans(
    payload: QueueEnqueueRequest,
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> list[QueueEnqueueResultResponse]:
    """加入入库队列：只校验路径与存在性，不读内容、不设体积上限。"""
    outcomes = await service.enqueue(payload.storage_paths)
    return [_enqueue_result(outcome) for outcome in outcomes]


@router.delete(
    "/storage/disk-orphans/queue",
    response_model=list[QueueDeleteResultResponse],
    responses=error_responses(401, 403, 422, 429, 500),
)
async def delete_disk_orphans(
    payload: QueueDeleteRequest,
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> list[QueueDeleteResultResponse]:
    """逐条删除：未登记直接删磁盘，已入库走既有异步删除链路。"""
    outcomes = await service.delete(payload.storage_paths)
    return [_delete_result(outcome) for outcome in outcomes]


@router.post(
    "/storage/disk-orphans/queue/start",
    response_model=QueueSnapshotResponse,
    responses=error_responses(401, 403, 429, 500),
)
async def start_disk_orphan_queue(
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> QueueSnapshotResponse:
    return _queue_snapshot(service.start())


@router.post(
    "/storage/disk-orphans/queue/stop",
    response_model=QueueSnapshotResponse,
    responses=error_responses(401, 403, 429, 500),
)
async def stop_disk_orphan_queue(
    principal: Principal = Depends(required_admin_principal),
    service: DiskOrphanService = Depends(disk_orphans),
) -> QueueSnapshotResponse:
    return _queue_snapshot(service.stop())
