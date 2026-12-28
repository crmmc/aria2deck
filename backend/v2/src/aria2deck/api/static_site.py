from __future__ import annotations

import os
from os import PathLike
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope


class _StaticFiles(StaticFiles):
    """静态资源挂载：含 NUL 的路径在 lookup_path 的 os.path.realpath 处抛 ValueError，
    Starlette 只接 PermissionError 与 OSError，这里转成明确 404。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except ValueError:
            raise StarletteHTTPException(status_code=404) from None


class _SpaStaticFiles(StaticFiles):
    """SPA 站点：真实文件按文件返回，其余路径回 index.html；条件请求协商由 StaticFiles 完成。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except ValueError:
            # 含 NUL 的路径不是未知路由：明确 404，不回退 index.html。
            raise StarletteHTTPException(status_code=404) from None
        except StarletteHTTPException as error:
            if error.status_code != 404:
                raise
            response = await super().get_response("index.html", scope)
        return response

    def file_response(
        self,
        full_path: str | PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if str(full_path).endswith(".html"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    def is_not_modified(self, response_headers: Headers, request_headers: Headers) -> bool:
        # StaticFiles 不认 If-None-Match: *（RFC 9110 13.1.2：资源存在即匹配），到这里的文件必然存在。
        return request_headers.get("if-none-match") == "*" or super().is_not_modified(
            response_headers, request_headers
        )


def register_static_site(app: FastAPI, *, static_dir: Path) -> None:
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", _StaticFiles(directory=assets_dir), name="assets")
    site = _SpaStaticFiles(directory=static_dir, html=True, check_dir=False)

    @app.get("/{requested_path:path}", include_in_schema=False)
    async def serve_page(requested_path: str, request: Request) -> Response:
        if requested_path in {"docs", "redoc", "openapi.json"}:
            raise HTTPException(status_code=404, detail="接口不存在")
        if requested_path == "api" or requested_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="接口不存在")
        if not (static_dir / "index.html").is_file():
            raise HTTPException(status_code=503, detail="前端页面尚未构建")
        return await site.get_response(site.get_path(request.scope), request.scope)
