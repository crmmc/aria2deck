from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import Protocol, cast

from ...domain.downloads import LIVE_ATTEMPT_STATUSES
from ...domain.errors import DomainError, ErrorCode
from ...domain.settings import SystemSettings
from ..ports import UnitOfWork
from .commands import SubmissionBackend, TrackerProvider
from .lifecycle import DownloadLifecycleService
from .models import AttemptRecord, Submission
from .preflight import (
    HttpPreflight,
    PreflightTimeoutError,
    http_payload_uris,
    payload_json,
)

logger = logging.getLogger(__name__)

UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
Sleep = Callable[[float], Awaitable[None]]

POLL_INTERVAL_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    recovered: int = 0
    uncertain: int = 0
    stopped: int = 0
    failed: int = 0


class FollowRecovery(Protocol):
    async def recover_incomplete(self) -> None: ...

    async def expire_pending(self, now_ms: int) -> None: ...


class RecoveryRepository(Protocol):
    async def list_recovery_submissions(self) -> list[Submission]: ...

    async def list_submitted_http(self) -> list[Submission]: ...

    async def get_preflight_user_id(self, attempt_id: int) -> int | None: ...

    async def rewrite_http_payload(self, source_id: int, payload_json: str) -> None: ...

    async def mark_planned(self, attempt_id: int) -> None: ...

    async def list_uncertain_stops(self) -> list[str]: ...

    async def get_attempt(self, attempt_id: int) -> AttemptRecord: ...

    async def mark_submitted(self, attempt_id: int) -> None: ...

    async def mark_uncertain(self, attempt_id: int) -> None: ...

    async def fail_attempt(
        self,
        attempt_id: int,
        *,
        error_code: str,
        now_ms: int,
        expected_gid: str | None = None,
    ) -> None: ...

    async def mark_stop_confirmed(self, attempt_id: int) -> None: ...

    async def confirm_stopped_gid(self, gid: str) -> None: ...

    async def list_quota_user_ids(self) -> list[int]: ...


class RecoveryQuotaRepository(Protocol):
    async def rebuild(self, user_id: int) -> object: ...


RepositoryFactory = Callable[[UnitOfWork], RecoveryRepository]
QuotaRepositoryFactory = Callable[[UnitOfWork], RecoveryQuotaRepository]


