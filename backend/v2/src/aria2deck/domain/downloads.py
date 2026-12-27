from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import overload
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from .content import validate_display_name
from .errors import DomainError, ErrorCode


class AttemptStatus(StrEnum):
    QUEUED = "queued"
    ACTIVE = "active"
    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class SubscriptionStatus(StrEnum):
    QUEUED = "queued"
    ACTIVE = "active"
    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class TaskCursor:
    created_at_ms: int
    id: int

    def encode(self) -> str:
        return f"{self.created_at_ms}:{self.id}"


def parse_task_cursor(value: str) -> TaskCursor:
    created_at, separator, task_id = value.partition(":")
    try:
        if (
            not separator
            or not created_at.isascii()
            or not created_at.isdigit()
            or not task_id.isascii()
            or not task_id.isdigit()
        ):
            raise ValueError
        cursor = TaskCursor(created_at_ms=int(created_at), id=int(task_id))
    except ValueError:
        raise DomainError(ErrorCode.INVALID_INPUT, "任务游标无效") from None
    if cursor.id < 1 or cursor.created_at_ms > 2**63 - 1 or cursor.id > 2**63 - 1:
        raise DomainError(ErrorCode.INVALID_INPUT, "任务游标无效")
    return cursor


ADMISSION_PAUSED = "admission_paused"
METADATA_ADMISSION_PAUSED = "metadata_admission_paused"
EXTERNAL_PAUSED = "external_paused"
SELECTION_PAUSED = "selection_paused"
SYSTEM_PAUSE_CODES = frozenset({ADMISSION_PAUSED, METADATA_ADMISSION_PAUSED})


@dataclass(frozen=True, slots=True)
class DownloadPreferences:
    auto_follow_bt: bool = True
    select_files_before_follow: bool = False
    keep_follow_source_torrent: bool = False


class FollowState(StrEnum):
    CREATING = "creating"
    FOLLOWED = "followed"
    FOLLOWING = "following"
    PENDING_SELECTION = "pending_selection"
    APPLYING_SELECTION = "applying_selection"
    NOT_TORRENT = "not_torrent"
    DELIVER_ONLY = "deliver_only"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class FollowAction(StrEnum):
    NOT_TORRENT = "not_torrent"
    DELIVER_ONLY = "deliver_only"
    CREATE_ALL = "create_all"
    CREATE_PENDING = "create_pending"


def decide_follow(
    *,
    torrent_valid: bool,
    file_count: int,
    preferences: DownloadPreferences,
) -> FollowAction:
    if not torrent_valid:
        return FollowAction.NOT_TORRENT
    if not preferences.auto_follow_bt:
        return FollowAction.DELIVER_ONLY
    if preferences.select_files_before_follow and file_count > 1:
        return FollowAction.CREATE_PENDING
    return FollowAction.CREATE_ALL

LIVE_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.QUEUED,
        AttemptStatus.ACTIVE,
        AttemptStatus.WAITING,
        AttemptStatus.PAUSED,
    }
)
LIVE_SUBSCRIPTION_STATUSES = frozenset(
    {
        SubscriptionStatus.QUEUED,
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.WAITING,
        SubscriptionStatus.PAUSED,
    }
)

