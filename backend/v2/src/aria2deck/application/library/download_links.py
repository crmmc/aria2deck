"""临时下载链接：摘要键的有界 TTL 缓存、批量签发编排与重启后的数据库恢复。

内存缓存只承担高频验证：容量满时跳过写入，链接本身仍然有效；SQLite 中的摘要行
才是权威，进程重启后按原 URL 回查恢复。
"""

from __future__ import annotations

import logging
import secrets
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import Protocol

from ...domain.content import ContentKind
from ...domain.errors import DomainError, ErrorCode
from ..ports import UnitOfWork
from .download import DownloadRepository
from .models import LINK_IDLE_MS, LINK_MAX_MS, LinkRecord

logger = logging.getLogger(__name__)

DEFAULT_CAPACITY = 10_000
DEFAULT_NEGATIVE_TTL_MS = 60 * 1000


@dataclass(frozen=True, slots=True)
class LinkGrant:
    user_id: int
    file_id: int
    path: str | None
    credential_generation: int
    token_digest: str
    verified_at_ms: int


@dataclass(frozen=True, slots=True)
class PreparedLink:
    """签发中间态：原始 token 只发给客户端，缓存与数据库都只认摘要。"""

    token: str
    digest: str
    record: LinkRecord


@dataclass(frozen=True, slots=True)
class LinkCheck:
    """验证结果；`database_miss` 表示结论来自 token 表查询，仅无效链接会置真。"""

    grant: LinkGrant | None
    database_miss: bool


@dataclass(frozen=True, slots=True)
class LinkRequest:
    file_id: int
    path: str | None = None


@dataclass(frozen=True, slots=True)
class LinkIssued:
    token: str
    filename: str


@dataclass(frozen=True, slots=True)
class LinkRejected:
    error_code: str
    message: str


IssuedLink = LinkIssued | LinkRejected


class LinkTokenRepository(Protocol):
    async def insert_token(self, *, digest: str, record: LinkRecord) -> None: ...

    async def get_token(self, digest: str) -> LinkRecord | None: ...

    async def touch_token(self, *, digest: str, now_ms: int, idle_ms: int) -> bool: ...

    async def purge_expired(self, *, now_ms: int, idle_ms: int) -> int: ...


class DownloadLinkStore:
    """临时下载链接的内存 TTL 缓存：摘要为键，命中即滑动续期。

    容量打满时只跳过缓存写入，不再淘汰有效链接——被跳过缓存的链接在数据库里仍然
    可用，下次验证走数据库恢复后按容量回填。
    """

    def __init__(
        self,
        *,
        clock_ms: Callable[[], int],
        digest: Callable[[str], str],
        capacity: int = DEFAULT_CAPACITY,
        idle_ms: int = LINK_IDLE_MS,
        max_ms: int = LINK_MAX_MS,
        negative_ttl_ms: int = DEFAULT_NEGATIVE_TTL_MS,
    ) -> None:
        if capacity < 1 or idle_ms < 1 or max_ms < 1 or negative_ttl_ms < 1:
            raise DomainError(ErrorCode.INVALID_INPUT, "链接容量或有效期无效")
        self.clock_ms = clock_ms
        self.digest = digest
        self.capacity = capacity
        self.idle_ms = idle_ms
        self.max_ms = max_ms
        self.negative_ttl_ms = negative_ttl_ms
        self._tokens: dict[str, LinkRecord] = {}
        self._by_user: defaultdict[int, set[str]] = defaultdict(set)
        # 无效 token 的短 TTL 负缓存：吸收重复请求，避免每次都打 SQLite。
        self._missing: dict[str, int] = {}

    def prepare(
        self, *, user_id: int, file_id: int, path: str | None, credential_generation: int
    ) -> PreparedLink:
        """只生成 token、摘要与授权记录；是否进缓存由事务提交后的 `cache` 决定。"""
        now = self.clock_ms()
        token = secrets.token_urlsafe(32)
        record = LinkRecord(
            user_id=user_id,
            file_id=file_id,
            path=path,
            credential_generation=credential_generation,
            issued_at_ms=now,
            last_used_ms=now,
            max_expires_at_ms=now + self.max_ms,
        )
        return PreparedLink(token=token, digest=self.digest(token), record=record)

    def cache(self, digest: str, record: LinkRecord) -> bool:
        """写入正缓存；容量满返回 False（只丢缓存，不影响链接有效性）。"""
        if digest in self._tokens:
            return True
        if len(self._tokens) >= self.capacity:
            self._drop_expired(self.clock_ms())
        if len(self._tokens) >= self.capacity:
            return False
        self._tokens[digest] = record
        self._by_user[record.user_id].add(digest)
        self._missing.pop(digest, None)
        return True

    def lookup(self, token: str) -> LinkGrant | None:
        digest = self.digest(token)
        record = self._tokens.get(digest)
        if record is None:
            return None
        now = self.clock_ms()
        if self.expired(record, now):
            self._drop(digest, record)
            return None
        # 检查与滑动之间没有 await：asyncio 单线程下原子，无需加锁。
        slid = replace(record, last_used_ms=now)
        self._tokens[digest] = slid
        return LinkGrant(
            slid.user_id,
            slid.file_id,
            slid.path,
            slid.credential_generation,
            digest,
            now,
        )

    def expired(self, record: LinkRecord, now_ms: int) -> bool:
        return now_ms >= min(record.last_used_ms + self.idle_ms, record.max_expires_at_ms)

    def mark_missing(self, token: str) -> None:
        digest = self.digest(token)
        now = self.clock_ms()
        if len(self._missing) >= self.capacity:
            self._drop_expired_missing(now)
        if len(self._missing) >= self.capacity:
            return
        self._missing[digest] = now + self.negative_ttl_ms

    def is_missing(self, token: str) -> bool:
        digest = self.digest(token)
        expires_at = self._missing.get(digest)
        if expires_at is None:
            return False
        if self.clock_ms() >= expires_at:
            del self._missing[digest]
            return False
        return True

    def revoke_user(self, user_id: int) -> int:
        digests = self._by_user.pop(user_id, set())
        for digest in digests:
            self._tokens.pop(digest, None)
        return len(digests)

    def sweep(self) -> tuple[int, int]:
        """清掉过期正/负缓存条目，返回 (正缓存条数, 负缓存条数)。"""
        now = self.clock_ms()
        return self._drop_expired(now), self._drop_expired_missing(now)

    def _drop(self, digest: str, record: LinkRecord) -> None:
        self._tokens.pop(digest, None)
        digests = self._by_user[record.user_id]
        digests.discard(digest)
        if not digests:
            del self._by_user[record.user_id]

    def _drop_expired(self, now: int) -> int:
        dropped = 0
        for digest, record in list(self._tokens.items()):
            if self.expired(record, now):
                self._drop(digest, record)
                dropped += 1
        return dropped

    def _drop_expired_missing(self, now: int) -> int:
        dropped = 0
        for digest, expires_at in list(self._missing.items()):
            if now >= expires_at:
                del self._missing[digest]
                dropped += 1
        return dropped


