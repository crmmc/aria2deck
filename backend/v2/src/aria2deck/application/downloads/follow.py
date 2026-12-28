from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from ...domain.downloads import (
    TERMINAL_SUBSCRIPTION_STATUSES,
    AttemptStatus,
    DownloadPreferences,
    FollowAction,
    FollowState,
    SubscriptionStatus,
    bt_v1_resource_key,
    decide_follow,
    effective_task_status,
)
from ...domain.errors import DomainError, ErrorCode
from ...domain.torrents import MAX_TORRENT_BYTES, TorrentMetadata
from ..ports import UnitOfWork
from .models import (
    AttemptRecord,
    CancellationResult,
    ContentPreparation,
    DownloadObservation,
    DownloadRecord,
    DownloadWriteResult,
    FollowPlan,
    FollowPlanItem,
    FollowRecord,
    ManifestEntry,
    SourceRecord,
)
from .preflight import payload_json
from .torrent_parsing import parse_torrent_offload

PENDING_SELECTION_TTL_MS = 7 * 24 * 60 * 60 * 1000
FOLLOW_CREATE_FAILED = "follow_create_failed"
FOLLOW_APPLY_FAILED = "follow_apply_failed"
# aria2.unpause 对非 paused 任务返回 code=1（不是 missing_gid）：恢复时看到这些状态视为已恢复。
_RESUMED_STATUSES = frozenset({"active", "waiting", "complete"})

logger = logging.getLogger(__name__)


class FollowCommands(Protocol):
    async def cancel(
        self, *, user_id: int, task_ids: list[int]
    ) -> list[DownloadWriteResult]: ...

    async def create_torrent(
        self,
        *,
        user_id: int,
        payload_base64: str,
        selected_file_indexes: list[int] | None,
        allow_rename: bool = True,
        submit: bool = True,
        check_rate_limit: bool = True,
        pause_for_selection: bool = False,
        inherited_display_name: str | None = None,
        exclude_task_id: int | None = None,
    ) -> DownloadWriteResult: ...


class FollowRepository(Protocol):
    async def list_subscription_owners(
        self, attempt_id: int
    ) -> list[tuple[int, int]]: ...

    async def list_live_subscription_owners(
        self, attempt_id: int
    ) -> list[tuple[int, int]]: ...

    async def get_preferences(self, user_id: int) -> DownloadPreferences: ...

    async def get_follow(
        self, *, source_attempt_id: int, user_id: int
    ) -> FollowRecord | None: ...

    async def create_follow(
        self,
        *,
        source_attempt_id: int | None,
        user_id: int,
        state: FollowState,
        info_hash: str | None,
        source_uri: str | None,
        file_count: int | None,
        source_content_id: int | None,
        requires_selection: bool,
        source_delivered: bool,
        error_code: str | None,
        now_ms: int,
        expires_at_ms: int | None = None,
        bt_task_id: int | None = None,
    ) -> FollowRecord: ...

    async def save_follow(self, follow: FollowRecord) -> None: ...

    async def get_follow_for_task(self, task_id: int) -> FollowRecord | None: ...

    async def list_follows_for_task(self, task_id: int) -> list[FollowRecord]: ...

    async def list_open_follows(self) -> list[FollowRecord]: ...

    async def find_pending_follow(
        self, *, user_id: int, info_hash: str
    ) -> FollowRecord | None: ...

    async def get_task(
        self, *, user_id: int, task_id: int
    ) -> DownloadRecord: ...

    async def get_attempt(self, attempt_id: int) -> AttemptRecord: ...

    async def get_source_for_attempt(self, attempt_id: int) -> SourceRecord: ...

    async def find_source(self, resource_key: str) -> SourceRecord | None: ...

    async def find_live_attempt(
        self, resource_keys: Sequence[str]
    ) -> AttemptRecord | None: ...

    async def find_completed_attempt(
        self, resource_keys: Sequence[str]
    ) -> AttemptRecord | None: ...

    async def cancel_subscription(
        self, *, user_id: int, task_id: int, now_ms: int
    ) -> CancellationResult: ...

    async def retarget_follow_task(
        self,
        old_task_id: int,
        new_task_id: int,
        *,
        state: FollowState,
        now_ms: int,
        expected_state: FollowState | None = None,
    ) -> None: ...

    async def retarget_pending_selection(
        self,
        *,
        attempt_id: int,
        source_id: int,
        new_key: str,
        selected_json: str,
    ) -> None: ...

    async def attach_pending_selection(
        self,
        *,
        attempt_id: int,
        source_id: int,
        target_source_id: int,
        new_key: str,
        selected_json: str,
        payload_json: str,
        options_json: str,
        display_name: str,
        display_uri: str | None,
    ) -> None: ...

    async def resize_reservation(
        self, *, attempt_id: int, target_bytes: int, now_ms: int
    ) -> None: ...

    async def finish_terminal_cleanup(
        self, attempt_id: int, *, expected_gid: str, now_ms: int
    ) -> None: ...

    async def mark_stop_uncertain(self, attempt_id: int) -> None: ...


