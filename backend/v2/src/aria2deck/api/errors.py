from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from ..domain.errors import DomainError, ErrorCode, public_error_message
from .contracts import ErrorResponse

logger = logging.getLogger(__name__)

STATUS_BY_ERROR_CODE = {
    ErrorCode.INVALID_INPUT: 422,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.ACCOUNT_FROZEN: 403,
    ErrorCode.ACCOUNT_LOCKED: 403,
    ErrorCode.CREDENTIAL_INVALID: 401,
    ErrorCode.MISSING_CREDENTIALS: 401,
    ErrorCode.INVALID_CREDENTIALS: 403,
    ErrorCode.PERMISSION_DENIED: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.DUPLICATE_RESOURCE: 409,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.QUOTA_EXCEEDED: 409,
    ErrorCode.PHYSICAL_SPACE_EXCEEDED: 409,
    ErrorCode.CONTENT_BUSY: 409,
    ErrorCode.CONTENT_PENDING_DELETE: 409,
    ErrorCode.LAST_ADMIN: 409,
    ErrorCode.SELF_DELETE: 409,
    ErrorCode.SHARE_LIMIT_EXCEEDED: 409,
    ErrorCode.STALE_EVENT: 409,
    ErrorCode.SHARE_EXPIRED: 410,
    ErrorCode.SHARE_REVOKED: 410,
    ErrorCode.SHARE_EXHAUSTED: 410,
    ErrorCode.SHARE_UNAVAILABLE: 410,
    ErrorCode.RANGE_NOT_SATISFIABLE: 416,
    ErrorCode.SUBMISSION_UNCERTAIN: 502,
    ErrorCode.TASK_TOO_LARGE: 413,
    ErrorCode.DOWNLOAD_UNAVAILABLE: 410,
    ErrorCode.UPSTREAM_FAILURE: 502,
    ErrorCode.RECOVERY_UNSAFE: 503,
    ErrorCode.RPC_UNAVAILABLE: 503,
    ErrorCode.MANIFEST_UNAVAILABLE: 503,
    ErrorCode.CONFIGURATION_INVALID: 500,
    ErrorCode.SCHEMA_MISMATCH: 500,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.NOT_IMPLEMENTED: 501,
}

HTTP_MESSAGES = {
    400: "请求无效",
    401: "请先登录",
    403: "没有执行该操作的权限",
    404: "接口不存在",
    405: "请求方法不允许",
    409: "请求状态冲突",
    413: "请求体过大",
    422: "请求参数无效",
    429: "请求过于频繁",
    500: "服务器内部错误",
    502: "外部服务暂不可用",
    503: "服务暂不可用",
}


def error_content(code: str | ErrorCode, message: str) -> dict[str, object]:
    return {"error": {"code": str(code), "message": public_error_message(message)}}


def domain_error_status(error: DomainError) -> int:
    return STATUS_BY_ERROR_CODE.get(error.code, 500)


def http_error_content(status: int, detail: object = None) -> dict[str, object]:
    code = {
        401: ErrorCode.UNAUTHENTICATED,
        403: ErrorCode.PERMISSION_DENIED,
        404: ErrorCode.NOT_FOUND,
        409: ErrorCode.INVALID_STATE,
        413: ErrorCode.TASK_TOO_LARGE,
        422: ErrorCode.INVALID_INPUT,
    }.get(status, "http_error")
    message = (
        detail
        if isinstance(detail, str)
        and any("\u4e00" <= character <= "\u9fff" for character in detail)
        else HTTP_MESSAGES.get(status, "请求失败")
    )
    return error_content(code, message)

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


_LOCATION_PREFIXES = frozenset({"body", "query", "path", "header", "cookie"})
_NUMERIC_RULES = {
    "greater_than": ("大于", "gt"),
    "greater_than_equal": ("大于等于", "ge"),
    "less_than": ("小于", "lt"),
    "less_than_equal": ("小于等于", "le"),
}
_EXPECTED_TYPES = {
    "list_type": "数组",
    "string_type": "字符串",
    "int_type": "整数",
    "int_parsing": "整数",
    "float_type": "数字",
    "float_parsing": "数字",
    "bool_type": "布尔值",
    "bool_parsing": "布尔值",
    "dict_type": "对象",
    "model_type": "对象",
}
_CURRENT_TYPES = {
    str: "字符串",
    list: "数组",
    tuple: "数组",
    dict: "对象",
    int: "整数",
    float: "数字",
    bool: "布尔值",
    type(None): "空值",
}


def _validation_field(location: Sequence[object]) -> str:
    field = ""
    for part in location:
        if isinstance(part, str) and part in _LOCATION_PREFIXES and not field:
            continue
        if isinstance(part, int):
            field += f"[{part}]"
        else:
            field = f"{field}.{part}" if field else str(part)
    return field or "请求"


def _validation_item_message(
    *,
    location: Sequence[object],
    kind: str,
    context: Mapping[str, object],
    value: object,
) -> str:
    field = _validation_field(location)
    if kind == "missing":
        return f"{field} 为必填字段，当前缺失"
    if kind in {"too_short", "too_long", "string_too_short", "string_too_long"}:
        is_array = kind in {"too_short", "too_long"} and context.get("field_type") == "List"
        noun = "数量" if is_array else "长度"
        unit = "条" if is_array else "字符"
        is_short = kind in {"too_short", "string_too_short"}
        limit_key = "min_length" if is_short else "max_length"
        comparison = "不能少于" if is_short else "不能超过"
        actual_length = context.get(
            "actual_length", len(value) if isinstance(value, str) else 0
        )
        return (
            f"{field} {noun}{comparison} {context[limit_key]}，"
            f"当前 {actual_length} {unit}"
        )
    if kind in _NUMERIC_RULES:
        comparison, limit_key = _NUMERIC_RULES[kind]
        return f"{field} 必须{comparison} {context[limit_key]}，当前 {value}"
    expected = _EXPECTED_TYPES.get(kind)
    if expected is not None:
        return f"{field} 必须是{expected}，当前为{_CURRENT_TYPES.get(type(value), '其它类型')}"
    return f"{field} 取值或类型无效，当前为{_CURRENT_TYPES.get(type(value), '其它类型')}"


def _validation_message(error: RequestValidationError) -> str:
    return "；".join(
        _validation_item_message(
            location=item["loc"],
            kind=item["type"],
            context=item.get("ctx") or {},
            value=item.get("input"),
        )
        for item in error.errors()
    )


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
    async def validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_content(ErrorCode.INVALID_INPUT, _validation_message(error)),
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
