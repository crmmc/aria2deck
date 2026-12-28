from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Path, Query

from ..application.accounts.models import Principal
from ..application.downloads.broadcast import task_message
from ..application.downloads.commands import DownloadCommandService
from ..application.downloads.follow import TorrentFollowService
from ..application.downloads.history import HistoryService
from ..application.downloads.models import (
    DownloadWriteResult,
    TaskProjection,
    TaskStats,
    UriDownloadInput,
)
from ..application.downloads.queries import DownloadQueryService
from ..domain.downloads import (
    DownloadPreferences,
    SubscriptionStatus,
    public_error_code,
)
from ..domain.errors import DomainError, ErrorCode, public_error_message
from ..domain.quota import available_user_bytes
from .contracts import (
    DiskSpaceResponse,
    DownloadPreferencesRequest,
    DownloadPreferencesResponse,
    ErrorBody,
    HistoryDeleteResponse,
    HistoryItemResponse,
    HistoryListResponse,
    TaskActionRequest,
    TaskBatchCreateRequest,
    TaskBatchResponse,
    TaskListResponse,
    TaskQuotaResponse,
    TaskResponse,
    TaskRetryRequest,
    TaskSelectionRequest,
    TaskStatsResponse,
    TaskStatusCountsResponse,
    TaskWriteResultResponse,
    TorrentCreateRequest,
    TorrentFilePreviewResponse,
    TorrentPreviewRequest,
    TorrentPreviewResponse,
)
from .dependencies import (
    download_commands,
    download_follow,
    download_history,
    download_queries,
    required_principal,
)
from .errors import error_responses

router = APIRouter(prefix="/api/v2", tags=["downloads"])


def _task(task: TaskProjection) -> TaskResponse:
    """REST 与 WS 共用唯一序列化点：broadcast.task_message 是 TaskResponse 的唯一来源。"""
    return TaskResponse.model_validate(task_message(task).payload)


def _stats(stats: TaskStats) -> TaskStatsResponse:
    return TaskStatsResponse(
        counts=TaskStatusCountsResponse(
            **{status.value: count for status, count in stats.counts.items()}
        ),
        total=stats.total,
        download_speed=stats.download_speed,
        upload_speed=stats.upload_speed,
        quota=TaskQuotaResponse(
            quota_bytes=stats.quota.quota_bytes,
            used_bytes=stats.quota.used_bytes,
            reserved_bytes=stats.quota.reserved_bytes,
            available_bytes=available_user_bytes(stats.quota),
            # 配额账目块不受磁盘余量限制；limited 只属于 disk/space 可见口径块。
            limited=False,
        ),
        disk=DiskSpaceResponse(
            total_bytes=stats.disk.total_bytes,
            used_bytes=stats.disk.used_bytes,
            reserved_bytes=stats.disk.reserved_bytes,
            available_bytes=stats.disk.available_bytes,
            limited=stats.disk.limited,
        ),
    )


@router.get(
    "/tasks/preferences",
    response_model=DownloadPreferencesResponse,
    responses=error_responses(401, 429, 500),
)
async def get_download_preferences(
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
) -> DownloadPreferencesResponse:
    return DownloadPreferencesResponse.model_validate(
        await service.preferences(principal.user.id), from_attributes=True
    )


