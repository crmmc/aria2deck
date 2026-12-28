from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, replace
from typing import Protocol, cast

from ...domain.downloads import (
    ADMISSION_PAUSED,
    LIVE_ATTEMPT_STATUSES,
    SELECTION_PAUSED,
    DownloadPreferences,
    FollowState,
    NormalizedResource,
    RegistrationOutcome,
    SubscriptionStatus,
    allocate_download_display_name,
    bt_lookup_keys,
    decide_registration,
    effective_task_status,
    http_resource_key,
    legacy_http_resource_key,
    magnet_missing_name_fallback,
    normalize_download_options,
    normalize_resource,
    parse_allow_rename_policy,
    pending_selection_resource_key,
    require_retryable,
    resource_display_name,
)
from ...domain.errors import DomainError, ErrorCode
from ...domain.quota import PhysicalDownload, PhysicalPack, available_machine_bytes
from ...domain.settings import SystemSettings
from ...domain.torrents import TorrentMetadata
from ..library.models import UserFileRecord
from ..ports import UnitOfWork
from ..settings.rate_limit import RateLimiter
from .follow import FOLLOW_CREATE_FAILED
from .models import (
    AttemptRecord,
    BackendSubmissionResult,
    CancellationResult,
    DownloadRecord,
    DownloadWriteResult,
    FollowPlanItem,
    FollowRecord,
    PreparedDownload,
    RegistrationResult,
    SourceRecord,
    Submission,
    UriDownloadInput,
)
from .preflight import HttpPreflight, http_payload_uris, payload_json
from .torrent_parsing import parse_torrent_offload

logger = logging.getLogger(__name__)

UowFactory = Callable[[], AbstractAsyncContextManager[UnitOfWork]]


class FollowLifecycle(Protocol):
    async def plan_uploaded(
        self, *, user_id: int, payload_base64: str, allow_rename: bool = True
    ) -> FollowPlanItem: ...

    async def on_task_cancelled(self, *, user_id: int, task_id: int) -> None: ...

    async def retry_requires_selection(self, task_id: int) -> bool: ...

    async def on_task_retried(
        self, *, old_task_id: int, new_task_id: int, requires_selection: bool
    ) -> None: ...


class ContentView(Protocol):
    @property
    def size(self) -> int: ...


class CommandRepository(Protocol):
    async def get_preferences(self, user_id: int) -> DownloadPreferences: ...

    async def set_preferences(
        self, user_id: int, preferences: DownloadPreferences, now_ms: int
    ) -> None: ...
    async def find_latest_subscription(
        self, *, resource_keys: Sequence[str], user_id: int
    ) -> DownloadRecord | None: ...

    async def find_live_attempt(self, resource_keys: Sequence[str]) -> AttemptRecord | None: ...

    async def list_active_physical(self) -> list[PhysicalDownload]: ...

    async def find_completed_attempt(
        self, resource_keys: Sequence[str]
    ) -> AttemptRecord | None: ...

    async def get_follow(
        self, *, source_attempt_id: int, user_id: int
    ) -> FollowRecord | None: ...

    async def list_occupied_display_names(
        self, user_id: int, *, exclude_task_id: int | None = None
    ) -> set[str]: ...

    async def find_source(self, resource_key: str) -> SourceRecord | None: ...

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
    ) -> int: ...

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
    ) -> None: ...

    async def rewrite_http_payload(self, source_id: int, payload_json: str) -> None: ...

    async def create_attempt(
        self,
        *,
        source_id: int,
        resource_key: str,
        gid: str,
        now_ms: int,
        total_length: int | None = None,
        physical_reserved_bytes: int = 0,
        error_code: str | None = None,
    ) -> int: ...

    async def set_planned_gid(self, attempt_id: int, gid: str) -> None: ...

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
    ) -> int: ...

    async def get_attempt(self, attempt_id: int) -> AttemptRecord: ...

    async def get_submission(self, attempt_id: int) -> Submission: ...

    async def mark_submitted(self, attempt_id: int) -> None: ...

    async def mark_uncertain(self, attempt_id: int) -> None: ...

    async def fail_attempt(self, attempt_id: int, *, error_code: str, now_ms: int) -> None: ...

    async def get_task(self, *, user_id: int, task_id: int) -> DownloadRecord: ...

    async def get_source_for_attempt(self, attempt_id: int) -> SourceRecord: ...

    async def cancel_subscription(
        self, *, user_id: int, task_id: int, now_ms: int
    ) -> CancellationResult: ...

    async def mark_stop_confirmed(self, attempt_id: int) -> None: ...

    async def mark_stop_uncertain(self, attempt_id: int) -> None: ...