class FollowBackend(Protocol):
    async def snapshot(
        self, *, gid: str, attempt_id: int
    ) -> DownloadObservation | None: ...

    async def change_option(self, *, gid: str, options: dict[str, str]) -> None: ...

    async def unpause(self, *, gid: str) -> None: ...

    async def stop(self, *, gid: str) -> None: ...


class FollowContentStore(Protocol):
    def physical_path(self, storage_path: str) -> Path: ...

    async def cleanup_attempt(self, attempt_id: int) -> None: ...


UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]
RepositoryFactory = Callable[[UnitOfWork], FollowRepository]


class TorrentFollowService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        commands: FollowCommands,
        content_store: FollowContentStore,
        backend: FollowBackend,
        clock_ms: Callable[[], int],
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.commands = commands
        self.content_store = content_store
        self.backend = backend
        self.clock_ms = clock_ms

    async def _metadata(
        self, preparation: ContentPreparation, manifest: tuple[ManifestEntry, ...]
    ) -> TorrentMetadata | None:
        if len(manifest) != 1 or manifest[0].size > MAX_TORRENT_BYTES:
            return None
        payload = await asyncio.to_thread(
            self.content_store.physical_path(preparation.storage_path).read_bytes
        )
        try:
            return await parse_torrent_offload(base64.b64encode(payload).decode())
        except DomainError as error:
            if error.code is ErrorCode.INVALID_INPUT:
                return None
            raise

    async def plan(
        self,
        *,
        attempt: AttemptRecord,
        source: SourceRecord,
        preparation: ContentPreparation,
        manifest: tuple[ManifestEntry, ...],
    ) -> FollowPlan:
        if source.kind not in ("http", "magnet"):
            return FollowPlan()
        metadata = await self._metadata(preparation, manifest)
        async with self.uow_factory() as uow:
            subscribers = await self.repository_factory(uow).list_live_subscription_owners(
                attempt.id
            )
        items: list[FollowPlanItem] = []
        for source_task_id, user_id in subscribers:
            items.append(
                await self._start_follow_for_user(
                    user_id=user_id,
                    metadata=metadata,
                    source_attempt_id=attempt.id,
                    source_task_id=source_task_id,
                    source_uri=source.display_uri,
                    source_content_id=attempt.completed_content_id,
                    inherited_display_name=metadata.name if metadata is not None else None,
                )
            )
        return FollowPlan(tuple(items))

    async def plan_uploaded(
        self, *, user_id: int, payload_base64: str, allow_rename: bool = True
    ) -> FollowPlanItem:
        """上传种子：没有源 attempt 与源任务，对上传者本人走同一套跟随决策。"""
        metadata = await parse_torrent_offload(payload_base64, None)
        return await self._start_follow_for_user(
            user_id=user_id,
            metadata=metadata,
            source_attempt_id=None,
            source_task_id=None,
            source_uri=None,
            source_content_id=None,
            inherited_display_name=None,
            allow_rename=allow_rename,
            force_auto_follow=True,
        )

    async def _start_follow_for_user(
        self,
        *,
        user_id: int,
        metadata: TorrentMetadata | None,
        source_attempt_id: int | None,
        source_task_id: int | None,
        source_uri: str | None,
        source_content_id: int | None,
        inherited_display_name: str | None,
        allow_rename: bool = True,
        force_auto_follow: bool = False,
    ) -> FollowPlanItem:
        """为一个订阅者走「查 follow → 查偏好 → decide_follow → 建 follow → 建 BT 任务」；上传种子没有源 attempt。"""
        torrent_valid = metadata is not None
        file_count = len(metadata.files) if metadata is not None else 0
        info_hash = metadata.info_hash if metadata is not None else None
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            follow = None
            # follow 以源 attempt 识别：上传种子没有源 attempt，每次都新建，不能拿 (NULL, user_id) 查到别的上传。
            if source_attempt_id is not None:
                follow = await repository.get_follow(
                    source_attempt_id=source_attempt_id, user_id=user_id
                )
            if follow is None:
                preferences = await repository.get_preferences(user_id)
                # 上传种子是明确的 BT 请求：auto_follow_bt 只约束 HTTP 下到 .torrent 时是否跟随，对上传不生效。
                if force_auto_follow and not preferences.auto_follow_bt:
                    preferences = replace(preferences, auto_follow_bt=True)
                action = decide_follow(
                    torrent_valid=torrent_valid,
                    file_count=file_count,
                    preferences=preferences,
                )
                if action is FollowAction.NOT_TORRENT:
                    state = FollowState.NOT_TORRENT
                    requires_selection = False
                    deliver_source = True
                elif action is FollowAction.DELIVER_ONLY:
                    state = FollowState.DELIVER_ONLY
                    requires_selection = False
                    deliver_source = True
                else:
                    state = FollowState.CREATING
                    requires_selection = action is FollowAction.CREATE_PENDING
                    deliver_source = preferences.keep_follow_source_torrent
                follow = await repository.create_follow(
                    source_attempt_id=source_attempt_id,
                    user_id=user_id,
                    state=state,
                    info_hash=info_hash,
                    source_uri=source_uri,
                    file_count=file_count,
                    source_content_id=source_content_id,
                    requires_selection=requires_selection,
                    source_delivered=deliver_source,
                    error_code=None,
                    now_ms=self.clock_ms(),
                )
            elif follow.bt_task_id is None and follow.state in {
                FollowState.NOT_TORRENT,
                FollowState.DELIVER_ONLY,
                FollowState.FAILED,
            }:
                follow = replace(
                    follow, source_delivered=True, updated_at_ms=self.clock_ms()
                )
                await repository.save_follow(follow)
        if follow.bt_task_id is not None:
            return FollowPlanItem(user_id, follow.source_delivered, follow)
        if follow.state in {
            FollowState.NOT_TORRENT,
            FollowState.DELIVER_ONLY,
            FollowState.FAILED,
        }:
            return FollowPlanItem(user_id, True, follow)
        if metadata is None:
            follow = replace(
                follow,
                state=FollowState.FAILED,
                source_delivered=True,
                error_code=FOLLOW_CREATE_FAILED,
                updated_at_ms=self.clock_ms(),
            )
            async with self.uow_factory() as uow:
                await self.repository_factory(uow).save_follow(follow)
            return FollowPlanItem(user_id, True, follow)
        if follow.requires_selection:
            async with self.uow_factory() as uow:
                repository = self.repository_factory(uow)
                shared = await repository.find_pending_follow(
                    user_id=user_id, info_hash=metadata.info_hash
                )
            if shared is not None and shared.id != follow.id:
                follow = replace(
                    follow,
                    state=FollowState.PENDING_SELECTION,
                    bt_task_id=shared.bt_task_id,
                    expires_at_ms=shared.expires_at_ms,
                    updated_at_ms=self.clock_ms(),
                )
                async with self.uow_factory() as uow:
                    await self.repository_factory(uow).save_follow(follow)
                return FollowPlanItem(user_id, follow.source_delivered, follow)
        try:
            result = await self.commands.create_torrent(
                user_id=user_id,
                payload_base64=metadata.payload_base64,
                selected_file_indexes=None,
                allow_rename=allow_rename,
                check_rate_limit=False,
                pause_for_selection=follow.requires_selection,
                inherited_display_name=inherited_display_name,
                # 保留源种子时源任务完成会建同名 user_file，源订阅名必须留在占用集，
                # BT 任务才能拿到带序号的名字；不交付源文件时源订阅名可以交接给 BT 任务。
                exclude_task_id=None if follow.source_delivered else source_task_id,
            )
        except DomainError as error:
            result = DownloadWriteResult(
                accepted=False,
                error_code=error.code.value,
                message=str(error),
            )
        if result.accepted and result.task_id is not None:
            follow = replace(
                follow,
                state=(
                    FollowState.PENDING_SELECTION
                    if follow.requires_selection
                    else FollowState.FOLLOWED
                ),
                bt_task_id=result.task_id,
                expires_at_ms=(
                    self.clock_ms() + PENDING_SELECTION_TTL_MS
                    if follow.requires_selection
                    else None
                ),
                error_code=None,
                updated_at_ms=self.clock_ms(),
            )
        else:
            follow = replace(
                follow,
                state=FollowState.FAILED,
                source_delivered=True,
                error_code=result.error_code or FOLLOW_CREATE_FAILED,
                updated_at_ms=self.clock_ms(),
            )
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).save_follow(follow)
        return FollowPlanItem(user_id, follow.source_delivered, follow)

    async def confirm_selection(
        self, *, user_id: int, task_id: int, selected_file_indexes: list[int]
    ) -> DownloadWriteResult:
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            record = await repository.get_task(user_id=user_id, task_id=task_id)
            attempt = await repository.get_attempt(record.attempt_id)
            source = await repository.get_source_for_attempt(attempt.id)
            follow = await repository.get_follow_for_task(task_id)
        if (
            effective_task_status(record.subscription_status, record.attempt_status)
            is not SubscriptionStatus.PAUSED
            or attempt.status is not AttemptStatus.PAUSED
            or attempt.error_code != "selection_paused"
            or follow is None
            or follow.state is not FollowState.PENDING_SELECTION
            or follow.info_hash is None
            or follow.file_count is None
        ):
            raise DomainError(ErrorCode.INVALID_STATE, "文件选择已确认")
        if (
            not selected_file_indexes
            or any(
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 1 <= index <= follow.file_count
                for index in selected_file_indexes
            )
            or len(set(selected_file_indexes)) != len(selected_file_indexes)
        ):
            raise DomainError(ErrorCode.INVALID_INPUT, "请选择至少一个有效文件")
        indexes = sorted(selected_file_indexes)
        snapshot = await self.backend.snapshot(gid=attempt.gid, attempt_id=attempt.id)
        if snapshot is None:
            raise DomainError(ErrorCode.INVALID_STATE, "无法读取种子文件清单")
        sizes = {item.index: item.total_bytes for item in snapshot.files}
        if any(index not in sizes for index in indexes):
            raise DomainError(ErrorCode.INVALID_INPUT, "种子文件选择无效")
        selected_size = sum(sizes[index] for index in indexes)
        target_key = bt_v1_resource_key(follow.info_hash, indexes)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            live = await repository.find_live_attempt((target_key,))
            completed = await repository.find_completed_attempt((target_key,))
        existing = live or completed
        if existing is not None:
            payload = source.payload.get("torrent")
            if not isinstance(payload, str):
                raise DomainError(ErrorCode.INVALID_STATE, "种子来源数据无效")
            result = await self.commands.create_torrent(
                user_id=user_id,
                payload_base64=payload,
                selected_file_indexes=indexes,
                allow_rename=True,
                check_rate_limit=False,
                inherited_display_name=record.name,
                exclude_task_id=task_id,
            )
            if not result.accepted or result.task_id is None:
                raise DomainError(ErrorCode.INVALID_STATE, "文件选择无法应用")
            async with self.uow_factory() as uow:
                repository = self.repository_factory(uow)
                cancellation = await repository.cancel_subscription(
                    user_id=user_id, task_id=task_id, now_ms=self.clock_ms()
                )
                await repository.retarget_follow_task(
                    task_id,
                    result.task_id,
                    state=FollowState.FOLLOWED,
                    now_ms=self.clock_ms(),
                )
            # 事务已提交：引擎停止失败不改变结果，attempt 留 uncertain 交给 recover_pending
            # 重发 stop 收敛，响应与 cancel 端点同一语义（accepted 表示已提交）。
            stop_confirmed = True
            if cancellation.stop_attempt:
                try:
                    await self.backend.stop(gid=attempt.gid)
                except DomainError:
                    stop_confirmed = False
                    logger.warning(
                        "文件选择已应用但引擎未确认停止 attempt_id=%s gid=%s",
                        attempt.id,
                        attempt.gid,
                    )
                    async with self.uow_factory() as uow:
                        await self.repository_factory(uow).mark_stop_uncertain(attempt.id)
                if stop_confirmed:
                    await self.content_store.cleanup_attempt(attempt.id)
                    async with self.uow_factory() as uow:
                        await self.repository_factory(uow).finish_terminal_cleanup(
                            attempt.id,
                            expected_gid=attempt.gid,
                            now_ms=self.clock_ms(),
                        )
            return DownloadWriteResult(
                accepted=True,
                task_id=result.task_id,
                attempt_id=result.attempt_id,
                outcome=result.outcome,
                stop_confirmed=stop_confirmed,
            )
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            current_record = await repository.get_task(user_id=user_id, task_id=task_id)
            current_attempt = await repository.get_attempt(record.attempt_id)
            current_follow = await repository.get_follow_for_task(task_id)
            if (
                effective_task_status(
                    current_record.subscription_status, current_record.attempt_status
                )
                is not SubscriptionStatus.PAUSED
                or current_attempt.status is not AttemptStatus.PAUSED
                or current_attempt.error_code != "selection_paused"
                or current_follow is None
                or current_follow.state is not FollowState.PENDING_SELECTION
                or current_follow.info_hash is None
                or current_follow.file_count is None
            ):
                raise DomainError(ErrorCode.STALE_EVENT, "文件选择已确认或任务状态已变化")
            record = current_record
            attempt = current_attempt
            follow = current_follow
            selected_json = payload_json(indexes)
            existing_source = await repository.find_source(target_key)
            if existing_source is None:
                await repository.retarget_pending_selection(
                    attempt_id=attempt.id,
                    source_id=source.id,
                    new_key=target_key,
                    selected_json=selected_json,
                )
            else:
                # download_sources.resource_key 全局唯一：同选择集曾创建过的任务（attempt 已终态
                # 或 completed 内容已进删除链）永久占着 target_key，改键必撞约束，改为让 attempt
                # 直接指向该 source 行。事务外查询之后才出现的 live attempt 不能挂接
                # （撞 live 唯一索引），让用户重试时走加入分支。
                if await repository.find_live_attempt((target_key,)) is not None:
                    raise DomainError(ErrorCode.STALE_EVENT, "同选择集任务已在下载，请重试")
                await repository.attach_pending_selection(
                    attempt_id=attempt.id,
                    source_id=source.id,
                    target_source_id=existing_source.id,
                    new_key=target_key,
                    selected_json=selected_json,
                    payload_json=payload_json(source.payload),
                    options_json=payload_json(source.options),
                    display_name=source.display_name,
                    display_uri=source.display_uri,
                )
            await repository.resize_reservation(
                attempt_id=attempt.id,
                target_bytes=selected_size,
                now_ms=self.clock_ms(),
            )
            await repository.retarget_follow_task(
                task_id,
                task_id,
                state=FollowState.APPLYING_SELECTION,
                now_ms=self.clock_ms(),
                expected_state=FollowState.PENDING_SELECTION,
            )
        await self.backend.change_option(
            gid=attempt.gid,
            options={"select-file": ",".join(str(index) for index in indexes)},
        )
        await self.backend.unpause(gid=attempt.gid)
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).retarget_follow_task(
                task_id,
                task_id,
                state=FollowState.FOLLOWED,
                now_ms=self.clock_ms(),
            )
        return DownloadWriteResult(
            accepted=True, task_id=task_id, attempt_id=attempt.id
        )

    async def recover_incomplete(self) -> None:
        async with self.uow_factory() as uow:
            follows = await self.repository_factory(uow).list_open_follows()
        recovered_tasks: set[int] = set()
        for follow in follows:
            # 单条 follow 的失败只记日志：不得拖垮整轮，更不得让恢复 worker 退出。
            try:
                await self._recover_follow(follow, recovered_tasks)
            except DomainError as error:
                logger.warning(
                    "跟随恢复失败，下一轮重试 source_attempt_id=%s task_id=%s state=%s error_code=%s",
                    follow.source_attempt_id,
                    follow.bt_task_id,
                    follow.state.value,
                    error.code.value,
                )

    async def _recover_follow(
        self, follow: FollowRecord, recovered_tasks: set[int]
    ) -> None:
        if follow.state is FollowState.CREATING:
            async with self.uow_factory() as uow:
                repository = self.repository_factory(uow)
                if follow.source_attempt_id is not None:
                    source_attempt = await repository.get_attempt(follow.source_attempt_id)
                    if source_attempt.status not in {
                        AttemptStatus.COMPLETED,
                        AttemptStatus.FAILED,
                        AttemptStatus.CANCELLED,
                    }:
                        return
                # 上传种子的 follow 没有源 attempt 可等：CREATING 只可能是建 BT 任务途中中断，直接收口为失败。
                await repository.save_follow(
                    replace(
                        follow,
                        state=FollowState.FAILED,
                        source_delivered=True,
                        error_code=FOLLOW_CREATE_FAILED,
                        updated_at_ms=self.clock_ms(),
                    )
                )
            return
        if (
            follow.state is not FollowState.APPLYING_SELECTION
            or follow.bt_task_id is None
            or follow.bt_task_id in recovered_tasks
        ):
            return
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            record = await repository.get_task(
                user_id=follow.user_id, task_id=follow.bt_task_id
            )
            attempt = await repository.get_attempt(record.attempt_id)
            source = await repository.get_source_for_attempt(attempt.id)
            if attempt.status is AttemptStatus.COMPLETED:
                # unpause 成功后、置 followed 前任务已跑完：按已跟随收口。
                await repository.retarget_follow_task(
                    follow.bt_task_id,
                    follow.bt_task_id,
                    state=FollowState.FOLLOWED,
                    now_ms=self.clock_ms(),
                )
                recovered_tasks.add(follow.bt_task_id)
                return
            if attempt.status in {AttemptStatus.FAILED, AttemptStatus.CANCELLED}:
                # 任务已终止（例如 GID 缺失被判失败），选择无从应用。
                await repository.save_follow(
                    replace(
                        follow,
                        state=FollowState.FAILED,
                        error_code=FOLLOW_APPLY_FAILED,
                        updated_at_ms=self.clock_ms(),
                    )
                )
                return
        if source.selected_file_indexes is None:
            return
        snapshot = await self.backend.snapshot(gid=attempt.gid, attempt_id=attempt.id)
        # 已恢复的直接收口；GID 缺失或出错/被移除的任务交给 lifecycle 判定终态后由上面收口。
        if snapshot is None or snapshot.status not in {*_RESUMED_STATUSES, "paused"}:
            return
        if snapshot.status == "paused":
            await self.backend.change_option(
                gid=attempt.gid,
                options={
                    "select-file": ",".join(
                        str(index) for index in source.selected_file_indexes
                    )
                },
            )
            await self.backend.unpause(gid=attempt.gid)
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).retarget_follow_task(
                follow.bt_task_id,
                follow.bt_task_id,
                state=FollowState.FOLLOWED,
                now_ms=self.clock_ms(),
            )
        recovered_tasks.add(follow.bt_task_id)

    async def expire_pending(self, now_ms: int) -> None:
        async with self.uow_factory() as uow:
            follows = await self.repository_factory(uow).list_open_follows()
        expired_tasks: set[int] = set()
        for follow in follows:
            if (
                follow.state is not FollowState.PENDING_SELECTION
                or follow.bt_task_id is None
                or follow.expires_at_ms is None
                or follow.expires_at_ms > now_ms
                or follow.bt_task_id in expired_tasks
            ):
                continue
            # 到期时 BT 任务已终态或订阅行已不在该用户名下：直接标 expired，不再取消。
            # 终态订阅取消会抛 INVALID_STATE，旧实现每轮白开一次写事务再回滚。
            try:
                async with self.uow_factory() as uow:
                    record = await self.repository_factory(uow).get_task(
                        user_id=follow.user_id, task_id=follow.bt_task_id
                    )
                closed = (
                    effective_task_status(record.subscription_status, record.attempt_status)
                    in TERMINAL_SUBSCRIPTION_STATUSES
                )
            except DomainError as error:
                if error.code is not ErrorCode.NOT_FOUND:
                    raise
                closed = True
            if closed:
                async with self.uow_factory() as uow:
                    await self.repository_factory(uow).retarget_follow_task(
                        follow.bt_task_id,
                        follow.bt_task_id,
                        state=FollowState.EXPIRED,
                        now_ms=now_ms,
                    )
                expired_tasks.add(follow.bt_task_id)
                continue
            results = await self.commands.cancel(
                user_id=follow.user_id, task_ids=[follow.bt_task_id]
            )
            if not results or not results[0].accepted:
                continue
            async with self.uow_factory() as uow:
                await self.repository_factory(uow).retarget_follow_task(
                    follow.bt_task_id,
                    follow.bt_task_id,
                    state=FollowState.EXPIRED,
                    now_ms=now_ms,
                )
            expired_tasks.add(follow.bt_task_id)

    async def on_task_failed(self, *, attempt_id: int) -> None:
        # lifecycle 写终态时经此收口 follow（_fail 与 _stop_failed 都挂在这里）：只收
        # pending_selection，followed 由取消收口，applying_selection 由 _recover_follow 收口。
        # bt_task_id 保留供重试沿用。
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            source = await repository.get_source_for_attempt(attempt_id)
            if source.kind != "torrent":
                return
            for task_id, user_id in await repository.list_subscription_owners(attempt_id):
                for follow in await repository.list_follows_for_task(task_id):
                    if (
                        follow.state is FollowState.PENDING_SELECTION
                        and follow.user_id == user_id
                    ):
                        await repository.save_follow(
                            replace(
                                follow,
                                state=FollowState.FAILED,
                                updated_at_ms=self.clock_ms(),
                            )
                        )

    async def on_task_cancelled(self, *, user_id: int, task_id: int) -> None:
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            follows = await repository.list_follows_for_task(task_id)
            for follow in follows:
                if follow.user_id == user_id and follow.state in {
                    FollowState.PENDING_SELECTION,
                    FollowState.APPLYING_SELECTION,
                    FollowState.FOLLOWED,
                }:
                    await repository.save_follow(
                        replace(
                            follow,
                            state=FollowState.CANCELLED,
                            updated_at_ms=self.clock_ms(),
                        )
                    )

    async def retry_requires_selection(self, task_id: int) -> bool:
        async with self.uow_factory() as uow:
            follow = await self.repository_factory(uow).get_follow_for_task(task_id)
        return follow is not None and follow.requires_selection

    async def on_task_retried(
        self, *, old_task_id: int, new_task_id: int, requires_selection: bool
    ) -> None:
        state = (
            FollowState.PENDING_SELECTION
            if requires_selection
            else FollowState.FOLLOWED
        )
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            await repository.retarget_follow_task(
                old_task_id,
                new_task_id,
                state=state,
                now_ms=self.clock_ms(),
            )
            follows = await repository.list_follows_for_task(new_task_id)
            for follow in follows:
                await repository.save_follow(
                    replace(
                        follow,
                        expires_at_ms=(
                            self.clock_ms() + PENDING_SELECTION_TTL_MS
                            if requires_selection
                            else None
                        ),
                        updated_at_ms=self.clock_ms(),
                    )
                )
