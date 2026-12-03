from __future__ import annotations

import logging
from functools import partial
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response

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
from ..application.library.models import CanonicalEntry, DownloadTarget, UserFileView, UserGuard
from ..application.library.queries import LibraryQueryService
from ..application.settings.download_limit import (
    DownloadConnectionLease,
    DownloadConnectionLimiter,
)
from ..application.settings.rate_limit import RateLimiter
from ..domain.accounts import require_session
from ..domain.content import ContentKind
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
    StorageDeleteRequest,
    StorageDeleteResponse,
    StorageDeleteResultResponse,
    StorageFileListResponse,
    StorageFileResponse,
    StorageReferencingUserListResponse,
    StorageReferencingUserResponse,
    TaskQuotaResponse,
)
from .dependencies import (
    client_ip,
    disk_orphans,
    download_connections,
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
from .download_headers import download_headers
from .errors import error_responses
from .streaming import LeaseStreamingResponse, release_all

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2", tags=["files"])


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
    principal: Principal = Depends(required_principal),
    service: LibraryQueryService = Depends(library_queries),
    queries: DownloadQueryService = Depends(download_queries),
    limiter: RateLimiter = Depends(rate_limiter),
) -> FileListResponse | FileSearchResponse:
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
    items, total, _quota = await service.list_root_files(
        user_id=principal.user.id, page=page, page_size=page_size
    )
    return FileListResponse(
        items=[_file(item) for item in items],
        total=total,
        page=page,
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
    principal: Principal = Depends(required_principal),
    service: LibraryQueryService = Depends(library_queries),
) -> FileEntryListResponse:
    entries, breadcrumbs, total = await service.browse_directory(
        user_id=principal.user.id, file_id=file_id, path=path, page=page, page_size=page_size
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
    """先查缓存/数据库，再只对「数据库确认无效」的请求记账。"""
    check: LinkCheck = await links.verify(token)
    if check.database_miss:
        limiter.check_public(client)
    if check.grant is None:
        raise _link_expired(token)
    return check.grant


async def _open_link_download(
    grant: LinkGrant,
    range_header: str | None,
    service: LibraryDownloadService,
    connections: DownloadConnectionLimiter,
    links: DownloadLinkService,
    acquire_lease: bool = True,
) -> tuple[DownloadTarget, DownloadConnectionLease]:
    # 凭证先行：无效 token 不占用连接档；连接仍按 token 所属用户计数，不走匿名池。
    try:
        lease = await connections.acquire_authenticated(
            user_id=grant.user_id, file_key=str(grant.file_id)
        )
    except BaseException:
        # 429 等准入失败同样滑动续期：验证成功即续期是既有语义。
        await links.mark_used(grant)
        raise
    try:
        target = await service.open_download(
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
            acquire_lease=acquire_lease,
        )
    except BaseException:
        await lease.release()
        await links.mark_used(grant)
        raise
    return target, lease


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
    connections: DownloadConnectionLimiter = Depends(download_connections),
    links: DownloadLinkService = Depends(download_links),
    limiter: RateLimiter = Depends(rate_limiter),
) -> LeaseStreamingResponse:
    grant = await _verify_link(token, links, limiter, client_ip(request))
    target, lease = await _open_link_download(grant, range_header, service, connections, links)
    status_code, headers = download_headers(target, fallback_id=grant.file_id)
    # 连接租约与内容读租约都挂进 releases=：ASGI finally 覆盖正常结束、
    # 中途异常与客户端断开；Starlette 的 BackgroundTask 在断开时不会执行，
    # 曾导致读租约只增不减、删除后的内容永久 pending_delete（实测回归）。
    return LeaseStreamingResponse(
        service.iter_chunks(target),
        releases=(lease.release, partial(service.release, target)),
        status_code=status_code,
        headers=headers,
    )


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
    connections: DownloadConnectionLimiter = Depends(download_connections),
    links: DownloadLinkService = Depends(download_links),
    limiter: RateLimiter = Depends(rate_limiter),
) -> Response:
    """轻量 HEAD：同一准入与头构造，但不读内容，租约当场归还。"""
    grant = await _verify_link(token, links, limiter, client_ip(request))
    target, lease = await _open_link_download(
        grant, range_header, service, connections, links, acquire_lease=False
    )
    status_code, headers = download_headers(target, fallback_id=grant.file_id)
    await release_all((lease.release, partial(service.release, target)))
    return Response(status_code=status_code, headers=headers)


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


@router.post(
    "/storage/files/delete",
    response_model=StorageDeleteResponse,
    status_code=202,
    responses=error_responses(401, 403, 422, 429, 500),
)
async def delete_storage_files(
    payload: StorageDeleteRequest,
    principal: Principal = Depends(required_admin_principal),
    service: LibraryCommandService = Depends(library_commands),
) -> StorageDeleteResponse:
    unique_ids = list(dict.fromkeys(payload.content_ids))
    outcomes = await service.storage_delete_orphans(unique_ids)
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
