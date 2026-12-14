from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, cast
from urllib.parse import SplitResult, urlsplit

from .errors import DomainError, ErrorCode

SECRET_MASK = "********"  # noqa: S105  # 掩码不是密钥
DEFAULT_SITE_TITLE = "Aria2Deck"
# Nginx 下载连接限制：总量与各分档 0=不限，匿名池 0=全面拒绝匿名下载。
DOWNLOAD_CONNECTION_LIMIT_KEYS = (
    "total_connections",
    "per_link_connections",
    "per_ip_connections",
    "anonymous_total_connections",
    "anonymous_per_ip_connections",
    "anonymous_per_file_connections",
)
DEFAULT_DOWNLOAD_CONNECTION_LIMITS: tuple[tuple[str, int], ...] = (
    ("total_connections", 100),
    ("per_link_connections", 8),
    ("per_ip_connections", 16),
    ("anonymous_total_connections", 40),
    ("anonymous_per_ip_connections", 4),
    ("anonymous_per_file_connections", 2),
)
_RATE_LIMIT_FIELDS = (
    "account_security_rate_limit",
    "authenticated_api_rate_limit",
    "public_api_rate_limit",
    "share_access_rate_limit",
    "create_task_rate_limit",
    "create_torrent_rate_limit",
    "create_pack_rate_limit",
    "aria2_connection_test_rate_limit",
    "rpc_rate_limit",
    "file_search_rate_limit",
    "create_share_rate_limit",
)
# 打包压缩线程数设置：正值是线程数，0 与负值是「逻辑核数加该值」，最少 1 个线程。
PACK_COMPRESSION_THREADS_MIN = -1024
PACK_COMPRESSION_THREADS_MAX = 256


@dataclass(frozen=True, slots=True)
class SystemSettings:
    site_title: str = DEFAULT_SITE_TITLE
    max_task_size: int = 100 * 1024**3
    min_free_disk: int = 1024**3
    aria2_rpc_url: str = "http://127.0.0.1:6800/jsonrpc"
    aria2_rpc_secret: str | None = field(default=None, repr=False)
    # BT 停滞停止超时：默认两天。aria2 语义是下载速度连续为 0 超过该时长即终止任务。
    aria2_bt_stop_timeout_seconds: int = 172800
    pack_format: str = "zip"
    pack_compression_level: int = 3
    pack_compression_threads: int = 0
    ws_reconnect_max_delay_seconds: int = 30
    ws_reconnect_jitter_seconds: int = 1
    ws_reconnect_factor: int = 2
    history_retention_days: int = 30
    tracker_fixed_list: tuple[str, ...] = ()
    tracker_remote_urls: tuple[str, ...] = ()
    tracker_refresh_interval_minutes: int = 0
    download_connection_limits: dict[str, int] = field(default_factory=dict)
    account_security_rate_limit: int = 10
    authenticated_api_rate_limit: int = 600
    public_api_rate_limit: int = 300
    share_access_rate_limit: int = 30
    create_task_rate_limit: int = 60
    create_torrent_rate_limit: int = 30
    create_pack_rate_limit: int = 30
    aria2_connection_test_rate_limit: int = 10
    rpc_rate_limit: int = 600
    file_search_rate_limit: int = 120
    create_share_rate_limit: int = 60
    updated_at_ms: int = 0

    def __post_init__(self) -> None:
        if not 1 <= len(self.site_title) <= 100 or "\x00" in self.site_title:
            raise DomainError(ErrorCode.INVALID_INPUT, "站点标题长度或内容无效")
        if not 0 <= self.max_task_size <= 2**63 - 1:
            raise DomainError(ErrorCode.INVALID_INPUT, "单任务大小上限无效")
        if not 0 <= self.min_free_disk <= 2**63 - 1:
            raise DomainError(ErrorCode.INVALID_INPUT, "磁盘保留空间无效")
        _validate_http_url(self.aria2_rpc_url, "aria2 RPC 地址无效")
        if self.aria2_rpc_secret is not None and not 1 <= len(self.aria2_rpc_secret) <= 4096:
            raise DomainError(ErrorCode.INVALID_INPUT, "aria2 RPC 密钥长度无效")
        if not 1 <= self.aria2_bt_stop_timeout_seconds <= 604800:
            raise DomainError(ErrorCode.INVALID_INPUT, "BT 停止超时时间无效")
        if self.pack_format not in {"zip", "tar.zst"}:
            raise DomainError(ErrorCode.INVALID_INPUT, "打包格式无效")
        # 等级上限按格式：zlib 只接受 0 到 9，zstd 接受 0 到 22。
        level_max = 9 if self.pack_format == "zip" else 22
        if not 0 <= self.pack_compression_level <= level_max:
            raise DomainError(
                ErrorCode.INVALID_INPUT,
                f"{self.pack_format} 打包压缩级别必须在 0 到 {level_max} 之间",
            )
        if not PACK_COMPRESSION_THREADS_MIN <= self.pack_compression_threads <= PACK_COMPRESSION_THREADS_MAX:
            raise DomainError(
                ErrorCode.INVALID_INPUT,
                f"打包压缩线程数必须在 {PACK_COMPRESSION_THREADS_MIN} 到 {PACK_COMPRESSION_THREADS_MAX} 之间",
            )
        if not 1 <= self.ws_reconnect_max_delay_seconds <= 300:
            raise DomainError(ErrorCode.INVALID_INPUT, "WebSocket 最大重连延迟无效")
        if not 0 <= self.ws_reconnect_jitter_seconds <= 30:
            raise DomainError(ErrorCode.INVALID_INPUT, "WebSocket 重连抖动无效")
        if not 1 <= self.ws_reconnect_factor <= 10:
            raise DomainError(ErrorCode.INVALID_INPUT, "WebSocket 重连倍数无效")
        if not 1 <= self.history_retention_days <= 3650:
            raise DomainError(ErrorCode.INVALID_INPUT, "历史保留天数无效")
        if self.tracker_refresh_interval_minutes != 0 and not 5 <= self.tracker_refresh_interval_minutes <= 10080:
            raise DomainError(ErrorCode.INVALID_INPUT, "Tracker 刷新间隔无效")
        if len(self.tracker_fixed_list) + len(self.tracker_remote_urls) > 5000:
            raise DomainError(ErrorCode.INVALID_INPUT, "Tracker 数量不能超过 5000")
        for tracker in self.tracker_fixed_list:
            _validate_tracker(tracker)
        for url in self.tracker_remote_urls:
            _validate_http_url(url, "Tracker 远程地址无效")
        for key, value in self.download_connection_limits.items():
            if key not in DOWNLOAD_CONNECTION_LIMIT_KEYS or not 0 <= value <= 1000:
                raise DomainError(ErrorCode.INVALID_INPUT, "下载连接数配置无效")
        for name in _RATE_LIMIT_FIELDS:
            if not 1 <= getattr(self, name) <= 1_000_000:
                raise DomainError(ErrorCode.INVALID_INPUT, "限流配置必须介于 1 和 1000000 之间")
        if self.updated_at_ms < 0:
            raise DomainError(ErrorCode.INVALID_INPUT, "配置更新时间无效")


