from __future__ import annotations

from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response

from ..application.settings.rate_limit import RateLimiter
from ..application.shares.access import PublicShareService
from ..domain.errors import DomainError, ErrorCode
from .contracts import (
    PublicEntryItemResponse,
    PublicEntryListResponse,
    PublicShareInfoResponse,
    PublicShareMemberResponse,
    PublicShareMembersResponse,
    ShareVerifyRequest,
    ShareVerifyResponse,
)
from .dependencies import client_ip, public_shares, rate_limiter
from .download_headers import download_response
from .errors import error_responses

router = APIRouter(prefix="/api/s", tags=["public-shares"])


def _bearer_token(authorization: str | None) -> str:
    """Access tokens travel ONLY in the Bearer header or POST form; query is never read."""
    if authorization is None:
        return ""
    scheme, separator, value = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not separator:
        return ""
    return value.strip()


@router.get(
    "/{code}/info",
    response_model=PublicShareInfoResponse,
    responses=error_responses(404, 410, 422, 429, 500),
)
async def share_info(
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> PublicShareInfoResponse:
    ip = client_ip(request)
    limiter.check_public(ip)
    limiter.check_share_access(ip)
    info = await service.info(code)
    return PublicShareInfoResponse(
        file_name=info.file_name,
        file_size=info.file_size,
        file_kind=info.file_kind,
        has_password=info.has_password,
        expires_at_ms=info.expires_at_ms,
        max_downloads=info.max_downloads,
        download_count=info.download_count,
    )


@router.post(
    "/{code}/verify",
    response_model=ShareVerifyResponse,
    responses=error_responses(400, 403, 404, 410, 422, 429, 500),
)
async def verify_share(
    payload: ShareVerifyRequest,
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> ShareVerifyResponse:
    ip = client_ip(request)
    limiter.check_public(ip)
    limiter.check_share_access(ip)
    token, expires_in = await service.verify(code, payload.password)
    return ShareVerifyResponse(access_token=token)


@router.get(
    "/{code}/entries",
    response_model=PublicEntryListResponse,
    responses=error_responses(400, 401, 404, 410, 422, 429, 500),
)
async def browse_share(
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    path: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    authorization: Annotated[str | None, Header()] = None,
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> PublicEntryListResponse:
    ip = client_ip(request)
    limiter.check_public(ip)
    limiter.check_share_access(ip)
    entries, breadcrumbs, total = await service.browse(
        code=code,
        token=_bearer_token(authorization),
        path=path,
        page=page,
        page_size=page_size,
    )
    return PublicEntryListResponse(
        items=[
            PublicEntryItemResponse(
                name=entry.name, path=entry.path, kind=entry.kind.value, size=entry.size
            )
            for entry in entries
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{code}/members",
    response_model=PublicShareMembersResponse,
    responses=error_responses(401, 404, 410, 422, 429, 500),
)
async def list_share_members(
    request: Request,
    response: Response,
    code: str = Path(min_length=1, max_length=64),
    authorization: Annotated[str | None, Header()] = None,
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> PublicShareMembersResponse:
    ip = client_ip(request)
    limiter.check_public(ip)
    limiter.check_share_access(ip)
    members = await service.members(code, _bearer_token(authorization))
    response.headers["Cache-Control"] = "no-store"
    return PublicShareMembersResponse(items=[
        PublicShareMemberResponse(member_id=member.member_id, name=member.name, size=member.size)
        for member in members
    ])


async def _download_response(
    request: Request,
    code: str,
    path: str | None,
    range_header: str | None,
    token: str,
    limiter: RateLimiter,
    service: PublicShareService,
    *,
    count_request: bool,
    member_id: str | None,
) -> Response:
    ip = client_ip(request)
    limiter.check_public(ip)
    limiter.check_share_access(ip)
    result = await service.download(
        code, token, path, range_header, count_request=count_request, member_id=member_id
    )
    return download_response(result.target, fallback_id=result.content_id)


@router.get(
    "/{code}/download",
    responses=error_responses(400, 401, 403, 404, 410, 416, 422, 429, 500),
)
async def download_share(
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    path: str | None = Query(default=None),
    member_id: str | None = Query(default=None),
    range_header: str | None = Header(default=None, alias="Range"),
    authorization: Annotated[str | None, Header()] = None,
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> Response:
    return await _download_response(
        request,
        code,
        path,
        range_header,
        _bearer_token(authorization),
        limiter,
        service,
        count_request=True,
        member_id=member_id,
    )


@router.post(
    "/{code}/download",
    responses=error_responses(400, 401, 403, 404, 410, 413, 416, 422, 429, 500),
)
async def download_share_form(
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    range_header: str | None = Header(default=None, alias="Range"),
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> Response:
    """表单提交下载：令牌与子路径来自 urlencoded body，其余与 GET 完全一致。"""
    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    if content_type != "application/x-www-form-urlencoded":
        raise DomainError(ErrorCode.INVALID_INPUT, "表单下载只支持 urlencoded")
    body = await request.body()
    if len(body) > 64 * 1024:
        raise DomainError(ErrorCode.TASK_TOO_LARGE, "表单下载请求体过大")
    try:
        fields = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as exc:
        raise DomainError(ErrorCode.INVALID_INPUT, "表单下载请求体不是 UTF-8 编码") from exc
    token = next((value for key, value in fields if key == "token"), "")
    path = next((value for key, value in fields if key == "path"), None)
    member_id = next((value for key, value in fields if key == "member_id"), None)
    return await _download_response(
        request, code, path, range_header, token, limiter, service,
        count_request=True, member_id=member_id,
    )


@router.head(
    "/{code}/download",
    responses=error_responses(400, 401, 403, 404, 410, 416, 422, 429, 500),
)
async def download_share_head(
    request: Request,
    code: str = Path(min_length=1, max_length=64),
    path: str | None = Query(default=None),
    member_id: str | None = Query(default=None),
    range_header: str | None = Header(default=None, alias="Range"),
    authorization: Annotated[str | None, Header()] = None,
    limiter: RateLimiter = Depends(rate_limiter),
    service: PublicShareService = Depends(public_shares),
) -> Response:
    return await _download_response(
        request,
        code,
        path,
        range_header,
        _bearer_token(authorization),
        limiter,
        service,
        count_request=False,
        member_id=member_id,
    )