_ATTEMPT_TRANSITIONS = {
    AttemptStatus.QUEUED: frozenset(
        {
            AttemptStatus.ACTIVE,
            AttemptStatus.WAITING,
            AttemptStatus.PAUSED,
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        }
    ),
    AttemptStatus.ACTIVE: frozenset(
        {
            AttemptStatus.WAITING,
            AttemptStatus.PAUSED,
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        }
    ),
    AttemptStatus.WAITING: frozenset(
        {
            AttemptStatus.QUEUED,
            AttemptStatus.ACTIVE,
            AttemptStatus.PAUSED,
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        }
    ),
    AttemptStatus.PAUSED: frozenset(
        {
            AttemptStatus.QUEUED,
            AttemptStatus.ACTIVE,
            AttemptStatus.WAITING,
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        }
    ),
    AttemptStatus.COMPLETED: frozenset(),
    AttemptStatus.FAILED: frozenset(),
    AttemptStatus.CANCELLED: frozenset(),
}
_SUBSCRIPTION_TRANSITIONS = {
    SubscriptionStatus.QUEUED: frozenset(
        {
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.WAITING,
            SubscriptionStatus.PAUSED,
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
            SubscriptionStatus.EXPIRED,
        }
    ),
    SubscriptionStatus.ACTIVE: frozenset(
        {
            SubscriptionStatus.WAITING,
            SubscriptionStatus.PAUSED,
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
        }
    ),
    SubscriptionStatus.WAITING: frozenset(
        {
            SubscriptionStatus.QUEUED,
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.PAUSED,
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
            SubscriptionStatus.EXPIRED,
        }
    ),
    SubscriptionStatus.PAUSED: frozenset(
        {
            SubscriptionStatus.QUEUED,
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.WAITING,
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
            SubscriptionStatus.EXPIRED,
        }
    ),
    SubscriptionStatus.COMPLETED: frozenset({SubscriptionStatus.EXPIRED}),
    SubscriptionStatus.FAILED: frozenset({SubscriptionStatus.EXPIRED}),
    SubscriptionStatus.CANCELLED: frozenset({SubscriptionStatus.EXPIRED}),
    SubscriptionStatus.EXPIRED: frozenset(),
}


def transition_attempt(current: AttemptStatus, target: AttemptStatus) -> AttemptStatus:
    if current == target:
        return current
    if target not in _ATTEMPT_TRANSITIONS[current]:
        raise DomainError(ErrorCode.INVALID_STATE, "下载尝试不允许该状态转换")
    return target


def transition_subscription(
    current: SubscriptionStatus, target: SubscriptionStatus
) -> SubscriptionStatus:
    if current == target:
        return current
    if target not in _SUBSCRIPTION_TRANSITIONS[current]:
        raise DomainError(ErrorCode.INVALID_STATE, "用户任务不允许该状态转换")
    return target


TERMINAL_SUBSCRIPTION_STATUSES = frozenset(
    {
        SubscriptionStatus.COMPLETED,
        SubscriptionStatus.FAILED,
        SubscriptionStatus.CANCELLED,
        SubscriptionStatus.EXPIRED,
    }
)

ATTEMPT_TERMINAL_TO_SUBSCRIPTION = {
    AttemptStatus.COMPLETED: SubscriptionStatus.COMPLETED,
    AttemptStatus.FAILED: SubscriptionStatus.FAILED,
    AttemptStatus.CANCELLED: SubscriptionStatus.CANCELLED,
}

_STATUS_LABELS = {
    SubscriptionStatus.QUEUED: "排队中",
    SubscriptionStatus.ACTIVE: "下载中",
    SubscriptionStatus.WAITING: "等待中",
    SubscriptionStatus.PAUSED: "已暂停",
    SubscriptionStatus.COMPLETED: "已完成",
    SubscriptionStatus.FAILED: "已失败",
    SubscriptionStatus.CANCELLED: "已取消",
    SubscriptionStatus.EXPIRED: "已过期",
}


def effective_task_status(
    subscription: SubscriptionStatus, attempt: AttemptStatus
) -> SubscriptionStatus:
    if subscription in TERMINAL_SUBSCRIPTION_STATUSES:
        return subscription
    return ATTEMPT_TERMINAL_TO_SUBSCRIPTION.get(attempt, subscription)


def task_status_label(
    status: SubscriptionStatus, *, ingestion_pending: bool = False
) -> str:
    if ingestion_pending and status in LIVE_SUBSCRIPTION_STATUSES:
        return "入库中"
    return _STATUS_LABELS[status]


# 无长度来源三段探测（GET → Range → HEAD）都拿不到长度时的拒绝文案，预检与测试共用。
UPSTREAM_SIZE_UNDECLARED = "上游服务器未声明文件大小，且不支持 Range 或 HEAD 探测，无法添加"