RepositoryFactory = Callable[[UnitOfWork], DownloadRepository]
TokenRepositoryFactory = Callable[[UnitOfWork], LinkTokenRepository]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


@dataclass(frozen=True, slots=True)
class _ResolvedLink:
    filename: str
    path: str | None


class DownloadLinkService:
    """批量签发：一次事务内校验归属并写入摘要行，提交后才回填内存缓存。

    验证是缓存旁路：内存命中不查 token 表，未命中才按摘要查库并回填。
    """

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        read_factory: UowFactory,
        repository_factory: RepositoryFactory,
        token_repository_factory: TokenRepositoryFactory,
        store: DownloadLinkStore,
    ) -> None:
        self.uow_factory = uow_factory
        self.read_factory = read_factory
        self.repository_factory = repository_factory
        self.token_repository_factory = token_repository_factory
        self.store = store

    async def issue(
        self,
        *,
        user_id: int,
        credential_generation: int,
        requests: Sequence[LinkRequest],
    ) -> list[IssuedLink]:
        results: list[IssuedLink] = []
        prepared: list[PreparedLink] = []
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            tokens = self.token_repository_factory(uow)
            for request in requests:
                try:
                    resolved = await self._resolve(repository, user_id=user_id, request=request)
                except DomainError as error:
                    results.append(LinkRejected(str(error.code), str(error)))
                    continue
                link = self.store.prepare(
                    user_id=user_id,
                    file_id=request.file_id,
                    path=resolved.path,
                    credential_generation=credential_generation,
                )
                await tokens.insert_token(digest=link.digest, record=link.record)
                results.append(LinkIssued(link.token, resolved.filename))
                prepared.append(link)
        # 事务提交成功后才回填缓存：签发失败时不会留下「可用但没落库」的内存 token。
        for link in prepared:
            self.store.cache(link.digest, link.record)
        issued = sum(1 for result in results if isinstance(result, LinkIssued))
        logger.info("签发下载链接 user_id=%s total=%s issued=%s", user_id, len(results), issued)
        return results

    def cached(self, token: str) -> bool:
        """纯内存预探：正缓存命中或负缓存命中都算有结论，调用方不必先查库。"""
        return self.store.lookup(token) is not None or self.store.is_missing(token)

    async def verify(self, token: str) -> LinkCheck:
        grant = self.store.lookup(token)
        if grant is not None:
            return LinkCheck(grant, database_miss=False)
        if self.store.is_missing(token):
            return LinkCheck(None, database_miss=False)
        digest = self.store.digest(token)
        now_ms = self.store.clock_ms()
        async with self.read_factory() as read:
            record = await self.token_repository_factory(read).get_token(digest)
        if record is None or self.store.expired(record, now_ms):
            self.store.mark_missing(token)
            return LinkCheck(None, database_miss=True)
        record = replace(record, last_used_ms=now_ms)
        self.store.cache(digest, record)
        return LinkCheck(
            LinkGrant(
                record.user_id,
                record.file_id,
                record.path,
                record.credential_generation,
                digest,
                now_ms,
            ),
            database_miss=False,
        )

    async def mark_used(self, grant: LinkGrant) -> None:
        """验证成功但请求失败的补偿续期：保持「命中即滑动」的老语义。

        记录已撤销或过期时不写回，调用方的原始错误保持不变。
        """
        async with self.uow_factory() as uow:
            await self.token_repository_factory(uow).touch_token(
                digest=grant.token_digest, now_ms=grant.verified_at_ms, idle_ms=self.store.idle_ms
            )

    async def _resolve(
        self, repository: DownloadRepository, *, user_id: int, request: LinkRequest
    ) -> _ResolvedLink:
        path = request.path
        record = await repository.get_user_file(user_id=user_id, file_id=request.file_id)
        filename = record.display_name
        if path is None:
            if record.kind is not ContentKind.FILE:
                raise DomainError(ErrorCode.INVALID_INPUT, "目录不能整体下载")
            return _ResolvedLink(filename, None)
        if record.kind is not ContentKind.DIRECTORY:
            raise DomainError(ErrorCode.INVALID_INPUT, "文件不包含子路径")
        entry = await repository.get_entry(content_id=record.content_id, path=path)
        if entry.entry_kind is not ContentKind.FILE:
            raise DomainError(ErrorCode.INVALID_INPUT, "目录条目不能整体下载")
        return _ResolvedLink(entry.name, entry.path)
