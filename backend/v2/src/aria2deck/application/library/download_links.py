"""临时下载链接：进程内令牌存储（滑动过期 + LRU 容量）与批量签发编排。"""

from __future__ import annotations

import logging
import secrets
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from ...domain.content import ContentKind
from ...domain.errors import DomainError, ErrorCode
from ..ports import UnitOfWork
from .download import DownloadRepository

logger = logging.getLogger(__name__)

DEFAULT_CAPACITY = 10_000
DEFAULT_IDLE_MS = 30 * 60 * 1000
DEFAULT_MAX_MS = 12 * 3600 * 1000


@dataclass(slots=True)
class LinkRecord:
    user_id: int
    file_id: int
    path: str | None
    credential_generation: int
    last_used_ms: int
    max_expires_at_ms: int


@dataclass(frozen=True, slots=True)
class LinkGrant:
    user_id: int
    file_id: int
    path: str | None
    credential_generation: int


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


class DownloadLinkStore:
    """临时下载链接的进程内令牌存储：命中即滑动续期，静置或到达最大存活即失效。

    shortcut: 单实例部署下内存即权威；多实例需换共享存储；重启即全部失效。
    """

    def __init__(
        self,
        *,
        clock_ms: Callable[[], int],
        capacity: int = DEFAULT_CAPACITY,
        idle_ms: int = DEFAULT_IDLE_MS,
        max_ms: int = DEFAULT_MAX_MS,
    ) -> None:
        if capacity < 1 or idle_ms < 1 or max_ms < 1:
            raise DomainError(ErrorCode.INVALID_INPUT, "链接容量或有效期无效")
        self.clock_ms = clock_ms
        self.capacity = capacity
        self.idle_ms = idle_ms
        self.max_ms = max_ms
        self._tokens: OrderedDict[str, LinkRecord] = OrderedDict()
        self._by_user: defaultdict[int, set[str]] = defaultdict(set)

    def issue(
        self, *, user_id: int, file_id: int, path: str | None, credential_generation: int
    ) -> str:
        now = self.clock_ms()
        if len(self._tokens) >= self.capacity:
            self._evict_expired(now)
        while len(self._tokens) >= self.capacity:
            self._evict_lru()
        token = secrets.token_urlsafe(32)
        self._tokens[token] = LinkRecord(
            user_id, file_id, path, credential_generation, now, now + self.max_ms
        )
        self._by_user[user_id].add(token)
        return token

    def verify(self, token: str) -> LinkGrant | None:
        record = self._tokens.get(token)
        if record is None:
            return None
        now = self.clock_ms()
        if now >= min(record.last_used_ms + self.idle_ms, record.max_expires_at_ms):
            self._remove(token, record)
            return None
        # 检查与滑动之间没有 await：asyncio 单线程下原子，无需加锁。
        record.last_used_ms = now
        self._tokens.move_to_end(token)
        return LinkGrant(record.user_id, record.file_id, record.path, record.credential_generation)

    def revoke_user(self, user_id: int) -> int:
        tokens = self._by_user.pop(user_id, set())
        for token in tokens:
            del self._tokens[token]
        return len(tokens)

    def _remove(self, token: str, record: LinkRecord) -> None:
        del self._tokens[token]
        tokens = self._by_user[record.user_id]
        tokens.discard(token)
        if not tokens:
            del self._by_user[record.user_id]

    def _evict_expired(self, now: int) -> None:
        for token, record in list(self._tokens.items()):
            if now >= min(record.last_used_ms + self.idle_ms, record.max_expires_at_ms):
                self._remove(token, record)

    def _evict_lru(self) -> None:
        token, record = next(iter(self._tokens.items()))
        self._remove(token, record)


RepositoryFactory = Callable[[UnitOfWork], DownloadRepository]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


class DownloadLinkService:
    """批量签发：一次事务内逐条校验归属与存在性，不取内容、不建读租约。"""

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        store: DownloadLinkStore,
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.store = store

    async def issue(
        self,
        *,
        user_id: int,
        credential_generation: int,
        requests: Sequence[LinkRequest],
    ) -> list[IssuedLink]:
        results: list[IssuedLink] = []
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            for request in requests:
                results.append(
                    await self._issue_one(
                        repository,
                        user_id=user_id,
                        credential_generation=credential_generation,
                        request=request,
                    )
                )
        issued = sum(1 for result in results if isinstance(result, LinkIssued))
        logger.info("签发下载链接 user_id=%s total=%s issued=%s", user_id, len(results), issued)
        return results

    async def _issue_one(
        self,
        repository: DownloadRepository,
        *,
        user_id: int,
        credential_generation: int,
        request: LinkRequest,
    ) -> IssuedLink:
        path = request.path
        try:
            record = await repository.get_user_file(user_id=user_id, file_id=request.file_id)
            filename = record.display_name
            if path is None:
                if record.kind is not ContentKind.FILE:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录不能整体下载")
            else:
                if record.kind is not ContentKind.DIRECTORY:
                    raise DomainError(ErrorCode.INVALID_INPUT, "文件不包含子路径")
                entry = await repository.get_entry(content_id=record.content_id, path=path)
                if entry.entry_kind is not ContentKind.FILE:
                    raise DomainError(ErrorCode.INVALID_INPUT, "目录条目不能整体下载")
                path = entry.path
                filename = entry.name
        except DomainError as error:
            return LinkRejected(str(error.code), str(error))
        return LinkIssued(
            self.store.issue(
                user_id=user_id,
                file_id=request.file_id,
                path=path,
                credential_generation=credential_generation,
            ),
            filename,
        )