# error_code → 用户可见中文原因：RPC errorMessage 与 REST error_message 的唯一来源。
# 输入是受控 snake_case 码（DomainError 值 / aria2_{数字} / 生命周期标记），绝不落入
# 路径、URI 或异常原文；未收录的码一律通用文案，内部代号不出后端。
GENERIC_TASK_FAILURE_MESSAGE = "下载失败"
# 下载后端的技术细节不对用户展示：统一文案与统一对外码，
# 真实错误码只留在数据库 error_code 与后端日志，供排障使用。
BACKEND_TASK_FAILURE_MESSAGE = "服务器后端失败"
BACKEND_TASK_FAILURE_CODE = "backend_failure"

_TASK_FAILURE_MESSAGES: dict[str, str] = {
    # 会写到下载任务上的 DomainError 码。
    "upstream_failure": "上游下载失败",
    "download_unavailable": "下载不可用",
    "rpc_unavailable": BACKEND_TASK_FAILURE_MESSAGE,
    "aria2_rejected": BACKEND_TASK_FAILURE_MESSAGE,
    "task_too_large": "任务超出大小限制",
    "quota_exceeded": "存储配额不足",
    "physical_space_exceeded": "机器空间不足",
    "submission_uncertain": "提交结果不可确认",
    "submission_timeout": "提交超时，结果无法确认",
    "recovery_unsafe": "恢复不安全",
    "invalid_input": "输入无效",
    "invalid_state": "状态无效",
    "content_busy": "内容被占用",
    "stale_event": "下载事件已过期",
    # 生命周期与 aria2 观测产生的运行期码（lifecycle/recovery/下载观察）。
    "aria2_error": BACKEND_TASK_FAILURE_MESSAGE,
    "aria2_removed": BACKEND_TASK_FAILURE_MESSAGE,
    "aria2_gid_missing": BACKEND_TASK_FAILURE_MESSAGE,
    "ingestion_timeout": "下载完成后入库超时",
    "manifest_unavailable": "下载完成后无法核对文件清单，文件已保留在下载目录中，请联系管理员处理",
    "expired": "任务已过期",
    "handoff_invalid": "下载交接目标无效",
    # 系统暂停标记：不是失败原因，但会随暂停态显示在任务上。
    "admission_paused": "系统暂停期间任务未提交",
    "metadata_admission_paused": "系统暂停期间元数据未提交",
    "external_paused": "任务被外部暂停",
    "selection_paused": "等待选择文件",
    "follow_create_failed": "跟随 BT 下载创建失败",
    "follow_apply_failed": "跟随 BT 下载应用文件选择失败",
}


def task_failure_message(error_code: str | None) -> str:
    """error_code → 用户可见中文原因；无错误空串，未收录的码返回通用文案。"""
    if error_code is None:
        return ""
    message = _TASK_FAILURE_MESSAGES.get(error_code)
    if message is not None:
        return message
    if error_code.startswith("aria2_"):
        # 提交 fault、运行期观测与原生 errorCode 都不向用户暴露后端技术细节。
        return BACKEND_TASK_FAILURE_MESSAGE
    return GENERIC_TASK_FAILURE_MESSAGE


@overload
def public_error_code(error_code: str) -> str: ...


@overload
def public_error_code(error_code: None) -> None: ...


def public_error_code(error_code: str | None) -> str | None:
    """对外错误码：aria2 相关内部码统一泛化，真实码只留在数据库与后端日志。"""
    if error_code is not None and error_code.startswith("aria2_"):
        return BACKEND_TASK_FAILURE_CODE
    return error_code


def can_retry(status: SubscriptionStatus) -> bool:
    return status in {SubscriptionStatus.FAILED, SubscriptionStatus.CANCELLED}


def require_retryable(status: SubscriptionStatus) -> None:
    if not can_retry(status):
        raise DomainError(ErrorCode.INVALID_STATE, "只有失败或已取消的任务可以重试")


