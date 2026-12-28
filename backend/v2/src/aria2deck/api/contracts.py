from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ..application.library.models import StorageReclaimStatus
from ..domain.accounts import AccountStatus
from ..domain.downloads import FollowState, SubscriptionStatus


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody


class OkResponse(BaseModel):
    ok: bool = True


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class PasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    old_password: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    new_password: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    is_admin: bool = False
    is_initial_password: bool = False
    quota_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str | None = Field(default=None, min_length=1, max_length=64)
    password: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    is_admin: bool | None = None
    is_initial_password: bool | None = None
    quota_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    status: Literal["active", "frozen"] | None = None


class UserResponse(BaseModel):
    id: int
    username: str
    status: AccountStatus
    is_admin: bool
    quota_bytes: int
    is_initial_password: bool
    pending_delete: bool
    used_bytes: int
    reserved_bytes: int
    available_bytes: int


class UserPasswordResetResponse(BaseModel):
    user: UserResponse
    temporary_password: str = Field(description="仅本次成功响应返回一次，之后无法再次读取")


class UserListResponse(BaseModel):
    items: list[UserResponse]
    total: int
    page: int
    page_size: int


class DeleteUserResponse(BaseModel):
    ok: bool = True
    state: Literal["pending"] = "pending"
    accepted: bool = True


class RpcAccessUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class RpcAccessResponse(BaseModel):
    enabled: bool
    secret: str | None


class CredentialInvalidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str


class CredentialInvalidateResponse(BaseModel):
    ok: bool = True
    api_token_count: int
    rpc_secret_count: int



class PublicSiteInfoResponse(BaseModel):
    site_title: str
    ws_reconnect_max_delay_seconds: int = Field(description="客户端 WebSocket 重连最大延迟（秒）")
    ws_reconnect_jitter_seconds: int = Field(description="客户端 WebSocket 重连抖动（秒）")
    ws_reconnect_factor: int = Field(description="客户端 WebSocket 重连退避倍数")


class SettingsResponse(BaseModel):
    site_title: str
    max_task_size: int
    min_free_disk: int
    aria2_rpc_url: str
    aria2_rpc_secret: str | None = Field(description="仅返回掩码，不返回密钥原文")
    aria2_bt_stop_timeout_seconds: int
    pack_format: Literal["zip", "tar.zst"]
    pack_compression_level: int
    pack_compression_threads: int
    ws_reconnect_max_delay_seconds: int
    ws_reconnect_jitter_seconds: int
    ws_reconnect_factor: int
    history_retention_days: int
    tracker_fixed_list: list[str]
    tracker_remote_urls: list[str]
    tracker_refresh_interval_minutes: int
    download_connection_limits: dict[str, int]
    account_security_rate_limit: int
    authenticated_api_rate_limit: int
    public_api_rate_limit: int
    share_access_rate_limit: int
    create_task_rate_limit: int
    create_torrent_rate_limit: int
    create_pack_rate_limit: int
    aria2_connection_test_rate_limit: int
    rpc_rate_limit: int
    file_search_rate_limit: int
    create_share_rate_limit: int
    updated_at_ms: int


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site_title: str | None = Field(default=None, max_length=100)
    max_task_size: int | None = Field(default=None, ge=0, le=2**63 - 1)
    min_free_disk: int | None = Field(default=None, ge=0, le=2**63 - 1)
    aria2_rpc_url: str | None = Field(default=None, max_length=2048)
    aria2_rpc_secret: str | None = Field(default=None, max_length=4096)
    aria2_bt_stop_timeout_seconds: int | None = Field(default=None, ge=1, le=604800)
    pack_format: Literal["zip", "tar.zst"] | None = None
    pack_compression_level: int | None = Field(default=None, ge=0, le=22)
    pack_compression_threads: int | None = Field(default=None, ge=-1024, le=256)
    ws_reconnect_max_delay_seconds: int | None = Field(default=None, ge=1, le=300)
    ws_reconnect_jitter_seconds: int | None = Field(default=None, ge=0, le=30)
    ws_reconnect_factor: int | None = Field(default=None, ge=1, le=10)
    history_retention_days: int | None = Field(default=None, ge=1, le=3650)
    tracker_fixed_list: list[str] | None = None
    tracker_remote_urls: list[str] | None = None
    tracker_refresh_interval_minutes: int | None = Field(default=None, ge=0, le=10080)
    download_connection_limits: dict[str, int] | None = None
    account_security_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    authenticated_api_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    public_api_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    share_access_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    create_task_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    create_torrent_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    create_pack_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    aria2_connection_test_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    rpc_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    file_search_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    create_share_rate_limit: int | None = Field(default=None, ge=1, le=1_000_000)


