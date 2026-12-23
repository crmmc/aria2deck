from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace as dataclasses_replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from ..application.downloads.models import (
    BackendSubmissionResult,
    DownloadObservation,
    ObservedFile,
    Submission,
)
from ..domain.downloads import FETCH_CAPABILITY_HEADER, submission_pause_options
from ..domain.errors import DomainError, ErrorCode
from ..domain.settings import SystemSettings
from ..domain.torrents import rebuild_torrent_peer_payload, torrent_peer_candidates
from .http import PublicResolver, require_public_address, validate_public_url
from .security import CredentialManager

logger = logging.getLogger(__name__)

# 单个主机名的解析上限。提交侧的 tracker/webseed/node 列表里常混着已死的域名，
# 解析必须短线止损：一个死域名不能让整批磁力提交卡到 submission_timeout。
_HOST_RESOLVE_TIMEOUT_SECONDS = 3.0


def _uncertain(message: str = "aria2 提交结果无法确认") -> DomainError:
    return DomainError(ErrorCode.SUBMISSION_UNCERTAIN, message)


_MISSING = object()

# 原生 errorMessage 只用于日志：tracker 长 URL 会刷屏，截断后仍足够定因。
_OBSERVED_ERROR_MESSAGE_LIMIT = 500

# aria2 为磁力元数据下载生成的占位文件名（`[METADATA]<info hash>`），不是真名。
_METADATA_FILE_PREFIX = "[METADATA]"


class _RpcRejected(Exception):
    def __init__(self, code: object, message: object = None) -> None:
        super().__init__(code)
        self.code = code if isinstance(code, int) else -32603
        self.message = message if isinstance(message, str) else None

    @property
    def missing_gid(self) -> bool:
        # aria2 对「GID 不存在」和「secret 错误」都返回 code=1，只能靠 message 区分。
        return self.code == 1 and "not found" in (self.message or "").lower()

    @property
    def unauthorized(self) -> bool:
        # aria2 1.37 对 secret 配错返回 code=1 且 message="Unauthorized"（RpcMethod.cc:86）。
        return self.code == 1 and "unauthorized" in (self.message or "").lower()


async def _require_public_host(host: str, port: int, resolver: PublicResolver) -> None:
    normalized = host.rstrip(".").lower()
    if (
        not host
        or not normalized
        or any(not label for label in normalized.split("."))
        or host != host.strip()
        or any(ord(character) < 33 or ord(character) == 127 for character in host)
        or any(character in host for character in "\\/?#@[]")
        or normalized == "localhost"
        or normalized.endswith(".localhost")
    ):
        raise DomainError(ErrorCode.PERMISSION_DENIED, "目标主机无效")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if ":" in host:
            raise DomainError(ErrorCode.PERMISSION_DENIED, "目标主机无效") from None
        try:
            await asyncio.wait_for(
                resolver.resolve(host, port), timeout=_HOST_RESOLVE_TIMEOUT_SECONDS
            )
        except DomainError:
            raise
        except TimeoutError:
            raise DomainError(ErrorCode.UPSTREAM_FAILURE, "目标域名解析超时") from None
        except (OSError, UnicodeError):
            # 超长 IDNA 标签让 getaddrinfo 抛 UnicodeError（ValueError 子类，不是 OSError）。
            raise DomainError(ErrorCode.UPSTREAM_FAILURE, "目标域名无法解析") from None
    else:
        require_public_address(host)


async def _resolves_to_public_host(host: str, port: int, resolver: PublicResolver) -> bool:
    """提交侧口径：主机不可用（私网，或解析失败/超时）一律只剔除该条目，不向上抛错。

    tracker/webseed/node 只是可选的对端提示，死域名必须只丢自己一条：
    让它冒泡成 upstream_failure 会把整批提交连活域名一起打死。
    """
    try:
        await _require_public_host(host, port, resolver)
    except DomainError as error:
        if error.code is not ErrorCode.PERMISSION_DENIED:
            # 只记主机名，不记完整 URI（可能含 passkey 等私有参数）。
            logger.debug("跳过无法解析的下载对端主机 %s（%s）", host, error.code)
        return False
    return True


def _is_http_url(value: str) -> bool:
    try:
        return urlsplit(value).scheme in {"http", "https"}
    except ValueError:
        return False