class RegistrationOutcome(StrEnum):
    CREATED = "created"
    JOINED_LIVE = "joined_live"
    ATTACHED_COMPLETED = "attached_completed"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class RegistrationDecision:
    outcome: RegistrationOutcome
    should_submit: bool


def decide_registration(
    *,
    attempt_status: AttemptStatus | None,
    subscription_status: SubscriptionStatus | None,
    content_available: bool,
    owns_content: bool,
) -> RegistrationDecision:
    if subscription_status in LIVE_SUBSCRIPTION_STATUSES:
        return RegistrationDecision(RegistrationOutcome.DUPLICATE, False)
    # 「拥有内容」的事实源是 user_files，不是订阅状态：删文件只解绑引用、不改写历史，
    # completed 订阅但已无文件时必须放行到重新挂载或重新下载。
    if subscription_status is SubscriptionStatus.COMPLETED and owns_content:
        return RegistrationDecision(RegistrationOutcome.DUPLICATE, False)
    if content_available:
        return RegistrationDecision(RegistrationOutcome.ATTACHED_COMPLETED, False)
    if attempt_status in LIVE_ATTEMPT_STATUSES:
        return RegistrationDecision(RegistrationOutcome.JOINED_LIVE, False)
    return RegistrationDecision(RegistrationOutcome.CREATED, True)


@dataclass(frozen=True, slots=True)
class CancellationDecision:
    release_reserved: int
    stop_attempt: bool
    attempt_status: AttemptStatus | None


def plan_cancellation(
    status: SubscriptionStatus,
    *,
    remaining_subscriptions: int,
    reserved_bytes: int,
) -> CancellationDecision:
    if status not in LIVE_SUBSCRIPTION_STATUSES:
        raise DomainError(ErrorCode.INVALID_STATE, "终态任务不能重复取消")
    if remaining_subscriptions < 0 or reserved_bytes < 0:
        raise DomainError(ErrorCode.INVALID_INPUT, "订阅数量或预留空间无效")
    stop = remaining_subscriptions == 0
    return CancellationDecision(
        release_reserved=reserved_bytes,
        stop_attempt=stop,
        attempt_status=AttemptStatus.CANCELLED if stop else None,
    )


@dataclass(frozen=True, slots=True)
class NormalizedResource:
    kind: str
    canonical_uri: str
    resource_key: str
    display_uri: str
    info_hash: str | None = None


def _invalid_resource(message: str = "下载地址无效") -> DomainError:
    return DomainError(ErrorCode.INVALID_INPUT, message)


def _resource_key(kind: str, canonical_uri: str) -> str:
    digest = hashlib.sha256(f"{kind}\0{canonical_uri}".encode()).hexdigest()
    return f"{kind}:{digest}"


def _normalize_http(uri: str) -> NormalizedResource:
    try:
        parsed = urlsplit(uri)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise _invalid_resource() from None
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise _invalid_resource("仅支持 HTTP(S) 或 Magnet 下载地址")
    default_port = 443 if parsed.scheme == "https" else 80
    safe_netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        safe_netloc = f"{safe_netloc}:{port}"
    canonical = urlunsplit((parsed.scheme, safe_netloc, parsed.path or "/", parsed.query, ""))
    display = urlunsplit((parsed.scheme, safe_netloc, parsed.path or "/", "", ""))
    return NormalizedResource("http", canonical, _resource_key("http", canonical), display)


def _normalize_btih(value: str) -> str:
    """40 位 hex 与 32 位 Base32 都是同一个 20 字节 info hash，统一成小写 hex。"""
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return value.lower()
    if re.fullmatch(r"[0-9A-Z2-7]{32}", value):
        try:
            return base64.b32decode(value).hex()
        except binascii.Error:
            raise _invalid_resource("Magnet info-hash 无效") from None
    raise _invalid_resource("Magnet info-hash 无效")


