from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from ..domain.errors import DomainError, ErrorCode
from .contracts import ErrorResponse
from .error_contract import (
    HTTP_MESSAGES,
    domain_error_status,
    error_content,
    http_error_content,
)

logger = logging.getLogger(__name__)

ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "请求无效"},
    401: {"model": ErrorResponse, "description": "未认证"},
    403: {"model": ErrorResponse, "description": "无权限"},
    404: {"model": ErrorResponse, "description": "资源不存在"},
    409: {"model": ErrorResponse, "description": "状态冲突"},
    410: {"model": ErrorResponse, "description": "分享已失效"},
    413: {"model": ErrorResponse, "description": "内容过大"},
    416: {"model": ErrorResponse, "description": "请求的区间无法满足"},
    422: {"model": ErrorResponse, "description": "输入无效"},
    429: {"model": ErrorResponse, "description": "请求过于频繁"},
    500: {"model": ErrorResponse, "description": "服务器错误"},
    501: {"model": ErrorResponse, "description": "暂未实现"},
    502: {"model": ErrorResponse, "description": "外部服务结果不可确认"},
    503: {"model": ErrorResponse, "description": "服务暂不可用"},
}


def error_responses(*status_codes: int) -> dict[int | str, dict[str, object]]:
    return {status: ERROR_RESPONSES[status] for status in status_codes}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError) -> JSONResponse:
        headers = (
            {"Retry-After": str(error.retry_after_seconds)}
            if error.retry_after_seconds is not None
            else None
        )
        return JSONResponse(
            status_code=domain_error_status(error),
            content=error_content(error.code, str(error)),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_content(ErrorCode.INVALID_INPUT, "请求参数无效"),
        )

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content=http_error_content(error.status_code, error.detail),
            headers=error.headers,
        )

    @app.exception_handler(Exception)
    async def internal_error(_request: Request, error: Exception) -> JSONResponse:
        logger.error("未处理请求异常 error_type=%s", type(error).__name__)
        return JSONResponse(
            status_code=500,
            content=error_content("internal_error", HTTP_MESSAGES[500]),
        )