async def _valid_tracker(tracker: str, resolver: PublicResolver) -> bool:
    try:
        # bt-tracker 使用逗号分隔多个端点；候选项含逗号时必须拒绝，不能校验一部分却转发整串。
        if "," in tracker:
            return False
        parsed = urlsplit(tracker)
        host = parsed.hostname
        if parsed.scheme in {"http", "https"}:
            if host is None:
                return False
            validate_public_url(tracker)
            port = parsed.port if parsed.port is not None else (
                443 if parsed.scheme == "https" else 80
            )
        elif parsed.scheme == "udp":
            udp_port = parsed.port
            if (
                not host
                or udp_port is None
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                return False
            port = udp_port
        else:
            return False
        if not 1 <= port <= 65535:
            return False
        return await _resolves_to_public_host(host, port, resolver)
    except ValueError:
        return False
    except DomainError:
        # validate_public_url 只抛 PERMISSION_DENIED（协议/userinfo/fragment/localhost）。
        return False


def _peer_verdict(peer: str, verdict: bool | BaseException) -> bool:
    """gather(return_exceptions=True) 的逐条判定：DomainError 按剔除该条目处理，程序错误原样上抛。"""
    if not isinstance(verdict, BaseException):
        return verdict
    if not isinstance(verdict, DomainError):
        raise verdict
    # 只记主机名，不记完整 URI（可能含 passkey 等私有参数）。
    logger.warning(
        "剔除解析异常的下载对端主机 %s error_type=%s",
        urlsplit(peer).hostname or peer,
        type(verdict).__name__,
    )
    return False


async def _filter_trackers(
    trackers: tuple[str, ...], resolver: PublicResolver
) -> tuple[str, ...]:
    """并发校验并按首次出现顺序去重：N 个死域名的总耗时 ≈ 单次解析超时，不是 N 倍。"""
    unique = tuple(dict.fromkeys(trackers))
    verdicts = await asyncio.gather(
        *(_valid_tracker(tracker, resolver) for tracker in unique),
        return_exceptions=True,
    )
    return tuple(
        tracker
        for tracker, verdict in zip(unique, verdicts, strict=True)
        if _peer_verdict(tracker, verdict)
    )


async def _filter_webseeds(
    webseeds: tuple[str, ...], resolver: PublicResolver
) -> tuple[str, ...]:
    """webseed 只允许 HTTP(S)，其余校验复用 _valid_tracker 的完整 SSRF 判定链。"""
    eligible = tuple(webseed for webseed in dict.fromkeys(webseeds) if _is_http_url(webseed))
    verdicts = await asyncio.gather(
        *(_valid_tracker(webseed, resolver) for webseed in eligible),
        return_exceptions=True,
    )
    return tuple(
        webseed
        for webseed, verdict in zip(eligible, verdicts, strict=True)
        if _peer_verdict(webseed, verdict)
    )


async def _valid_node(host: str, port: int, resolver: PublicResolver) -> bool:
    if not 1 <= port <= 65535:
        return False
    return await _resolves_to_public_host(host, port, resolver)


async def _filter_nodes(
    nodes: tuple[tuple[str, int], ...], resolver: PublicResolver
) -> tuple[tuple[str, int], ...]:
    unique = tuple(dict.fromkeys(nodes))
    verdicts = await asyncio.gather(
        *(_valid_node(host, port, resolver) for host, port in unique),
        return_exceptions=True,
    )
    return tuple(
        node
        for node, verdict in zip(unique, verdicts, strict=True)
        if _peer_verdict(node[0], verdict)
    )


async def _sanitize_torrent(payload: str, resolver: PublicResolver) -> str:
    trackers, webseeds, nodes = torrent_peer_candidates(payload)
    valid_trackers, valid_webseeds, valid_nodes = await asyncio.gather(
        _filter_trackers(trackers, resolver),
        _filter_webseeds(webseeds, resolver),
        _filter_nodes(nodes, resolver),
        return_exceptions=True,
    )
    if (
        isinstance(valid_trackers, BaseException)
        or isinstance(valid_webseeds, BaseException)
        or isinstance(valid_nodes, BaseException)
    ):
        # 三路 filter 都已逐条兜底，再穿出只能是程序错误：fail closed，不伪装成空列表提交。
        raise DomainError(ErrorCode.UPSTREAM_FAILURE, "种子下载源校验失败")
    return rebuild_torrent_peer_payload(
        payload, trackers=valid_trackers, webseeds=valid_webseeds, nodes=valid_nodes
    )


class Aria2SubmissionClient:
    def __init__(
        self,
        *,
        settings: Callable[[], SystemSettings],
        credentials: CredentialManager,
        internal_base_url: str,
        download_directory: Path,
        timeout_seconds: float = 10.0,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.internal_base_url = internal_base_url.rstrip("/")
        self.download_directory = download_directory
        # aria2 的 `files[].path` 是 `dir + "/" + 名字`，dir 由平台设为 `{下载根}/{attempt_id}`；
        # 统一成 posix 分隔符后按此前缀裁出清单用的相对路径（Windows 下两侧都可能带反斜杠）。
        self._download_prefix = f"{str(download_directory).replace('\\', '/').rstrip('/')}/"
        self.timeout_seconds = timeout_seconds
        self.clock_ms = clock_ms
        # 空闲时生命周期循环每 2 秒探测一次版本；每次新建会话等于每轮重开一条 TCP。
        # 会话惰性创建、同事件循环内复用，由 close() 在关闭流程里释放。
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def _http_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            if self._closed:
                raise _uncertain("aria2 连接失败")
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds)
            )
        return self._session

    async def close(self) -> None:
        """释放共享会话；关闭后本客户端不再承担任何调用（重连会留下无人回收的连接池）。"""
        self._closed = True
        session = self._session
        self._session = None
        if session is not None:
            await session.close()

    async def _call(
        self,
        settings: SystemSettings,
        method: str,
        params: list[object],
        *,
        authenticate: bool = True,
    ) -> object:
        request_id = f"v2:{uuid.uuid4().hex}"
        actual_params = list(params)
        secret = settings.aria2_rpc_secret
        if authenticate and secret is not None:
            actual_params.insert(0, f"token:{secret}")
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": actual_params,
        }
        try:
            async with self._http_session().post(settings.aria2_rpc_url, json=body) as response:
                raw = await response.read()
                if response.status != 200:
                    # aria2 对 JSON-RPC 方法级错误（如 GID 不存在、结果未完成）也返回非 200：
                    # 按协议解析 error，让 missing_ok 等方法级语义生效，不误判为传输故障。
                    try:
                        error_payload: object = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        logger.warning(
                            "aria2 非 200 响应无法解析 method=%s status=%s raw=%r",
                            method,
                            response.status,
                            raw[:200],
                        )
                        raise _uncertain("aria2 返回了无法解析的响应") from None
                    if not isinstance(error_payload, dict):
                        logger.warning(
                            "aria2 非 200 响应不是协议对象 method=%s status=%s raw=%r",
                            method,
                            response.status,
                            raw[:200],
                        )
                        raise _uncertain("aria2 返回了无法确认的响应")
                    error = error_payload.get("error")
                    if (
                        isinstance(error, dict)
                        and error_payload.get("jsonrpc") == "2.0"
                        and error_payload.get("id") == request_id
                    ):
                        code = error.get("code")
                        raise _RpcRejected(code, error.get("message"))
                    logger.warning(
                        "aria2 非 200 响应缺少协议字段 method=%s status=%s raw=%r",
                        method,
                        response.status,
                        raw[:200],
                    )
                    raise _uncertain("aria2 返回了无法确认的响应")
        except (TimeoutError, aiohttp.ClientError, OSError) as transport_error:
            logger.warning(
                "aria2 传输异常 method=%s error_type=%s error=%s",
                method,
                type(transport_error).__name__,
                transport_error,
            )
            raise _uncertain("aria2 连接失败") from None
        try:
            payload: object = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise _uncertain("aria2 返回了无效响应") from None
        if (
            not isinstance(payload, dict)
            or payload.get("jsonrpc") != "2.0"
            or payload.get("id") != request_id
        ):
            raise _uncertain("aria2 响应身份不匹配")
        error = payload.get("error")
        if isinstance(error, dict):
            raise _RpcRejected(error.get("code"), error.get("message"))
        if "result" not in payload:
            raise _uncertain("aria2 响应缺少结果")
        return payload["result"]

    def _internal_uri(self, *, attempt_id: int, source_index: int) -> str:
        return f"{self.internal_base_url}/api/v2/internal/fetch/{attempt_id}/{source_index}"

    def _call_spec(self, submission: Submission, trackers: tuple[str, ...]) -> dict[str, object]:
        source = submission.source
        options: dict[str, object] = dict(submission_pause_options(source.kind))
        options["gid"] = submission.gid
        options["dir"] = str(self.download_directory / str(submission.attempt_id))
        if source.kind in {"magnet", "torrent"}:
            options["bt-stop-timeout"] = str(self.settings().aria2_bt_stop_timeout_seconds)
            # 平台在下载完成后立即入库，不做种，避免 aria2 长期停留 active。
            options["seed-time"] = "0"
        if trackers and source.kind in {"magnet", "torrent"}:
            options["bt-tracker"] = ",".join(trackers)
        if source.kind == "torrent":
            # 选择子集下载完成后由 aria2 移除未选中文件（沿用旧版生产配置验证过的行为），
            # 否则未选中占位会被扫描计入入库内容。
            options["bt-remove-unselected-file"] = "true"
        params: list[object]
        if source.kind == "http":
            raw_uris = source.payload.get("uris")
            if not isinstance(raw_uris, list) or not raw_uris or not all(
                isinstance(uri, str) for uri in raw_uris
            ):
                raise DomainError(ErrorCode.INVALID_STATE, "HTTP 下载来源数据无效")
            uris = [
                self._internal_uri(attempt_id=submission.attempt_id, source_index=index)
                for index in range(len(raw_uris))
            ]
            options["out"] = source.display_name
            if isinstance(source.options.get("max-connection-per-server"), int):
                options["max-connection-per-server"] = str(
                    source.options["max-connection-per-server"]
                )
            capability = self.credentials.sign_download_fetch(
                attempt_id=submission.attempt_id, source_index=0
            )
            options["header"] = [f"{FETCH_CAPABILITY_HEADER}: {capability}"]
            params = [uris, options]
            method = "aria2.addUri"
        elif source.kind == "magnet":
            uri = source.payload.get("uri")
            if not isinstance(uri, str):
                raise DomainError(ErrorCode.INVALID_STATE, "Magnet 下载来源数据无效")
            # 用户级 out / max-connection-per-server 透传给 aria2（A9，旧版 magnet 路径同位）。
            if isinstance(source.options.get("out"), str):
                options["out"] = source.options["out"]
            if isinstance(source.options.get("max-connection-per-server"), int):
                options["max-connection-per-server"] = str(
                    source.options["max-connection-per-server"]
                )
            params = [[uri], options]
            method = "aria2.addUri"
        elif source.kind == "torrent":
            torrent = source.payload.get("torrent")
            if not isinstance(torrent, str):
                raise DomainError(ErrorCode.INVALID_STATE, "种子下载来源数据无效")
            if source.selected_file_indexes:
                options["select-file"] = ",".join(
                    str(index) for index in source.selected_file_indexes
                )
            params = [torrent, [], options]
            method = "aria2.addTorrent"
        else:
            raise DomainError(ErrorCode.INVALID_STATE, "下载来源类型无效")
        secret = self.settings().aria2_rpc_secret
        if secret is not None:
            params.insert(0, f"token:{secret}")
        return {"methodName": method, "params": params}

    async def submit_many(
        self, submissions: list[Submission], *, trackers: tuple[str, ...]
    ) -> list[BackendSubmissionResult]:
        if not submissions:
            return []
        settings = self.settings()
        resolver = PublicResolver()
        try:
            has_bittorrent = any(
                submission.source.kind in {"magnet", "torrent"}
                for submission in submissions
            )
            valid_trackers = (
                await _filter_trackers(trackers, resolver) if has_bittorrent else ()
            )
            calls: list[dict[str, object]] = []
            for submission in submissions:
                if submission.source.kind == "torrent":
                    torrent = submission.source.payload.get("torrent")
                    if isinstance(torrent, str):
                        cleaned = await _sanitize_torrent(torrent, resolver)
                        submission = dataclasses_replace(
                            submission,
                            source=dataclasses_replace(
                                submission.source,
                                payload={**submission.source.payload, "torrent": cleaned},
                            ),
                        )
                calls.append(self._call_spec(submission, valid_trackers))
        finally:
            await resolver.close()
        try:
            result = await self._call(settings, "system.multicall", [calls], authenticate=False)
        except _RpcRejected:
            raise _uncertain("aria2 批量提交被拒绝") from None
        if not isinstance(result, list) or len(result) != len(submissions):
            raise _uncertain("aria2 批量响应数量不匹配")
        replies: list[BackendSubmissionResult] = []
        for submission, item in zip(submissions, result, strict=True):
            if isinstance(item, dict):
                code = item.get("code")
                if not isinstance(code, int):
                    raise _uncertain("aria2 批量错误响应无效")
                message = item.get("message")
                logger.warning(
                    "aria2 批量提交子项被拒绝 gid=%s code=%s message=%s",
                    submission.gid,
                    code,
                    message[:_OBSERVED_ERROR_MESSAGE_LIMIT] if isinstance(message, str) else "",
                )
                replies.append(
                    BackendSubmissionResult(False, error_code=f"aria2_{code}")
                )
            elif (
                isinstance(item, list)
                and len(item) == 1
                and isinstance(item[0], str)
                and item[0] == submission.gid
            ):
                replies.append(BackendSubmissionResult(True, gid=item[0]))
            else:
                raise _uncertain("aria2 批量响应身份不匹配")
        return replies

    async def confirm(self, *, gid: str) -> bool:
        try:
            result = await self._call(self.settings(), "aria2.tellStatus", [gid])
        except _RpcRejected:
            return False
        return isinstance(result, dict) and result.get("gid") == gid

    async def version(
        self, *, url: str | None = None, secret: str | None = None
    ) -> tuple[str, list[str]]:
        """aria2.getVersion：连接测试用，失败统一抛 DomainError（不可达/认证失败/超时）。

        传入表单值时用请求值探测（不落库）；None 表示沿用当前配置。
        """
        settings = self.settings()
        if url is not None or secret is not None:
            settings = dataclasses_replace(
                settings,
                aria2_rpc_url=url if url is not None else settings.aria2_rpc_url,
                aria2_rpc_secret=secret if secret is not None else settings.aria2_rpc_secret,
            )
        try:
            result = await self._call(settings, "aria2.getVersion", [])
        except _RpcRejected as error:
            if error.unauthorized:
                # test_aria2 只看 code 分流 reason，不展示该文案。
                raise DomainError(
                    ErrorCode.INVALID_CREDENTIALS, "aria2 拒绝了 RPC Secret（连接测试请求被拒绝）"
                ) from None
            raise _uncertain("aria2 连接测试请求被拒绝") from None
        if not isinstance(result, dict):
            raise _uncertain("aria2 版本响应无效")
        version = result.get("version")
        if not isinstance(version, str):
            raise _uncertain("aria2 版本响应无效")
        features_value = result.get("enabledFeatures")
        features = (
            [item for item in features_value if isinstance(item, str)]
            if isinstance(features_value, list)
            else []
        )
        return version, features

    async def stop(self, *, gid: str) -> None:
        settings = self.settings()
        try:
            result = await self._call(settings, "aria2.forceRemove", [gid])
            if result != gid:
                raise DomainError(ErrorCode.INVALID_STATE, "aria2 下载停止结果尚未确认")
            return
        except _RpcRejected as error:
            # GID 已不在 aria2（如重启丢会话）：没有东西可停，视为已停止。
            if error.missing_gid:
                return
        try:
            observed = await self._call(settings, "aria2.tellStatus", [gid])
        # 变量名刻意不同于上一处：mypy --warn-unreachable 对同名 except 变量误报不可达。
        except _RpcRejected as rejection:
            if rejection.missing_gid:
                return
            raise DomainError(ErrorCode.INVALID_STATE, "aria2 下载停止结果尚未确认") from None
        if not isinstance(observed, dict) or observed.get("status") not in {
            "removed",
            "complete",
            "error",
        }:
            raise DomainError(ErrorCode.INVALID_STATE, "aria2 下载停止结果尚未确认")


    @staticmethod
    def _unavailable() -> DomainError:
        return DomainError(ErrorCode.RPC_UNAVAILABLE, "aria2 暂时不可用")

    async def _lifecycle_call(
        self, method: str, params: list[object], *, missing_ok: bool = False
    ) -> object | None:
        try:
            return await self._call(self.settings(), method, params)
        except _RpcRejected as error:
            if missing_ok and error.missing_gid:
                return _MISSING
            # 与 stop() 同口径：只有「not found」才是 GID 缺失；Unauthorized 等 code=1 拒绝
            # 按 RPC_UNAVAILABLE 上抛，否则 secret 配错会让全部活跃任务被判 aria2_gid_missing 并删目录。
            # aria2 的拒绝 message 是协议文本（Unauthorized / <gid> is not found），不含 secret。
            logger.warning(
                "aria2 拒绝请求 method=%s code=%s message=%s",
                method,
                error.code,
                (error.message or "")[:200],
            )
            raise self._unavailable() from None
        except DomainError as error:
            # 用户级文案固定，原始异常细节只进日志。
            logger.warning(
                "aria2 调用失败按不可用处理 method=%s code=%s error=%s",
                method,
                error.code,
                error,
            )
            raise self._unavailable() from None

    @staticmethod
    def _number(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, str | int):
            raise Aria2SubmissionClient._unavailable()
        try:
            number = int(value)
        except ValueError:
            raise Aria2SubmissionClient._unavailable() from None
        if number < 0:
            raise Aria2SubmissionClient._unavailable()
        return number

    @staticmethod
    def _gids(value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, list) or not all(
            isinstance(gid, str) and gid for gid in value
        ):
            raise Aria2SubmissionClient._unavailable()
        return tuple(value)

    def _parse_snapshot(
        self, result: object, gid: str, attempt_id: int
    ) -> DownloadObservation:
        if not isinstance(result, dict) or result.get("gid") != gid:
            raise self._unavailable()
        status = result.get("status")
        if status not in {"active", "waiting", "paused", "complete", "error", "removed"}:
            raise self._unavailable()
        raw_files = result.get("files", [])
        if not isinstance(raw_files, list):
            raise self._unavailable()
        prefix = f"{self._download_prefix}{attempt_id}/"
        files: list[ObservedFile] = []
        for item in raw_files:
            if not isinstance(item, dict):
                raise self._unavailable()
            raw_path = item.get("path", "")
            if not isinstance(raw_path, str):
                raise self._unavailable()
            selected = item.get("selected", "true")
            if selected not in {"true", "false", True, False}:
                raise self._unavailable()
            total_bytes = self._number(item.get("length", "0"))
            completed_bytes = self._number(item.get("completedLength", "0"))
            # dir 是平台设的，路径不在本次尝试目录下只可能是 aria2 报告异常或任务串了：
            # 不猜、不转换，整条剔除（清单宁缺勿错，缺文件会在入库校验时暴露）。
            normalized = raw_path.replace("\\", "/")
            relpath = normalized[len(prefix) :] if normalized.startswith(prefix) else ""
            if not relpath:
                logger.warning(
                    "观测文件路径不在任务目录下，已剔除 gid=%s attempt_id=%s path=%s",
                    gid,
                    attempt_id,
                    raw_path[:200],
                )
                continue
            files.append(
                ObservedFile(
                    name=relpath.rsplit("/", 1)[-1],
                    total_bytes=total_bytes,
                    completed_bytes=completed_bytes,
                    selected=selected in {"true", True},
                    relpath=relpath,
                )
            )
        following_value = result.get("following")
        following: tuple[str, ...]
        if isinstance(following_value, str):
            following = (following_value,) if following_value else ()
        else:
            following = self._gids(following_value)
        return DownloadObservation(
            gid=gid,
            observed_at_ms=self.clock_ms(),
            status=status,
            total_length=self._number(result.get("totalLength", "0")),
            completed_length=self._number(result.get("completedLength", "0")),
            download_speed=self._number(result.get("downloadSpeed", "0")),
            upload_speed=self._number(result.get("uploadSpeed", "0")),
            peer_count=self._number(result.get("numPeers", "0")),
            connection_count=self._number(result.get("connections", "0")),
            files=tuple(files),
            followed_by=self._gids(result.get("followedBy")),
            following=following,
            name=self._observed_name(result, files),
            error_code=self._observed_error_code(result),
            error_message=self._observed_error_message(result),
        )

    @staticmethod
    def _observed_error_code(result: dict[str, object]) -> str | None:
        # 无错恒 "0"，按无原生码处理；异常形态不拖垮整份观测。
        raw = result.get("errorCode")
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            raw = str(raw)
        if not isinstance(raw, str) or raw == "0":
            return None
        if not 1 <= len(raw) <= 3 or not raw.isascii() or not raw.isdigit():
            return None
        return raw

    @staticmethod
    def _observed_error_message(result: dict[str, object]) -> str:
        # 原文可能带 tracker 长 URL，截断到固定长度供日志排障使用。
        raw = result.get("errorMessage")
        return raw[:_OBSERVED_ERROR_MESSAGE_LIMIT] if isinstance(raw, str) else ""

    @staticmethod
    def _observed_name(
        result: dict[str, object], files: list[ObservedFile]
    ) -> str | None:
        """真实下载名：优先 bittorrent.info.name（man：magnet 元数据任务没有该键）。

        名字只用于展示，异常形态不得让整份观测变成 rpc_unavailable，所以这里宽松取值。
        多文件时 files[0] 只是内层文件名（不是任务名），不拿来当名字；
        `[METADATA]` 前缀是 aria2 的元数据占位文件，也不是真名。
        """
        torrent = result.get("bittorrent")
        if isinstance(torrent, dict):
            info = torrent.get("info")
            if isinstance(info, dict):
                info_name = info.get("name")
                if isinstance(info_name, str) and info_name:
                    return info_name
        if len(files) != 1:
            return None
        only = files[0].name
        return None if only.startswith(_METADATA_FILE_PREFIX) else only

    async def snapshot(self, *, gid: str, attempt_id: int) -> DownloadObservation | None:
        result = await self._lifecycle_call("aria2.tellStatus", [gid], missing_ok=True)
        if result is _MISSING:
            return None
        return self._parse_snapshot(result, gid, attempt_id)

    async def unpause(self, *, gid: str) -> None:
        if await self._lifecycle_call("aria2.unpause", [gid]) != gid:
            raise self._unavailable()

    async def remove_result(self, *, gid: str) -> None:
        result = await self._lifecycle_call(
            "aria2.removeDownloadResult", [gid], missing_ok=True
        )
        if result is not _MISSING and result != "OK":
            raise self._unavailable()

    @staticmethod
    def _live_gid(item: object) -> str:
        """枚举在跑 GID 只认 gid 本身：文件路径必须绑定 attempt 才有相对路径，这里不解析文件。"""
        if not isinstance(item, dict) or not isinstance(item.get("gid"), str):
            raise Aria2SubmissionClient._unavailable()
        return str(item["gid"])

    async def list_live_gids(self) -> list[str]:
        """列出 aria2 正在跑/待跑的 GID。

        只读 gid 一个字段：完整观测需要 attempt 上下文（目录前缀），枚举场景没有。
        """
        active = await self._lifecycle_call("aria2.tellActive", [])
        if not isinstance(active, list):
            raise self._unavailable()
        gids = [self._live_gid(item) for item in active if isinstance(item, dict)]
        if len(gids) != len(active):
            raise self._unavailable()
        offset = 0
        while True:
            waiting = await self._lifecycle_call("aria2.tellWaiting", [offset, 1000])
            if not isinstance(waiting, list):
                raise self._unavailable()
            parsed = [self._live_gid(item) for item in waiting if isinstance(item, dict)]
            if len(parsed) != len(waiting):
                raise self._unavailable()
            gids.extend(parsed)
            if len(waiting) < 1000:
                return list(dict.fromkeys(gids))
            offset += len(waiting)

    async def listen(self, on_gid: Callable[[str], Awaitable[None]]) -> None:
        settings = self.settings()
        parsed = urlsplit(settings.aria2_rpc_url)
        if parsed.scheme not in {"http", "https"}:
            raise self._unavailable()
        url = urlunsplit(("wss" if parsed.scheme == "https" else "ws", parsed.netloc, parsed.path, parsed.query, ""))
        methods = {
            "aria2.onDownloadStart",
            "aria2.onDownloadPause",
            "aria2.onDownloadStop",
            "aria2.onDownloadComplete",
            "aria2.onDownloadError",
            "aria2.onBtDownloadComplete",
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                    url, timeout=aiohttp.ClientWSTimeout(ws_close=self.timeout_seconds)
                ) as socket:
                    async for message in socket:
                        if message.type is aiohttp.WSMsgType.ERROR:
                            raise self._unavailable()
                        if message.type is not aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            payload: object = json.loads(message.data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(payload, dict) or payload.get("method") not in methods:
                            continue
                        params = payload.get("params")
                        if not isinstance(params, list) or not params:
                            continue
                        event = params[0]
                        if not isinstance(event, dict) or not isinstance(event.get("gid"), str):
                            continue
                        await on_gid(event["gid"])
        except (TimeoutError, aiohttp.ClientError, OSError):
            raise self._unavailable() from None