class ContentCommands(Protocol):
    async def find_user_file(self, *, user_id: int, content_id: int) -> int | None: ...

    async def get_user_file(self, *, user_id: int, file_id: int) -> UserFileRecord: ...

    async def add_user_file(
        self, *, user_id: int, content_id: int, display_name: str, now_ms: int
    ) -> int: ...

    async def get_object(self, content_id: int) -> ContentView: ...


class QuotaCommands(Protocol):
    async def reserve(self, user_id: int, amount: int) -> object: ...

    async def complete_download(
        self,
        user_id: int,
        reserved_bytes: int,
        *,
        content_size: int,
        already_owned: bool,
    ) -> object: ...


class PackPhysicalRepository(Protocol):
    async def list_active_physical(self) -> list[PhysicalPack]: ...


class MachineSpacePort(Protocol):
    def machine_free_bytes(self) -> int: ...

    def ensure_attempt_directory(self, attempt_id: int) -> None: ...


class SubmissionBackend(Protocol):
    async def submit_many(
        self, submissions: list[Submission], *, trackers: tuple[str, ...]
    ) -> list[BackendSubmissionResult]: ...

    async def confirm(self, *, gid: str) -> bool: ...

    async def stop(self, *, gid: str) -> None: ...


class AttemptBroadcast(Protocol):
    async def broadcast_attempt(self, attempt_id: int) -> None: ...


class TrackerProvider(Protocol):
    async def current(self) -> tuple[str, ...]: ...


RepositoryFactory = Callable[[UnitOfWork], CommandRepository]
ContentRepositoryFactory = Callable[[UnitOfWork], ContentCommands]
QuotaRepositoryFactory = Callable[[UnitOfWork], QuotaCommands]
PackRepositoryFactory = Callable[[UnitOfWork], PackPhysicalRepository]


@dataclass(frozen=True, slots=True)
class UriPlan:
    """URI 条目的同步规划结果：限流在预检前按 charge_key 去重扣减。"""

    resource: NormalizedResource
    options: dict[str, object]
    allow_rename: bool
    display_name: str
    charge_key: str


def plan_uri_download(uri: str, options: Mapping[str, object]) -> UriPlan:
    resource = normalize_resource(uri)
    allow_rename = parse_allow_rename_policy(options.get("allow_rename"))
    # 策略只服务本次注册：不进入资源身份、不持久化到共享 source、不交给 aria2。
    normalized_options, _placeholder = normalize_download_options(
        resource, {key: value for key, value in options.items() if key != "allow_rename"}
    )
    display_name = resource_display_name(resource, uri.strip())
    if isinstance(normalized_options.get("out"), str):
        # 用户显式指定的输出名优先（A9）；display_name 是 V2 文件命名的唯一来源。
        display_name = str(normalized_options["out"])
    charge_key = (
        legacy_http_resource_key(resource.canonical_uri, normalized_options)
        if resource.kind == "http"
        else resource.resource_key
    )
    return UriPlan(resource, normalized_options, allow_rename, display_name, charge_key)


async def prepare_uri_download(
    plan: UriPlan, *, user_id: int, preflight: HttpPreflight, max_bytes: int
) -> PreparedDownload:
    resource, options = plan.resource, plan.options
    if resource.kind != "http":
        # Magnet identity and submission deliberately discard user-supplied trackers.
        return PreparedDownload(
            kind=resource.kind,
            resource_key=resource.resource_key,
            payload={"uri": resource.canonical_uri},
            options=options,
            display_name=plan.display_name,
            display_uri=resource.display_uri,
            allow_rename=plan.allow_rename,
            lookup_keys=bt_lookup_keys("magnet", str(resource.info_hash), None),
        )
    mirrors = cast(list[str], options["mirrors"])
    originals = (resource.canonical_uri, *mirrors)
    result = await preflight.payload(
        user_id=user_id,
        uris=originals, options=options, max_bytes=max_bytes, original_uris=originals
    )
    return PreparedDownload(
        kind="http",
        resource_key=http_resource_key(result.uris, options),
        # 任务身份以预检后的最终 URL 为准；用户提交的原始 URL 键只用于升级前记录回查。
        lookup_keys=(http_resource_key(result.uris, options), plan.charge_key),
        payload=result.as_payload(),
        options=options,
        display_name=plan.display_name,
        display_uri=resource.display_uri,
        total_bytes=result.declared_size,
        allow_rename=plan.allow_rename,
    )


