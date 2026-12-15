from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ..application.accounts.models import Principal
from ..application.system.connectivity import BackendConnectivity
from ..application.system.logs import LogService
from ..application.system.machine import MachineStatsService
from ..application.system.monitoring import MonitoringService
from .contracts import (
    BackendStatusResponse,
    LogDownloadQuery,
    LogPageResponse,
    LogQuery,
    MachineStatsResponse,
    MetricsResponse,
    SystemStatusResponse,
)
from .dependencies import (
    connectivity,
    log_service,
    machine_stats,
    monitoring,
    required_admin_principal,
    required_principal,
)
from .errors import error_responses

router = APIRouter(prefix="/api/v2", tags=["system"])


@router.get(
    "/system/status", response_model=SystemStatusResponse, responses=error_responses(401, 429, 500)
)
def system_status(
    principal: Principal = Depends(required_principal),
    service: BackendConnectivity = Depends(connectivity),
) -> SystemStatusResponse:
    status = service.status(is_admin=principal.user.is_admin)
    return SystemStatusResponse(
        download_backend=BackendStatusResponse(status=status.status, message=status.message)
    )


@router.get(
    "/system/metrics",
    response_model=MetricsResponse,
    responses=error_responses(401, 403, 429, 500),
)
async def system_metrics(
    response: Response,
    principal: Principal = Depends(required_admin_principal),
    service: MonitoringService = Depends(monitoring),
) -> MetricsResponse:
    response.headers["Cache-Control"] = "no-store"
    return MetricsResponse.model_validate(await service.metrics(), from_attributes=True)


@router.get(
    "/system/logs",
    response_model=LogPageResponse,
    responses=error_responses(401, 403, 409, 422, 429, 500),
)
async def system_logs(
    response: Response,
    query: Annotated[LogQuery, Query()],
    principal: Principal = Depends(required_admin_principal),
    service: LogService = Depends(log_service),
) -> LogPageResponse:
    response.headers["Cache-Control"] = "no-store"
    page = await service.query(
        query.source,
        start=query.start,
        end=query.end,
        level=query.level,
        keyword=query.keyword,
        cursor=query.cursor,
        before=query.before,
    )
    return LogPageResponse.model_validate(page, from_attributes=True)


class LogDownloadResponse(StreamingResponse):
    media_type = "text/plain"

    def __init__(self, stream: AsyncGenerator[bytes, None], source: str) -> None:
        self._stream = stream
        super().__init__(
            stream,
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{source}.log"',
                "X-Content-Type-Options": "nosniff",
                "X-Accel-Buffering": "no",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with aclosing(self._stream):
            await super().__call__(scope, receive, send)


@router.get(
    "/system/logs/download",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/plain": {"schema": {"type": "string"}}}},
        **error_responses(401, 403, 404, 409, 422, 429, 500),
    },
)
async def download_system_logs(
    query: Annotated[LogDownloadQuery, Query()],
    principal: Principal = Depends(required_admin_principal),
    service: LogService = Depends(log_service),
) -> LogDownloadResponse:
    stream = await service.download(
        query.source,
        start=query.start,
        end=query.end,
        level=query.level,
        keyword=query.keyword,
        snapshot=query.snapshot,
    )
    return LogDownloadResponse(stream, query.source)


@router.get(
    "/stats/machine",
    response_model=MachineStatsResponse,
    responses=error_responses(401, 403, 429, 500),
)
async def machine_disk_stats(
    principal: Principal = Depends(required_admin_principal),
    service: MachineStatsService = Depends(machine_stats),
) -> MachineStatsResponse:
    """E1 机器磁盘统计：仅管理员可见的只读快照。"""
    view = await service.stats()
    return MachineStatsResponse(
        total_bytes=view.total_bytes,
        used_bytes=view.used_bytes,
        free_bytes=view.free_bytes,
        download_used_bytes=view.download_used_bytes,
        system_used_bytes=view.system_used_bytes,
    )