class DownloadRecoveryService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        read_factory: UowFactory,
        repository_factory: RepositoryFactory,
        backend: SubmissionBackend,
        trackers: TrackerProvider,
        clock_ms: Callable[[], int],
        lifecycle: DownloadLifecycleService | None = None,
        follow: FollowRecovery | None = None,
        settings: Callable[[], SystemSettings],
        preflight: HttpPreflight,
        quota_repository_factory: QuotaRepositoryFactory | None = None,
        submission_lock: asyncio.Lock | None = None,
        submission_timeout_ms: int = 60_000,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.uow_factory = uow_factory
        self.read_factory = read_factory
        self.repository_factory = repository_factory
        self.backend = backend
        self.trackers = trackers
        self.clock_ms = clock_ms
        self.lifecycle = lifecycle
        self.follow = follow
        self.settings = settings
        self.preflight = preflight
        self.quota_repository_factory = quota_repository_factory
        self.submission_lock = submission_lock or asyncio.Lock()
        self.submission_timeout_ms = submission_timeout_ms
        self.poll_interval_seconds = poll_interval_seconds
        self.sleep = sleep

    async def _fail_submission(self, submission: Submission, error_code: str) -> bool:
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            # 当前记录校验与失败释放必须共用同一个 BEGIN IMMEDIATE 事务。
            attempt = await repository.get_attempt(submission.attempt_id)
            if (
                attempt.gid != submission.gid
                or attempt.status not in LIVE_ATTEMPT_STATUSES
                or attempt.completed_content_id is not None
                or attempt.ingestion_started_at_ms is not None
            ):
                return False
            await repository.fail_attempt(
                submission.attempt_id,
                error_code=error_code,
                now_ms=self.clock_ms(),
                expected_gid=submission.gid,
            )
        if self.lifecycle is not None:
            await self.lifecycle.broadcast_attempt(submission.attempt_id)
        return True

    async def _preflight_legacy_http(
        self, submission: Submission
    ) -> tuple[Submission, str | None]:
        """升级前登记的 HTTP 来源在提交前预检并改写载荷；返回 (候选, 失败错误码)。

        写入键保持旧键（attempt 复合外键要求与 source 行一致），不改 resource_key。
        """
        source = submission.source
        if source.kind != "http" or source.payload.get("preflighted") is True:
            return submission, None
        try:
            uris = http_payload_uris(source.payload)
            original = source.payload.get("original_uris")
            async with self.read_factory() as read:
                user_id = await self.repository_factory(read).get_preflight_user_id(
                    submission.attempt_id
                )
            result = await self.preflight.payload(
                # 升级遗留的无活跃订阅 attempt 使用稳定的系统桶，不占真实用户额度。
                user_id=user_id or 0,
                uris=uris,
                options=source.options,
                max_bytes=self.settings().max_task_size,
                original_uris=cast(list[str], original) if isinstance(original, list) else uris,
            )
            async with self.uow_factory() as uow:
                await self.repository_factory(uow).rewrite_http_payload(
                    source.id, payload_json(result.as_payload())
                )
        except PreflightTimeoutError:
            raise
        except DomainError as error:
            return submission, error.code.value
        return replace(submission, source=replace(source, payload=result.as_payload())), None

    async def recover_pending(self) -> RecoveryReport:
        async with self.submission_lock:
            # 候选只读预判：没有待办就不开写事务；候选读取与外部提交仍全部在共享锁内。
            async with self.read_factory() as read:
                repository = self.repository_factory(read)
                submissions = await repository.list_recovery_submissions()
                stops = await repository.list_uncertain_stops()
            if not submissions and not stops:
                return RecoveryReport()
            recovered = uncertain = stopped = failed = 0
            for submission in submissions:
                try:
                    if not await self.backend.confirm(gid=submission.gid):
                        # aria2 已有同 gid 的候选不预检：对已在下载的任务预检会白白消耗一次
                        # 上游请求，一次性签名 URL 会被消耗。
                        submission, failure = await self._preflight_legacy_http(submission)
                        if failure is not None:
                            if await self._fail_submission(submission, failure):
                                failed += 1
                            continue
                        replies = await self.backend.submit_many(
                            [submission], trackers=await self.trackers.current()
                        )
                        if (
                            len(replies) != 1
                            or not replies[0].accepted
                            or replies[0].gid != submission.gid
                        ):
                            if replies and not replies[0].accepted:
                                if await self._fail_submission(
                                    submission, replies[0].error_code or "aria2_rejected"
                                ):
                                    failed += 1
                                continue
                            raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "恢复提交无法确认")
                        if not await self.backend.confirm(gid=submission.gid):
                            raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "恢复提交后无法确认")
                    async with self.uow_factory() as uow:
                        await self.repository_factory(uow).mark_submitted(submission.attempt_id)
                    recovered += 1
                except DomainError:
                    async with self.uow_factory() as uow:
                        await self.repository_factory(uow).mark_uncertain(submission.attempt_id)
                    uncertain += 1
                    if self.clock_ms() - submission.created_at_ms >= self.submission_timeout_ms:
                        if await self._fail_submission(submission, "submission_timeout"):
                            failed += 1
        # stops 候选是终态 attempt，不参与提交状态机；网络停止放锁外，aria2 不可达时不阻塞提交。
        for gid in stops:
            try:
                await self.backend.stop(gid=gid)
                async with self.uow_factory() as uow:
                    # 已取消或失败的 GID 都不是 live 资源，按稳定值确认停止。
                    await self.repository_factory(uow).confirm_stopped_gid(gid)
            except DomainError:
                uncertain += 1
                continue
            stopped += 1
        return RecoveryReport(recovered, uncertain, stopped, failed)

    async def _requeue_legacy_submitted(self) -> None:
        """升级前已提交到 aria2 的 HTTP 任务指向已删除的内部 fetch 端点：停止后回到 planned。

        同 gid 重提由 aria2 默认 continue 续传，不丢已下载进度。stop 失败（aria2 不可达）时
        保持 submitted，用户手动重试会走预检路径。
        """
        async with self.read_factory() as read:
            candidates = await self.repository_factory(read).list_submitted_http()
        for submission in candidates:
            if submission.source.payload.get("preflighted") is True:
                continue
            try:
                await self.backend.stop(gid=submission.gid)
            except DomainError as error:
                logger.warning(
                    "升级前 HTTP 任务停止失败，保持已提交状态 attempt_id=%s error_code=%s",
                    submission.attempt_id,
                    error.code.value,
                )
                continue
            async with self.uow_factory() as uow:
                await self.repository_factory(uow).mark_planned(submission.attempt_id)

    async def recover(self) -> RecoveryReport:
        await self._requeue_legacy_submitted()
        report = await self.recover_pending()
        candidates_complete = report.uncertain == 0
        if self.lifecycle is not None:
            if not await self.lifecycle.recover_ingestions():
                candidates_complete = False
            if await self.lifecycle.reconcile_live() is False:
                candidates_complete = False
        if self.follow is not None:
            await self.follow.recover_incomplete()
            await self.follow.expire_pending(self.clock_ms())
        if self.quota_repository_factory is not None:
            async with self.uow_factory() as uow:
                user_ids = await self.repository_factory(uow).list_quota_user_ids()
            for user_id in user_ids:
                async with self.uow_factory() as uow:
                    await self.quota_repository_factory(uow).rebuild(user_id)
        if self.lifecycle is not None:
            if not await self.lifecycle.cleanup_terminal():
                candidates_complete = False
            if candidates_complete:
                try:
                    await self.lifecycle.purge_orphans()
                except DomainError:
                    # 孤儿枚举或清理失败时放弃本轮，不得阻断启动；下轮恢复会重新评估。
                    pass
        return report

    async def run_worker(self) -> None:
        while True:
            await self.recover_pending()
            if self.follow is not None:
                await self.follow.recover_incomplete()
                await self.follow.expire_pending(self.clock_ms())
            await self.sleep(self.poll_interval_seconds)
