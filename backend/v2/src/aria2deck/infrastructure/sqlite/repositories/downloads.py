from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from sqlalchemy import String, and_, bindparam, case, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Row, RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement, Join, Select

from ....application.downloads.models import (
    AttemptRecord,
    CancellationResult,
    DownloadRecord,
    FollowLink,
    FollowRecord,
    HistoryExpiration,
    ManifestEntry,
    SourceRecord,
    Submission,
)
from ....domain.content import ContentDeletionState
from ....domain.downloads import (
    ADMISSION_PAUSED,
    ATTEMPT_TERMINAL_TO_SUBSCRIPTION,
    EXTERNAL_PAUSED,
    LIVE_ATTEMPT_STATUSES,
    LIVE_SUBSCRIPTION_STATUSES,
    SYSTEM_PAUSE_CODES,
    TERMINAL_SUBSCRIPTION_STATUSES,
    AttemptStatus,
    DownloadPreferences,
    FollowState,
    SubscriptionStatus,
    TaskCursor,
    allocate_download_display_name,
    effective_task_status,
    plan_cancellation,
    reconciled_total_length,
    require_gid_match,
    transition_attempt,
    transition_subscription,
)
from ....domain.errors import DomainError, ErrorCode
from ....domain.packs import PackStatus
from ....domain.quota import PhysicalDownload, available_machine_bytes
from ..schema import (
    attempt_manifests,
    content_objects,
    download_attempts,
    download_preferences,
    download_sources,
    pack_jobs,
    task_subscriptions,
    torrent_follows,
    user_files,
    users,
)
from .content import DELETE_LEASE_OWNER, DELETE_LEASE_TTL_MS, ContentRepository
from .packs import PackRepository
from .quota import QuotaRepository

# 排序键白名单：枚举值映射到列对象，禁止任何用户输入以字符串形式拼进 SQL。
_TASK_SORT_COLUMNS: dict[str, ColumnElement[Any]] = {
    "created_at": task_subscriptions.c.created_at_ms,
    "updated_at": task_subscriptions.c.updated_at_ms,
    "name": task_subscriptions.c.display_name,
    "size": download_attempts.c.total_length,
}

# effective_task_status 的 SQL 同构（domain/downloads.py 是唯一规则所有者，
# 这里只把同一映射翻译成 CASE；终态订阅优先，其次 attempt 终态映射，否则订阅态）。
_EFFECTIVE_TASK_STATUS = case(
    (
        task_subscriptions.c.status.in_(
            [status.value for status in TERMINAL_SUBSCRIPTION_STATUSES]
        ),
        task_subscriptions.c.status,
    ),
    *[
        (download_attempts.c.status == attempt.value, subscription.value)
        for attempt, subscription in ATTEMPT_TERMINAL_TO_SUBSCRIPTION.items()
    ],
    else_=task_subscriptions.c.status,
)

_OPEN_FOLLOW_STATES = (
    FollowState.CREATING,
    FollowState.PENDING_SELECTION,
    FollowState.APPLYING_SELECTION,
)


def _open_states_indexed() -> ColumnElement[bool]:
    """以字面量复述 `ix_torrent_follows_open` 的部分索引条件。

    SQLite 只在查询 WHERE 与索引 WHERE 精确匹配时才用部分索引：`IN (?, ?, ?)` 绑定参数不匹配
    `IN ('creating','pending_selection','applying_selection')`，单值等值也不做「属于列表」的推导。
    两条 follow 查询因此都带上这个字面量列表，`find_pending_follow` 另保留等值条件做实际过滤。
    值取自 FollowState 常量而非外部输入，转义由 SQLAlchemy 的 literal_execute 负责。
    """
    return torrent_follows.c.state.in_(
        [
            bindparam(f"follow_state_{index}", state.value, type_=String, literal_execute=True)
            for index, state in enumerate(_OPEN_FOLLOW_STATES)
        ]
    )

# 终态与非终态订阅的状态值：统计把计数拆成「终态覆盖索引计数」与「非终态 JOIN 计数」
# 两段，两者按 SubscriptionStatus 互补划分，行集合互斥且合起来覆盖该用户的全部订阅行。
_TERMINAL_STATUS_VALUES = tuple(
    status.value for status in SubscriptionStatus if status in TERMINAL_SUBSCRIPTION_STATUSES
)
_NON_TERMINAL_STATUS_VALUES = tuple(
    status.value
    for status in SubscriptionStatus
    if status not in TERMINAL_SUBSCRIPTION_STATUSES
)

# 统计口径的状态：投影会把「系统暂停码 + 有效状态 paused」记成 queued（等待放行阶段），
# 计数必须跟着投影走；直接按 _EFFECTIVE_TASK_STATUS 分组会把这类任务算成 paused。
# 调整只会 paused → queued，其余状态原样透传，所以「有效状态为 active」的判定不受影响。
_STAT_TASK_STATUS = case(
    (
        and_(
            func.coalesce(
                task_subscriptions.c.error_code, download_attempts.c.error_code
            ).in_(sorted(SYSTEM_PAUSE_CODES)),
            _EFFECTIVE_TASK_STATUS == SubscriptionStatus.PAUSED.value,
        ),
        SubscriptionStatus.QUEUED.value,
    ),
    else_=_EFFECTIVE_TASK_STATUS,
)


# 生命周期轮询的三类候选谓词：候选列表与慢速模式判定共用同一份定义，不另写一份。
def _live_submitted() -> ColumnElement[bool]:
    return and_(
        download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES),
        download_attempts.c.submission_state == "submitted",
    )


def _completion_intent() -> ColumnElement[bool]:
    return and_(
        download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES),
        or_(
            download_attempts.c.completed_content_id.is_not(None),
            download_attempts.c.ingestion_started_at_ms.is_not(None),
        ),
    )


def _terminal_cleanup() -> ColumnElement[bool]:
    return and_(
        download_attempts.c.status.in_(
            (AttemptStatus.COMPLETED, AttemptStatus.FAILED, AttemptStatus.CANCELLED)
        ),
        download_attempts.c.result_consumed_at_ms.is_(None),
        download_attempts.c.submission_state != "uncertain",
    )


def _exists(predicate: ColumnElement[bool]) -> ColumnElement[bool]:
    return select(download_attempts.c.id).where(predicate).exists()


class DownloadRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def create_source(
        self,
        *,
        kind: str,
        resource_key: str,
        payload_json: str,
        options_json: str,
        selected_file_indexes_json: str | None,
        display_name: str,
        display_uri: str | None,
        now_ms: int,
    ) -> int:
        try:
            result = await self.connection.execute(
                download_sources.insert().values(
                    kind=kind,
                    resource_key=resource_key,
                    payload_json=payload_json,
                    options_json=options_json,
                    selected_file_indexes_json=selected_file_indexes_json,
                    display_name=display_name,
                    display_uri=display_uri,
                    created_at_ms=now_ms,
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "下载资源已存在") from None
        return int(result.inserted_primary_key[0])

    async def rebuild_source(
        self,
        *,
        source_id: int,
        resource_key: str,
        payload_json: str,
        options_json: str,
        selected_file_indexes_json: str | None,
        display_name: str,
        display_uri: str | None,
    ) -> None:
        result = await self.connection.execute(
            update(download_sources)
            .where(download_sources.c.id == source_id)
            .where(download_sources.c.resource_key == resource_key)
            .values(
                payload_json=payload_json,
                options_json=options_json,
                selected_file_indexes_json=selected_file_indexes_json,
                display_name=display_name,
                display_uri=display_uri,
                detached_at_ms=None,
            )
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "下载来源已变化，请重试")

    async def rewrite_http_payload(self, source_id: int, payload_json: str) -> None:
        """升级前的 HTTP 来源在预检后改写载荷（最终 URI、original_uris、preflighted、declared_size）。

        不改 resource_key：attempt 通过复合外键引用 source 行，两表换键没有合法的中间态。
        """
        result = await self.connection.execute(
            update(download_sources)
            .where(download_sources.c.id == source_id)
            .where(download_sources.c.kind == "http")
            .values(payload_json=payload_json)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "下载来源已变化，请重试")

    def _attempt(self, row: Row[Any]) -> AttemptRecord:
        record = row._mapping
        return AttemptRecord(
            id=int(record["id"]),
            source_id=int(record["source_id"]),
            resource_key=str(record["resource_key"]),
            gid=str(record["gid"]),
            status=AttemptStatus(record["status"]),
            completed_content_id=(
                None
                if record["completed_content_id"] is None
                else int(record["completed_content_id"])
            ),
            submission_state=str(record["submission_state"]),
            total_length=None if record["total_length"] is None else int(record["total_length"]),
            completed_length=int(record["completed_length"]),
            physical_reserved_bytes=int(record["physical_reserved_bytes"]),
            result_consumed_at_ms=(
                None
                if record["result_consumed_at_ms"] is None
                else int(record["result_consumed_at_ms"])
            ),
            error_code=record["error_code"],
            created_at_ms=int(record["created_at_ms"]),
            ingestion_started_at_ms=(
                None
                if record["ingestion_started_at_ms"] is None
                else int(record["ingestion_started_at_ms"])
            ),
        )

    async def create_attempt(
        self,
        *,
        source_id: int,
        resource_key: str,
        gid: str,
        now_ms: int,
        status: AttemptStatus = AttemptStatus.QUEUED,
        total_length: int | None = None,
        physical_reserved_bytes: int = 0,
        error_code: str | None = None,
    ) -> int:
        try:
            result = await self.connection.execute(
                download_attempts.insert().values(
                    source_id=source_id,
                    resource_key=resource_key,
                    gid=gid,
                    status=status,
                    total_length=total_length,
                    physical_reserved_bytes=physical_reserved_bytes,
                    error_code=error_code,
                    created_at_ms=now_ms,
                    updated_at_ms=now_ms,
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "活动下载或 GID 已存在") from None
        return int(result.inserted_primary_key[0])

    async def get_attempt(self, attempt_id: int) -> AttemptRecord:
        row = (
            await self.connection.execute(
                select(download_attempts).where(download_attempts.c.id == attempt_id)
            )
        ).first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "下载尝试不存在")
        return self._attempt(row)

    async def find_live_attempt(self, resource_keys: Sequence[str]) -> AttemptRecord | None:
        """按键序列（新键 + 升级前旧键）找 live attempt；两代键同时命中时取最早的一条。"""
        row = (
            await self.connection.execute(
                select(download_attempts)
                .where(download_attempts.c.resource_key.in_(tuple(resource_keys)))
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
                .order_by(download_attempts.c.id)
            )
        ).first()
        return None if row is None else self._attempt(row)

    async def complete_attempt(
        self, attempt_id: int, *, content_id: int, now_ms: int
    ) -> None:
        attempt = await self.get_attempt(attempt_id)
        if attempt.status is AttemptStatus.COMPLETED:
            if attempt.completed_content_id == content_id:
                return
            raise DomainError(ErrorCode.INVALID_STATE, "完成尝试不能改写内容身份")
        transition_attempt(attempt.status, AttemptStatus.COMPLETED)
        available_content = (
            await self.connection.execute(
                select(content_objects.c.id)
                .where(content_objects.c.id == content_id)
                .where(content_objects.c.deletion_state == ContentDeletionState.ACTIVE)
            )
        ).first()
        if available_content is None:
            raise DomainError(ErrorCode.NOT_FOUND, "完成内容不存在或不可用")
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .values(
                status=AttemptStatus.COMPLETED,
                completed_content_id=content_id,
                updated_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
        )
        await self.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.attempt_id == attempt_id)
            .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
            .values(
                status=SubscriptionStatus.COMPLETED,
                updated_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
        )

    async def find_completed_content_id(self, resource_key: str) -> int | None:
        value = (
            await self.connection.execute(
                select(download_attempts.c.completed_content_id)
                .join(
                    content_objects,
                    content_objects.c.id == download_attempts.c.completed_content_id,
                )
                .where(download_attempts.c.resource_key == resource_key)
                .where(download_attempts.c.status == AttemptStatus.COMPLETED)
                .where(content_objects.c.deletion_state == ContentDeletionState.ACTIVE)
                .order_by(download_attempts.c.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return None if value is None else int(value)

    async def retarget_pending_selection(
        self,
        *,
        attempt_id: int,
        source_id: int,
        new_key: str,
        selected_json: str,
    ) -> None:
        await self.connection.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
        # 同 source 下已终态的旧尝试仍以旧键挂着，复合外键 (source_id, resource_key) 要求它们
        # 与 source 行一起改键；检查推迟到 COMMIT，此时 source 行已落到 new_key。
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.source_id == source_id)
            .where(download_attempts.c.id != attempt_id)
            .values(resource_key=new_key)
        )
        attempt_update = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status == AttemptStatus.PAUSED)
            .where(download_attempts.c.error_code == "selection_paused")
            .values(resource_key=new_key, error_code=None)
        )
        if attempt_update.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "待选择任务已变化")
        source_update = await self.connection.execute(
            update(download_sources)
            .where(download_sources.c.id == source_id)
            .values(
                resource_key=new_key,
                selected_file_indexes_json=selected_json,
            )
        )
        if source_update.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "待选择来源已变化")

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
    ) -> None:
        """待选择 attempt 挂接到已占住 new_key 的 source 行，不改写该行下的历史 attempt。

        download_sources.resource_key 全局唯一，同选择集曾创建过的任务（attempt 已终态，
        或 completed 内容已进删除链）永久占着该键，改键必然撞约束；挂接让 attempt 直接指向
        既有 source 行，复合外键立即满足，不需要 defer_foreign_keys。既有 source 行的载荷
        刷成本次待选择来源的值，重试与元数据生命周期按最近一次请求走。
        """
        attempt_update = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.source_id == source_id)
            .where(download_attempts.c.status == AttemptStatus.PAUSED)
            .where(download_attempts.c.error_code == "selection_paused")
            .values(source_id=target_source_id, resource_key=new_key, error_code=None)
        )
        if attempt_update.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "待选择任务已变化")
        source_update = await self.connection.execute(
            update(download_sources)
            .where(download_sources.c.id == target_source_id)
            .where(download_sources.c.resource_key == new_key)
            .values(
                payload_json=payload_json,
                options_json=options_json,
                selected_file_indexes_json=selected_json,
                display_name=display_name,
                display_uri=display_uri,
                detached_at_ms=None,
            )
        )
        if source_update.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "待选择来源已变化")

    async def resize_reservation(
        self, *, attempt_id: int, target_bytes: int, now_ms: int
    ) -> None:
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        quota = QuotaRepository(self.connection)
        for row in rows:
            current = int(row.reserved_bytes)
            user_id = int(row.user_id)
            if target_bytes > current:
                await quota.reserve(user_id, target_bytes - current)
            elif target_bytes < current:
                await quota.release(user_id, current - target_bytes)
            await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .values(reserved_bytes=target_bytes, updated_at_ms=now_ms)
            )
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .values(
                total_length=target_bytes,
                physical_reserved_bytes=target_bytes,
                updated_at_ms=now_ms,
            )
        )

    async def create_subscription(
        self,
        *,
        attempt_id: int,
        user_id: int,
        reserved_bytes: int,
        display_name: str,
        display_uri: str | None,
        now_ms: int,
        status: SubscriptionStatus = SubscriptionStatus.QUEUED,
    ) -> int:
        try:
            result = await self.connection.execute(
                task_subscriptions.insert().values(
                    attempt_id=attempt_id,
                    user_id=user_id,
                    status=status,
                    reserved_bytes=reserved_bytes,
                    display_name=display_name,
                    display_uri=display_uri,
                    created_at_ms=now_ms,
                    updated_at_ms=now_ms,
                    finished_at_ms=(
                        now_ms if status in TERMINAL_SUBSCRIPTION_STATUSES else None
                    ),
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.DUPLICATE_RESOURCE, "用户任务或关联对象无效") from None
        return int(result.inserted_primary_key[0])

    @staticmethod
    def _task_join() -> Join:
        """任务与提交尝试的内连接：任务查询与统计聚合共用同一份关联定义。"""
        return task_subscriptions.join(
            download_attempts,
            download_attempts.c.id == task_subscriptions.c.attempt_id,
        )

    @classmethod
    def _task_query(cls) -> Select[Any]:
        source_follow = aliased(torrent_follows)
        bt_follow = aliased(torrent_follows)
        source_follow_id = (
            select(source_follow.c.id)
            .where(source_follow.c.source_attempt_id == task_subscriptions.c.attempt_id)
            .where(source_follow.c.user_id == task_subscriptions.c.user_id)
            .correlate(task_subscriptions)
            .limit(1)
            .scalar_subquery()
        )
        bt_follow_id = (
            select(bt_follow.c.id)
            .where(bt_follow.c.bt_task_id == task_subscriptions.c.id)
            .correlate(task_subscriptions)
            .order_by(bt_follow.c.id)
            .limit(1)
            .scalar_subquery()
        )
        follow_id = func.coalesce(source_follow_id, bt_follow_id)
        source_subscription = aliased(task_subscriptions)
        follow_source_task_id = (
            select(source_subscription.c.id)
            .where(source_subscription.c.attempt_id == torrent_follows.c.source_attempt_id)
            .where(source_subscription.c.user_id == torrent_follows.c.user_id)
            .order_by(source_subscription.c.id)
            .limit(1)
            .scalar_subquery()
        )
        return (
            select(
                task_subscriptions.c.id.label("task_id"),
                task_subscriptions.c.attempt_id,
                task_subscriptions.c.status.label("subscription_status"),
                task_subscriptions.c.reserved_bytes,
                task_subscriptions.c.display_name,
                task_subscriptions.c.display_uri,
                task_subscriptions.c.created_at_ms.label("subscription_created_at_ms"),
                task_subscriptions.c.updated_at_ms.label("subscription_updated_at_ms"),
                task_subscriptions.c.finished_at_ms.label("subscription_finished_at_ms"),
                download_attempts.c.gid,
                download_attempts.c.status.label("attempt_status"),
                download_attempts.c.total_length,
                download_attempts.c.completed_length,
                download_attempts.c.completed_content_id,
                func.coalesce(
                    task_subscriptions.c.error_code, download_attempts.c.error_code
                ).label("error_code"),
                source_follow_id.label("source_follow_id"),
                bt_follow_id.label("bt_follow_id"),
                torrent_follows.c.state.label("follow_state"),
                torrent_follows.c.info_hash.label("follow_info_hash"),
                torrent_follows.c.bt_task_id.label("follow_bt_task_id"),
                torrent_follows.c.source_uri.label("follow_source_uri"),
                follow_source_task_id.label("follow_source_task_id"),
            )
            .select_from(
                cls._task_join().outerjoin(
                    torrent_follows, torrent_follows.c.id == follow_id
                )
            )
        )

    @staticmethod
    def _task(row: RowMapping) -> DownloadRecord:
        follow = None
        if row["source_follow_id"] is not None:
            follow = FollowLink(
                state=FollowState(row["follow_state"]),
                info_hash=row["follow_info_hash"],
                bt_task_id=row["follow_bt_task_id"],
                source_uri=row["follow_source_uri"],
            )
        elif row["bt_follow_id"] is not None:
            follow = FollowLink(
                state=FollowState(row["follow_state"]),
                info_hash=row["follow_info_hash"],
                source_task_id=row["follow_source_task_id"],
                source_uri=row["follow_source_uri"],
            )
        return DownloadRecord(
            id=int(row["task_id"]),
            attempt_id=int(row["attempt_id"]),
            gid=str(row["gid"]),
            subscription_status=SubscriptionStatus(row["subscription_status"]),
            attempt_status=AttemptStatus(row["attempt_status"]),
            name=str(row["display_name"]),
            display_uri=row["display_uri"],
            total_bytes=(
                None if row["total_length"] is None else int(row["total_length"])
            ),
            completed_bytes=int(row["completed_length"]),
            reserved_bytes=int(row["reserved_bytes"]),
            error_code=row["error_code"],
            created_at_ms=int(row["subscription_created_at_ms"]),
            updated_at_ms=int(row["subscription_updated_at_ms"]),
            finished_at_ms=row["subscription_finished_at_ms"],
            completed_content_id=(
                None
                if row["completed_content_id"] is None
                else int(row["completed_content_id"])
            ),
            ingestion_pending=(
                row["completed_content_id"] is not None
                and AttemptStatus(row["attempt_status"]) in LIVE_ATTEMPT_STATUSES
            ),
            follow=follow,
        )

    async def list_tasks(
        self,
        *,
        user_id: int,
        sort: str = "updated_at",
        order: str = "desc",
    ) -> list[DownloadRecord]:
        column = _TASK_SORT_COLUMNS[sort]
        ascending = order == "asc"
        result = await self.connection.execute(
            self._task_query()
            .where(task_subscriptions.c.user_id == user_id)
            .order_by(
                column.asc() if ascending else column.desc(),
                task_subscriptions.c.id.asc() if ascending else task_subscriptions.c.id.desc(),
            )
        )
        return [self._task(row) for row in result.mappings().all()]

    async def user_file_ids_for_contents(
        self, *, user_id: int, content_ids: set[int]
    ) -> dict[int, int]:
        rows = await self.connection.execute(
            select(user_files.c.content_id, user_files.c.id)
            .where(user_files.c.user_id == user_id, user_files.c.content_id.in_(content_ids))
        )
        return {int(row.content_id): int(row.id) for row in rows}

    async def count_tasks_by_status(self, *, user_id: int) -> dict[SubscriptionStatus, int]:
        """按投影口径的有效状态分组计数：SQL 只回聚合行，不回任务明细。

        计数拆成两段并在同一连接上合并。终态订阅的有效状态就是订阅状态
        （`effective_task_status` 对终态订阅直接返回订阅态），既不读
        `download_attempts` 也不需要系统暂停调整，因此只用
        `(user_id, status)` 覆盖索引分组，不按历史行回表逐行求值 CASE。
        非终态订阅与活跃任务同量级，仍走带 CASE 的 JOIN 复刻投影的暂停调整
        （系统暂停码 + paused 记 queued）。

        两段状态集合是 `TERMINAL_SUBSCRIPTION_STATUSES` 的互补划分，一条订阅只进
        一段。非终态段里尝试终态会把订阅映射成终态（如 waiting + failed → failed），
        因此两段结果可能命中同一个状态，合并必须相加而不是覆盖。`attempt_id` 是
        NOT NULL 外键，终态段省略 JOIN 既不漏行也不多行。非终态段用
        `status IN (...)` 而非 `NOT IN`：SQLite 只在等值条件下用上
        `(user_id, status)` 索引的第二列，`NOT IN` 会退化成只按 `user_id`
        前缀搜索再逐行过滤。
        """
        terminal_rows = (
            await self.connection.execute(
                select(
                    task_subscriptions.c.status.label("task_status"),
                    func.count().label("total"),
                )
                .select_from(task_subscriptions)
                .where(task_subscriptions.c.user_id == user_id)
                .where(task_subscriptions.c.status.in_(_TERMINAL_STATUS_VALUES))
                .group_by(task_subscriptions.c.status)
            )
        ).all()
        live_rows = (
            await self.connection.execute(
                select(
                    _STAT_TASK_STATUS.label("task_status"),
                    func.count().label("total"),
                )
                .select_from(self._task_join())
                .where(task_subscriptions.c.user_id == user_id)
                .where(task_subscriptions.c.status.in_(_NON_TERMINAL_STATUS_VALUES))
                .group_by(_STAT_TASK_STATUS)
            )
        ).all()
        counts: dict[SubscriptionStatus, int] = {}
        for row in (*terminal_rows, *live_rows):
            status = SubscriptionStatus(row.task_status)
            counts[status] = counts.get(status, 0) + int(row.total)
        return counts

    async def list_active_tasks(self, *, user_id: int) -> list[DownloadRecord]:
        """有效状态为 active 的任务：统计时唯一需要逐条投影求速度的集合。

        `effective == active` 精确等价于「订阅是 active 且尝试不是终态」：订阅终态优先
        返回订阅态，尝试终态映射成终态，其余情况返回订阅态。写成两个等值/不等值条件
        后能用上 `(user_id, status)` 索引前缀，不必为该用户的历史行逐行求值 CASE。
        """
        result = await self.connection.execute(
            self._task_query()
            .where(task_subscriptions.c.user_id == user_id)
            .where(task_subscriptions.c.status == SubscriptionStatus.ACTIVE.value)
            .where(
                download_attempts.c.status.not_in(
                    [attempt.value for attempt in ATTEMPT_TERMINAL_TO_SUBSCRIPTION]
                )
            )
        )
        return [self._task(row) for row in result.mappings().all()]

    async def page_tasks(
        self,
        *,
        user_id: int,
        statuses: tuple[SubscriptionStatus, ...] | None,
        sort: str,
        order: str,
        page: int,
        page_size: int,
        cursor: TaskCursor | None = None,
        search: str = "",
    ) -> tuple[list[DownloadRecord], int, bool]:
        """单页查询：有效状态、搜索、排序、游标与分页全部下推到 SQL。

        `casefold` 是连接建立时注册的 Python Unicode 折叠函数，参数仍由 SQLAlchemy 绑定，
        因而与服务层原来的 `str.casefold` 子串匹配保持一致。
        """
        column = _TASK_SORT_COLUMNS[sort]
        ascending = order == "asc"
        tie = task_subscriptions.c.id.asc() if ascending else task_subscriptions.c.id.desc()
        where = [task_subscriptions.c.user_id == user_id]
        if statuses is not None:
            where.append(
                _EFFECTIVE_TASK_STATUS.in_([status.value for status in statuses])
            )
        if search:
            where.append(
                or_(
                    func.instr(func.casefold(task_subscriptions.c.display_name), search) > 0,
                    func.instr(
                        func.casefold(
                            func.coalesce(task_subscriptions.c.display_uri, "")
                        ),
                        search,
                    ) > 0,
                )
            )
        join = task_subscriptions.join(
            download_attempts,
            download_attempts.c.id == task_subscriptions.c.attempt_id,
        )
        total = int(
            (
                await self.connection.execute(
                    select(func.count()).select_from(join).where(*where)
                )
            ).scalar_one()
        )
        if cursor is not None:
            where.append(
                or_(
                    column < cursor.created_at_ms,
                    and_(
                        column == cursor.created_at_ms,
                        task_subscriptions.c.id < cursor.id,
                    ),
                )
            )
        start = (page - 1) * page_size
        result = await self.connection.execute(
            self._task_query()
            .where(*where)
            .order_by(column.asc() if ascending else column.desc(), tie)
            .limit(page_size + 1)
            .offset(min(start, total) if cursor is None else 0)
        )
        rows = [self._task(row) for row in result.mappings().all()]
        has_more = len(rows) > page_size
        return rows[:page_size], total, has_more

    async def page_rpc_tasks(
        self,
        *,
        user_id: int,
        statuses: tuple[SubscriptionStatus, ...],
        offset: int,
        num: int,
    ) -> list[DownloadRecord]:
        """aria2 分桶窗口：按订阅 id 升序筛选，负 offset 的窗口在 SQL 定位后倒序。"""
        where = [
            task_subscriptions.c.user_id == user_id,
            _EFFECTIVE_TASK_STATUS.in_([status.value for status in statuses]),
        ]
        query = self._task_query().where(*where).order_by(task_subscriptions.c.id.asc())
        if num < 0:
            result = await self.connection.execute(query)
            return [self._task(row) for row in result.mappings().all()]

        join = task_subscriptions.join(
            download_attempts,
            download_attempts.c.id == task_subscriptions.c.attempt_id,
        )
        total = int(
            (
                await self.connection.execute(
                    select(func.count()).select_from(join).where(*where)
                )
            ).scalar_one()
        )
        size = max(num, 0)
        reverse = offset < 0
        if reverse:
            end = total + offset
            if end < 0:
                return []
            start = max(end - size + 1, 0)
            limit = end - start + 1
        else:
            start = min(offset, total)
            limit = min(size, total - start)
        if limit <= 0:
            return []
        result = await self.connection.execute(query.limit(limit).offset(start))
        records = [self._task(row) for row in result.mappings().all()]
        return list(reversed(records)) if reverse else records

    async def find_task_by_gid(self, *, user_id: int, gid: str) -> DownloadRecord | None:
        row = (
            await self.connection.execute(
                self._task_query()
                .where(task_subscriptions.c.user_id == user_id)
                .where(download_attempts.c.gid == gid)
            )
        ).mappings().first()
        return None if row is None else self._task(row)

    async def get_task(self, *, user_id: int, task_id: int) -> DownloadRecord:
        row = (
            await self.connection.execute(
                self._task_query()
                .where(task_subscriptions.c.user_id == user_id)
                .where(task_subscriptions.c.id == task_id)
            )
        ).mappings().first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "任务不存在")
        return self._task(row)

    async def list_subscription_owners(
        self, attempt_id: int
    ) -> list[tuple[int, int]]:
        rows = (
            await self.connection.execute(
                select(task_subscriptions.c.id, task_subscriptions.c.user_id)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        return [(int(row.id), int(row.user_id)) for row in rows]

    @staticmethod
    def _follow(row: RowMapping) -> FollowRecord:
        source_attempt_id = row["source_attempt_id"]
        return FollowRecord(
            id=int(row["id"]),
            source_attempt_id=None if source_attempt_id is None else int(source_attempt_id),
            user_id=int(row["user_id"]),
            state=FollowState(row["state"]),
            info_hash=row["info_hash"],
            source_uri=row["source_uri"],
            file_count=row["file_count"],
            bt_task_id=row["bt_task_id"],
            source_content_id=row["source_content_id"],
            requires_selection=bool(row["requires_selection"]),
            source_delivered=bool(row["source_delivered"]),
            error_code=row["error_code"],
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            expires_at_ms=row["expires_at_ms"],
        )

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
    ) -> FollowRecord:
        result = await self.connection.execute(
            sqlite_insert(torrent_follows).values(
                source_attempt_id=source_attempt_id,
                user_id=user_id,
                state=state,
                info_hash=info_hash,
                source_uri=source_uri,
                file_count=file_count,
                bt_task_id=bt_task_id,
                source_content_id=source_content_id,
                requires_selection=requires_selection,
                source_delivered=source_delivered,
                error_code=error_code,
                created_at_ms=now_ms,
                updated_at_ms=now_ms,
                expires_at_ms=expires_at_ms,
            )
        )
        return FollowRecord(
            id=int(result.inserted_primary_key[0]),
            source_attempt_id=source_attempt_id,
            user_id=user_id,
            state=state,
            info_hash=info_hash,
            source_uri=source_uri,
            file_count=file_count,
            bt_task_id=bt_task_id,
            source_content_id=source_content_id,
            requires_selection=requires_selection,
            source_delivered=source_delivered,
            error_code=error_code,
            created_at_ms=now_ms,
            updated_at_ms=now_ms,
            expires_at_ms=expires_at_ms,
        )

    async def save_follow(self, follow: FollowRecord) -> None:
        await self.connection.execute(
            update(torrent_follows)
            .where(torrent_follows.c.id == follow.id)
            .values(
                state=follow.state,
                info_hash=follow.info_hash,
                source_uri=follow.source_uri,
                file_count=follow.file_count,
                bt_task_id=follow.bt_task_id,
                source_content_id=follow.source_content_id,
                requires_selection=follow.requires_selection,
                source_delivered=follow.source_delivered,
                error_code=follow.error_code,
                updated_at_ms=follow.updated_at_ms,
                expires_at_ms=follow.expires_at_ms,
            )
        )

    async def get_follow(
        self, *, source_attempt_id: int, user_id: int
    ) -> FollowRecord | None:
        row = (
            await self.connection.execute(
                select(torrent_follows)
                .where(torrent_follows.c.source_attempt_id == source_attempt_id)
                .where(torrent_follows.c.user_id == user_id)
            )
        ).mappings().first()
        return None if row is None else self._follow(row)

    async def get_follow_for_task(self, task_id: int) -> FollowRecord | None:
        row = (
            await self.connection.execute(
                select(torrent_follows)
                .where(torrent_follows.c.bt_task_id == task_id)
                .order_by(torrent_follows.c.id)
                .limit(1)
            )
        ).mappings().first()
        return None if row is None else self._follow(row)

    async def list_follows_for_task(self, task_id: int) -> list[FollowRecord]:
        rows = (
            await self.connection.execute(
                select(torrent_follows)
                .where(torrent_follows.c.bt_task_id == task_id)
                .order_by(torrent_follows.c.id)
            )
        ).mappings().all()
        return [self._follow(row) for row in rows]

    async def find_pending_follow(
        self, *, user_id: int, info_hash: str
    ) -> FollowRecord | None:
        row = (
            await self.connection.execute(
                select(torrent_follows)
                .where(torrent_follows.c.user_id == user_id)
                .where(torrent_follows.c.info_hash == info_hash)
                .where(torrent_follows.c.state == FollowState.PENDING_SELECTION)
                .where(_open_states_indexed())
                .where(torrent_follows.c.bt_task_id.is_not(None))
                .order_by(torrent_follows.c.id)
                .limit(1)
            )
        ).mappings().first()
        return None if row is None else self._follow(row)

    async def list_open_follows(self) -> list[FollowRecord]:
        rows = (
            await self.connection.execute(
                select(torrent_follows)
                .where(_open_states_indexed())
                .order_by(torrent_follows.c.id)
            )
        ).mappings().all()
        return [self._follow(row) for row in rows]

    async def retarget_follow_task(
        self,
        old_task_id: int,
        new_task_id: int,
        *,
        state: FollowState,
        now_ms: int,
        expected_state: FollowState | None = None,
    ) -> None:
        values: dict[str, object] = {
            "bt_task_id": new_task_id,
            "state": state,
            "updated_at_ms": now_ms,
        }
        # 置 FOLLOWED 的调用点都是「选择已确定」，之后重试不得再回到等待选择；
        # PENDING_SELECTION 等状态不动这一列，待选择任务取消后重试仍保持先选文件。
        if state is FollowState.FOLLOWED:
            values["requires_selection"] = False
        statement = (
            update(torrent_follows)
            .where(torrent_follows.c.bt_task_id == old_task_id)
            .values(**values)
        )
        if expected_state is not None:
            statement = statement.where(torrent_follows.c.state == expected_state)
        result = await self.connection.execute(statement)
        if expected_state is not None and result.rowcount == 0:
            raise DomainError(ErrorCode.STALE_EVENT, "待选择跟随状态已变化")

    async def list_live_subscription_owners(
        self, attempt_id: int
    ) -> list[tuple[int, int]]:
        rows = (
            await self.connection.execute(
                select(task_subscriptions.c.id, task_subscriptions.c.user_id)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        return [(int(row.id), int(row.user_id)) for row in rows]

    async def count_live_subscriptions(self, attempt_id: int) -> int:
        result = await self.connection.execute(
            select(func.count(task_subscriptions.c.id))
            .where(task_subscriptions.c.attempt_id == attempt_id)
            .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
        )
        return int(result.scalar_one())


    async def list_attempts_to_stop(self, user_id: int) -> list[str]:
        rows = (
            await self.connection.execute(
                select(
                    task_subscriptions.c.attempt_id,
                    task_subscriptions.c.status,
                    task_subscriptions.c.reserved_bytes,
                    download_attempts.c.gid,
                )
                .join(
                    download_attempts,
                    download_attempts.c.id == task_subscriptions.c.attempt_id,
                )
                .where(task_subscriptions.c.user_id == user_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            )
        ).all()
        gids: list[str] = []
        for row in rows:
            decision = plan_cancellation(
                SubscriptionStatus(row.status),
                remaining_subscriptions=await self.count_live_subscriptions(row.attempt_id) - 1,
                reserved_bytes=int(row.reserved_bytes),
            )
            if decision.stop_attempt:
                gids.append(str(row.gid))
        return gids

    async def cleanup_user(self, *, user_id: int, now_ms: int) -> None:
        if (
            await self.connection.execute(select(users.c.id).where(users.c.id == user_id))
        ).first() is None:
            return
        rows = (
            await self.connection.execute(
                select(
                    task_subscriptions.c.attempt_id,
                    task_subscriptions.c.status,
                    task_subscriptions.c.reserved_bytes,
                    download_attempts.c.status.label("attempt_status"),
                    download_attempts.c.submission_state,
                )
                .join(
                    download_attempts,
                    download_attempts.c.id == task_subscriptions.c.attempt_id,
                )
                .where(task_subscriptions.c.user_id == user_id)
            )
        ).all()
        for row in rows:
            status = SubscriptionStatus(row.status)
            if status not in LIVE_SUBSCRIPTION_STATUSES:
                continue
            decision = plan_cancellation(
                status,
                remaining_subscriptions=await self.count_live_subscriptions(row.attempt_id) - 1,
                reserved_bytes=int(row.reserved_bytes),
            )
            await QuotaRepository(self.connection).release_best_effort(
                user_id, decision.release_reserved
            )
            if decision.stop_attempt:
                attempt_status = AttemptStatus(row.attempt_status)
                transition_attempt(attempt_status, AttemptStatus.CANCELLED)
                result = await self.connection.execute(
                    update(download_attempts)
                    .where(download_attempts.c.id == row.attempt_id)
                    .where(download_attempts.c.status == attempt_status)
                    .values(
                        status=AttemptStatus.CANCELLED,
                        physical_reserved_bytes=0,
                        # 与 cancel_subscription 同一状态机：已提交过的停止交给恢复器确认；
                        # planned 从未到达 aria2，不需要停。
                        submission_state=(
                            "uncertain"
                            if row.submission_state != "planned"
                            else row.submission_state
                        ),
                        updated_at_ms=now_ms,
                        finished_at_ms=now_ms,
                    )
                )
                if result.rowcount != 1:
                    raise DomainError(ErrorCode.INVALID_STATE, "下载尝试已变化，请重试清理")
        await self.connection.execute(
            delete(torrent_follows).where(torrent_follows.c.user_id == user_id)
        )
        await self.connection.execute(
            delete(task_subscriptions).where(task_subscriptions.c.user_id == user_id)
        )
        await self.detach_unused_sources(now_ms=now_ms)


    @staticmethod
    def _json_object(value: object) -> dict[str, object]:
        try:
            parsed: object = json.loads(str(value))
        except json.JSONDecodeError:
            raise DomainError(ErrorCode.INVALID_STATE, "下载来源数据无效") from None
        if not isinstance(parsed, dict):
            raise DomainError(ErrorCode.INVALID_STATE, "下载来源数据无效")
        return parsed

    def _source(self, row: RowMapping) -> SourceRecord:
        raw_selected = row["selected_file_indexes_json"]
        selected: tuple[int, ...] | None = None
        if raw_selected is not None:
            try:
                parsed: object = json.loads(str(raw_selected))
            except json.JSONDecodeError:
                raise DomainError(ErrorCode.INVALID_STATE, "种子选择数据无效") from None
            if not isinstance(parsed, list) or not all(
                isinstance(index, int) and not isinstance(index, bool) for index in parsed
            ):
                raise DomainError(ErrorCode.INVALID_STATE, "种子选择数据无效")
            selected = tuple(parsed)
        return SourceRecord(
            id=int(row["id"]),
            kind=str(row["kind"]),
            resource_key=str(row["resource_key"]),
            payload=self._json_object(row["payload_json"]),
            options=self._json_object(row["options_json"]),
            selected_file_indexes=selected,
            display_name=str(row["display_name"]),
            display_uri=row["display_uri"],
            detached_at_ms=row["detached_at_ms"],
        )

    async def find_source(self, resource_key: str) -> SourceRecord | None:
        row = (
            await self.connection.execute(
                select(download_sources).where(download_sources.c.resource_key == resource_key)
            )
        ).mappings().first()
        return None if row is None else self._source(row)

    async def get_source(self, source_id: int) -> SourceRecord:
        row = (
            await self.connection.execute(
                select(download_sources).where(download_sources.c.id == source_id)
            )
        ).mappings().first()
        if row is None:
            raise DomainError(ErrorCode.NOT_FOUND, "下载来源不存在")
        return self._source(row)

    async def get_source_for_attempt(self, attempt_id: int) -> SourceRecord:
        attempt = await self.get_attempt(attempt_id)
        return await self.get_source(attempt.source_id)

    async def find_latest_subscription(
        self, *, resource_keys: Sequence[str], user_id: int
    ) -> DownloadRecord | None:
        row = (
            await self.connection.execute(
                self._task_query()
                .where(download_attempts.c.resource_key.in_(tuple(resource_keys)))
                .where(task_subscriptions.c.user_id == user_id)
                .order_by(task_subscriptions.c.id.desc())
                .limit(1)
            )
        ).mappings().first()
        return None if row is None else self._task(row)

    async def find_completed_attempt(
        self, resource_keys: Sequence[str]
    ) -> AttemptRecord | None:
        row = (
            await self.connection.execute(
                select(download_attempts)
                .join(
                    content_objects,
                    content_objects.c.id == download_attempts.c.completed_content_id,
                )
                .where(download_attempts.c.resource_key.in_(tuple(resource_keys)))
                .where(download_attempts.c.status == AttemptStatus.COMPLETED)
                .where(content_objects.c.deletion_state == ContentDeletionState.ACTIVE)
                .order_by(download_attempts.c.id.desc())
                .limit(1)
            )
        ).first()
        return None if row is None else self._attempt(row)

    async def get_preferences(self, user_id: int) -> DownloadPreferences:
        row = (
            await self.connection.execute(
                select(download_preferences).where(download_preferences.c.user_id == user_id)
            )
        ).mappings().first()
        if row is None:
            return DownloadPreferences()
        return DownloadPreferences(
            auto_follow_bt=bool(row["auto_follow_bt"]),
            select_files_before_follow=bool(row["select_files_before_follow"]),
            keep_follow_source_torrent=bool(row["keep_follow_source_torrent"]),
        )

    async def set_preferences(
        self, user_id: int, preferences: DownloadPreferences, now_ms: int
    ) -> None:
        values = {
            "user_id": user_id,
            "auto_follow_bt": preferences.auto_follow_bt,
            "select_files_before_follow": preferences.select_files_before_follow,
            "keep_follow_source_torrent": preferences.keep_follow_source_torrent,
            "updated_at_ms": now_ms,
        }
        await self.connection.execute(
            sqlite_insert(download_preferences)
            .values(**values)
            .on_conflict_do_update(index_elements=["user_id"], set_=values)
        )

    async def list_occupied_display_names(
        self, user_id: int, *, exclude_task_id: int | None = None
    ) -> set[str]:
        """同用户已占用的显示名：全部用户文件 + 所有 live 任务订阅 + 活跃打包输出名（注册 UoW 内调用）。

        下载注册与打包准入共用这一份占用定义；PENDING/PACKING 之外的打包不占名，
        保留输出的完成打包由 user_files 继续占用。
        exclude_task_id 把指定订阅自己的名字排除在占用集之外，供名称交接使用；
        用户文件与其他订阅的占用不受影响。
        """
        file_names = (
            await self.connection.execute(
                select(user_files.c.display_name).where(user_files.c.user_id == user_id)
            )
        ).scalars().all()
        live = (
            select(task_subscriptions.c.display_name)
            .where(task_subscriptions.c.user_id == user_id)
            .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
        )
        if exclude_task_id is not None:
            live = live.where(task_subscriptions.c.id != exclude_task_id)
        live_names = (await self.connection.execute(live)).scalars().all()
        # 活跃打包的输出名同样占用：下载先建与打包先建两种顺序都据此裁决。
        # signature 为 NULL 的升级前活跃打包照样计入，不要求经过新准入。
        pack_names = (
            await self.connection.execute(
                select(pack_jobs.c.output_name)
                .where(pack_jobs.c.owner_id == user_id)
                .where(pack_jobs.c.status.in_((PackStatus.PENDING, PackStatus.PACKING)))
            )
        ).scalars().all()
        return {str(name) for name in [*file_names, *live_names, *pack_names]}

    async def set_planned_gid(self, attempt_id: int, gid: str) -> None:
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.submission_state == "planned")
            .values(gid=gid)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "计划 GID 写入失败")

    async def get_submission(self, attempt_id: int) -> Submission:
        attempt = await self.get_attempt(attempt_id)
        return Submission(
            attempt_id=attempt.id,
            gid=attempt.gid,
            source=await self.get_source(attempt.source_id),
            created_at_ms=attempt.created_at_ms,
        )

    async def get_preflight_user_id(self, attempt_id: int) -> int | None:
        user_id = (
            await self.connection.execute(
                select(func.min(task_subscriptions.c.user_id))
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
            )
        ).scalar_one()
        return None if user_id is None else int(user_id)

    async def list_recovery_submissions(self) -> list[Submission]:
        rows = (
            await self.connection.execute(
                select(download_attempts.c.id)
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
                .where(download_attempts.c.submission_state.in_(("planned", "uncertain")))
                .order_by(download_attempts.c.id)
            )
        ).scalars().all()
        return [await self.get_submission(int(attempt_id)) for attempt_id in rows]

    async def list_uncertain_stops(self) -> list[str]:
        rows = (
            await self.connection.execute(
                select(download_attempts.c.gid)
                .where(download_attempts.c.status.in_((AttemptStatus.CANCELLED, AttemptStatus.FAILED)))
                .where(download_attempts.c.submission_state == "uncertain")
                .order_by(download_attempts.c.id)
            )
        ).scalars().all()
        return [str(gid) for gid in rows]

    async def list_submitted_http(self) -> list[Submission]:
        """已提交到 aria2 的 HTTP 候选：升级前指向内部 fetch 端点，启动时停止后预检重提。"""
        rows = (
            await self.connection.execute(
                select(download_attempts.c.id)
                .join(
                    download_sources,
                    download_sources.c.id == download_attempts.c.source_id,
                )
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
                .where(download_attempts.c.submission_state == "submitted")
                .where(download_sources.c.kind == "http")
                .order_by(download_attempts.c.id)
            )
        ).scalars().all()
        return [await self.get_submission(int(attempt_id)) for attempt_id in rows]

    async def mark_planned(self, attempt_id: int) -> None:
        """已提交的 attempt 停止后回到 planned，gid 不变，等待预检后同 gid 重提续传。"""
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            .where(download_attempts.c.submission_state == "submitted")
            .values(submission_state="planned")
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "重排队目标已变化")

    async def mark_submitted(self, attempt_id: int) -> None:
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            .values(submission_state="submitted")
        )

    async def mark_uncertain(self, attempt_id: int) -> None:
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            .where(download_attempts.c.submission_state != "submitted")
            .values(submission_state="uncertain")
        )

    async def mark_stop_uncertain(self, attempt_id: int) -> None:
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status.in_((AttemptStatus.CANCELLED, AttemptStatus.FAILED)))
            .values(submission_state="uncertain")
        )

    async def mark_stop_confirmed(self, attempt_id: int) -> None:
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.status.in_((AttemptStatus.CANCELLED, AttemptStatus.FAILED)))
            .values(submission_state="submitted")
        )

    async def confirm_stopped_gid(self, gid: str) -> None:
        """停止确认是幂等的：cancel 在锁外可能先于 recover 确认同一 GID，后到者不得抛。"""
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.gid == gid)
            .where(
                download_attempts.c.status.in_(
                    (AttemptStatus.CANCELLED, AttemptStatus.FAILED)
                )
            )
            .where(download_attempts.c.submission_state.in_(("uncertain", "submitted")))
            .values(submission_state="submitted")
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "停止恢复目标已变化")

    async def fail_attempt(
        self,
        attempt_id: int,
        *,
        error_code: str,
        now_ms: int,
        expected_gid: str | None = None,
    ) -> None:
        attempt = await self.get_attempt(attempt_id)
        if expected_gid is not None:
            require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.status is AttemptStatus.FAILED:
            return
        if attempt.status in {AttemptStatus.COMPLETED, AttemptStatus.CANCELLED}:
            raise DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧失败事件")
        transition_attempt(attempt.status, AttemptStatus.FAILED)
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
            )
        ).all()
        for row in rows:
            status = SubscriptionStatus(row.status)
            transition_subscription(status, SubscriptionStatus.FAILED)
            reserved = int(row.reserved_bytes)
            if reserved:
                await QuotaRepository(self.connection).release_best_effort(
                    int(row.user_id), reserved
                )
            await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .where(task_subscriptions.c.status == status)
                .values(
                    status=SubscriptionStatus.FAILED,
                    reserved_bytes=0,
                    error_code=error_code,
                    updated_at_ms=now_ms,
                    finished_at_ms=now_ms,
                )
            )
        await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .values(
                status=AttemptStatus.FAILED,
                physical_reserved_bytes=0,
                error_code=error_code,
                updated_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
        )

    async def cancel_subscription(
        self, *, user_id: int, task_id: int, now_ms: int
    ) -> CancellationResult:
        record = await self.get_task(user_id=user_id, task_id=task_id)
        effective = effective_task_status(record.subscription_status, record.attempt_status)
        remaining = await self.count_live_subscriptions(record.attempt_id) - 1
        decision = plan_cancellation(
            effective,
            remaining_subscriptions=remaining,
            reserved_bytes=record.reserved_bytes,
        )
        updated = await self.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.id == task_id)
            .where(task_subscriptions.c.status == record.subscription_status)
            .values(
                status=SubscriptionStatus.CANCELLED,
                reserved_bytes=0,
                updated_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
        )
        if updated.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "任务已变化，请重试取消")
        if decision.release_reserved:
            await QuotaRepository(self.connection).release_best_effort(
                user_id, decision.release_reserved
            )
        attempt = await self.get_attempt(record.attempt_id)
        stop_attempt = decision.stop_attempt and attempt.submission_state != "planned"
        if decision.stop_attempt:
            transition_attempt(attempt.status, AttemptStatus.CANCELLED)
            stopped = await self.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == attempt.id)
                .where(download_attempts.c.status == attempt.status)
                .values(
                    status=AttemptStatus.CANCELLED,
                    physical_reserved_bytes=0,
                    submission_state=(
                        "uncertain" if stop_attempt else attempt.submission_state
                    ),
                    updated_at_ms=now_ms,
                    finished_at_ms=now_ms,
                )
            )
            if stopped.rowcount != 1:
                raise DomainError(ErrorCode.INVALID_STATE, "下载尝试已变化，请重试取消")
        return CancellationResult(
            task_id=task_id,
            attempt_id=record.attempt_id,
            gid=record.gid,
            stop_attempt=stop_attempt,
            submission_state=attempt.submission_state,
        )

    async def delete_history(self, *, user_id: int, task_id: int, now_ms: int) -> bool:
        record = await self.get_task(user_id=user_id, task_id=task_id)
        status = effective_task_status(record.subscription_status, record.attempt_status)
        if status not in TERMINAL_SUBSCRIPTION_STATUSES:
            raise DomainError(ErrorCode.INVALID_STATE, "进行中的任务不能作为历史删除")
        result = await self.connection.execute(
            delete(task_subscriptions)
            .where(task_subscriptions.c.id == task_id)
            .where(task_subscriptions.c.user_id == user_id)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.INVALID_STATE, "历史任务已变化，请重试")
        await self.detach_unused_sources(now_ms=now_ms)
        return True

    async def clear_history(self, *, user_id: int, now_ms: int) -> int:
        """一键清空本人全部终态任务（A2，旧版 clear_terminal_user_tasks 语义）。"""
        terminal_attempts = select(download_attempts.c.id).where(
            download_attempts.c.status.in_(
                (
                    AttemptStatus.COMPLETED,
                    AttemptStatus.FAILED,
                    AttemptStatus.CANCELLED,
                )
            )
        )
        result = await self.connection.execute(
            delete(task_subscriptions)
            .where(task_subscriptions.c.user_id == user_id)
            .where(
                or_(
                    task_subscriptions.c.status.in_(TERMINAL_SUBSCRIPTION_STATUSES),
                    task_subscriptions.c.attempt_id.in_(terminal_attempts),
                )
            )
        )
        await self.detach_unused_sources(now_ms=now_ms)
        return int(result.rowcount)

    async def detach_unused_sources(self, *, now_ms: int) -> int:
        attempts_for_source = (
            select(download_attempts.c.id)
            .join(
                task_subscriptions,
                task_subscriptions.c.attempt_id == download_attempts.c.id,
            )
            # 同值 BETWEEN 保持等值语义，避免 ANALYZE 后优化器改用全索引扫描。
            .where(
                download_attempts.c.source_id.between(
                    download_sources.c.id, download_sources.c.id
                )
            )
        )
        live_history = attempts_for_source.where(
            task_subscriptions.c.status != SubscriptionStatus.EXPIRED
        )
        result = await self.connection.execute(
            update(download_sources)
            .where(~live_history.exists())
            .where(download_sources.c.detached_at_ms.is_(None))
            .values(
                payload_json="{}",
                options_json="{}",
                selected_file_indexes_json=None,
                display_uri=None,
                detached_at_ms=now_ms,
            )
        )
        return int(result.rowcount)

    async def expire_history(self, *, cutoff_ms: int, now_ms: int) -> HistoryExpiration:
        terminal = (
            SubscriptionStatus.COMPLETED,
            SubscriptionStatus.FAILED,
            SubscriptionStatus.CANCELLED,
        )
        result = await self.connection.execute(
            update(task_subscriptions)
            .where(task_subscriptions.c.status.in_(terminal))
            .where(task_subscriptions.c.finished_at_ms.is_not(None))
            .where(task_subscriptions.c.finished_at_ms <= cutoff_ms)
            .values(
                status=SubscriptionStatus.EXPIRED,
                reserved_bytes=0,
                expired_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
        )
        detached = await self.detach_unused_sources(now_ms=now_ms)
        return HistoryExpiration(int(result.rowcount), detached)


    async def find_attempt_by_gid(self, gid: str) -> AttemptRecord | None:
        row = (
            await self.connection.execute(
                select(download_attempts).where(download_attempts.c.gid == gid)
            )
        ).first()
        return None if row is None else self._attempt(row)

    async def list_active_physical(self) -> list[PhysicalDownload]:
        rows = (
            await self.connection.execute(
                select(
                    download_attempts.c.status,
                    download_attempts.c.total_length,
                    download_attempts.c.completed_length,
                    download_attempts.c.physical_reserved_bytes,
                )
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
                .order_by(download_attempts.c.id)
            )
        ).all()
        return [
            PhysicalDownload(
                status=AttemptStatus(row.status),
                total_length=(
                    None if row.total_length is None else int(row.total_length)
                ),
                completed_length=int(row.completed_length),
                committed_bytes=int(row.physical_reserved_bytes),
            )
            for row in rows
        ]

    async def list_live_attempts(self, *, submitted_only: bool = False) -> list[AttemptRecord]:
        predicate = _live_submitted() if submitted_only else download_attempts.c.status.in_(
            LIVE_ATTEMPT_STATUSES
        )
        statement = select(download_attempts).where(predicate)
        rows = (await self.connection.execute(statement.order_by(download_attempts.c.id))).all()
        return [self._attempt(row) for row in rows]

    async def list_completion_intents(self) -> list[AttemptRecord]:
        rows = (
            await self.connection.execute(
                select(download_attempts)
                .where(_completion_intent())
                .order_by(download_attempts.c.id)
            )
        ).all()
        return [self._attempt(row) for row in rows]

    async def has_pending_polling_work(self) -> bool:
        """慢速模式判定：三类候选各取一行即可，一条语句、谓词与候选列表共用。"""
        row = (
            await self.connection.execute(
                select(
                    _exists(_completion_intent()),
                    _exists(_live_submitted()),
                    _exists(_terminal_cleanup()),
                )
            )
        ).one()
        return any(row)

    async def record_manifest(
        self, attempt_id: int, *, entries: tuple[ManifestEntry, ...], now_ms: int
    ) -> None:
        """写完成清单。首次写入生效，后到的观测不覆盖。

        同一 attempt 的 GID 与文件集合不会变，清单是完成时刻的一次性事实，
        所以用 insert-or-ignore：后到的观测不可能更准，空观测更不可能更准。
        真正需要补写的只有“本来没有”（升级前的未完成入库），同样走插入。
        """
        await self.connection.execute(
            sqlite_insert(attempt_manifests)
            .values(
                attempt_id=attempt_id,
                files_json=json.dumps(
                    [{"path": entry.path, "size": entry.size} for entry in entries]
                ),
                created_at_ms=now_ms,
            )
            .on_conflict_do_nothing(index_elements=[attempt_manifests.c.attempt_id])
        )

    async def get_manifest(self, attempt_id: int) -> tuple[ManifestEntry, ...] | None:
        """None = 没有清单（不知道有哪些文件）；() = 空清单（明确知道没有文件）。"""
        raw = (
            await self.connection.execute(
                select(attempt_manifests.c.files_json).where(
                    attempt_manifests.c.attempt_id == attempt_id
                )
            )
        ).scalar_one_or_none()
        if raw is None:
            return None
        try:
            parsed: object = json.loads(str(raw))
        except json.JSONDecodeError:
            raise DomainError(ErrorCode.INVALID_STATE, "完成清单数据无效") from None
        if not isinstance(parsed, list):
            raise DomainError(ErrorCode.INVALID_STATE, "完成清单数据无效")
        entries: list[ManifestEntry] = []
        for item in parsed:
            if not isinstance(item, dict):
                raise DomainError(ErrorCode.INVALID_STATE, "完成清单数据无效")
            path = item.get("path")
            size = item.get("size")
            if not isinstance(path, str) or not isinstance(size, int) or isinstance(size, bool):
                raise DomainError(ErrorCode.INVALID_STATE, "完成清单数据无效")
            entries.append(ManifestEntry(path=path, size=size))
        return tuple(entries)

    async def apply_observation(
        self,
        attempt_id: int,
        *,
        expected_gid: str,
        status: AttemptStatus,
        completed_length: int,
        total_length: int | None,
        now_ms: int,
        clear_pause: bool = False,
        external_pause: bool = False,
    ) -> bool:
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            return False
        transition_attempt(attempt.status, status)
        total = reconciled_total_length(attempt.total_length, total_length)
        completed = max(attempt.completed_length, completed_length)
        if completed < 0 or total is not None and completed > total:
            raise DomainError(ErrorCode.INVALID_STATE, "aria2 返回了不一致的下载进度")
        values: dict[str, object] = {
            "status": status,
            "total_length": total,
            "completed_length": completed,
            "updated_at_ms": now_ms,
        }
        if clear_pause:
            values["error_code"] = None
        elif external_pause:
            values["error_code"] = EXTERNAL_PAUSED
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.gid == expected_gid)
            .where(download_attempts.c.status == attempt.status)
            .values(**values)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "下载代际已变化，忽略旧观察")
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
            )
        ).all()
        target = SubscriptionStatus(status.value)
        for row in rows:
            current = SubscriptionStatus(row.status)
            transition_subscription(current, target)
            await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .where(task_subscriptions.c.status == current)
                .values(status=target, updated_at_ms=now_ms)
            )
        return True

    async def adopt_display_name(
        self, attempt_id: int, *, fallback_name: str, display_name: str, now_ms: int
    ) -> None:
        """把仍停在兜底名（info hash）的活动订阅改成观测到的真名，按用户分配无冲突名。

        只选中 display_name 仍等于兜底名的订阅：用户自定义名、dn 名、已分配后缀的名字都不
        等于兜底名，不会被覆写；重复观测时订阅已改名，查询为空，天然幂等。同一用户内新名
        立即计入占用集，共享 attempt 的多个订阅者各自得到可用名，不靠入库唯一约束兜底。
        """
        rows = (
            await self.connection.execute(
                select(task_subscriptions.c.id, task_subscriptions.c.user_id)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .where(task_subscriptions.c.display_name == fallback_name)
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        occupied_by_user: dict[int, set[str]] = {}
        for row in rows:
            user_id = int(row.user_id)
            if user_id not in occupied_by_user:
                occupied_by_user[user_id] = await self.list_occupied_display_names(user_id)
            occupied = occupied_by_user[user_id]
            allocated = allocate_download_display_name(display_name, occupied)
            occupied.add(allocated)
            await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .where(task_subscriptions.c.display_name == fallback_name)
                .values(display_name=allocated, updated_at_ms=now_ms)
            )

    async def handoff_attempt(
        self, attempt_id: int, *, expected_gid: str, new_gid: str, now_ms: int
    ) -> None:
        if not new_gid or new_gid == expected_gid:
            raise DomainError(ErrorCode.INVALID_STATE, "下载交接 GID 无效")
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            return
        try:
            result = await self.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == attempt_id)
                .where(download_attempts.c.gid == expected_gid)
                .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
                .values(
                    gid=new_gid,
                    status=AttemptStatus.WAITING,
                    total_length=None,
                    completed_length=0,
                    physical_reserved_bytes=0,
                    error_code=ADMISSION_PAUSED,
                    updated_at_ms=now_ms,
                )
            )
        except IntegrityError:
            raise DomainError(ErrorCode.STALE_EVENT, "交接目标已属于其他下载") from None
        if result.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "交接源已变化")
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
            )
        ).all()
        for row in rows:
            current = SubscriptionStatus(row.status)
            transition_subscription(current, SubscriptionStatus.WAITING)
            await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .where(task_subscriptions.c.status == current)
                .values(status=SubscriptionStatus.WAITING, updated_at_ms=now_ms)
            )

    async def start_ingestion(
        self, attempt_id: int, *, expected_gid: str, now_ms: int
    ) -> None:
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            raise DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧入库事件")
        if attempt.ingestion_started_at_ms is not None:
            return
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.gid == expected_gid)
            .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            .where(download_attempts.c.ingestion_started_at_ms.is_(None))
            .values(ingestion_started_at_ms=now_ms, updated_at_ms=now_ms)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "入库目标已变化")

    async def begin_completion(
        self, attempt_id: int, *, expected_gid: str, content_id: int, now_ms: int
    ) -> None:
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            # 已终态必须整体回滚本次 content/entries/完成意图 UoW，禁止继续 install。
            raise DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧完成事件")
        if attempt.completed_content_id not in {None, content_id}:
            raise DomainError(ErrorCode.INVALID_STATE, "入库意图已指向其他内容")
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.gid == expected_gid)
            .where(download_attempts.c.status.in_(LIVE_ATTEMPT_STATUSES))
            .values(completed_content_id=content_id, updated_at_ms=now_ms)
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "入库目标已变化")

    async def finalize_completion(
        self,
        attempt_id: int,
        *,
        expected_gid: str,
        now_ms: int,
        non_delivering_user_ids: frozenset[int] = frozenset(),
    ) -> bool:
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        content_id = attempt.completed_content_id
        if content_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "下载尚未建立入库意图")
        if attempt.status is AttemptStatus.COMPLETED:
            return False
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            raise DomainError(ErrorCode.STALE_EVENT, "下载已结束，忽略旧完成事件")
        transition_attempt(attempt.status, AttemptStatus.COMPLETED)
        content_repository = ContentRepository(self.connection)
        content = await content_repository.get_object(content_id)
        if content.deletion_state is not ContentDeletionState.ACTIVE:
            raise DomainError(ErrorCode.CONTENT_PENDING_DELETE, "完成内容不可用")
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        quota = QuotaRepository(self.connection)
        # 完成结算按入库实测大小对账（不是下载开始时声明的 total_length）。
        # 超额用户不得新增占用：实测大小超出任一用户的剩余配额时，下方 complete_download
        # 会抛 QUOTA_EXCEEDED 使整个事务回滚、attempt 永远停在 queued。所以在迁移终态之前
        # 先判超额，让它成为一次可预期的失败（调用方 _fail(cleanup=True) 删半成品），而不是卡死。
        for row in rows:
            user_id = int(row.user_id)
            if user_id in non_delivering_user_ids:
                continue
            existing = await content_repository.find_user_file(
                user_id=user_id, content_id=content_id
            )
            account = await quota.get(user_id)
            need = 0 if existing is not None else content.size
            if need > account.quota_bytes - account.used_bytes:
                raise DomainError(ErrorCode.QUOTA_EXCEEDED, "用户配额不足")
        for row in rows:
            user_id = int(row.user_id)
            current = SubscriptionStatus(row.status)
            transition_subscription(current, SubscriptionStatus.COMPLETED)
            existing = await content_repository.find_user_file(
                user_id=user_id, content_id=content_id
            )
            if user_id not in non_delivering_user_ids and existing is None:
                await content_repository.add_user_file(
                    user_id=user_id,
                    content_id=content_id,
                    display_name=str(row.display_name),
                    now_ms=now_ms,
                )
            await quota.complete_download(
                user_id,
                int(row.reserved_bytes),
                content_size=(
                    0 if user_id in non_delivering_user_ids else content.size
                ),
                already_owned=(
                    True
                    if user_id in non_delivering_user_ids
                    else existing is not None
                ),
            )
            updated = await self.connection.execute(
                update(task_subscriptions)
                .where(task_subscriptions.c.id == row.id)
                .where(task_subscriptions.c.status == current)
                .values(
                    status=SubscriptionStatus.COMPLETED,
                    reserved_bytes=0,
                    error_code=None,
                    updated_at_ms=now_ms,
                    finished_at_ms=now_ms,
                )
            )
            if updated.rowcount != 1:
                raise DomainError(ErrorCode.STALE_EVENT, "用户订阅已变化")
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.gid == expected_gid)
            .where(download_attempts.c.status == attempt.status)
            .values(
                status=AttemptStatus.COMPLETED,
                total_length=content.size,
                completed_length=content.size,
                physical_reserved_bytes=0,
                error_code=None,
                updated_at_ms=now_ms,
                finished_at_ms=now_ms,
            )
        )
        if result.rowcount != 1:
            raise DomainError(ErrorCode.STALE_EVENT, "完成目标已变化")
        return True

    async def list_terminal_cleanup(self) -> list[AttemptRecord]:
        rows = (
            await self.connection.execute(
                select(download_attempts)
                .where(_terminal_cleanup())
                .order_by(download_attempts.c.id)
            )
        ).all()
        return [self._attempt(row) for row in rows]

    async def finish_terminal_cleanup(
        self, attempt_id: int, *, expected_gid: str, now_ms: int
    ) -> None:
        """终态 attempt 的原子收尾：同一 UoW 内条件写 consumed 并做最终内容认领。

        认领被其他保护者、合法引用或 pending pack source 阻挡时仍提交 consumed；
        任何异常回滚全部写入，保留终态清理入口。重复调用保持幂等。
        """
        attempt = await self.get_attempt(attempt_id)
        require_gid_match(attempt_id, expected=expected_gid, observed=attempt.gid)
        if attempt.result_consumed_at_ms is not None:
            return
        if attempt.status not in (
            AttemptStatus.COMPLETED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
        ):
            # 并发护栏：调用方（cleanup_terminal 等）在锁内重读时已复核终态；
            # 单线程路径下 list_terminal_cleanup 查询只返回终态，不可达。
            raise DomainError(ErrorCode.STALE_EVENT, "下载未终态，忽略清理请求")  # pragma: no cover -- 同上，第二道复核
        result = await self.connection.execute(
            update(download_attempts)
            .where(download_attempts.c.id == attempt_id)
            .where(download_attempts.c.gid == expected_gid)
            .where(
                download_attempts.c.status.in_(
                    (AttemptStatus.COMPLETED, AttemptStatus.FAILED, AttemptStatus.CANCELLED)
                )
            )
            .where(download_attempts.c.result_consumed_at_ms.is_(None))
            .values(result_consumed_at_ms=now_ms)
        )
        if result.rowcount != 1:  # pragma: no cover -- 并发护栏：锁内条件 UPDATE 与上方复核同事务，单实例下不可达
            raise DomainError(ErrorCode.STALE_EVENT, "结果清理目标已变化")
        if attempt.completed_content_id is not None:
            await ContentRepository(self.connection).claim_orphan_delete(
                attempt.completed_content_id,
                now_ms=now_ms,
                lease_owner=DELETE_LEASE_OWNER,
                lease_ttl_ms=DELETE_LEASE_TTL_MS,
                exclude_attempt_id=attempt_id,
            )

    async def list_all_gids(self) -> list[str]:
        rows = (await self.connection.execute(select(download_attempts.c.gid))).scalars().all()
        return [str(gid) for gid in rows]

    async def list_quota_user_ids(self) -> list[int]:
        rows = (await self.connection.execute(select(users.c.id).order_by(users.c.id))).scalars().all()
        return [int(user_id) for user_id in rows]

    async def admit_size(
        self,
        *,
        attempt_id: int,
        observed_bytes: int,
        known_total: bool,
        disk_free_bytes: int,
        min_free_bytes: int,
        max_task_bytes: int,
        now_ms: int,
    ) -> DomainError | None:
        if observed_bytes < 0:
            raise DomainError(ErrorCode.INVALID_INPUT, "下载大小不能为负数")
        # 单任务大小规则的唯一所有者：大小可信（known_total）即对照上限，
        # 未知大小不查——等观测给出 total 时由本函数拦截。
        size_failure: DomainError | None = None
        if known_total and max_task_bytes > 0 and observed_bytes > max_task_bytes:
            size_failure = DomainError(
                ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限"
            )
        attempt = await self.get_attempt(attempt_id)
        if attempt.status not in LIVE_ATTEMPT_STATUSES:
            raise DomainError(ErrorCode.DOWNLOAD_UNAVAILABLE, "下载已结束")
        target = max(attempt.total_length or 0, observed_bytes)
        rows = (
            await self.connection.execute(
                select(task_subscriptions)
                .where(task_subscriptions.c.attempt_id == attempt_id)
                .where(task_subscriptions.c.status.in_(LIVE_SUBSCRIPTION_STATUSES))
                .order_by(task_subscriptions.c.id)
            )
        ).all()
        if not rows:
            raise DomainError(ErrorCode.DOWNLOAD_UNAVAILABLE, "下载已没有有效订阅")
        current = PhysicalDownload(
            status=attempt.status,
            total_length=attempt.total_length,
            completed_length=attempt.completed_length,
            committed_bytes=attempt.physical_reserved_bytes,
        )
        target_reservation = max(attempt.physical_reserved_bytes, target)
        target_remaining = max(target_reservation - attempt.completed_length, 0)
        additional = max(target_remaining - current.reserved_bytes, 0)
        downloads = await self.list_active_physical()
        packs = await PackRepository(self.connection).list_active_physical()
        machine_available = available_machine_bytes(
            disk_free_bytes,
            min_free_bytes,
            downloads,
            packs,
        )
        machine_failure: DomainError | None = None
        if additional > machine_available:
            machine_failure = DomainError(
                ErrorCode.PHYSICAL_SPACE_EXCEEDED, "机器可用空间不足"
            )
        first_failure: DomainError | None = None
        for row in rows:
            user_id = int(row.user_id)
            reserved = int(row.reserved_bytes)
            desired = max(reserved, target)
            delta = desired - reserved
            try:
                if size_failure is not None:
                    raise size_failure
                if machine_failure is not None:
                    raise machine_failure
                if delta:
                    await QuotaRepository(self.connection).reserve(user_id, delta)
            except DomainError as error:
                if error.code not in {
                    ErrorCode.QUOTA_EXCEEDED,
                    ErrorCode.PHYSICAL_SPACE_EXCEEDED,
                    ErrorCode.TASK_TOO_LARGE,
                }:
                    raise
                if reserved:
                    await QuotaRepository(self.connection).release_best_effort(user_id, reserved)
                status = SubscriptionStatus(row.status)
                transition_subscription(status, SubscriptionStatus.FAILED)
                await self.connection.execute(
                    update(task_subscriptions)
                    .where(task_subscriptions.c.id == row.id)
                    .values(
                        status=SubscriptionStatus.FAILED,
                        reserved_bytes=0,
                        error_code=error.code.value,
                        updated_at_ms=now_ms,
                        finished_at_ms=now_ms,
                    )
                )
                first_failure = first_failure or error
            else:
                await self.connection.execute(
                    update(task_subscriptions)
                    .where(task_subscriptions.c.id == row.id)
                    .values(reserved_bytes=desired, updated_at_ms=now_ms)
                )
        remaining = await self.count_live_subscriptions(attempt_id)
        if remaining == 0:
            failure = first_failure or DomainError(ErrorCode.QUOTA_EXCEEDED, "用户配额不足")
            transition_attempt(attempt.status, AttemptStatus.FAILED)
            await self.connection.execute(
                update(download_attempts)
                .where(download_attempts.c.id == attempt_id)
                .values(
                    status=AttemptStatus.FAILED,
                    physical_reserved_bytes=0,
                    error_code=failure.code.value,
                    updated_at_ms=now_ms,
                    finished_at_ms=now_ms,
                )
            )
            return failure
        values: dict[str, object] = {
            "physical_reserved_bytes": max(attempt.physical_reserved_bytes, target),
            "updated_at_ms": now_ms,
        }
        if known_total:
            values["total_length"] = target
        await self.connection.execute(
            update(download_attempts).where(download_attempts.c.id == attempt_id).values(**values)
        )
        return None
