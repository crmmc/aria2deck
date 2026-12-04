"""下载授权响应：应用给出内部 URI，Nginx 计算文件与 Range 响应头。"""

from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import Response

from ..application.library.models import DownloadTarget

DOWNLOAD_CONTENT_TYPE = "application/octet-stream"


def content_disposition(name: str, *, fallback_id: int) -> str:
    """attachment 头：ASCII 回退名给只认 filename= 的旧客户端，原名走 filename*=。

    非 ASCII 名的回退不再是字面量 download：保留 ASCII 安全的 stem 与原扩展名，
    stem 全是非 ASCII 时退化为 file，无扩展名时退化为 file-<fallback_id>。
    """
    fallback = _ascii_fallback(name, fallback_id)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def download_response(target: DownloadTarget, *, fallback_id: int) -> Response:
    response = Response(
        status_code=200,
        headers={
            "Content-Disposition": content_disposition(
                target.display_name, fallback_id=fallback_id
            ),
            "Content-Type": DOWNLOAD_CONTENT_TYPE,
            "X-Accel-Redirect": target.internal_uri,
        },
    )
    # Starlette 为空 Response 自动补 Content-Length: 0。该头由 Nginx 按真实文件生成。
    del response.headers["content-length"]
    return response


def _ascii_fallback(name: str, fallback_id: int) -> str:
    sanitized = "".join(
        character if " " <= character <= "~" and character not in "\"\\" else "_"
        for character in name
    )
    if sanitized == name:
        return name
    stem, dot, extension = sanitized.rpartition(".")
    if not dot or not stem:
        return f"file-{fallback_id}"
    stem = re.sub(r"_+", "_", stem).strip("_ ")
    return f"{stem or 'file'}.{extension}"