class Aria2TestResponse(BaseModel):
    connected: bool
    version: str | None = Field(default=None, description="连接成功时的 aria2 版本号")
    features: list[str] = Field(default_factory=list, description="连接成功时启用的特性列表")
    reason: Literal["unauthorized", "unreachable"] | None = Field(
        default=None,
        description="失败原因：aria2 拒绝了 RPC Secret 为 unauthorized，后端不可达为 unreachable",
    )


class Aria2TestRequest(BaseModel):
    """可选表单值：提供时优先用请求值测试，不落库；掩码密钥复用已存值。"""

    model_config = ConfigDict(extra="forbid")
    aria2_rpc_url: str | None = Field(default=None, max_length=2048)
    aria2_rpc_secret: str | None = Field(default=None, max_length=4096)


class BackendStatusResponse(BaseModel):
    status: Literal["ok", "degraded"]
    message: str


class SystemStatusResponse(BaseModel):
    download_backend: BackendStatusResponse


class WorkerStatusResponse(BaseModel):
    name: str
    state: str
    required: bool
    error_type: str | None


class MetricsResponse(SystemStatusResponse):
    sampled_at_ms: int
    cpu_percent: float | None
    rss_bytes: int | None
    disk_total_bytes: int | None
    disk_free_bytes: int | None
    uptime_seconds: int
    workers: list[WorkerStatusResponse]


class LogFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["app", "aria2", "nginx"]
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None
    keyword: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def validate_time_range(self) -> Self:
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError("开始时间不能晚于结束时间")
        return self


LogPosition = Annotated[str, Field(min_length=1, max_length=512)]


class LogQuery(LogFilters):
    cursor: LogPosition | None = None
    before: LogPosition | None = None


class LogDownloadQuery(LogFilters):
    snapshot: LogPosition | None = None


class LogRecordResponse(BaseModel):
    timestamp: int | None
    level: str
    message: str


class LogPageResponse(BaseModel):
    available: bool
    records: list[LogRecordResponse]
    cursor: str | None
    before: str | None
    snapshot: str | None
    dropped: int


class DownloadPreferencesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_follow_bt: StrictBool
    select_files_before_follow: StrictBool
    keep_follow_source_torrent: StrictBool


class DownloadPreferencesRequest(DownloadPreferencesResponse):
    pass


class TaskFileResponse(BaseModel):
    name: str
    index: int
    total_bytes: int
    completed_bytes: int
    selected: bool


class TaskFollowResponse(BaseModel):
    state: FollowState
    info_hash: str | None
    bt_task_id: int | None
    source_task_id: int | None
    source_uri: str | None


class TaskSummaryResponse(BaseModel):
    id: int
    status: SubscriptionStatus
    status_label: str
    name: str
    uri: str | None
    total_bytes: int | None
    completed_bytes: int
    download_speed: int
    upload_speed: int
    reserved_bytes: int
    error_code: str | None
    error_message: str = Field(description="error_code 对应的中文原因；无错误时为空串")
    retryable: bool
    created_at_ms: int
    updated_at_ms: int
    finished_at_ms: int | None
    follow: TaskFollowResponse | None = None


class TaskResponse(TaskSummaryResponse):
    peer_count: int
    connection_count: int
    files: list[TaskFileResponse]
    observation_fresh: bool


class TaskListResponse(BaseModel):
    items: list[TaskResponse]
    total: int
    page: int
    page_size: int
    next_cursor: str | None = Field(description="默认 created_at desc 的下一页游标；末页或非默认排序为 null")


class HistoryItemResponse(TaskSummaryResponse):
    user_file_id: int | None


class HistoryListResponse(BaseModel):
    items: list[HistoryItemResponse]
    total: int
    page: int
    page_size: int


