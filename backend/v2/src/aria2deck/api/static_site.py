from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.staticfiles import NotModifiedResponse


def register_static_site(app: FastAPI, *, static_dir: Path) -> None:
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{requested_path:path}", include_in_schema=False)
    def serve_page(requested_path: str, request: Request) -> Response:
        if requested_path == "api" or requested_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="接口不存在")

        index_file = static_dir / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=503, detail="前端页面尚未构建")
        # 入口页每次重新验证：stat_result 让 etag 在构造时就绪，才能对照 If-None-Match 回 304。
        response = FileResponse(
            index_file, stat_result=index_file.stat(), headers={"Cache-Control": "no-cache"}
        )
        if response.headers["etag"] in [
            tag.strip(" W/") for tag in request.headers.get("if-none-match", "").split(",")
        ]:
            return NotModifiedResponse(response.headers)
        return response
