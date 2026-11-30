"""下载响应头：库内下载、公开分享、临时链接三处出口共用同一构造。"""

from __future__ import annotations

import re
from urllib.parse import quote

from ..application.library.models import DownloadTarget

# 必须是 generic 类型：浏览器下载器扩展对 text/plain 等精确 MIME 反而更不愿接管。
DOWNLOAD_CONTENT_TYPE = "application/octet-stream"


def content_disposition(name: str, *, fallback_id: int) -> str:
    """attachment 头：ASCII 回退名给只认 filename= 的旧客户端，原名走 filename*=。

    非 ASCII 名的回退不再是字面量 download：保留 ASCII 安全的 stem 与原扩展名，
    stem 全是非 ASCII 时退化为 file，无扩展名时退化为 file-<fallback_id>。
    """
    fallback = _ascii_fallback(name, fallback_id)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def download_headers(target: DownloadTarget, *, fallback_id: int) -> tuple[int, dict[str, str]]:
    """返回 (status_code, headers)：Range 命中为 206 并带 Content-Range，否则 200。"""
    headers = {
        "Content-Disposition": content_disposition(target.display_name, fallback_id=fallback_id),
        "Accept-Ranges": "bytes",
        "Content-Type": DOWNLOAD_CONTENT_TYPE,
    }
    if target.range_spec is None:
        headers["Content-Length"] = str(target.total_size)
        return 200, headers
    headers["Content-Length"] = str(target.range_spec.length)
    headers["Content-Range"] = (
        f"bytes {target.range_spec.start}-{target.range_spec.end}/{target.total_size}"
    )
    return 206, headers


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
