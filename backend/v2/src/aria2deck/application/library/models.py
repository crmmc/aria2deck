from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

from ...domain.content import ContentDeletionState, ContentKind

# 临时下载链接的有效期语义：静置 30 分钟失效，签发后最晚 12 小时失效。
LINK_IDLE_MS = 30 * 60 * 1000
LINK_MAX_MS = 12 * 3600 * 1000


@dataclass(frozen=True, slots=True)
class LinkRecord:
    """一条临时下载链接的授权记录：内存缓存与 SQLite 行是同一形状。"""

    user_id: int
    file_id: int
    path: str | None
    credential_generation: int
    issued_at_ms: int
    last_used_ms: int
    max_expires_at_ms: int


@dataclass(frozen=True, slots=True)
class ContentRecord:
    id: int
    content_key: str
    kind: ContentKind
    size: int
    storage_path: str
    digest: str
    deletion_state: ContentDeletionState
    delete_lease_owner: str | None = None
    delete_lease_expires_at_ms: int | None = None
    tombstone_path: str | None = None
    created_at_ms: int = 0


@dataclass(frozen=True, slots=True)
class CanonicalEntry:
    """规范存储位上的一个条目；摘要就在文件名里，识别它不需要读内容。"""

    storage_path: str
    kind: ContentKind
    digest: str
    size: int
    modified_at_ns: int

    @property
    def modified_at_ms(self) -> int:
        return self.modified_at_ns // 1_000_000


@dataclass(frozen=True, slots=True)
class UserFileRecord:
    id: int
    user_id: int
    content_id: int
    display_name: str
    created_at_ms: int
    kind: ContentKind
    size: int
    deletion_state: ContentDeletionState
    storage_path: str
    digest: str


@dataclass(frozen=True, slots=True)
class ContentEntryRecord:
    id: int
    content_id: int
    parent_path: str
    name: str
    path: str
    entry_kind: ContentKind
    size: int
    modified_at_ms: int | None


@dataclass(frozen=True, slots=True)
class UserFileSearchHit:
    user_file_id: int
    display_name: str
    path: str
    kind: ContentKind
    size: int


@dataclass(frozen=True, slots=True)
class StorageObjectRecord:
    content_id: int
    content_key: str
    kind: ContentKind
    size: int
    storage_path: str
    deletion_state: ContentDeletionState
    reference_count: int
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class StorageReferencingUser:
    user_id: int
    username: str
    display_name: str
    referenced_at_ms: int


@dataclass(frozen=True, slots=True)
class DeletionCandidate:
    content_id: int
    deletion_state: ContentDeletionState
    storage_path: str
    tombstone_path: str | None
    reference_count: int


@dataclass(frozen=True, slots=True)
class EntryDiff:
    """Read-model drift between content_entries and a physical scan."""

    missing: tuple[str, ...]  # 物理存在但读模型缺失
    unexpected: tuple[str, ...]  # 读模型存在但物理缺失
    size_mismatch: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not (self.missing or self.unexpected or self.size_mismatch)


@dataclass(frozen=True, slots=True)
class UserFileView:
    id: int
    display_name: str
    kind: ContentKind
    size: int
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class RootFileQuery:
    page: int
    page_size: int
    sort: Literal["name", "type", "size", "created_at"] | None = None
    order: Literal["asc", "desc"] = "asc"
    type_eq: str | None = None
    type_ne: tuple[str, ...] = ()
    size_gte: int | None = None
    size_lt: int | None = None
    locate_id: int | None = None
    locate_history_id: int | None = None


# 目录条目白名单排序：字段限定 content_entries 已有列，方向只有 asc/desc。
DirectoryEntrySort = Literal["name", "size", "modified_at_ms"]
DirectoryEntryOrder = Literal["asc", "desc"]


@dataclass(frozen=True, slots=True)
class RootFilePage:
    items: list[UserFileView]
    total: int
    page: int
    type_options: list[str]


@dataclass(frozen=True, slots=True)
class DirectoryEntryView:
    name: str
    path: str
    kind: ContentKind
    size: int


@dataclass(frozen=True, slots=True)
class BreadcrumbItem:
    name: str
    path: str


@dataclass(frozen=True, slots=True)
class SearchHitView:
    user_file_id: int
    display_name: str
    path: str
    kind: ContentKind
    size: int


@dataclass(frozen=True, slots=True)
class StorageFileView:
    content_id: int
    content_key: str
    kind: ContentKind
    size: int
    storage_path: str
    on_disk: bool
    reference_count: int
    deletion_state: ContentDeletionState
    created_at_ms: int = 0
    file_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StorageReferencingUserView:
    user_id: int
    username: str
    display_name: str
    referenced_at_ms: int


@dataclass(frozen=True, slots=True)
class StorageDeleteOutcome:
    content_id: int
    accepted: bool
    error_code: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class StorageDeleteTarget:
    content_id: int
    content_key: str
    created_at_ms: int

    def matches(self, content_key: str, created_at_ms: int) -> bool:
        return (self.content_key, self.created_at_ms) == (content_key, created_at_ms)


@dataclass(frozen=True, slots=True)
class StorageReclaimCandidate:
    content_key: str
    created_at_ms: int
    storage_path: str
    size: int
    deletion_state: ContentDeletionState
    referenced: bool
    in_use: bool


StorageReclaimStatus = Literal[
    "reclaimable", "referenced", "in_use", "deleting", "missing_on_disk", "missing", "changed", "unknown"
]


@dataclass(frozen=True, slots=True)
class StorageReclaimItem:
    content_id: int
    status: StorageReclaimStatus
    estimated_bytes: int = 0


@dataclass(frozen=True, slots=True)
class UserGuard:
    """下载准入时额外校验的用户状态快照：用户必须仍正常且凭证代数未变。

    `token_digest`/`verified_at_ms` 只在临时链接链路上有值：准入事务里顺手把
    `last_used_ms` 写进 token 表，正常请求只多一条 UPDATE。
    """

    user_id: int
    credential_generation: int
    token_digest: str | None = None
    verified_at_ms: int | None = None


@dataclass(frozen=True, slots=True)
class DownloadTarget:
    """一次已完成准入、等待 Nginx 接管正文的下载目标。"""

    content_id: int
    storage_path: str
    entry_relative_path: str | None
    display_name: str
    total_size: int

    @property
    def internal_uri(self) -> str:
        relative = self.storage_path
        if self.entry_relative_path is not None:
            relative = f"{relative}/{self.entry_relative_path}"
        return f"/_aria2deck_content/{quote(relative, safe='/')}"
