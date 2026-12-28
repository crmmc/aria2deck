from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ..domain.errors import DomainError, ErrorCode
from ..domain.settings import SystemSettings


def _stop_failed() -> DomainError:
    return DomainError(ErrorCode.INVALID_STATE, "aria2 下载停止结果尚未确认")


class _RpcRejected(Exception):
    """aria2 的 JSON-RPC 错误应答；对外仍由 stop() 转成失败关闭的 DomainError。"""

    def __init__(self, code: object, message: object) -> None:
        super().__init__(code)
        self.code = code
        self.message = message if isinstance(message, str) else None

    @property
    def missing_gid(self) -> bool:
        # aria2 对「GID 不存在」和「secret 错误」都返回 code=1，只能靠 message 区分；
        # message 不是字符串时无法判定，按失败关闭。
        return self.code == 1 and "not found" in (self.message or "").lower()


class Aria2DownloadControl:
    def __init__(
        self, *, settings: Callable[[], SystemSettings], timeout_seconds: float = 10.0
    ) -> None:
        self.settings = settings
        self.timeout_seconds = timeout_seconds

    async def stop(self, *, gid: str) -> None:
        settings = self.settings()
        try:
            result = await asyncio.to_thread(
                self._call, settings, "aria2.forceRemove", gid
            )
        except (_RpcRejected, DomainError) as failure:
            # aria2 明确说 GID 不存在才算已停止；传输与协议错误照旧回查一次。
            if isinstance(failure, _RpcRejected) and failure.missing_gid:
                return
            await self._confirm_stopped(settings, gid)
            return
        if result != gid:
            raise _stop_failed()

    async def _confirm_stopped(self, settings: SystemSettings, gid: str) -> None:
        """回查一次：已终态或已不存在都算停止，其余保持失败关闭。"""
        try:
            observed = await asyncio.to_thread(
                self._call, settings, "aria2.tellStatus", gid
            )
        except _RpcRejected as follow_up:
            if follow_up.missing_gid:
                return
            raise _stop_failed() from None
        if isinstance(observed, dict) and observed.get("status") in {
            "removed",
            "complete",
            "error",
        }:
            return
        raise _stop_failed()

    def _call(self, settings: SystemSettings, method: str, gid: str) -> object:
        request_id = f"account-cleanup:{method}"
        params = [gid]
        if settings.aria2_rpc_secret is not None:
            params.insert(0, f"token:{settings.aria2_rpc_secret}")
        request = Request(  # noqa: S310  # 配置入口仅允许 HTTP(S) 地址
            settings.aria2_rpc_url,
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # SystemSettings 已限制为 HTTP(S)，此处固定 POST RPC，不支持 file:// 读取。
        rejected = False
        try:
            with urlopen(  # noqa: S310  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
                request, timeout=self.timeout_seconds
            ) as response:
                body = response.read()
        except HTTPError as rejection:
            # aria2 对 JSON-RPC 方法级错误（如 GID 不存在）也返回非 200：响应体仍是协议对象，
            # 按协议解析 error 让 missing_gid 生效，不误判为传输故障。HTTPError 是 OSError 子类，
            # 必须先于 OSError 捕获。
            try:
                body = rejection.read()
            except OSError:
                raise _stop_failed() from None
            finally:
                rejection.close()
            rejected = True
        except OSError:
            raise _stop_failed() from None
        try:
            payload: object = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise _stop_failed() from None
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            raise _stop_failed()
        if payload.get("id") != request_id:
            raise _stop_failed()
        error = payload.get("error")
        if isinstance(error, dict):
            raise _RpcRejected(error.get("code"), error.get("message"))
        if rejected or "error" in payload or "result" not in payload:
            raise _stop_failed()
        return payload["result"]
