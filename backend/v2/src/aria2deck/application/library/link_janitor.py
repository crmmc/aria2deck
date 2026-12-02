"""临时下载链接的过期清理：内存缓存与 SQLite 摘要行一起收敛。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager

from ..ports import UnitOfWork
from .download_links import DownloadLinkStore, LinkTokenRepository

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 60.0

TokenRepositoryFactory = Callable[[UnitOfWork], LinkTokenRepository]
UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
Sleep = Callable[[float], Awaitable[object]]


class DownloadLinkJanitor:
    """每轮清掉过期内存条目与数据库行；清理失败只记日志，留到下一轮再试。"""

    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        token_repository_factory: TokenRepositoryFactory,
        store: DownloadLinkStore,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.uow_factory = uow_factory
        self.token_repository_factory = token_repository_factory
        self.store = store
        self.poll_interval_seconds = poll_interval_seconds
        self.sleep = sleep

    async def run_worker(self) -> None:
        while True:
            await self.step_once()
            await self.sleep(self.poll_interval_seconds)

    async def step_once(self) -> tuple[int, int, int]:
        """返回 (清掉的正缓存条数, 清掉的负缓存条数, 删除的数据库行数)。"""
        dropped_tokens, dropped_missing = self.store.sweep()
        now_ms = self.store.clock_ms()
        try:
            async with self.uow_factory() as uow:
                purged = await self.token_repository_factory(uow).purge_expired(
                    now_ms=now_ms, idle_ms=self.store.idle_ms
                )
        except Exception as error:  # 清理失败不得影响在线请求，下一轮重试
            logger.warning("下载链接过期清理失败 error_type=%s", type(error).__name__)
            purged = 0
        return dropped_tokens, dropped_missing, purged
