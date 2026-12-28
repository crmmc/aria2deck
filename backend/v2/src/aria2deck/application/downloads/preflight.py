from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Protocol, cast

from ...domain.errors import DomainError, ErrorCode


@dataclass(frozen=True, slots=True)
class PreflightLimits:
    connect_timeout_seconds: float = 10.0
    read_timeout_seconds: float = 15.0
    total_timeout_seconds: float = 60.0
    max_redirects: int = 10
    concurrency: int = 4


class PreflightTimeoutError(DomainError):
    """预检排队或执行超时，恢复提交需要保留重试语义。"""


@dataclass(frozen=True, slots=True)
class PreflightOutcome:
    final_url: str
    # Content-Length，或 206 的 Content-Range 总大小，或 HEAD 的 Content-Length；
    # HTTP 来源三段探测都拿不到时在添加前拒绝（UPSTREAM_SIZE_UNDECLARED），不以 None 交给 aria2
    declared_size: int | None


class PreflightHttpClient(Protocol):
    async def preflight(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        limits: PreflightLimits,
    ) -> PreflightOutcome: ...


def payload_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _authorization(credentials: tuple[str | None, str | None]) -> dict[str, str]:
    # http-user/http-passwd → Basic 认证，与直连交给 aria2 的认证同口径；
    # 用户已给 Authorization 头时由调用方的 setdefault 保证不覆盖。
    username, password = credentials
    if username is None:
        return {}
    raw = f"{username}:{password or ''}".encode()
    return {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}


_RISK_CONTROL_CODES = frozenset({ErrorCode.PERMISSION_DENIED, ErrorCode.TASK_TOO_LARGE})


def _source_label(index: int) -> str:
    return "主地址" if index == 0 else f"第 {index} 个镜像"


def _rejected(error: DomainError, label: str) -> DomainError:
    # 风控拒绝与上游故障在结果里可区分：只有前者带「被风控拒绝添加的任务」前缀，
    # 普通上游故障不伪装成安全风险。
    if isinstance(error, PreflightTimeoutError):
        return PreflightTimeoutError(error.code, f"{error}（{label}）")
    if error.code in _RISK_CONTROL_CODES:
        return DomainError(error.code, f"被风控拒绝添加的任务：{error}（{label}）")
    return DomainError(error.code, f"{error}（{label}）")


@dataclass(frozen=True, slots=True)
class HttpPreflightResult:
    uris: tuple[str, ...]
    original_uris: tuple[str, ...]
    declared_size: int | None

    def as_payload(self) -> dict[str, object]:
        return {
            "uris": list(self.uris),
            "original_uris": list(self.original_uris),
            "preflighted": True,
            "declared_size": self.declared_size,
        }


def http_payload_uris(payload: Mapping[str, object]) -> tuple[str, ...]:
    """校验并取出 HTTP 来源载荷里的地址列表（与 aria2 提交侧同口径）。"""
    raw_uris = payload.get("uris")
    if raw_uris is None and isinstance(payload.get("uri"), str):
        raw_uris = [payload["uri"]]
    if not isinstance(raw_uris, list) or not raw_uris or not all(
        isinstance(uri, str) for uri in raw_uris
    ):
        raise DomainError(ErrorCode.INVALID_STATE, "HTTP 下载来源数据无效")
    return tuple(raw_uris)


@dataclass(slots=True)
class _UserSlot:
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    references: int = 0


class HttpPreflight:
    """HTTP 来源的添加前预检：主 URL 与每个镜像各一次 GET，任一来源违规整条拒绝。

    同一用户最多执行一个预检，进程全局默认最多四个。排队等待与上游执行共享单来源总预算。
    """

    def __init__(
        self, *, client: PreflightHttpClient, limits: PreflightLimits | None = None
    ) -> None:
        self.client = client
        self.limits = limits or PreflightLimits()
        self.semaphore = asyncio.Semaphore(self.limits.concurrency)
        self._user_slots: dict[int, _UserSlot] = {}
        self._user_slots_lock = asyncio.Lock()

    @asynccontextmanager
    async def _user_slot(self, user_id: int) -> AsyncIterator[None]:
        async with self._user_slots_lock:
            slot = self._user_slots.get(user_id)
            if slot is None:
                slot = _UserSlot()
                self._user_slots[user_id] = slot
            slot.references += 1
        acquired = False
        try:
            await slot.semaphore.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                slot.semaphore.release()
            async with self._user_slots_lock:
                slot.references -= 1
                if slot.references == 0 and not slot.semaphore.locked():
                    del self._user_slots[user_id]

    async def source(
        self,
        *,
        user_id: int,
        url: str,
        headers: Mapping[str, str],
        credentials: tuple[str | None, str | None],
        max_bytes: int,
    ) -> PreflightOutcome:
        request_headers = dict(headers)
        for name, value in _authorization(credentials).items():
            request_headers.setdefault(name, value)
        executing = False
        try:
            async with asyncio.timeout(self.limits.total_timeout_seconds):
                async with self._user_slot(user_id):
                    async with self.semaphore:
                        executing = True
                        return await self.client.preflight(
                            url=url,
                            headers=request_headers,
                            max_bytes=max_bytes,
                            limits=self.limits,
                        )
        except TimeoutError:
            message = "上游预检超时" if executing else "上游预检排队超时"
            raise PreflightTimeoutError(ErrorCode.UPSTREAM_FAILURE, message) from None

    async def payload(
        self,
        *,
        user_id: int,
        uris: Sequence[str],
        options: Mapping[str, object],
        max_bytes: int,
        original_uris: Sequence[str] | None = None,
    ) -> HttpPreflightResult:
        """预检主 URL 与全部镜像，返回最终地址列表与主 URL 的可信大小。

        镜像的可信大小不进结果：每个镜像的长度一致性由 aria2 自己处理。
        """
        headers = cast(Mapping[str, str], options.get("headers", {}))
        credentials = cast(
            tuple[str | None, str | None],
            (options.get("http-user"), options.get("http-passwd")),
        )
        finals: list[str] = []
        declared: int | None = None
        for index, url in enumerate(uris):
            try:
                outcome = await self.source(
                    user_id=user_id,
                    url=url,
                    headers=headers,
                    credentials=credentials,
                    max_bytes=max_bytes,
                )
            except DomainError as error:
                raise _rejected(error, _source_label(index)) from None
            finals.append(outcome.final_url)
            if index == 0:
                declared = outcome.declared_size
        return HttpPreflightResult(
            tuple(finals), tuple(original_uris or uris), declared
        )