def _normalize_magnet(uri: str) -> NormalizedResource:
    values = parse_qs(urlsplit(uri).query).get("xt", [])
    # 纯 v2（只有 btmh）没有 btih，这里明确不支持；btih + btmh 的混合磁力按 btih 进入 BT v1 路径。
    hashes = {
        _normalize_btih(value[9:])
        for value in values
        if value.lower().startswith("urn:btih:")
    }
    if not hashes:
        raise _invalid_resource("Magnet 缺少有效的 info-hash")
    if len(hashes) > 1:
        raise _invalid_resource("Magnet 包含多个不同的 info-hash")
    normalized_hash = hashes.pop()
    canonical = f"magnet:?xt=urn:btih:{normalized_hash}"
    return NormalizedResource(
        "magnet",
        canonical,
        bt_v1_metadata_key(normalized_hash),
        canonical,
        normalized_hash,
    )


def normalize_resource(uri: str) -> NormalizedResource:
    stripped = uri.strip()
    if not stripped or any(ord(character) < 32 for character in stripped):
        raise _invalid_resource()
    try:
        scheme = urlsplit(stripped).scheme.lower()
    except ValueError:
        raise _invalid_resource() from None
    if scheme == "magnet":
        return _normalize_magnet(stripped)
    if scheme == "ftp":
        raise _invalid_resource("不支持 FTP 下载")
    if scheme in {"http", "https"}:
        return _normalize_http(stripped)
    raise _invalid_resource("仅支持 HTTP(S)、Magnet 或种子下载")


def bt_v1_resource_key(info_hash: str, selected_file_indexes: object) -> str:
    """BT v1 内容任务的资源身份（种子任务与磁力入库后建的 BT 任务）：默认全部文件为 all，精确子集按升序索引。

    磁力元数据下载是另一个资源，见 `bt_v1_metadata_key`。
    """
    if not re.fullmatch(r"[0-9a-fA-F]{40}", info_hash):
        raise DomainError(ErrorCode.INVALID_INPUT, "种子 info-hash 无效")
    normalized_hash = info_hash.lower()
    if selected_file_indexes is None:
        return f"bt:v1:{normalized_hash}:all"
    if not isinstance(selected_file_indexes, list | tuple):
        raise DomainError(ErrorCode.INVALID_INPUT, "种子文件选择无效")
    indexes = list(selected_file_indexes)
    if not indexes or any(not isinstance(index, int) or index < 1 for index in indexes):
        raise DomainError(ErrorCode.INVALID_INPUT, "种子文件选择无效")
    if len(set(indexes)) != len(indexes):
        raise DomainError(ErrorCode.INVALID_INPUT, "种子文件选择不能重复")
    selection = ",".join(str(index) for index in sorted(indexes))
    return f"bt:v1:{normalized_hash}:selected:{selection}"


def pending_selection_resource_key(info_hash: str, user_id: int) -> str:
    normalized = bt_v1_resource_key(info_hash, None).removesuffix(":all")
    return f"{normalized}:pending:{user_id}"


def bt_v1_metadata_key(info_hash: str) -> str:
    """磁力元数据下载的资源身份：aria2 以 bt-metadata-only 只下元数据，与同 hash 的 BT 内容任务是两个下载。"""
    normalized = bt_v1_resource_key(info_hash, None).removesuffix(":all")
    return f"{normalized}:metadata"


def bt_lookup_keys(kind: str, info_hash: str, selected_file_indexes: object) -> tuple[str, ...]:
    """BT v1 资源的查询键：新键在前，升级前的旧键（magnet:<sha256> / torrent:<hash>:...）在后。

    旧键行被历史 attempt 的复合外键锁定，不改写；去重查询同时命中两代键，升级前后连续。
    磁力的新键是 metadata 后缀：升级前磁力用 all 键，不回查，重复提交建新任务，在途磁力由用户自行处理。
    """
    current = bt_v1_resource_key(info_hash, selected_file_indexes)
    if kind == "magnet":
        # 磁力只下元数据，与同 hash 的 BT 内容任务是两个资源：同 hash 的 BT 任务在跑也不挡磁力提交，
        # 元数据到手后由 plan() 决定加入哪个 BT 任务。
        current = bt_v1_metadata_key(info_hash)
        legacy = _resource_key("magnet", f"magnet:?xt=urn:btih:{info_hash.lower()}")
    elif kind == "torrent":
        legacy = f"torrent:{current.removeprefix('bt:v1:')}"
    else:
        raise DomainError(ErrorCode.INVALID_INPUT, "下载类型无效")
    return (current, legacy)