class TaskStatusCountsResponse(BaseModel):
    queued: int
    active: int
    waiting: int
    paused: int
    completed: int
    failed: int
    cancelled: int
    expired: int


class TaskQuotaResponse(BaseModel):
    """用户可见空间口径：与 /tasks/stats 的 disk 块同为 visible_space 结果。"""

    quota_bytes: int
    used_bytes: int
    reserved_bytes: int
    available_bytes: int
    limited: bool


class TaskStatsResponse(BaseModel):
    counts: TaskStatusCountsResponse
    total: int
    download_speed: int
    upload_speed: int
    quota: TaskQuotaResponse
    disk: DiskSpaceResponse


class DiskSpaceResponse(BaseModel):
    """用户可见磁盘口径（旧版 STAT-01）：机器余量不足时收紧总量并置 limited。"""

    total_bytes: int
    used_bytes: int
    reserved_bytes: int
    available_bytes: int
    limited: bool


class DownloadOptionsRequest(BaseModel):
    """任务创建选项白名单（键名沿用 aria2 形式，RPC 与 REST 一致）。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    headers: dict[str, str] = Field(default_factory=dict)
    mirrors: list[str] = Field(default_factory=list, max_length=10)
    out: str | None = Field(default=None, min_length=1, max_length=200)
    http_user: str | None = Field(default=None, alias="http-user", max_length=4096)
    http_passwd: str | None = Field(default=None, alias="http-passwd", max_length=4096)
    max_connection_per_server: int | None = Field(
        default=None, alias="max-connection-per-server", ge=1, le=16
    )
    allow_rename: bool = Field(
        default=True,
        alias="allow_rename",
        description="同名时自动追加后缀；false 表示严格拒绝（duplicate_resource）",
    )


class TaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uri: str = Field(min_length=1, max_length=8192)
    options: DownloadOptionsRequest = Field(default_factory=DownloadOptionsRequest)


class TaskBatchCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[TaskCreateRequest] = Field(min_length=1, max_length=30)


class TaskWriteResultResponse(BaseModel):
    accepted: bool
    task_id: int | None = None
    task: TaskResponse | None = None
    outcome: str | None = None
    error: ErrorBody | None = None
    stop_confirmed: bool | None = None


class TaskBatchResponse(BaseModel):
    items: list[TaskWriteResultResponse]
    accepted_count: int
    rejected_count: int


class HistoryDeleteResponse(TaskBatchResponse):
    processed_count: int
    remaining_count: int


class TaskSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected_file_indexes: list[int] = Field(min_length=1, max_length=10000)


class TaskActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_ids: list[int] = Field(min_length=1, max_length=1000)


class TorrentPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    torrent: str = Field(min_length=1, max_length=14_000_000)


class TorrentCreateRequest(TorrentPreviewRequest):
    selected_file_indexes: list[int] | None = Field(default=None, min_length=1)
    allow_rename: bool = Field(default=True, description="同名时自动追加后缀；false 表示严格拒绝")
    model_config = ConfigDict(extra="forbid")


class TaskRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_rename: bool = Field(
        default=True, description="同名时自动追加后缀；false 表示严格拒绝（duplicate_resource）"
    )


class TorrentFilePreviewResponse(BaseModel):
    index: int
    path: str
    size: int


class TorrentPreviewResponse(BaseModel):
    info_hash: str
    name: str
    files: list[TorrentFilePreviewResponse]
    total_size: int
    default_selection: list[int]


class FileBatchDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: list[int] = Field(min_length=1, max_length=1000)


class FileBatchDeleteResultResponse(BaseModel):
    file_id: int
    accepted: bool
    error: ErrorBody | None = None


class FileBatchDeleteResponse(BaseModel):
    accepted_count: int
    rejected_count: int
    results: list[FileBatchDeleteResultResponse]


class DownloadLinkEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: int = Field(ge=1)
    path: str | None = Field(default=None, max_length=1024)


class DownloadLinksRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[DownloadLinkEntry] = Field(min_length=1, max_length=200)


class DownloadLinkItem(BaseModel):
    index: int
    url: str | None = None
    filename: str | None = None
    error: ErrorBody | None = None


class DownloadLinksResponse(BaseModel):
    links: list[DownloadLinkItem]


class PackClearRecordsResponse(BaseModel):
    """清空全部终态打包记录（保留输出文件）（A3）。"""

    cleared_count: int


class TrackerStatusResponse(BaseModel):
    items: list[str]
    entry_count: int
    refresh_status: str
    failed_urls: list[str]
    updated_at_ms: int | None
    last_refresh_at_ms: int | None


class FileItemResponse(BaseModel):
    id: int
    display_name: str
    kind: Literal["file", "directory"]
    size: int
    created_at_ms: int


class RootFileItemResponse(FileItemResponse):
    file_type: str


class FileListResponse(BaseModel):
    items: list[RootFileItemResponse]
    type_options: list[str]
    total: int
    page: int
    page_size: int
    space: TaskQuotaResponse


class FileEntryItemResponse(BaseModel):
    name: str
    path: str
    kind: Literal["file", "directory"]
    size: int


class DirectoryBreadcrumbResponse(BaseModel):
    name: str
    path: str


class FileEntryListResponse(BaseModel):
    items: list[FileEntryItemResponse]
    total: int
    page: int
    page_size: int


class FileSearchHitResponse(BaseModel):
    user_file_id: int
    display_name: str
    path: str
    kind: Literal["file", "directory"]
    size: int


class FileSearchResponse(BaseModel):
    hits: list[FileSearchHitResponse]
    truncated: bool


class FileRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)


class StorageFileResponse(BaseModel):
    content_id: int
    content_key: str
    kind: Literal["file", "directory"]
    size: int
    on_disk: bool
    reference_count: int
    deletion_state: Literal["active", "pending_delete", "tombstoned"]
    created_at_ms: int = 0
    file_names: list[str] = Field(default_factory=list)


class StorageFileListResponse(BaseModel):
    items: list[StorageFileResponse]
    total: int
    page: int
    page_size: int


class StorageReferencingUserResponse(BaseModel):
    user_id: int
    username: str
    display_name: str
    referenced_at_ms: int


class StorageReferencingUserListResponse(BaseModel):
    items: list[StorageReferencingUserResponse]


class StorageDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_ids: list[int] = Field(min_length=1, max_length=1000)


class StorageDeleteTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_id: int = Field(strict=True, ge=1, le=2**63 - 1)
    content_key: str = Field(min_length=1, max_length=74)
    created_at_ms: int = Field(strict=True, ge=-(2**63), le=2**63 - 1)


class StorageDeleteTargetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[StorageDeleteTargetRequest] = Field(min_length=1, max_length=1000)


class StorageReclaimItemResponse(BaseModel):
    content_id: int
    status: StorageReclaimStatus
    estimated_bytes: int


class StorageReclaimPreviewResponse(BaseModel):
    estimated_reclaimable_bytes: int
    items: list[StorageReclaimItemResponse]


class StorageDeleteResultResponse(BaseModel):
    content_id: int
    accepted: bool
    error: ErrorBody | None = None


class StorageDeleteResponse(BaseModel):
    accepted_count: int
    rejected_count: int
    results: list[StorageDeleteResultResponse]


class DiskOrphanItemResponse(BaseModel):
    storage_path: str
    kind: Literal["file", "directory"]
    digest: str
    size: int
    modified_at_ms: int


class DiskOrphanListResponse(BaseModel):
    items: list[DiskOrphanItemResponse]
    total: int
    page: int
    page_size: int
    unrecognized_count: int


class QueueItemResponse(BaseModel):
    storage_path: str
    kind: Literal["file", "directory"]
    digest: str
    size: int
    state: Literal["queued", "running", "done", "failed"]
    enqueued_at_ms: int
    started_at_ms: int | None
    finished_at_ms: int | None
    processed_bytes: int
    content_id: int | None
    error: ErrorBody | None


class QueueSnapshotResponse(BaseModel):
    running: bool
    items: list[QueueItemResponse]
    queued_count: int
    running_count: int
    done_count: int
    failed_count: int
    pending_bytes: int


class QueueEnqueueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage_paths: list[str] = Field(min_length=1, max_length=1000)


class QueueEnqueueResultResponse(BaseModel):
    storage_path: str
    accepted: bool
    state: Literal["queued", "running", "done", "failed"] | None = None
    error: ErrorBody | None = None


class QueueDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    storage_paths: list[str] = Field(min_length=1, max_length=1000)


class QueueDeleteResultResponse(BaseModel):
    storage_path: str
    accepted: bool
    mode: Literal["immediate", "deferred"] | None = None
    freed_bytes: int = 0
    error: ErrorBody | None = None


class PackPrecomputeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[int] = Field(min_length=1, max_length=1000)


class PackPrecomputeItemResponse(BaseModel):
    user_file_id: int
    accepted: bool
    display_name: str | None = None
    size: int = 0
    error: ErrorBody | None = None


class PackPrecomputeResponse(BaseModel):
    items: list[PackPrecomputeItemResponse]
    total_size: int
    available_bytes: int


class PackCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[int] = Field(min_length=1, max_length=100)
    output_name: str = Field(default="", max_length=200)
    delete_source: bool = False


class PackOutputResponse(BaseModel):
    user_file_id: int
    display_name: str
    size: int


class PackViewResponse(BaseModel):
    id: int
    status: Literal["pending", "packing", "done", "failed", "cancelled"]
    step: Literal["validating", "compressing", "verifying"] | None
    step_progress: int
    step_started_at_ms: int | None
    created_at_ms: int
    updated_at_ms: int
    finished_at_ms: int | None
    error_code: str | None
    error_message: str = Field(description="error_code 对应的中文原因；无错误时为空串")
    delete_source: bool
    output_name: str = ""
    output: PackOutputResponse | None = None


class PackListResponse(BaseModel):
    """Recent pack jobs of the current user, newest first (F1 打包任务卡)."""

    items: list[PackViewResponse]


class MachineStatsResponse(BaseModel):
    """E1 管理员机器磁盘统计（只读）。"""

    total_bytes: int
    used_bytes: int
    free_bytes: int
    download_used_bytes: int
    system_used_bytes: int


class ShareCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_file_id: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None
    user_file_ids: list[Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]] | None = Field(
        default=None, min_length=2, max_length=100
    )
    expires_in_seconds: int | None = Field(default=None, ge=1, le=30 * 24 * 60 * 60)
    max_downloads: int | None = Field(default=None, ge=1, le=10000)
    password: str | None = Field(default=None, min_length=1, max_length=100)


class ShareItemResponse(BaseModel):
    id: int
    code: str
    file_name: str
    file_size: int
    file_kind: str
    status: Literal["active", "expired", "revoked", "exhausted", "unavailable"]
    expires_at_ms: int | None
    max_downloads: int | None
    download_count: int
    created_at_ms: int
    has_password: bool
    member_count: int | None = None
    revoke_reason: str | None = None


class ShareCreatedResponse(ShareItemResponse):
    pass


class ShareListResponse(BaseModel):
    items: list[ShareItemResponse]
    total: int
    page: int
    page_size: int


class ShareBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    share_ids: list[Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]] = Field(
        min_length=1, max_length=1000
    )


class ShareBatchItemResponse(BaseModel):
    share_id: int
    ok: bool
    already_revoked: bool = False
    error: ErrorBody | None = None


class ShareBatchResponse(BaseModel):
    results: list[ShareBatchItemResponse]
    accepted_count: int
    rejected_count: int


class ShareRevokeAllResponse(BaseModel):
    revoked_count: int


class PublicShareInfoResponse(BaseModel):
    file_name: str
    file_size: int
    file_kind: str
    has_password: bool
    expires_at_ms: int | None
    max_downloads: int | None
    download_count: int


class PublicShareMemberResponse(BaseModel):
    member_id: int
    name: str
    size: int


class PublicShareMembersResponse(BaseModel):
    items: list[PublicShareMemberResponse]


class ShareVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=100)


class ShareVerifyResponse(BaseModel):
    access_token: str


class PublicEntryItemResponse(BaseModel):
    name: str
    path: str
    kind: Literal["file", "directory"]
    size: int


class PublicBreadcrumbResponse(BaseModel):
    name: str
    path: str


class PublicEntryListResponse(BaseModel):
    items: list[PublicEntryItemResponse]
    total: int
    page: int
    page_size: int