def prepare_torrent_download(
    metadata: TorrentMetadata,
    *,
    allow_rename: bool = True,
) -> PreparedDownload:
    return PreparedDownload(
        kind="torrent",
        resource_key=metadata.resource_key,
        payload={"torrent": metadata.payload_base64},
        selected_file_indexes=metadata.selected_file_indexes,
        display_name=metadata.name,
        display_uri=f"torrent:{metadata.info_hash}",
        total_bytes=metadata.selected_size,
        allow_rename=allow_rename,
        lookup_keys=bt_lookup_keys("torrent", metadata.info_hash, metadata.selected_file_indexes),
    )


async def _from_source(source: SourceRecord) -> PreparedDownload:
    if source.detached_at_ms is not None:
        raise DomainError(ErrorCode.INVALID_STATE, "历史下载载荷已清理，不能重试")
    if source.kind == "torrent":
        payload = source.payload.get("torrent")
        if not isinstance(payload, str):
            raise DomainError(ErrorCode.INVALID_STATE, "种子来源数据无效")
        return prepare_torrent_download(
            await parse_torrent_offload(payload, source.selected_file_indexes)
        )
    if source.kind not in {"http", "magnet"}:
        raise DomainError(ErrorCode.INVALID_STATE, "下载来源类型无效")
    if not source.payload:
        raise DomainError(ErrorCode.INVALID_STATE, "历史下载载荷已清理，不能重试")
    # 升级前的旧键来源：写入键仍是旧键（attempt 复合外键要求与 source 行一致），
    # 去重查询同时带上新键，重试能加入升级后创建的同资源任务。
    lookup_keys: tuple[str, ...] = (source.resource_key,)
    if source.kind == "magnet":
        uri = source.payload.get("uri")
        if isinstance(uri, str):
            lookup_keys = bt_lookup_keys("magnet", magnet_missing_name_fallback(uri), None)
    return PreparedDownload(
        kind=source.kind,
        resource_key=source.resource_key,
        payload=source.payload,
        options=source.options,
        selected_file_indexes=source.selected_file_indexes,
        display_name=source.display_name,
        display_uri=source.display_uri,
        lookup_keys=lookup_keys,
    )


