from __future__ import annotations

from ..domain.errors import DomainError, ErrorCode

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
    return {"error": {"code": str(code), "message": message}}


def domain_error_status(error: DomainError) -> int:
    return STATUS_BY_ERROR_CODE.get(error.code, 500)


def http_error_content(status: int, detail: object = None) -> dict[str, object]:
    code = {
        401: ErrorCode.UNAUTHENTICATED,
        403: ErrorCode.PERMISSION_DENIED,
        404: ErrorCode.NOT_FOUND,
        409: ErrorCode.INVALID_STATE,
        422: ErrorCode.INVALID_INPUT,
    }.get(status, "http_error")
    message = (
        detail
        if isinstance(detail, str)
        and any("\u4e00" <= character <= "\u9fff" for character in detail)
        else HTTP_MESSAGES.get(status, "请求失败")
    )
    return error_content(code, message)
