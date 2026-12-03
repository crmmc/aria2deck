from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import partial

from aiohttp import web
from aiohttp.typedefs import Handler
from uvicorn.middleware.proxy_headers import _TrustedHosts

from ..application.library.download import LibraryDownloadService
from ..application.library.download_links import DownloadLinkService, LinkGrant
from ..application.library.models import DownloadTarget
from ..application.settings.download_limit import (
    DownloadConnectionLease,
    DownloadConnectionLimiter,
)
from ..application.settings.rate_limit import RateLimiter
from ..application.shares.access import PublicShareService
from ..domain.errors import DomainError
from .aiohttp_file_response import FallbackFactory, LeaseSendfileResponse
from .download_headers import download_headers
from .error_contract import (
    HTTP_MESSAGES,
    domain_error_status,
    error_content,
    http_error_content,
)
from .files import _open_link_download, _verify_link
from .public_shares import _bearer_token
from .streaming import release_all

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DownloadDataPlane:
    library_download: LibraryDownloadService
    download_links: DownloadLinkService
    public_shares: PublicShareService
    connections: DownloadConnectionLimiter
    rate_limiter: RateLimiter
    forwarded_allow_ips: str = "127.0.0.1"
    fallback_factory: FallbackFactory | None = None


def client_ip(request: web.Request, trusted_hosts: _TrustedHosts) -> str:
    remote = request.remote or ""
    if remote not in trusted_hosts:
        return remote
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded is None:
        return remote
    return trusted_hosts.get_trusted_client_host(forwarded) or remote


def _json_response(
    content: dict[str, object], *, status: int, headers: dict[str, str]
) -> web.Response:
    body = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return web.Response(
        body=body,
        status=status,
        headers={**headers, "Content-Type": "application/json"},
    )


@web.middleware
async def error_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
    try:
        response = await handler(request)
        response.headers["Server"] = "uvicorn"
        return response
    except DomainError as error:
        headers = {"Server": "uvicorn"}
        if error.retry_after_seconds is not None:
            headers["Retry-After"] = str(error.retry_after_seconds)
        return _json_response(
            error_content(error.code, str(error)),
            status=domain_error_status(error),
            headers=headers,
        )
    except web.HTTPException as error:
        headers = dict(error.headers or {})
        headers.pop("Content-Type", None)
        headers.pop("Content-Length", None)
        headers["Server"] = "uvicorn"
        return _json_response(
            http_error_content(error.status, error.text),
            status=error.status,
            headers=headers,
        )
    except Exception as error:
        logger.error("aiohttp 下载请求异常 error_type=%s", type(error).__name__)
        return _json_response(
            error_content("internal_error", HTTP_MESSAGES[500]),
            status=500,
            headers={"Server": "uvicorn"},
        )


def create_download_application(data: DownloadDataPlane) -> web.Application:
    trusted_hosts = _TrustedHosts(data.forwarded_allow_ips)

    async def open_link_target(
        request: web.Request, *, acquire_lease: bool = True
    ) -> tuple[LinkGrant, DownloadTarget, DownloadConnectionLease]:
        grant = await _verify_link(
            request.match_info["token"],
            data.download_links,
            data.rate_limiter,
            client_ip(request, trusted_hosts),
        )
        target, lease = await _open_link_download(
            grant,
            request.headers.get("Range"),
            data.library_download,
            data.connections,
            data.download_links,
            acquire_lease=acquire_lease,
        )
        return grant, target, lease

    async def download_by_link(request: web.Request) -> web.StreamResponse:
        grant, target, lease = await open_link_target(request)
        return await LeaseSendfileResponse.open(
            target=target,
            content_store=data.library_download.content_store,
            releases=(lease.release, partial(data.library_download.release, target)),
            fallback_id=grant.file_id,
            fallback_factory=data.fallback_factory,
        )

    async def download_by_link_head(request: web.Request) -> web.Response:
        grant, target, lease = await open_link_target(request, acquire_lease=False)
        status, headers = download_headers(target, fallback_id=grant.file_id)
        headers["Server"] = "uvicorn"
        await release_all((lease.release, partial(data.library_download.release, target)))
        return web.Response(status=status, headers=headers)

    async def download_share(request: web.Request) -> web.StreamResponse:
        ip = client_ip(request, trusted_hosts)
        data.rate_limiter.check_public(ip)
        data.rate_limiter.check_share_access(ip)
        code = request.match_info["code"]
        token = _bearer_token(request.headers.get("Authorization"))
        record = await data.public_shares.check_access(code, token)
        connection = await data.connections.acquire_anonymous(
            client_ip=ip, file_key=record.content_key
        )
        try:
            result = await data.public_shares.download(
                code, token, request.query.get("path"), request.headers.get("Range")
            )
        except BaseException:
            await connection.release()
            raise
        return await LeaseSendfileResponse.open(
            target=result.target,
            content_store=data.library_download.content_store,
            releases=(connection.release, partial(data.public_shares.release, result)),
            fallback_id=result.content_id,
            fallback_factory=data.fallback_factory,
        )

    app = web.Application(middlewares=[error_middleware])
    app.router.add_route(
        "GET", "/api/v2/dl/{token}/{filename}", download_by_link
    )
    app.router.add_route(
        "HEAD", "/api/v2/dl/{token}/{filename}", download_by_link_head
    )
    app.router.add_route("GET", "/api/s/{code}/download", download_share)
    return app