class DownloadCommandService:
    def __init__(
        self,
        *,
        uow_factory: UowFactory,
        repository_factory: RepositoryFactory,
        content_repository_factory: ContentRepositoryFactory,
        quota_repository_factory: QuotaRepositoryFactory,
        pack_repository_factory: PackRepositoryFactory,
        backend: SubmissionBackend,
        trackers: TrackerProvider,
        rate_limiter: RateLimiter,
        machine_space: MachineSpacePort,
        settings: Callable[[], SystemSettings],
        clock_ms: Callable[[], int],
        planned_gid: Callable[[int], str],
        attempt_broadcast: AttemptBroadcast,
        preflight: HttpPreflight,
        submission_lock: asyncio.Lock | None = None,
        follow: FollowLifecycle | None = None,
    ) -> None:
        self.uow_factory = uow_factory
        self.repository_factory = repository_factory
        self.content_repository_factory = content_repository_factory
        self.quota_repository_factory = quota_repository_factory
        self.pack_repository_factory = pack_repository_factory
        self.backend = backend
        self.trackers = trackers
        self.rate_limiter = rate_limiter
        self.machine_space = machine_space
        self.settings = settings
        self.clock_ms = clock_ms
        self.planned_gid = planned_gid
        self.attempt_broadcast = attempt_broadcast
        self.preflight = preflight
        self.follow = follow
        self.submission_lock = submission_lock or asyncio.Lock()

    async def preferences(self, user_id: int) -> DownloadPreferences:
        async with self.uow_factory() as uow:
            return await self.repository_factory(uow).get_preferences(user_id)

    async def update_preferences(
        self, user_id: int, preferences: DownloadPreferences
    ) -> DownloadPreferences:
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).set_preferences(
                user_id, preferences, self.clock_ms()
            )
        return preferences

    async def _register(
        self,
        *,
        user_id: int,
        prepared: PreparedDownload,
        pause_for_selection: bool = False,
        inherited_display_name: str | None = None,
        exclude_task_id: int | None = None,
    ) -> RegistrationResult:
        if inherited_display_name is not None:
            prepared = replace(prepared, display_name=inherited_display_name)
        if pause_for_selection:
            info_hash = (prepared.display_uri or "").removeprefix("torrent:")
            pending_key = pending_selection_resource_key(info_hash, user_id)
            prepared = replace(
                prepared, resource_key=pending_key, lookup_keys=(pending_key,)
            )
        now_ms = self.clock_ms()
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            lookup_keys = prepared.lookup_keys or (prepared.resource_key,)
            latest = await repository.find_latest_subscription(
                resource_keys=lookup_keys, user_id=user_id
            )
            live = await repository.find_live_attempt(lookup_keys)
            completed = await repository.find_completed_attempt(lookup_keys)
            subscription_status = (
                None
                if latest is None
                else effective_task_status(latest.subscription_status, latest.attempt_status)
            )
            owns_content = (
                latest is not None
                and latest.completed_content_id is not None
                and await self.content_repository_factory(uow).find_user_file(
                    user_id=user_id, content_id=latest.completed_content_id
                )
                is not None
            )
            decision = decide_registration(
                attempt_status=None if live is None else live.status,
                subscription_status=subscription_status,
                content_available=completed is not None,
                owns_content=owns_content,
            )
            if decision.outcome is RegistrationOutcome.DUPLICATE:
                existing_task = cast(DownloadRecord, latest)
                return RegistrationResult(
                    existing_task.id, existing_task.attempt_id, existing_task.gid, decision.outcome, False
                )
            occupied_names = await repository.list_occupied_display_names(
                user_id, exclude_task_id=exclude_task_id
            )
            outcome = decision.outcome
            if outcome is RegistrationOutcome.ATTACHED_COMPLETED:
                follow_record = await repository.get_follow(
                    source_attempt_id=cast(AttemptRecord, completed).id, user_id=user_id
                )
                if follow_record is not None and not follow_record.source_delivered:
                    # 该用户的源 .torrent 从未交付（默认不保留源种子）：重复添加应新建源任务，
                    # 完成后由 follow.plan 复用或重建 BT 任务，不能把源文件挂成完成内容。
                    # 转向先于 add_user_file 与配额结算，配额与订阅只在最终路径结算一次。
                    outcome = RegistrationOutcome.CREATED
            if outcome is RegistrationOutcome.ATTACHED_COMPLETED:
                completed_attempt = cast(AttemptRecord, completed)
                content_id = cast(int, completed_attempt.completed_content_id)
                content = self.content_repository_factory(uow)
                existing_file = await content.find_user_file(user_id=user_id, content_id=content_id)
                if existing_file is not None:
                    # 已拥有内容：订阅直接显示该文件实际名称，不分配新名、不加引用。
                    attached_name = (
                        await content.get_user_file(user_id=user_id, file_id=existing_file)
                    ).display_name
                else:
                    attached_name = allocate_download_display_name(
                        prepared.display_name, occupied_names, prepared.allow_rename
                    )
                    await content.add_user_file(
                        user_id=user_id,
                        content_id=content_id,
                        display_name=attached_name,
                        now_ms=now_ms,
                    )
                content_view = await content.get_object(content_id)
                await self.quota_repository_factory(uow).complete_download(
                    user_id,
                    0,
                    content_size=content_view.size,
                    already_owned=existing_file is not None,
                )
                task_id = await repository.create_subscription(
                    attempt_id=completed_attempt.id,
                    user_id=user_id,
                    reserved_bytes=0,
                    display_name=attached_name,
                    display_uri=prepared.display_uri,
                    now_ms=now_ms,
                    status=SubscriptionStatus.COMPLETED,
                )
                return RegistrationResult(
                    task_id, completed_attempt.id, completed_attempt.gid, decision.outcome, False
                )
            if outcome is RegistrationOutcome.JOINED_LIVE:
                live_attempt = cast(AttemptRecord, live)
                joined_name = allocate_download_display_name(
                    prepared.display_name, occupied_names, prepared.allow_rename
                )
                reserved = live_attempt.total_length or 0
                if reserved:
                    await self.quota_repository_factory(uow).reserve(user_id, reserved)
                task_id = await repository.create_subscription(
                    attempt_id=live_attempt.id,
                    user_id=user_id,
                    reserved_bytes=reserved,
                    display_name=joined_name,
                    display_uri=prepared.display_uri,
                    now_ms=now_ms,
                )
                return RegistrationResult(task_id, live_attempt.id, live_attempt.gid, decision.outcome, False)
            # CREATED：在任何 source/attempt/配额写入前分配最终名并核对已知大小（严格冲突/超限整笔回滚）。
            final_name = allocate_download_display_name(
                prepared.display_name, occupied_names, prepared.allow_rename
            )
            maximum = self.settings().max_task_size
            if (
                prepared.total_bytes is not None
                and maximum > 0
                and prepared.total_bytes > maximum
            ):
                raise DomainError(
                    ErrorCode.TASK_TOO_LARGE, "下载超过系统单任务大小上限"
                )
            source = await repository.find_source(prepared.resource_key)
            if source is None:
                source_id = await repository.create_source(
                    kind=prepared.kind,
                    resource_key=prepared.resource_key,
                    payload_json=payload_json(prepared.payload),
                    options_json=payload_json(prepared.options),
                    selected_file_indexes_json=(
                        None
                        if prepared.selected_file_indexes is None
                        else payload_json(prepared.selected_file_indexes)
                    ),
                    display_name=prepared.display_name,
                    display_uri=prepared.display_uri,
                    now_ms=now_ms,
                )
            elif (
                source.kind != prepared.kind
                or source.detached_at_ms is not None
                or not source.payload
            ):
                # 磁力与默认种子共享一个资源键，但首次 RPC 与元数据生命周期按 kind 区分：
                # 来源载荷必须跟随最近一次创建请求的 kind，不能让种子请求按磁力来源提交。
                await repository.rebuild_source(
                    source_id=source.id,
                    resource_key=prepared.resource_key,
                    payload_json=payload_json(prepared.payload),
                    options_json=payload_json(prepared.options),
                    selected_file_indexes_json=(
                        None
                        if prepared.selected_file_indexes is None
                        else payload_json(prepared.selected_file_indexes)
                    ),
                    display_name=prepared.display_name,
                    display_uri=prepared.display_uri,
                )
                source_id = source.id
            else:
                source_id = source.id
            reserved = prepared.total_bytes or 0
            downloads = await repository.list_active_physical()
            packs = await self.pack_repository_factory(uow).list_active_physical()
            machine_available = available_machine_bytes(
                self.machine_space.machine_free_bytes(),
                self.settings().min_free_disk,
                downloads,
                packs,
            )
            if reserved > machine_available:
                raise DomainError(ErrorCode.PHYSICAL_SPACE_EXCEEDED, "机器可用空间不足")
            if reserved:
                await self.quota_repository_factory(uow).reserve(user_id, reserved)
            attempt_id = await repository.create_attempt(
                source_id=source_id,
                resource_key=prepared.resource_key,
                gid=uuid.uuid4().hex[:16],
                now_ms=now_ms,
                total_length=prepared.total_bytes,
                physical_reserved_bytes=reserved,
                # 磁力以 bt-metadata-only 只下元数据，体量小不需要准入暂停；METADATA_ADMISSION_PAUSED
                # 是升级前老磁力的 Legacy 标记（complete 时走跳过分支），新磁力不能带它入库。
                error_code=(
                    SELECTION_PAUSED
                    if pause_for_selection
                    else (None if prepared.kind == "magnet" else ADMISSION_PAUSED)
                ),
            )
            gid = self.planned_gid(attempt_id)
            await repository.set_planned_gid(attempt_id, gid)
            task_id = await repository.create_subscription(
                attempt_id=attempt_id,
                user_id=user_id,
                reserved_bytes=reserved,
                display_name=final_name,
                display_uri=prepared.display_uri,
                now_ms=now_ms,
            )
            registered = RegistrationResult(task_id, attempt_id, gid, outcome, True)
        if prepared.kind == "magnet":
            # aria2 的 bt-save-metadata 不建父目录，磁力元数据下载纯内存、不落其他文件：提交前先把 attempt 目录建好。
            self.machine_space.ensure_attempt_directory(registered.attempt_id)
        return registered

    async def _submit(self, pending: dict[int, DownloadWriteResult]) -> None:
        async with self.submission_lock:
            await self._submit_locked(pending)

    async def _submit_locked(self, pending: dict[int, DownloadWriteResult]) -> None:
        if not pending:
            return
        submissions: list[Submission] = []
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            for attempt_id in pending:
                attempt = await repository.get_attempt(attempt_id)
                if attempt.status in LIVE_ATTEMPT_STATUSES and attempt.submission_state == "planned":
                    submissions.append(await repository.get_submission(attempt_id))
        if not submissions:
            return
        try:
            trackers = await self.trackers.current()
            replies = await self.backend.submit_many(submissions, trackers=trackers)
            if len(replies) != len(submissions):
                raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "下载提交结果数量不完整")
            for submission, reply in zip(submissions, replies, strict=True):
                if reply.accepted and reply.gid != submission.gid:
                    raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "aria2 返回的 GID 不匹配")
            for submission, reply in zip(submissions, replies, strict=True):
                if not reply.accepted:
                    await self._reject_submission(submission, reply, pending)
                    continue
                if not await self.backend.confirm(gid=submission.gid):
                    raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "下载提交后无法确认")
                async with self.uow_factory() as uow:
                    await self.repository_factory(uow).mark_submitted(submission.attempt_id)
        except DomainError as error:
            if error.code is not ErrorCode.SUBMISSION_UNCERTAIN:
                raise
            async with self.uow_factory() as uow:
                repository = self.repository_factory(uow)
                for submission in submissions:
                    await repository.mark_uncertain(submission.attempt_id)
            raise DomainError(ErrorCode.SUBMISSION_UNCERTAIN, "下载结果暂无法确认，将在恢复时核对") from None

    async def _reject_submission(
        self,
        submission: Submission,
        reply: BackendSubmissionResult,
        pending: dict[int, DownloadWriteResult],
    ) -> None:
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).fail_attempt(
                submission.attempt_id,
                error_code=reply.error_code or "aria2_rejected",
                now_ms=self.clock_ms(),
            )
        pending[submission.attempt_id] = replace(
            pending[submission.attempt_id],
            accepted=False,
            error_code=reply.error_code or "aria2_rejected",
            message="aria2 拒绝了下载提交",
        )

    async def create_uris(
        self, *, user_id: int, items: list[UriDownloadInput], submit: bool = True
    ) -> list[DownloadWriteResult]:
        """`submit=False` 只登记不提交（RPC 面“登记即返回”），提交交给恢复循环。

        预检是真实上游请求，在锁外执行：锁只保护登记与 aria2 提交，慢预检不阻塞取消、重试与恢复提交。
        """
        if not 1 <= len(items) <= 30:
            raise DomainError(ErrorCode.INVALID_INPUT, "每批必须包含 1 到 30 个下载")
        prepared: list[PreparedDownload | DomainError] = []
        seen: set[str] = set()
        for item in items:
            try:
                plan = plan_uri_download(item.uri, item.options)
                if plan.charge_key not in seen:
                    # 限流在预检前扣：预检是真实上游请求，不得绕过每用户创建配额。
                    self.rate_limiter.check_create_task(user_id=user_id)
                    seen.add(plan.charge_key)
                prepared.append(
                    await prepare_uri_download(
                        plan,
                        user_id=user_id,
                        preflight=self.preflight,
                        max_bytes=self.settings().max_task_size,
                    )
                )
            except DomainError as error:
                prepared.append(error)
        lock = self.submission_lock if submit else nullcontext()
        async with lock:
            results: list[DownloadWriteResult] = []
            pending: dict[int, DownloadWriteResult] = {}
            for outcome in prepared:
                if isinstance(outcome, DomainError):
                    results.append(
                        DownloadWriteResult(
                            accepted=False, error_code=outcome.code.value, message=str(outcome)
                        )
                    )
                    continue
                try:
                    registered = await self._register(user_id=user_id, prepared=outcome)
                    result = DownloadWriteResult(
                        accepted=True,
                        task_id=registered.task_id,
                        attempt_id=registered.attempt_id,
                        outcome=registered.outcome,
                    )
                    if registered.should_submit:
                        pending[registered.attempt_id] = result
                except DomainError as error:
                    result = DownloadWriteResult(
                        accepted=False, error_code=error.code.value, message=str(error)
                    )
                results.append(result)
            if submit:
                await self._submit_locked(pending)
            return [
                pending.get(result.attempt_id, result)
                if result.attempt_id is not None and result.outcome is RegistrationOutcome.CREATED
                else result
                for result in results
            ]

    async def preview_torrent(self, *, user_id: int, payload_base64: str) -> TorrentMetadata:
        self.rate_limiter.check_create_torrent(user_id=user_id)
        return await parse_torrent_offload(payload_base64)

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
    ) -> DownloadWriteResult:
        """`submit=False` 的语义见 `create_uris`。"""
        if check_rate_limit:
            self.rate_limiter.check_create_torrent(user_id=user_id)
        metadata = await parse_torrent_offload(payload_base64, selected_file_indexes)
        lock = self.submission_lock if submit else nullcontext()
        async with lock:
            registered = await self._register(
                user_id=user_id,
                prepared=prepare_torrent_download(metadata, allow_rename=allow_rename),
                pause_for_selection=pause_for_selection,
                inherited_display_name=inherited_display_name,
                exclude_task_id=exclude_task_id,
            )
            result = DownloadWriteResult(
                accepted=True,
                task_id=registered.task_id,
                attempt_id=registered.attempt_id,
                outcome=registered.outcome,
            )
            if registered.should_submit and submit:
                pending = {registered.attempt_id: result}
                await self._submit_locked(pending)
                return pending[registered.attempt_id]
            return result

    async def create_uploaded_torrent(
        self,
        *,
        user_id: int,
        payload_base64: str,
        allow_rename: bool = True,
        submit: bool = True,
        check_rate_limit: bool = True,
    ) -> DownloadWriteResult:
        """上传种子的入口：跟随前选文件偏好开启时建待选择的 BT 任务，关闭时建全部文件的任务。

        用户主动上传是用户发起的创建，与 HTTP 跟随（系统发起，免限流）不同：两条路径都在这里
        计一次 create_torrent 限流，偏好关闭时不再由 create_torrent 重复计。
        """
        if check_rate_limit:
            self.rate_limiter.check_create_torrent(user_id=user_id)
        follow = self.follow
        if (
            follow is not None
            and (await self.preferences(user_id)).select_files_before_follow
        ):
            item = await follow.plan_uploaded(
                user_id=user_id, payload_base64=payload_base64, allow_rename=allow_rename
            )
            if item.follow.bt_task_id is None or item.follow.state is FollowState.FAILED:
                return DownloadWriteResult(
                    accepted=False,
                    error_code=item.follow.error_code or FOLLOW_CREATE_FAILED,
                    message="未创建种子任务，请检查下载偏好后重试",
                )
            async with self.uow_factory() as uow:
                record = await self.repository_factory(uow).get_task(
                    user_id=user_id, task_id=item.follow.bt_task_id
                )
            return DownloadWriteResult(
                accepted=True, task_id=item.follow.bt_task_id, attempt_id=record.attempt_id
            )
        return await self.create_torrent(
            user_id=user_id,
            payload_base64=payload_base64,
            selected_file_indexes=None,
            allow_rename=allow_rename,
            submit=submit,
            check_rate_limit=False,
        )

    async def retry(
        self, *, user_id: int, task_id: int, allow_rename: bool = True
    ) -> DownloadWriteResult:
        self.rate_limiter.check_create_task(user_id=user_id)
        async with self.uow_factory() as uow:
            repository = self.repository_factory(uow)
            record = await repository.get_task(user_id=user_id, task_id=task_id)
            require_retryable(effective_task_status(record.subscription_status, record.attempt_status))
            source = await repository.get_source_for_attempt(record.attempt_id)
        requires_selection = (
            await self.follow.retry_requires_selection(task_id)
            if self.follow is not None
            else False
        )
        # 重试以当前任务名为本用户请求名，并注入本次调用策略（D1/D7）。
        prepared = replace(
            await _from_source(source),
            display_name=record.name,
            total_bytes=record.total_bytes,
            allow_rename=allow_rename,
        )
        if prepared.kind == "http" and prepared.payload.get("preflighted") is not True:
            # 升级前的 HTTP 来源：重提前预检并改写共享来源的载荷，否则 aria2 直连拿不到预检后的最终地址。
            prepared = await self._preflight_legacy_http(
                user_id=user_id, source=source, prepared=prepared
            )
        async with self.submission_lock:
            registered = await self._register(
                user_id=user_id,
                prepared=prepared,
                pause_for_selection=requires_selection,
            )
            result = DownloadWriteResult(
                accepted=True,
                task_id=registered.task_id,
                attempt_id=registered.attempt_id,
                outcome=registered.outcome,
            )
            if registered.should_submit:
                pending = {registered.attempt_id: result}
                await self._submit_locked(pending)
                result = pending[registered.attempt_id]
            if self.follow is not None:
                await self.follow.on_task_retried(
                    old_task_id=task_id,
                    new_task_id=registered.task_id,
                    requires_selection=requires_selection,
                )
            return result

    async def _preflight_legacy_http(
        self, *, user_id: int, source: SourceRecord, prepared: PreparedDownload
    ) -> PreparedDownload:
        uris = http_payload_uris(prepared.payload)
        original = prepared.payload.get("original_uris")
        result = await self.preflight.payload(
            user_id=user_id,
            uris=uris,
            options=prepared.options,
            max_bytes=self.settings().max_task_size,
            original_uris=cast(list[str], original) if isinstance(original, list) else uris,
        )
        async with self.uow_factory() as uow:
            await self.repository_factory(uow).rewrite_http_payload(
                source.id, payload_json(result.as_payload())
            )
        # 写入键仍是旧键（attempt 复合外键要求与 source 行一致），去重查询同时带上新键。
        return replace(
            prepared,
            payload=result.as_payload(),
            total_bytes=result.declared_size,
            lookup_keys=(http_resource_key(result.uris, prepared.options), prepared.resource_key),
        )

    async def cancel(
        self, *, user_id: int, task_ids: list[int]
    ) -> list[DownloadWriteResult]:
        if not 1 <= len(task_ids) <= 1000:
            raise DomainError(ErrorCode.INVALID_INPUT, "每批必须包含 1 到 1000 个任务")
        # 锁内只做状态变更：recover 的提交候选查询必须看到取消后的 CANCELLED，才不会把
        # 已取消的 attempt 再提交给 aria2。网络停止与确认放锁外并发，aria2 不可达时不阻塞提交。
        results: list[DownloadWriteResult | None] = [None] * len(task_ids)
        pending_stops: list[tuple[int, CancellationResult]] = []
        async with self.submission_lock:
            for index, task_id in enumerate(task_ids):
                try:
                    async with self.uow_factory() as uow:
                        cancellation = await self.repository_factory(uow).cancel_subscription(
                            user_id=user_id, task_id=task_id, now_ms=self.clock_ms()
                        )
                except DomainError as error:
                    results[index] = DownloadWriteResult(
                        accepted=False,
                        task_id=task_id,
                        error_code=error.code.value,
                        message=str(error),
                    )
                    continue
                except Exception as error:
                    logger.warning(
                        "逐项取消失败 user_id=%s task_id=%s error_type=%s",
                        user_id,
                        task_id,
                        type(error).__name__,
                    )
                    results[index] = DownloadWriteResult(
                        accepted=False,
                        task_id=task_id,
                        error_code=ErrorCode.INVALID_STATE.value,
                        message="取消未完成，请重试",
                    )
                    continue
                # 取消事务已提交，先固定停止义务，跟随失败不得撤掉停止或改写受理结果。
                if cancellation.stop_attempt:
                    pending_stops.append((index, cancellation))
                else:
                    results[index] = DownloadWriteResult(
                        accepted=True, task_id=task_id, stop_confirmed=True
                    )
                if self.follow is not None:
                    try:
                        await self.follow.on_task_cancelled(
                            user_id=user_id, task_id=task_id
                        )
                    except Exception as error:
                        logger.warning(
                            "取消跟随收口失败 user_id=%s task_id=%s error_type=%s",
                            user_id,
                            task_id,
                            type(error).__name__,
                        )
        finished = await asyncio.gather(
            *(self._finish_cancellation(cancellation) for _, cancellation in pending_stops),
            return_exceptions=True,
        )
        for (index, _cancellation), result in zip(pending_stops, finished, strict=True):
            if isinstance(result, BaseException):
                raise result
            results[index] = result
        return cast(list[DownloadWriteResult], results)

    async def _finish_cancellation(self, cancellation: CancellationResult) -> DownloadWriteResult:
        stop_confirmed = True
        try:
            try:
                await self.backend.stop(gid=cancellation.gid)
            except Exception as error:
                stop_confirmed = False
                logger.warning(
                    "取消已受理但引擎未确认停止 attempt_id=%s gid=%s error_type=%s",
                    cancellation.attempt_id,
                    cancellation.gid,
                    type(error).__name__,
                )
            async with self.uow_factory() as uow:
                repository = self.repository_factory(uow)
                if stop_confirmed:
                    await repository.mark_stop_confirmed(cancellation.attempt_id)
                else:
                    await repository.mark_stop_uncertain(cancellation.attempt_id)
            # 结算落库后经公开带锁入口扇出终态：停止失败也广播库里的取消终态，其他标签页不再显示进行中。
            await self.attempt_broadcast.broadcast_attempt(cancellation.attempt_id)
            return DownloadWriteResult(
                accepted=True, task_id=cancellation.task_id, stop_confirmed=stop_confirmed
            )
        except DomainError as error:
            return DownloadWriteResult(
                accepted=False,
                task_id=cancellation.task_id,
                error_code=error.code.value,
                message=str(error),
            )
        except Exception as error:
            logger.warning(
                "取消停止结算失败 attempt_id=%s gid=%s error_type=%s",
                cancellation.attempt_id,
                cancellation.gid,
                type(error).__name__,
            )
            return DownloadWriteResult(
                accepted=False,
                task_id=cancellation.task_id,
                error_code=ErrorCode.INVALID_STATE.value,
                message="停止结果确认失败，请重试",
            )