def derive_planned_gid(attempt_id: int, *, pepper: str) -> str:
    if attempt_id <= 0 or not pepper:
        raise DomainError(ErrorCode.INVALID_INPUT, "尝试 ID 或凭证密钥无效")
    return hmac.new(
        pepper.encode(), f"download-attempt:{attempt_id}".encode(), hashlib.sha256
    ).hexdigest()[:16]


def require_gid_match(attempt_id: int, *, expected: str, observed: str) -> None:
    if attempt_id <= 0 or not hmac.compare_digest(expected, observed):
        raise DomainError(ErrorCode.STALE_EVENT, "下载事件属于旧尝试，已忽略")


def reconciled_total_length(current: int | None, observed: int | None) -> int | None:
    if current is not None and current < 0 or observed is not None and observed < 0:
        raise DomainError(ErrorCode.INVALID_INPUT, "下载大小不能为负数")
    if current is None:
        return observed
    if observed is None:
        return current
    return max(current, observed)


def require_orphan_cleanup_safe(*, candidates_complete: bool) -> None:
    if not candidates_complete:
        raise DomainError(ErrorCode.RECOVERY_UNSAFE, "恢复候选不完整，禁止清理孤儿下载")


def submission_pause_options(kind: str) -> dict[str, str]:
    """提交时的准入策略：HTTP 与种子先暂停交给应用准入；磁力只下元数据并由 aria2 落盘。"""
    if kind == "http":
        return {"pause": "true", "pause-metadata": "true"}
    if kind == "magnet":
        # bt-metadata-only：aria2 拿到元数据即完成，不生成正片；bt-save-metadata：元数据以
        # <infohash>.torrent 落到 dir，应用 complete 后 _ingest 读到种子文件再由 plan() 建 BT 任务。
        # follow-torrent 只管 HTTP 下到的 .torrent，pause-metadata 暂停的是衍生下载，对磁力元数据都无效。
        return {"bt-metadata-only": "true", "bt-save-metadata": "true"}
    if kind == "torrent":
        return {"pause": "true"}
    raise DomainError(ErrorCode.INVALID_INPUT, "下载类型无效")


def _identity_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def http_resource_key(final_uris: Sequence[str], options: Mapping[str, object]) -> str:
    """HTTP 资源身份以预检后的最终 URL 列表为准；headers / http-user / http-passwd 参与身份。

    out 与 max-connection-per-server 不参与：同一资源换名或换连接数仍是同一下载。
    """
    identity = _identity_json(
        {
            "uris": list(final_uris),
            "headers": options.get("headers", {}),
            "http-user": options.get("http-user"),
            "http-passwd": options.get("http-passwd"),
        }
    )
    return f"http:{hashlib.sha256(identity.encode()).hexdigest()}"


def legacy_http_resource_key(
    canonical_uri: str, options: Mapping[str, object]
) -> str:
    """升级前的 HTTP 键（原始 URI 加原始镜像列表）：一个任务只有一个，供旧键回查。"""
    identity = _identity_json(
        {
            "uri": canonical_uri,
            "headers": options.get("headers", {}),
            "mirrors": options.get("mirrors", []),
            "http-user": options.get("http-user"),
            "http-passwd": options.get("http-passwd"),
        }
    )
    return f"http:{hashlib.sha256(identity.encode()).hexdigest()}"


