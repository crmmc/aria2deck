from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum

from .errors import DomainError, ErrorCode


class ContentKind(StrEnum):
    FILE = "file"
    DIRECTORY = "directory"


DIRECTORY_FILE_TYPE = "文件夹"


def file_type_label(name: str, kind: str) -> str:
    if kind == ContentKind.DIRECTORY:
        return DIRECTORY_FILE_TYPE
    name = name.lower()
    for suffix in ("tar.gz", "tar.bz2", "tar.xz", "tar.zst"):
        if name.endswith(f".{suffix}"):
            return suffix
    dot = name.rfind(".")
    return name[dot + 1 :] if 0 < dot < len(name) - 1 else "-"


@dataclass(frozen=True, slots=True)
class ContentIdentity:
    kind: ContentKind
    digest: str

    @property
    def key(self) -> str:
        return f"{self.kind.value}:{self.digest}"


@dataclass(frozen=True, slots=True)
class ContentEntryIdentity:
    path: str
    kind: ContentKind
    size: int
    digest: str | None = None


def directory_content_digest(entries: list[ContentEntryIdentity]) -> str:
    """Hash the sorted directory manifest; file bytes already own their digests."""
    manifest: list[dict[str, object]] = []
    for entry in sorted(entries, key=lambda item: item.path):
        path = normalize_relative_path(entry.path)
        if entry.size < 0:
            raise DomainError(ErrorCode.INVALID_INPUT, "目录内容大小无效")
        if entry.kind is ContentKind.FILE:
            identity = content_identity(entry.kind, entry.digest or "")
            digest: str | None = identity.digest
        elif entry.digest is None:
            digest = None
        else:
            raise DomainError(ErrorCode.INVALID_INPUT, "目录条目不能携带文件摘要")
        manifest.append(
            {"path": path, "kind": entry.kind.value, "size": entry.size, "digest": digest}
        )
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def content_identity(kind: ContentKind, digest: str) -> ContentIdentity:
    normalized = digest.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise DomainError(ErrorCode.INVALID_INPUT, "内容摘要必须是 SHA-256")
    return ContentIdentity(kind, normalized)


def validate_display_name(name: str) -> str:
    if not 1 <= len(name) <= 200 or name in {".", ".."}:
        raise DomainError(ErrorCode.INVALID_INPUT, "文件名长度或内容无效")
    if any(character in name for character in ("/", "\\", "\x00")):
        raise DomainError(ErrorCode.INVALID_INPUT, "文件名不能包含路径分隔符")
    return name


def normalize_relative_path(path: str, *, allow_root: bool = False) -> str:
    if path == "" and allow_root:
        return ""
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        raise DomainError(ErrorCode.INVALID_INPUT, "内容路径必须是明确的相对路径")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise DomainError(ErrorCode.INVALID_INPUT, "内容路径包含非法层级")
    for part in parts:
        validate_display_name(part)
    return "/".join(parts)


def join_relative_path(parent: str, name: str) -> str:
    normalized_parent = normalize_relative_path(parent, allow_root=True)
    normalized_name = validate_display_name(name)
    return f"{normalized_parent}/{normalized_name}" if normalized_parent else normalized_name


# 规范存储位：objects/<kind>-<digest>，可选代际后缀 `-a<attempt_id>`（下载）或 `-p<pack_id>`（打包）。
# 代际只在同键存在非 ACTIVE 旧对象时启用，让新内容的物理路径与所有旧代际不同，后台删除只触碰旧路径。
CANONICAL_NAME = re.compile(r"(file|directory)-([0-9a-f]{64})(?:-([ap][0-9]+))?")
CANONICAL_PATH = re.compile(rf"objects/{CANONICAL_NAME.pattern}")


def download_generation(attempt_id: int) -> str:
    return f"a{attempt_id}"


def pack_generation(pack_id: int) -> str:
    return f"p{pack_id}"


def canonical_storage_path(
    kind: ContentKind, digest: str, *, generation: str | None = None
) -> str:
    identity = content_identity(kind, digest)
    suffix = f"-{generation}" if generation else ""
    return f"objects/{identity.kind.value}-{identity.digest}{suffix}"