def _parse_url(value: str, message: str) -> SplitResult:
    try:
        parsed = urlsplit(value)
        _port = parsed.port
    except ValueError:
        raise DomainError(ErrorCode.INVALID_INPUT, message) from None
    return parsed


def _validate_http_url(value: str, message: str) -> None:
    parsed = _parse_url(value, message)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise DomainError(ErrorCode.INVALID_INPUT, message)


def _validate_tracker(value: str) -> None:
    if not 1 <= len(value) <= 2048 or any(character.isspace() for character in value):
        raise DomainError(ErrorCode.INVALID_INPUT, "Tracker 地址无效")
    parsed = _parse_url(value, "Tracker 地址无效")
    if parsed.scheme not in {"http", "https", "udp"} or not parsed.hostname:
        raise DomainError(ErrorCode.INVALID_INPUT, "Tracker 地址无效")


def resolve_pack_compression_threads(value: int, cpu_count: int | None) -> int:
    """设置值换算成 zstd 工作线程数，库只收到正数。

    `value > 0` 是线程数本身；`value <= 0` 是逻辑核数加该值，最低 1（核数未知按 1 算）。
    领域层不认识 `os.cpu_count`，核数由调用方传入。
    """
    if value > 0:
        return value
    return max(1, (cpu_count or 1) + value)


def normalize_site_title(value: str) -> str:
    return value.strip() or DEFAULT_SITE_TITLE


def normalize_string_list(values: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for raw in values:
        value = raw.strip()
        if value and value not in normalized:
            normalized.append(value)
    return tuple(normalized)


def apply_settings_patch(
    current: SystemSettings, changes: Mapping[str, object]
) -> SystemSettings:
    allowed = set(SystemSettings.__dataclass_fields__) - {"updated_at_ms"}
    if any(key not in allowed for key in changes):
        raise DomainError(ErrorCode.INVALID_INPUT, "配置包含未知字段")
    normalized = {key: value for key, value in changes.items() if value is not None}
    if normalized.get("aria2_rpc_secret") == SECRET_MASK:
        normalized.pop("aria2_rpc_secret")
    if "site_title" in normalized:
        normalized["site_title"] = normalize_site_title(str(normalized["site_title"]))
    for name in ("tracker_fixed_list", "tracker_remote_urls"):
        if name in normalized:
            value = normalized[name]
            if not isinstance(value, list | tuple):
                raise DomainError(ErrorCode.INVALID_INPUT, "Tracker 列表格式无效")
            normalized[name] = normalize_string_list(value)
    return replace(current, **cast(Any, normalized))


def merge_trackers(*groups: tuple[str, ...]) -> tuple[str, ...]:
    """Merge fixed, remote and source trackers without changing their order."""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw in group:
            tracker = raw.strip()
            if not tracker:
                continue
            _validate_tracker(tracker)
            if tracker not in seen and len(merged) < 5000:
                seen.add(tracker)
                merged.append(tracker)
    return tuple(merged)


def effective_download_limits(config: Mapping[str, int]) -> dict[str, int]:
    """补全下载并发上限：未配置的键回落到默认值。"""
    return {key: int(config.get(key, default)) for key, default in DEFAULT_DOWNLOAD_CONNECTION_LIMITS}


def parse_tracker_text(text: str) -> tuple[str, ...]:
    """Read newline-delimited remote trackers; comments and bad lines are ignored."""
    values: list[str] = []
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        try:
            _validate_tracker(value)
        except DomainError:
            continue
        values.append(value)
    return tuple(values)