def normalize_download_options(
    resource: NormalizedResource, options: Mapping[str, object]
) -> tuple[dict[str, object], str]:
    """Validate the small write-option contract.

    白名单与旧版对齐：headers / mirrors / out / http-user / http-passwd /
    max-connection-per-server（A9）。HTTP 资源键由调用方在预检后用
    `http_resource_key` 重算，这里对 HTTP 只返回占位。
    """
    allowed = {
        "headers",
        "mirrors",
        "out",
        "http-user",
        "http-passwd",
        "max-connection-per-server",
    }
    if any(key not in allowed for key in options):
        raise DomainError(ErrorCode.INVALID_INPUT, "下载选项包含未知字段")
    raw_headers = options.get("headers", {})
    raw_mirrors = options.get("mirrors", [])
    if not isinstance(raw_headers, Mapping) or not isinstance(raw_mirrors, list | tuple):
        raise DomainError(ErrorCode.INVALID_INPUT, "下载请求头或镜像格式无效")
    if resource.kind != "http" and (
        raw_headers or raw_mirrors or "http-user" in options or "http-passwd" in options
    ):
        raise DomainError(ErrorCode.INVALID_INPUT, "仅 HTTP(S) 下载支持请求头、镜像和认证选项")
    if len(raw_headers) > 50 or len(raw_mirrors) > 10:
        raise DomainError(ErrorCode.INVALID_INPUT, "下载请求头或镜像数量过多")
    headers: dict[str, str] = {}
    forbidden = {"host", "content-length", "connection", "transfer-encoding"}
    for raw_name, raw_value in raw_headers.items():
        if not isinstance(raw_name, str) or not isinstance(raw_value, str):
            raise DomainError(ErrorCode.INVALID_INPUT, "下载请求头格式无效")
        name = raw_name.strip().lower()
        if (
            not re.fullmatch(r"[a-z0-9!#$%&'*+.^_`|~-]+", name)
            or name in forbidden
            or len(raw_value) > 8192
            or any(ord(character) < 32 or character == chr(127) for character in raw_value)
        ):
            raise DomainError(ErrorCode.INVALID_INPUT, "下载请求头无效")
        headers[name] = raw_value
    mirrors: list[str] = []
    for raw in raw_mirrors:
        if not isinstance(raw, str):
            raise DomainError(ErrorCode.INVALID_INPUT, "镜像地址无效")
        mirror = normalize_resource(raw)
        if mirror.kind != "http":
            raise DomainError(ErrorCode.INVALID_INPUT, "镜像仅支持 HTTP(S) 地址")
        if mirror.canonical_uri not in mirrors:
            mirrors.append(mirror.canonical_uri)
    out = _normalize_out_option(options.get("out"))
    username, password = _normalize_http_credentials(
        options.get("http-user"), options.get("http-passwd")
    )
    connections = _normalize_max_connections(options.get("max-connection-per-server"))
    normalized: dict[str, object] = {"headers": headers, "mirrors": mirrors}
    if out is not None:
        normalized["out"] = out
    if username is not None:
        normalized["http-user"] = username
    if password is not None:
        normalized["http-passwd"] = password
    if connections is not None:
        normalized["max-connection-per-server"] = connections
    return normalized, resource.resource_key


def _normalize_out_option(value: object) -> str | None:
    """out 必须是不含路径分隔符的文件名（防逃逸，与旧版同口径）。"""
    if value is None:
        return None
    if not isinstance(value, str) or not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise DomainError(ErrorCode.INVALID_INPUT, "无效的 out 选项：必须是不含路径分隔符的文件名")
    if len(value) > 200 or any(ord(character) < 32 for character in value):
        raise DomainError(ErrorCode.INVALID_INPUT, "无效的 out 选项：文件名过长或包含非法字符")
    return value