def parse_canonical_storage_path(storage_path: str) -> tuple[ContentKind, str, str | None]:
    """整串匹配规范存储位，返回 (kind, digest, 代际或 None)；不匹配即拒绝，绝不触碰文件系统。"""
    match = CANONICAL_PATH.fullmatch(storage_path)
    if match is None:
        raise DomainError(ErrorCode.INVALID_INPUT, "存储路径格式无效")
    return ContentKind(match.group(1)), match.group(2), match.group(3)


class ContentDeletionState(StrEnum):
    ACTIVE = "active"
    PENDING_DELETE = "pending_delete"
    TOMBSTONED = "tombstoned"


@dataclass(frozen=True, slots=True)
class ReferenceRemovalDecision:
    used_released: bool
    schedule_physical_delete: bool


def plan_reference_removal(
    *, reference_count: int, pending_pack_sources: bool
) -> ReferenceRemovalDecision:
    if reference_count < 1:
        raise DomainError(ErrorCode.INVALID_STATE, "内容引用数量不一致")
    last_reference = reference_count == 1
    if last_reference and pending_pack_sources:
        raise DomainError(ErrorCode.CONTENT_BUSY, "内容仍被打包任务引用")
    return ReferenceRemovalDecision(used_released=True, schedule_physical_delete=last_reference)


def require_physical_deletable(
    state: ContentDeletionState, reference_count: int
) -> None:
    if state is not ContentDeletionState.PENDING_DELETE:
        raise DomainError(ErrorCode.INVALID_STATE, "内容尚未进入待删除状态")
    if reference_count != 0:
        raise DomainError(ErrorCode.CONTENT_BUSY, "内容仍有引用")


@dataclass(frozen=True, slots=True)
class RangeSpec:
    """Inclusive byte range selected by a single-range header."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


@dataclass(frozen=True, slots=True)
class RangeFallback:
    """Marker: the range cannot be honored partially, serve the full body with 200."""


_RANGE_NUMBER = re.compile(r"[0-9]+")

# 文件大小是 64 位整数（最多 19 位十进制），更长的数字不可能小于任何文件大小。
RANGE_NUMBER_MAX_DIGITS = 19


def _unsatisfiable() -> DomainError:
    return DomainError(ErrorCode.RANGE_NOT_SATISFIABLE, "请求的区间无法满足")


def _range_number(text: str) -> int:
    if len(text) > RANGE_NUMBER_MAX_DIGITS:
        raise _unsatisfiable()
    return int(text)


def parse_range_header(header: str, total_size: int) -> RangeSpec | RangeFallback:
    if total_size < 0:
        raise DomainError(ErrorCode.INVALID_INPUT, "内容大小不能为负数")
    unit, separator, raw_set = header.strip().partition("=")
    if not separator or unit.strip().lower() != "bytes":
        return RangeFallback()
    raw_spec = raw_set.strip()
    if "," in raw_spec:
        return RangeFallback()
    start_text, hyphen, tail = raw_spec.partition("-")
    if not hyphen:
        raise _unsatisfiable()
    start_text = start_text.strip()
    tail = tail.strip()
    if start_text == "":
        # 后缀形式 bytes=-n：-0 非法，n 超过总大小按总大小截断（RFC 9110）。
        if _RANGE_NUMBER.fullmatch(tail) is None:
            raise _unsatisfiable()
        suffix = _range_number(tail)
        if suffix == 0 or total_size == 0:
            raise _unsatisfiable()
        return RangeSpec(max(total_size - suffix, 0), total_size - 1)
    if _RANGE_NUMBER.fullmatch(start_text) is None:
        raise _unsatisfiable()
    start = _range_number(start_text)
    if tail == "":
        end = total_size - 1
    elif _RANGE_NUMBER.fullmatch(tail) is None:
        raise _unsatisfiable()
    else:
        end = min(_range_number(tail), total_size - 1)
    if start > end or total_size == 0 or start >= total_size:
        raise _unsatisfiable()
    return RangeSpec(start, end)
