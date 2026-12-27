from __future__ import annotations

import base64
from collections.abc import Mapping

from aria2deck.application.downloads.models import (
    BackendSubmissionResult,
    Submission,
)
from aria2deck.application.downloads.preflight import (
    HttpPreflight,
    PreflightLimits,
    PreflightOutcome,
)
from aria2deck.domain.errors import DomainError, ErrorCode


def install_offline_preflight(preflight: HttpPreflight) -> FakePreflightClient:
    """把共享的预检客户端换成离线替身：HTTP 任务创建不得触网。

    恢复服务与命令服务共享同一个 HttpPreflight 实例，换一次两处生效。
    返回替身供用例按 URL 注入最终地址、可信大小或失败。
    """
    client = FakePreflightClient()
    preflight.client = client
    return client


class FakePreflightClient:
    """预检客户端替身：不跟随重定向，原样返回来源；可按 URL 注入失败、最终地址与可信大小。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.final_urls: dict[str, str] = {}
        self.sizes: dict[str, int | None] = {}
        self.errors: dict[str, DomainError] = {}

    async def preflight(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        limits: PreflightLimits,
    ) -> PreflightOutcome:
        self.calls.append((url, dict(headers)))
        if url in self.errors:
            raise self.errors[url]
        size = self.sizes.get(url)
        if size is not None and max_bytes > 0 and size > max_bytes:
            raise DomainError(ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限")
        return PreflightOutcome(
            final_url=self.final_urls.get(url, url), declared_size=size
        )


def bencode(value: object) -> bytes:
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, str):
        return bencode(value.encode())
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, tuple):
        return bencode(list(value))
    if isinstance(value, dict):
        items = sorted((key.encode() if isinstance(key, str) else key, item) for key, item in value.items())
        return b"d" + b"".join(bencode(key) + bencode(item) for key, item in items) + b"e"
    raise TypeError(type(value))


def make_torrent(
    files: list[tuple[str, int]] | None = None,
    *,
    name: str = "bundle",
    webseed: bool = False,
) -> str:
    if files is None:
        files = [("a.bin", 3)]
    info: dict[str, object] = {"name": name}
    if len(files) == 1:
        info["length"] = files[0][1]
    else:
        info["files"] = [
            {"length": size, "path": path.split("/")} for path, size in files
        ]
    root: dict[str, object] = {"info": info}
    if webseed:
        root["url-list"] = ["https://example.com/webseed"]
    return base64.b64encode(bencode(root)).decode()


class FakeSubmissionBackend:
    def __init__(self) -> None:
        self.submit_calls: list[list[Submission]] = []
        self.confirm_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.replies: list[BackendSubmissionResult] | None = None
        self.reject_indexes: set[int] = set()
        self.submit_error: Exception | None = None
        self.confirm_error: Exception | None = None
        self.stop_error: Exception | None = None
        self.confirm_results: dict[str, bool] = {}
        self.confirm_default = True
        self.mark_confirmed_on_submit = False
        # 已被 stop 的 gid：同真实 aria2 一样，tellStatus 回 status=removed，confirm 为 False，直到同 gid 重提。
        self.removed: set[str] = set()

    async def submit_many(
        self, submissions: list[Submission], *, trackers: tuple[str, ...]
    ) -> list[BackendSubmissionResult]:
        self.submit_calls.append(submissions)
        if self.mark_confirmed_on_submit:
            for item in submissions:
                self.confirm_results[item.gid] = True
        if self.submit_error is not None:
            raise self.submit_error
        replies = self.replies
        if replies is None:
            replies = [
                BackendSubmissionResult(False, error_code="aria2_1")
                if index in self.reject_indexes
                else BackendSubmissionResult(True, gid=item.gid)
                for index, item in enumerate(submissions)
            ]
        self.removed.difference_update(
            item.gid for reply, item in zip(replies, submissions, strict=False) if reply.accepted
        )
        return replies

    async def confirm(self, *, gid: str) -> bool:
        self.confirm_calls.append(gid)
        if self.confirm_error is not None:
            raise self.confirm_error
        if gid in self.removed:
            return False
        return self.confirm_results.get(gid, self.confirm_default)

    async def stop(self, *, gid: str) -> None:
        self.stop_calls.append(gid)
        if self.stop_error is not None:
            raise self.stop_error
        self.removed.add(gid)


class FakeTrackers:
    def __init__(self, values: tuple[str, ...] = ()) -> None:
        self.values = values

    async def current(self) -> tuple[str, ...]:
        return self.values