def _normalize_http_credentials(user: object, password: object) -> tuple[str | None, str | None]:
    def check(value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise DomainError(ErrorCode.INVALID_INPUT, "HTTP 认证选项无效")
        raw = value.encode()
        if len(raw) > 4096 or b"\r" in raw or b"\n" in raw or b"\x00" in raw:
            raise DomainError(ErrorCode.INVALID_INPUT, "HTTP 认证选项无效")
        return value

    return check(user), check(password)


def _normalize_max_connections(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 16:
        raise DomainError(ErrorCode.INVALID_INPUT, "max-connection-per-server 取值无效")
    return value


def magnet_missing_name_fallback(canonical_uri: str) -> str:
    """无 dn 的 Magnet 兜底展示名：canonical URI 尾段（归一化后的 info hash）。

    创建时的显示名与「元数据到达后改名」规则共用这一个定义，两边不会漂移。
    """
    return canonical_uri.rsplit(":", 1)[-1]


def adopted_display_name(
    *, kind: str, canonical_uri: str, observed_name: str | None
) -> str | None:
    """磁力元数据到达后应采用的种子真名；不该改名时返回 None。

    只有 magnet 的「哈希兜底名」允许被覆盖：用户 out 自定义名、dn 名、种子任务的
    名字都是用户可见的既有选择，不参与改名。观测名必须能当文件名用。
    """
    if kind != "magnet" or not observed_name:
        return None
    if observed_name == magnet_missing_name_fallback(canonical_uri):
        return None
    try:
        return validate_display_name(observed_name)
    except DomainError:
        return None


def resource_display_name(resource: NormalizedResource, original_uri: str) -> str:
    if resource.kind == "http":
        candidate = unquote(urlsplit(resource.canonical_uri).path).rsplit("/", 1)[-1]
    elif resource.kind == "magnet":
        values = parse_qs(urlsplit(original_uri).query).get("dn", [])
        candidate = (
            values[0]
            if values
            else magnet_missing_name_fallback(resource.canonical_uri)
        )
    else:
        candidate = "download"
    candidate = candidate.strip() or "download"
    if len(candidate) > 200 or any(
        character in candidate for character in ("/", chr(92), chr(0))
    ) or any(ord(character) < 32 for character in candidate):
        raise DomainError(ErrorCode.INVALID_INPUT, "下载名称无效")
    return candidate


_DISPLAY_NAME_HARD_LIMIT = 200


def parse_allow_rename_policy(value: object) -> bool:
    """解析 allow_rename 命名策略：默认自动加后缀，仅接受布尔或 aria2 风格 "true"/"false"。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value in {"true", "false"}:
        return value == "true"
    raise DomainError(ErrorCode.INVALID_INPUT, "allow_rename 取值无效：仅支持 true 或 false")


_SUFFIX_COUNTER = re.compile(r"^(.+) \((\d+)\)$")


def _split_display_name(name: str) -> tuple[str, str]:
    """按第一个非前导点拆分主体与完整扩展名：.env 不拆，.env.local 拆为 (.env, .local)。"""
    dot = next((index for index, character in enumerate(name) if character == "." and index > 0), None)
    if dot is None:
        return name, ""
    return name[:dot], name[dot:]


def allocate_download_display_name(
    requested: str,
    occupied: Collection[str],
    allow_rename: bool = True,
    *,
    max_attempts: int = 10_000,
) -> str:
    """按用户级占用分配显示名：冲突时从已有序号继续递增或追加 " (n)"，耗尽后拒绝。"""
    name = validate_display_name(requested)
    if name not in occupied:
        return name
    if not allow_rename:
        raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "同名文件或活动任务已存在")
    body, extension = _split_display_name(name)
    match = _SUFFIX_COUNTER.fullmatch(body)
    if match is not None:
        root = match.group(1)
        start = int(match.group(2)) + 1
    else:
        root = body
        start = 2
    taken = set(occupied)
    for index in range(start, start + max_attempts):
        counter = f" ({index})"
        candidate_body = root
        if len(candidate_body) + len(counter) + len(extension) > _DISPLAY_NAME_HARD_LIMIT:
            candidate_body = root[: _DISPLAY_NAME_HARD_LIMIT - len(counter) - len(extension)]
            if not candidate_body:
                raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "没有可用的同名后缀名称")
        candidate = validate_display_name(f"{candidate_body}{counter}{extension}")
        if candidate not in taken:
            return candidate
    raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "没有可用的同名后缀名称")