@router.put(
    "/tasks/preferences",
    response_model=DownloadPreferencesResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def update_download_preferences(
    payload: DownloadPreferencesRequest,
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
) -> DownloadPreferencesResponse:
    preferences = DownloadPreferences(
        auto_follow_bt=payload.auto_follow_bt,
        select_files_before_follow=payload.select_files_before_follow,
        keep_follow_source_torrent=payload.keep_follow_source_torrent,
    )
    return DownloadPreferencesResponse.model_validate(
        await service.update_preferences(principal.user.id, preferences),
        from_attributes=True,
    )


@router.get(
    "/tasks/stats",
    response_model=TaskStatsResponse,
    responses=error_responses(401, 429, 500),
)
async def task_stats(
    principal: Principal = Depends(required_principal),
    service: DownloadQueryService = Depends(download_queries),
) -> TaskStatsResponse:
    return _stats(await service.stats(user_id=principal.user.id))


@router.get(
    "/tasks",
    response_model=TaskListResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def list_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: Annotated[list[SubscriptionStatus] | None, Query()] = None,
    q: str = Query(default="", max_length=200),
    sort: Literal["created_at", "name", "size"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    cursor: str | None = Query(default=None),
    principal: Principal = Depends(required_principal),
    service: DownloadQueryService = Depends(download_queries),
) -> TaskListResponse:
    result = await service.list_tasks(
        user_id=principal.user.id,
        status=status,
        search=q,
        page=page,
        page_size=page_size,
        sort=sort,
        order=order,
        cursor=cursor,
    )
    return TaskListResponse(
        items=[_task(task) for task in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        next_cursor=result.next_cursor,
    )


async def _write_result(
    result: DownloadWriteResult,
    queries: DownloadQueryService,
    *,
    user_id: int,
    include_task: bool = True,
) -> TaskWriteResultResponse:
    task = None
    if include_task and result.task_id is not None and (
        result.accepted or result.outcome is not None
    ):
        try:
            task = _task(await queries.get_task(user_id=user_id, task_id=result.task_id))
        except DomainError as error:
            if error.code is not ErrorCode.NOT_FOUND:
                raise
    return TaskWriteResultResponse(
        accepted=result.accepted,
        task_id=result.task_id,
        task=task,
        outcome=result.outcome.value if result.outcome is not None else None,
        error=(
            ErrorBody(
                code=public_error_code(result.error_code),
                message=public_error_message(result.message),
            )
            if result.error_code is not None and result.message is not None
            else None
        ),
        stop_confirmed=result.stop_confirmed,
    )


async def _batch_response(
    results: list[DownloadWriteResult],
    queries: DownloadQueryService,
    *,
    user_id: int,
    include_task: bool = True,
) -> TaskBatchResponse:
    items = [
        await _write_result(result, queries, user_id=user_id, include_task=include_task)
        for result in results
    ]
    accepted = sum(item.accepted for item in items)
    return TaskBatchResponse(
        items=items, accepted_count=accepted, rejected_count=len(items) - accepted
    )


@router.post(
    "/tasks",
    response_model=TaskBatchResponse,
    responses=error_responses(401, 422, 429, 500, 502),
)
async def create_tasks(
    payload: TaskBatchCreateRequest,
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
    queries: DownloadQueryService = Depends(download_queries),
) -> TaskBatchResponse:
    results = await service.create_uris(
        user_id=principal.user.id,
        items=[
            # by_alias：http-user / http-passwd / max-connection-per-server 以
            # aria2 键名（连字符）进入领域白名单，与 RPC options 同一形态；
            # exclude_none：未设置的选项不进入 options（与 RPC 原始 dict 一致）。
            UriDownloadInput(
                uri=item.uri,
                options=item.options.model_dump(by_alias=True, exclude_none=True),
            )
            for item in payload.tasks
        ],
    )
    return await _batch_response(results, queries, user_id=principal.user.id)


@router.post(
    "/tasks/torrent/preview",
    response_model=TorrentPreviewResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def preview_torrent(
    payload: TorrentPreviewRequest,
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
) -> TorrentPreviewResponse:
    metadata = await service.preview_torrent(
        user_id=principal.user.id, payload_base64=payload.torrent
    )
    return TorrentPreviewResponse(
        info_hash=metadata.info_hash,
        name=metadata.name,
        files=[
            TorrentFilePreviewResponse(index=file.index, path=file.path, size=file.size)
            for file in metadata.files
        ],
        total_size=metadata.total_size,
        default_selection=[file.index for file in metadata.files],
    )


@router.post(
    "/tasks/torrent",
    response_model=TaskWriteResultResponse,
    responses=error_responses(401, 409, 422, 429, 500, 502),
)
async def create_torrent(
    payload: TorrentCreateRequest,
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
    queries: DownloadQueryService = Depends(download_queries),
) -> TaskWriteResultResponse:
    result = await service.create_uploaded_torrent(
        user_id=principal.user.id,
        payload_base64=payload.torrent,
        allow_rename=payload.allow_rename,
    )
    return await _write_result(result, queries, user_id=principal.user.id)


@router.post(
    "/tasks/cancel",
    response_model=TaskBatchResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def cancel_tasks(
    payload: TaskActionRequest,
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
    queries: DownloadQueryService = Depends(download_queries),
) -> TaskBatchResponse:
    results = await service.cancel(user_id=principal.user.id, task_ids=payload.task_ids)
    return await _batch_response(results, queries, user_id=principal.user.id)


@router.post(
    "/tasks/{task_id}/selection",
    response_model=TaskWriteResultResponse,
    responses=error_responses(401, 404, 409, 422, 429, 500),
)
async def confirm_task_selection(
    payload: TaskSelectionRequest,
    task_id: int = Path(ge=1),
    principal: Principal = Depends(required_principal),
    service: TorrentFollowService = Depends(download_follow),
    queries: DownloadQueryService = Depends(download_queries),
) -> TaskWriteResultResponse:
    result = await service.confirm_selection(
        user_id=principal.user.id,
        task_id=task_id,
        selected_file_indexes=payload.selected_file_indexes,
    )
    return await _write_result(result, queries, user_id=principal.user.id)


@router.post(
    "/tasks/{task_id}/retry",
    response_model=TaskWriteResultResponse,
    responses=error_responses(401, 404, 409, 422, 429, 500, 502),
)
async def retry_task(
    payload: Annotated[TaskRetryRequest | None, Body()] = None,
    task_id: int = Path(ge=1),
    principal: Principal = Depends(required_principal),
    service: DownloadCommandService = Depends(download_commands),
    queries: DownloadQueryService = Depends(download_queries),
) -> TaskWriteResultResponse:
    result = await service.retry(
        user_id=principal.user.id,
        task_id=task_id,
        allow_rename=True if payload is None else payload.allow_rename,
    )
    return await _write_result(result, queries, user_id=principal.user.id)


@router.get(
    "/history",
    response_model=HistoryListResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def list_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: SubscriptionStatus | None = None,
    q: str = Query(default="", max_length=200),
    sort: Literal["created_at", "updated_at", "name", "size"] = "updated_at",
    order: Literal["asc", "desc"] = "desc",
    principal: Principal = Depends(required_principal),
    service: HistoryService = Depends(download_history),
) -> HistoryListResponse:
    result = await service.list_history(
        user_id=principal.user.id,
        status=status,
        search=q,
        page=page,
        page_size=page_size,
        sort=sort,
        order=order,
    )
    return HistoryListResponse(
        items=[
            HistoryItemResponse.model_validate(
                task_message(item.task).payload | {"user_file_id": item.user_file_id}
            )
            for item in result.items
        ],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


@router.delete(
    "/history",
    response_model=HistoryDeleteResponse,
    responses=error_responses(401, 422, 429, 500),
)
async def delete_history(
    payload: TaskActionRequest,
    principal: Principal = Depends(required_principal),
    service: HistoryService = Depends(download_history),
    queries: DownloadQueryService = Depends(download_queries),
) -> HistoryDeleteResponse:
    results = await service.delete(user_id=principal.user.id, task_ids=payload.task_ids)
    batch = await _batch_response(results, queries, user_id=principal.user.id, include_task=False)
    return HistoryDeleteResponse(
        items=batch.items,
        accepted_count=batch.accepted_count,
        rejected_count=batch.rejected_count,
        processed_count=len(batch.items),
        remaining_count=batch.rejected_count,
    )

